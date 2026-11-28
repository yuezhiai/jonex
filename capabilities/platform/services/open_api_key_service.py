"""开放 API Key 管理服务。

设计要点：

* Key 明文形如 ``yxa_<32 字节 URL-safe 随机串>``，库里只存 HMAC-SHA256 哈希
  （与 MCP Key 同算法），``key_prefix`` 只存明文前 8 位。
* 状态是**派生**的，不落库：``revoked > expired > disabled > active``。
* 创建幂等：同 ``(tenant_id, client_request_id)`` 同载荷重放原结果（不再返回明文），
  不同载荷返回 409（``reason=duplicate_request``）。
* 授权两个维度：服务授权（``call`` / ``view``）与知识库授权（服务 × 库 × 可写）。
  显式提交时全量替换；取消服务授权会按服务维度清理其知识库授权。
* 审计失败不阻塞业务（与 MCP Key 同口径）。
"""

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.dtos.open_api_key_dto import (
    OpenApiKeyCreateRequest,
    OpenApiKeyCreateResponse,
    OpenApiKeyQuota,
    OpenApiKeyResponse,
    OpenApiKeyUpdateRequest,
)
from capabilities.platform.models.open_api_key import OpenApiKey
from capabilities.platform.repository.open_api_key_repository import (
    OpenApiKbGrantRepository,
    OpenApiKeyRepository,
    OpenApiServiceGrantRepository,
)
from jonex_core.common.crypto import generate_open_api_key, hash_mcp_key
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    QuotaExceededError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant
from jonex_core.security.user_auth import get_user_auth

logger = logging.getLogger(__name__)

#: 新建/重建 Key 的默认有效期（不传 expires_at 时）
DEFAULT_TTL_DAYS = 365

#: 复核状态取值（列上无枚举约束，服务层统一用这两个值）
REVIEW_NORMAL = "normal"
REVIEW_NEEDS_REVIEW = "needs_review"

#: 单租户开放 API Key 数量上限；<=0 表示不限量。
QUOTA_ENV = "OPEN_API_MAX_KEYS_PER_TENANT"
DEFAULT_MAX_KEYS_PER_TENANT = 100


def max_keys_per_tenant() -> int:
    """读取配额上限（每次现读，测试与运行期都可用环境变量调整）。"""
    raw = os.getenv(QUOTA_ENV)
    if raw is None or not str(raw).strip():
        return DEFAULT_MAX_KEYS_PER_TENANT
    try:
        return int(str(raw).strip())
    except ValueError:
        logger.warning("非法的 %s=%r，回退默认值 %s", QUOTA_ENV, raw, DEFAULT_MAX_KEYS_PER_TENANT)
        return DEFAULT_MAX_KEYS_PER_TENANT

_KbRow = tuple[str, str, int]  # (service_id, knowledge_base_id, can_write)


class OpenApiKeyService:
    """开放 API Key 管理服务。"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.key_repo = OpenApiKeyRepository(session)
        self.service_grant_repo = OpenApiServiceGrantRepository(session)
        self.kb_grant_repo = OpenApiKbGrantRepository(session)
        self.user_auth = get_user_auth()

    # ---------------- 操作者与校验 ----------------

    def _operator(self, authorization_header: str | None) -> str:
        """从 Authorization 提取操作者名；测试 token / 解码失败统一回落 ``test_token``。"""
        if not authorization_header or not authorization_header.startswith("Bearer "):
            return "test_token"
        token = authorization_header[7:]
        if not token or token.startswith("jonex_test_"):
            return "test_token"
        try:
            username = self.user_auth.decode_token(token).get("username")
            return username or "test_token"
        except Exception:
            logger.warning("开放 API Key 操作者解析失败，回落 test_token", exc_info=True)
            return "test_token"

    async def _validate_space_id(self, tenant_id: str, space_id: str) -> None:
        """校验空间属于当前租户且未删除（跨 schema 只读）。"""
        result = await self.session.execute(
            sa_text(
                "SELECT 1 FROM knowledge_base.spaces "
                "WHERE id = :sid AND tenant_id = :tid AND is_deleted = 0"
            ),
            {"sid": space_id, "tid": tenant_id},
        )
        if result.first() is None:
            raise InvalidParameterError(
                message=f"space_id 不存在或不属于当前租户: {space_id}",
                details={"space_id": space_id},
            )

    async def _validate_services_in_space(
        self, tenant_id: str, space_id: str, service_ids: Iterable[str]
    ) -> None:
        """校验服务都属于指定空间（跨 schema 只读）。"""
        service_ids = list(dict.fromkeys(service_ids))
        if not service_ids:
            return
        result = await self.session.execute(
            sa_text(
                "SELECT id FROM knowledge_base.services "
                "WHERE id = ANY(:sids) AND tenant_id = :tid "
                "AND space_id = :sid AND is_deleted = 0"
            ),
            {"sids": service_ids, "tid": tenant_id, "sid": space_id},
        )
        found = {row[0] for row in result.fetchall()}
        missing = sorted(set(service_ids) - found)
        if missing:
            raise InvalidParameterError(
                message=f"以下 service_id 不在指定空间内: {', '.join(missing)}",
                details={"space_id": space_id, "missing_service_ids": missing},
            )

    async def _validate_kb_grants(
        self, tenant_id: str, space_id: str, kb_grants: list[_KbRow]
    ) -> None:
        """校验知识库授权：库必须属于同租户同空间，且被该服务关联。

        只信任实时关联（service_knowledge_bases），不使用授权表快照。
        """
        if not kb_grants:
            return
        service_ids = sorted({sid for sid, _kb, _cw in kb_grants})
        kb_ids = sorted({kb for _sid, kb, _cw in kb_grants})
        result = await self.session.execute(
            sa_text(
                "SELECT skb.service_id, skb.kb_id "
                "FROM knowledge_base.service_knowledge_bases skb "
                "JOIN knowledge_base.knowledge_info ki ON ki.id = skb.kb_id "
                "WHERE skb.tenant_id = :tid AND skb.service_id = ANY(:sids) "
                "AND skb.kb_id = ANY(:kb_ids) AND skb.is_deleted = 0 "
                "AND ki.tenant_id = :tid AND ki.space_id = :sid AND ki.is_deleted = 0"
            ),
            {"tid": tenant_id, "sids": service_ids, "kb_ids": kb_ids, "sid": space_id},
        )
        found = {(row[0], row[1]) for row in result.fetchall()}
        missing = sorted(
            {f"{sid}/{kb}" for sid, kb, _cw in kb_grants if (sid, kb) not in found}
        )
        if missing:
            raise InvalidParameterError(
                message=f"以下知识库未关联到对应服务或不在指定空间内: {', '.join(missing)}",
                details={"missing_kb_grants": missing},
            )

    # ---------------- 操作者授权范围（fail-closed） ----------------

    def _operator_user_id(self, authorization_header: str | None) -> Optional[int]:
        """从 Authorization 解析操作者的数字用户 id。

        返回 ``None`` 表示**没有用户上下文**：请求未带 Authorization，或携带的是
        测试 token（``jonex_test_*``，生产由 ``require_test_token_allowed`` 拦截）。
        这两种情况只可能来自路由层已通过 ``require_permission`` 的调试 / 内部通道，
        授权范围校验跳过。

        ⚠️ 携带了真实 Bearer token 却解析不出 ``sub`` 时**必须拒绝**：
        否则伪造 / 异常 token 恰好绕过路由层时，会退化成「无用户 ⇒ 不校验」的提权路径。
        """
        if not authorization_header or not authorization_header.startswith("Bearer "):
            return None
        token = authorization_header[7:].strip()
        if not token or token.startswith("jonex_test_"):
            return None
        try:
            payload = self.user_auth.decode_token(token)
        except Exception:
            logger.warning("开放 API Key 操作者身份解析失败，拒绝授权变更")
            raise PermissionDeniedError(
                message="无法识别操作者身份，拒绝变更开放 API Key 授权",
                details={"reason": "operator_unresolved"},
            )
        raw = payload.get("sub")
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise PermissionDeniedError(
                message="操作者身份缺少有效用户标识，拒绝变更开放 API Key 授权",
                details={"reason": "operator_invalid_subject"},
            )

    async def _load_operator_scope(
        self, tenant_id: str, user_id: int
    ) -> tuple[Optional[set[str]], Optional[set[str]], Optional[set[str]]]:
        """返回 ``(可管理空间, 可见空间, 可访问知识库)``；元素为 ``None`` 表示不受限。

        判定口径与 knowledge_base 的空间 / KB 权限保持同源语义，但**直接查表**
        （跨 schema 只读）而不是 import knowledge_base 的服务层 —— 平台镜像不带
        KB 的完整依赖链，为一次判定拖入 `reasoner` 等模块会让容器起不来。

        - 可管理空间：``space_permissions.role = 'space_manager'``（授权写入用）；
        - 可见空间：``space_manager`` 或 ``member``，且空间未删除、状态为 active
          （**开放 API Key 列表与单条读取的收敛依据**，与
          `space_permission_service.get_visible_space_ids` 同口径）；
        - 可访问知识库：可见空间内未删除 KB ∪ 单独授权的 KB
          （后者是叠加授权，不受空间可见性约束）。

        三个 ``None`` 只在租户管理员时同时出现；其余情况都是实际集合（可能为空）。
        """
        from jonex_core.common.tenant_admin import is_tenant_admin

        if await is_tenant_admin(tenant_id, str(user_id)):
            return None, None, None

        uid = str(user_id)
        writable_result = await self.session.execute(
            sa_text(
                "SELECT DISTINCT space_id FROM knowledge_base.space_permissions "
                "WHERE tenant_id = :tid AND user_id = :uid "
                "AND role = 'space_manager' AND is_deleted = 0"
            ),
            {"tid": tenant_id, "uid": uid},
        )
        writable = {row[0] for row in writable_result.fetchall()}

        visible_result = await self.session.execute(
            sa_text(
                "SELECT DISTINCT sp.space_id FROM knowledge_base.space_permissions sp "
                "JOIN knowledge_base.spaces s "
                "  ON s.id = sp.space_id AND s.tenant_id = sp.tenant_id "
                "WHERE sp.tenant_id = :tid AND sp.user_id = :uid "
                "AND sp.role IN ('space_manager', 'member') AND sp.is_deleted = 0 "
                "AND s.is_deleted = 0 AND s.status = 'active'"
            ),
            {"tid": tenant_id, "uid": uid},
        )
        visible = {row[0] for row in visible_result.fetchall()}

        accessible: set[str] = set()
        if visible:
            kb_result = await self.session.execute(
                sa_text(
                    "SELECT id FROM knowledge_base.knowledge_info "
                    "WHERE tenant_id = :tid AND space_id = ANY(:sids) "
                    "AND is_deleted = 0"
                ),
                {"tid": tenant_id, "sids": sorted(visible)},
            )
            accessible = {row[0] for row in kb_result.fetchall()}
        granted_result = await self.session.execute(
            sa_text(
                "SELECT kb_id FROM knowledge_base.kb_permissions "
                "WHERE tenant_id = :tid AND user_id = :uid AND is_deleted = 0"
            ),
            {"tid": tenant_id, "uid": uid},
        )
        accessible.update(row[0] for row in granted_result.fetchall())
        return writable, visible, accessible

    async def _assert_grant_authority(
        self,
        tenant_id: str,
        operator_user_id: Optional[int],
        space_id: Optional[str],
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
    ) -> None:
        """保存前 fail-closed：操作者不得授出超出自身范围的权限。

        越界项**一次全部收集**后整单拒绝（403），不做部分保存：
        部分保存会让「哪些授权生效了」依赖遍历顺序，排查时无法复现。

        四条判据：
        1. Key 所属空间必须是操作者可管理的空间；
        2. 待授服务所在空间必须是操作者可管理的空间；
        3. 待授知识库必须是操作者可访问的知识库；
        4. 待授知识库必须实时关联到对应服务（由 ``_validate_kb_grants`` 负责）。
        """
        if operator_user_id is None:
            return

        writable, _visible, accessible = await self._load_operator_scope(
            tenant_id, operator_user_id
        )

        out_of_scope_spaces: list[str] = []
        out_of_scope_services: list[str] = []
        if writable is not None:
            if space_id and space_id not in writable:
                out_of_scope_spaces.append(space_id)
            service_ids = sorted({sid for sid, _pl in services})
            if service_ids:
                rows = await self.session.execute(
                    sa_text(
                        "SELECT id, space_id FROM knowledge_base.services "
                        "WHERE id = ANY(:sids) AND tenant_id = :tid AND is_deleted = 0"
                    ),
                    {"sids": service_ids, "tid": tenant_id},
                )
                for service_id, service_space_id in rows.fetchall():
                    if service_space_id not in writable:
                        out_of_scope_services.append(service_id)

        out_of_scope_kbs: list[str] = []
        if accessible is not None:
            out_of_scope_kbs = sorted(
                {kb for _sid, kb, _cw in kb_grants if kb not in accessible}
            )

        if out_of_scope_spaces or out_of_scope_services or out_of_scope_kbs:
            raise PermissionDeniedError(
                message=(
                    "存在超出操作者权限范围的授权项，已整单拒绝: "
                    f"spaces={out_of_scope_spaces or '[]'}, "
                    f"services={out_of_scope_services or '[]'}, "
                    f"knowledge_bases={out_of_scope_kbs or '[]'}"
                ),
                details={
                    "reason": "grant_out_of_scope",
                    "out_of_scope_space_ids": sorted(set(out_of_scope_spaces)),
                    "out_of_scope_service_ids": sorted(set(out_of_scope_services)),
                    "out_of_scope_kb_ids": out_of_scope_kbs,
                },
            )

    @staticmethod
    def _assert_view_level_has_no_write(
        services: list[tuple[str, str]], kb_grants: list[_KbRow]
    ) -> None:
        """``view`` 档服务不允许配置任何写入授权。

        写入能力由 KB 授权的 ``can_write`` 表达；``view`` 本身已表示「不可检索」，
        再挂写入授权会让权限语义自相矛盾（前端按档位展示也会错位）。
        """
        view_service_ids = {sid for sid, level in services if level == "view"}
        violating = sorted(
            {kb for sid, kb, can_write in kb_grants if can_write and sid in view_service_ids}
        )
        if violating:
            raise InvalidParameterError(
                message=(
                    "view 档服务下不允许配置写入授权: "
                    f"{', '.join(violating)}"
                ),
                details={"view_service_ids": sorted(view_service_ids), "kb_ids": violating},
            )

    # ---------------- 内部工具 ----------------

    @staticmethod
    def _normalize_services(items) -> list[tuple[str, str]]:
        return [(i.service_id, i.permission_level) for i in items]

    @staticmethod
    def _normalize_kb_grants(items) -> list[_KbRow]:
        return [
            (i.service_id, i.knowledge_base_id, int(i.can_write)) for i in items
        ]

    @staticmethod
    def _norm_dt(value: Optional[datetime]) -> Optional[datetime]:
        """把时间归一化为 UTC aware，避免「客户端未带时区、库里带时区」被误判为不同载荷。"""
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _fingerprint(
        cls,
        *,
        name: str,
        note: Optional[str],
        space_id: Optional[str],
        expires_at: Optional[datetime],
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
    ) -> tuple:
        """幂等判定用指纹：同键请求的载荷必须逐字段一致。"""
        return (
            name,
            note,
            space_id,
            cls._norm_dt(expires_at),
            tuple(sorted(services)),
            tuple(sorted(kb_grants)),
        )

    def _build_response(
        self,
        key: OpenApiKey,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
    ) -> OpenApiKeyResponse:
        return OpenApiKeyResponse(
            id=key.id,
            name=key.name or "",
            note=key.note,
            key_prefix=key.key_prefix or "",
            space_id=key.space_id,
            service_permissions=[
                {"service_id": sid, "permission_level": pl} for sid, pl in services
            ],
            kb_grants=[
                {
                    "service_id": sid,
                    "knowledge_base_id": kb,
                    "can_write": int(can_write),
                }
                for sid, kb, can_write in kb_grants
            ],
            status=OpenApiKey._derive_status(key),
            review_status=key.review_status or "normal",
            client_request_id=key.client_request_id,
            created_by=key.created_by,
            created_at=key.created_at,
            expires_at=key.expires_at,
            disabled_at=key.disabled_at,
            revoked_at=key.revoked_at,
            revoked_by=key.revoked_by,
            last_used_at=key.last_used_at,
            last_used_ip=key.last_used_ip,
        )

    async def _quota(self, tenant_id: str) -> OpenApiKeyQuota:
        """当前配额快照；``limit<=0`` 时 ``remaining`` 为 -1（不限量）。"""
        limit = max_keys_per_tenant()
        used = await self.key_repo.count_quota_usage(tenant_id)
        remaining = -1 if limit <= 0 else max(limit - used, 0)
        return OpenApiKeyQuota(limit=limit, used=used, remaining=remaining)

    async def _grants_of(
        self, key_id: str
    ) -> tuple[list[tuple[str, str]], list[_KbRow]]:
        services = await self.service_grant_repo.get_grants(key_id)
        kb_grants = await self.kb_grant_repo.get_grants(key_id)
        return services, kb_grants

    async def _replace_kb_grants(self, key_id: str, target: list[_KbRow]) -> None:
        """全量替换知识库授权：先按现有服务清空，再按服务分组写入。"""
        old = await self.kb_grant_repo.get_grants(key_id)
        for service_id in {row[0] for row in old}:
            await self.kb_grant_repo.remove_service_grants(key_id, service_id)

        grouped: dict[str, list[tuple[str, int]]] = {}
        for service_id, kb_id, can_write in target:
            grouped.setdefault(service_id, []).append((kb_id, can_write))
        for service_id, rows in grouped.items():
            await self.kb_grant_repo.set_grants(key_id, service_id, rows)

    async def _record_audit(
        self,
        *,
        tenant_id: str,
        action: str,
        key_id: str,
        operator: str,
        ip: str | None = None,
        request_params: dict | None = None,
    ) -> None:
        try:
            from capabilities.platform.services.audit_log_service import AuditLogService

            await AuditLogService(self.session).record(
                tenant_id=tenant_id,
                log_type="OPEN_API_KEY",
                action=action,
                resource="open_api_key",
                resource_id=key_id,
                username=operator,
                ip=ip,
                request_params=request_params,
                sync=True,
            )
        except Exception:
            logger.warning("开放 API Key 审计写入失败（不阻塞业务）action=%s", action)

    async def _get_key_or_404(self, tenant_id: str, key_id: str) -> OpenApiKey:
        key = await self.key_repo.get_by_id(key_id, tenant_id)
        if key is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )
        return key

    async def _get_key_for_operator(
        self, tenant_id: str, key_id: str, authorization_header: str | None
    ) -> OpenApiKey:
        """取 Key 并校验操作者对**它所属空间**有可见权限（领域空间隔离）。

        越权一律回 **404**，与「Key 不存在」同形：详情接口按 ``key_id`` 直取，
        若区分 403/404，就能靠状态码枚举出「这个 id 存在、只是我看不到」。
        这与知识库侧 ``require_space_visible`` 的防探测口径一致。

        操作者身份解析不出（无 ``Authorization``、dev 测试 token）时跳过空间校验，
        与 ``_operator_user_id`` 的既有语义一致 —— 这类调用没有真实用户 id，
        无法判定可见空间；生产入口由 ``require_test_token_allowed`` 拦截。
        """
        key = await self._get_key_or_404(tenant_id, key_id)
        operator_user_id = self._operator_user_id(authorization_header)
        if operator_user_id is None:
            return key

        _writable, visible, _accessible = await self._load_operator_scope(
            tenant_id, operator_user_id
        )
        if visible is not None and key.space_id not in visible:
            logger.warning(
                "开放 API Key 跨空间访问被拒: key=%s operator=%s",
                key_id,
                operator_user_id,
            )
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )
        return key

    @staticmethod
    def _conflict(message: str, reason: str, **details) -> ResourceConflictError:
        return ResourceConflictError(
            message=message, details={"reason": reason, **details}
        )

    # ---------------- CRUD ----------------

    async def create(
        self,
        tenant_id: str,
        req: OpenApiKeyCreateRequest,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> dict:
        """创建 Key：校验 → 幂等预查 → 生成 → 写授权 → 审计 → 一次性明文。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)

        services = self._normalize_services(req.service_permissions)
        kb_grants = self._normalize_kb_grants(req.kb_grants)

        if not services and not kb_grants:
            raise InvalidParameterError(
                message="至少需要一个服务授权（service_permissions）或知识库授权（kb_grants）",
                details={"space_id": req.space_id},
            )
        granted_service_ids = {sid for sid, _pl in services}
        orphan_kbs = sorted({sid for sid, _kb, _cw in kb_grants} - granted_service_ids)
        if orphan_kbs:
            raise InvalidParameterError(
                message=f"知识库授权引用了未授权的服务: {', '.join(orphan_kbs)}",
                details={"service_ids": orphan_kbs},
            )

        await self._validate_space_id(tenant_id, req.space_id)
        await self._validate_services_in_space(
            tenant_id, req.space_id, granted_service_ids
        )
        await self._validate_kb_grants(tenant_id, req.space_id, kb_grants)
        self._assert_view_level_has_no_write(services, kb_grants)
        await self._assert_grant_authority(
            tenant_id,
            self._operator_user_id(authorization_header),
            req.space_id,
            services,
            kb_grants,
        )

        incoming = self._fingerprint(
            name=req.name,
            note=req.note,
            space_id=req.space_id,
            expires_at=req.expires_at,
            services=services,
            kb_grants=kb_grants,
        ) if req.client_request_id else None

        existing = await self.key_repo.get_by_client_request_id(
            tenant_id, req.client_request_id
        )
        if existing is not None:
            existing_services, existing_kbs = await self._grants_of(existing.id)
            if self._fingerprint(
                name=existing.name or "",
                note=existing.note,
                space_id=existing.space_id,
                expires_at=existing.expires_at,
                services=existing_services,
                kb_grants=existing_kbs,
            ) == incoming:
                replay = self._build_response(
                    existing, existing_services, existing_kbs
                )
                return OpenApiKeyCreateResponse(
                    **replay.dict(),
                    plaintext=None,
                    idempotent=True,
                    quota=await self._quota(tenant_id),
                ).dict()
            raise self._conflict(
                "同一 client_request_id 的请求载荷与已有 Key 不一致",
                "duplicate_request",
                client_request_id=req.client_request_id,
            )

        # 配额校验放在幂等预查之后：重放不新建 Key，不该被上限挡住。
        limit = max_keys_per_tenant()
        if limit > 0:
            # 计数与插入必须在同一把租户级锁内，否则并发创建会各自读到 limit-1
            # 然后各插一把，上限被突破。
            await self.key_repo.lock_tenant_quota(tenant_id)
            used = await self.key_repo.count_quota_usage(tenant_id)
            if used >= limit:
                raise QuotaExceededError(
                    message=translate(
                        "err.open_api.key_quota_exceeded",
                        params={"used": used, "limit": limit},
                        fallback=(
                            f"开放 API Key 已达数量上限（{used}/{limit}），"
                            "请先撤销不再使用的 Key 再创建"
                        ),
                    ),
                    details={"limit": limit, "used": used, "remaining": 0},
                )

        plaintext = generate_open_api_key()
        savepoint = await self.session.begin_nested()
        try:
            key = await self.key_repo.create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                name=req.name,
                note=req.note,
                key_prefix=plaintext[:8],
                key_hash=hash_mcp_key(plaintext),
                space_id=req.space_id,
                client_request_id=req.client_request_id,
                created_by=operator,
                created_at=datetime.now(timezone.utc),
                expires_at=self._norm_dt(req.expires_at),
                review_status="normal",
                is_deleted=0,
            )
            await savepoint.commit()
        except IntegrityError:
            # 并发同键创建：回滚本次插入后重读，按幂等规则返回或报冲突
            await savepoint.rollback()
            existing = await self.key_repo.get_by_client_request_id(
                tenant_id, req.client_request_id
            )
            if existing is None:
                raise
            existing_services, existing_kbs = await self._grants_of(existing.id)
            if self._fingerprint(
                name=existing.name or "",
                note=existing.note,
                space_id=existing.space_id,
                expires_at=existing.expires_at,
                services=existing_services,
                kb_grants=existing_kbs,
            ) == incoming:
                replay = self._build_response(
                    existing, existing_services, existing_kbs
                )
                return OpenApiKeyCreateResponse(
                    **replay.dict(),
                    plaintext=None,
                    idempotent=True,
                    quota=await self._quota(tenant_id),
                ).dict()
            raise self._conflict(
                "同一 client_request_id 的请求载荷与已有 Key 不一致",
                "duplicate_request",
                client_request_id=req.client_request_id,
            )

        if services:
            await self.service_grant_repo.set_grants(key.id, services)
        await self._replace_kb_grants(key.id, kb_grants)

        logger.info("开放 API Key 已创建: id=%s, prefix=%s", key.id, key.key_prefix)
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.create",
            key_id=key.id,
            operator=operator,
            ip=ip,
            request_params={
                "key_prefix": key.key_prefix,
                "service_permissions": [
                    {"service_id": sid, "permission_level": pl} for sid, pl in services
                ],
                "kb_grants": [
                    {
                        "service_id": sid,
                        "knowledge_base_id": kb,
                        "can_write": int(cw),
                    }
                    for sid, kb, cw in kb_grants
                ],
            },
        )

        response = self._build_response(key, services, kb_grants)
        return OpenApiKeyCreateResponse(
            **response.dict(),
            plaintext=plaintext,
            idempotent=False,
            quota=await self._quota(tenant_id),
        ).dict()

    async def get_quota(self, tenant_id: str) -> OpenApiKeyQuota:
        """配额快照（列表页展示「已用 / 上限」，前端据此禁用创建按钮）。"""
        return await self._quota(require_tenant(tenant_id))

    async def list_all(
        self,
        tenant_id: str,
        *,
        viewer_username: Optional[str] = None,
        viewer_user_id: Optional[int] = None,
        can_manage: bool = True,
    ) -> list[OpenApiKeyResponse]:
        """租户下的 Key 元数据（含已撤销、已停用），不含哈希与明文。

        可见范围由**服务端**按调用方权限推导，不接受客户端指定，且是两道收敛的交集：

        1. 权限档位：有 ``openapi:key:manage`` → 全租户；只有查看权 → 仅本人创建的；
        2. 领域空间：调用方**看得见**的空间（``space_manager`` / ``member``，空间
           未删除且 active）。跨空间的 Key 一律不出现在列表里，与详情接口口径一致。

        ``can_manage`` 为假且拿不到调用方身份时返回空列表（fail closed），
        绝不退化成「看不到身份就给你看全部」。

        ``viewer_user_id`` 为空（内部链路）或为 0（dev 测试 token）时不做空间收敛：
        这两种身份没有真实的用户 id，无法计算可见空间；测试 token 仅 ``ENV=dev``
        可达，生产侧由 ``require_test_token_allowed`` 拦截。
        """
        tenant_id = require_tenant(tenant_id)
        if not can_manage and not viewer_username:
            logger.warning("开放 API Key 列表：查看权调用方缺少身份，按空列表返回")
            return []

        space_ids: Optional[set[str]] = None
        if viewer_user_id:
            _writable, visible, _accessible = await self._load_operator_scope(
                tenant_id, viewer_user_id
            )
            space_ids = visible

        keys = await self.key_repo.list_by_tenant(
            tenant_id,
            space_ids=space_ids,
            created_by=None if can_manage else viewer_username,
        )
        if not keys:
            return []

        key_ids = [k.id for k in keys]
        services_map = await self.service_grant_repo.get_grants_batch(key_ids)
        kb_map = await self.kb_grant_repo.get_grants_batch(key_ids)
        items = [
            self._build_response(k, services_map.get(k.id, []), kb_map.get(k.id, []))
            for k in keys
        ]
        for item in items:
            item.can_manage = can_manage
        return items

    async def get_by_id(
        self, tenant_id: str, key_id: str, authorization_header: str | None = None
    ) -> OpenApiKeyResponse:
        require_tenant(tenant_id)
        key = await self._get_key_for_operator(tenant_id, key_id, authorization_header)
        services, kb_grants = await self._grants_of(key_id)
        return self._build_response(key, services, kb_grants)

    async def update(
        self,
        tenant_id: str,
        key_id: str,
        req: OpenApiKeyUpdateRequest,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """原位编辑元数据与授权（不重置 Key、不返回明文）。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        key = await self._get_key_for_operator(
            tenant_id, key_id, authorization_header
        )
        status = OpenApiKey._derive_status(key)

        if status == "revoked":
            raise self._conflict(
                "已撤销的 Key 不可修改", "invalid_state_transition", key_id=key_id
            )
        if "expires_at" in req.__fields_set__ and status == "expired":
            raise self._conflict(
                "已过期的 Key 不可修改有效期，请重新创建",
                "invalid_state_transition",
                key_id=key_id,
            )

        services_before, kb_before = await self._grants_of(key_id)
        before = {
            "name": key.name,
            "note": key.note,
            "service_permissions": [
                {"service_id": sid, "permission_level": pl} for sid, pl in services_before
            ],
            "kb_grants": [
                {"service_id": sid, "knowledge_base_id": kb, "can_write": int(cw)}
                for sid, kb, cw in kb_before
            ],
        }

        if req.name is not None:
            key.name = req.name
        if req.note is not None:
            key.note = req.note
        if "expires_at" in req.__fields_set__:
            key.expires_at = self._norm_dt(req.expires_at)

        grant_changed = bool(
            {"service_permissions", "kb_grants"} & set(req.__fields_set__)
        )
        services_after = services_before
        kb_after = kb_before

        if grant_changed:
            services_after = (
                self._normalize_services(req.service_permissions)
                if "service_permissions" in req.__fields_set__
                else services_before
            )
            granted_service_ids = {sid for sid, _pl in services_after}

            if "kb_grants" in req.__fields_set__:
                kb_after = self._normalize_kb_grants(req.kb_grants)
            else:
                # 未提交知识库授权：保留现有，但随服务授权收缩而级联清理
                kb_after = [row for row in kb_before if row[0] in granted_service_ids]

            orphan_kbs = sorted(
                {sid for sid, _kb, _cw in kb_after} - granted_service_ids
            )
            if orphan_kbs:
                raise InvalidParameterError(
                    message=f"知识库授权引用了未授权的服务: {', '.join(orphan_kbs)}",
                    details={"service_ids": orphan_kbs},
                )
            if not services_after and not kb_after:
                raise InvalidParameterError(
                    message="更新后至少需要保留一个服务授权或知识库授权",
                    details={"key_id": key_id},
                )

            self._assert_view_level_has_no_write(services_after, kb_after)
            # space_id 已由 NOT NULL 约束保证存在（迁移见 update/20261126160000）；
            # 早期的 ``if key.space_id:`` 分支会让 NULL 行的整段空间校验被静默跳过，
            # 那是一条 fail-open 提权路径，不要加回去。
            await self._validate_services_in_space(
                tenant_id, key.space_id, granted_service_ids
            )
            await self._validate_kb_grants(tenant_id, key.space_id, kb_after)
            await self._assert_grant_authority(
                tenant_id,
                self._operator_user_id(authorization_header),
                key.space_id,
                services_after,
                kb_after,
            )

        await self.session.flush()

        if grant_changed:
            await self.service_grant_repo.set_grants(key_id, services_after)
            await self._replace_kb_grants(key_id, kb_after)

        logger.info("开放 API Key 已更新: id=%s", key_id)
        after = {
            "name": key.name,
            "note": key.note,
            "service_permissions": [
                {"service_id": sid, "permission_level": pl} for sid, pl in services_after
            ],
            "kb_grants": [
                {"service_id": sid, "knowledge_base_id": kb, "can_write": int(cw)}
                for sid, kb, cw in kb_after
            ],
        }
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.update",
            key_id=key_id,
            operator=operator,
            ip=ip,
            request_params={"before": before, "after": after},
        )
        if grant_changed:
            await self._record_audit(
                tenant_id=tenant_id,
                action="openapi_key.grant_change",
                key_id=key_id,
                operator=operator,
                ip=ip,
                request_params={"before": before, "after": after},
            )

        return self._build_response(key, services_after, kb_after)

    async def toggle(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """停用/启用（可逆）；已撤销不可切换。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        key = await self._get_key_for_operator(
            tenant_id, key_id, authorization_header
        )

        if key.revoked_at is not None:
            raise self._conflict(
                "已撤销的 Key 不可停用/启用",
                "invalid_state_transition",
                key_id=key_id,
            )

        if key.disabled_at is not None:
            key.disabled_at = None
            action = "openapi_key.enable"
        else:
            key.disabled_at = datetime.now(timezone.utc)
            action = "openapi_key.disable"

        await self.session.flush()
        await self._record_audit(
            tenant_id=tenant_id, action=action, key_id=key_id, operator=operator, ip=ip
        )

        services, kb_grants = await self._grants_of(key_id)
        return self._build_response(key, services, kb_grants)

    async def revoke(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> dict:
        """撤销（终态，幂等）。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        # 撤销不读 return 值，但仍要先过空间守卫：跨空间的 Key 对操作者等同不存在
        await self._get_key_for_operator(tenant_id, key_id, authorization_header)

        if not await self.key_repo.revoke(key_id, tenant_id, revoked_by=operator):
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found", fallback=f"开放 API Key 不存在: {key_id}"
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )

        logger.info("开放 API Key 已撤销: id=%s", key_id)
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.revoke",
            key_id=key_id,
            operator=operator,
            ip=ip,
        )
        return {"status": "revoked"}

    async def recreate(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None = None,
        expires_at: datetime | None = None,
        name: str | None = None,
        ip: str | None = None,
    ) -> dict:
        """重新创建（仅过期态）：新 Key 生效、旧 Key 立即失效、授权继承。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        old_key = await self._get_key_for_operator(
            tenant_id, key_id, authorization_header
        )

        status = OpenApiKey._derive_status(old_key)
        if status != "expired":
            raise self._conflict(
                "仅过期（expired）状态的 Key 可重新创建",
                "invalid_state_transition",
                key_id=key_id,
                status=status,
            )

        services, kb_grants = await self._grants_of(key_id)
        # 授权是继承的，但操作者当前范围可能已经缩小：重建不能成为绕过分配权校验的通道
        await self._assert_grant_authority(
            tenant_id,
            self._operator_user_id(authorization_header),
            old_key.space_id,
            services,
            kb_grants,
        )
        new_expires_at = (
            expires_at
            if expires_at is not None
            else datetime.now(timezone.utc) + timedelta(days=DEFAULT_TTL_DAYS)
        )
        new_name = name if name is not None else (old_key.name or "")

        plaintext = generate_open_api_key()
        new_key = await self.key_repo.create(
            id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            name=new_name,
            note=old_key.note,
            key_prefix=plaintext[:8],
            key_hash=hash_mcp_key(plaintext),
            space_id=old_key.space_id,
            client_request_id=None,
            created_by=operator,
            created_at=datetime.now(timezone.utc),
            expires_at=self._norm_dt(new_expires_at),
            review_status=old_key.review_status or "normal",
            is_deleted=0,
        )
        if services:
            await self.service_grant_repo.set_grants(new_key.id, services)
        await self._replace_kb_grants(new_key.id, kb_grants)

        # 旧 Key 立即失效（终态），避免新 Key 下发后旧凭据仍能调用
        await self.key_repo.revoke(key_id, tenant_id, revoked_by=operator)

        logger.info(
            "开放 API Key 已重建: old=%s, new=%s, prefix=%s",
            key_id,
            new_key.id,
            new_key.key_prefix,
        )
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.recreate",
            key_id=new_key.id,
            operator=operator,
            ip=ip,
            request_params={"replaces_key_id": key_id, "key_prefix": new_key.key_prefix},
        )

        response = self._build_response(new_key, services, kb_grants)
        return OpenApiKeyCreateResponse(
            **response.dict(), plaintext=plaintext, idempotent=False
        ).dict()

    # ---------------- 降权收敛与复核 ----------------

    async def mark_operator_keys_needs_review(
        self, tenant_id: str, operator_name: str
    ) -> int:
        """操作者被停用 / 软删 / 角色变更后，把其创建的 Key 标记待复核。

        只改标记、不动授权，也不做逐请求重算：
        逐请求重算会让「降权」变成每次调用一次的权限查询，且无法解释
        「这个 Key 现在为什么不能用了」。标记 + 人工复核把判定固定在一个
        可审计的时间点上（复核动作见 :meth:`review`）。
        """
        tenant_id = require_tenant(tenant_id)
        if not operator_name:
            return 0
        count = await self.key_repo.mark_creator_keys_needs_review(
            tenant_id, operator_name
        )
        if count:
            logger.info(
                "操作者 %s 权限变更，%d 个开放 API Key 标记待复核", operator_name, count
            )
        return count

    async def review(
        self,
        tenant_id: str,
        key_id: str,
        decision: str,
        *,
        service_permissions=None,
        kb_grants=None,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """复核待复核 Key：``keep`` 保留全部授权，``narrow`` 收窄后重走保存校验。

        - ``keep``：仅把 ``review_status`` 改回 ``normal``；
        - ``narrow``：必须提交至少一个授权维度（服务或知识库），复用
          :meth:`update` 的完整校验（含分配权 fail-closed），成功后改回 ``normal``。
        """
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        key = await self._get_key_for_operator(
            tenant_id, key_id, authorization_header
        )

        if decision not in ("keep", "narrow"):
            raise InvalidParameterError(
                message=f"无效的复核决定: {decision!r}，仅支持 keep / narrow",
                details={"key_id": key_id},
            )

        if decision == "narrow":
            if service_permissions is None and kb_grants is None:
                raise InvalidParameterError(
                    message="收窄授权必须提交 service_permissions 或 kb_grants",
                    details={"key_id": key_id},
                )
            # 只把显式提交的维度放进请求：``__fields_set__`` 决定 update 是否全量替换，
            # 传 None 会被当成「显式清空」。
            payload: dict = {}
            if service_permissions is not None:
                payload["service_permissions"] = service_permissions
            if kb_grants is not None:
                payload["kb_grants"] = kb_grants
            update_req = OpenApiKeyUpdateRequest(**payload)
            await self.update(
                tenant_id,
                key_id,
                update_req,
                authorization_header=authorization_header,
                ip=ip,
            )

        key.review_status = REVIEW_NORMAL
        await self.session.flush()
        services, kb_after = await self._grants_of(key_id)

        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.review",
            key_id=key_id,
            operator=operator,
            ip=ip,
            request_params={"decision": decision},
        )
        return self._build_response(key, services, kb_after)
