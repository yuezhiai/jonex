"""开放 API Key 管理服务。

设计要点：

* Key 明文形如 ``yxa_<32 字节 URL-safe 随机串>``，库里只存 HMAC-SHA256 哈希
  （与 MCP Key 同算法），``key_prefix`` 只存明文前 8 位。
* 状态是**派生**的，不落库：``revoked > expired > disabled > active``。
* 创建幂等：同 ``(tenant_id, client_request_id)`` 同载荷重放原结果（不再返回明文），
  不同载荷返回 409（``reason=duplicate_request``）。
* 授权以全局接口权限（``permissions``）与每资源权限快照
  （``resource_permissions``）为准；存量 legacy 行读取时展开为资源权限视图，
  提交资源权限变更时升级为 resource 模型。兼容投影表仅供运行时与审计使用。
* 审计失败不阻塞业务（与 MCP Key 同口径）。
"""

import hashlib
import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Iterable, NamedTuple, Optional

from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.business_domain.dtos.open_api_key_dto import (
    OpenApiKeyCreateRequest,
    OpenApiKeyCreateResponse,
    OpenApiKeyQuota,
    OpenApiKeyResponse,
    OpenApiKeyUpdateRequest,
    normalize_key_name,
)
from capabilities.business_domain.models.open_api_key import OpenApiKey
from capabilities.business_domain.repository.open_api_key_repository import (
    OpenApiKbGrantRepository,
    OpenApiKeyRepository,
    OpenApiPermissionRepository,
    OpenApiResourcePermissionRepository,
    OpenApiServiceGrantRepository,
)
from capabilities.business_domain.services import open_api_resource_permissions as resource_auth
from capabilities.business_domain.services.open_api_cache_invalidation import (
    invalidate_open_api_key_cache,
)
from capabilities.business_domain.services.open_api_scope import load_operator_scope
from jonex_core.common.audit import emit_audit
from jonex_core.common.crypto import generate_open_api_key, hash_mcp_key
from jonex_core.common.env_config import env_int
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    QuotaExceededError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_permissions import (
    HIGH_RISK_CONFIRMATION_CODES,
    IMPLEMENTED_PERMISSION_CODES,
    PERMISSION_CODES,
    RUNTIME_COMPAT_PERMISSION_CODES,
    WRITE_CONFIRMATION_CODES,
    order_permission_codes,
)
from jonex_core.common.service_availability import SERVICE_SEARCHABLE_WHERE
from jonex_core.common.tenant import require_tenant
from jonex_core.security.user_auth import get_user_auth

logger = logging.getLogger(__name__)

#: 新建/重建 Key 的默认有效期（不传 expires_at 时）
DEFAULT_TTL_DAYS = 365

#: 复核状态取值（列上无枚举约束，服务层统一用这两个值）
REVIEW_NORMAL = "normal"
REVIEW_NEEDS_REVIEW = "needs_review"

#: 区分「参数未提交」与「显式提交 None」的哨兵（复核 keep/narrow 严格校验用）。
_UNSET = object()


def _grant_item_field(item, name: str, default=None):
    """兼容字典与 DTO 两种形态读取授权条目字段。"""
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)

#: 开放 API Key 数量上限两级：租户级与领域空间级。
#: 语义：``0`` = 该层不限量；``<0`` = 非法，回落默认（**不再**等价于不限量）。
QUOTA_ENV = "OPEN_API_MAX_KEYS_PER_TENANT"
DEFAULT_MAX_KEYS_PER_TENANT = 500
SPACE_QUOTA_ENV = "OPEN_API_MAX_KEYS_PER_SPACE"
DEFAULT_MAX_KEYS_PER_SPACE = 50

#: 操作者回落 ``test_token`` 的累计次数（进程级计数，仅用于显式标注该降级通道）。
_operator_fallback_count = 0


def _bump_operator_fallback(kind: str) -> None:
    """显式记录一次操作者回落；``test_token`` 只影响审计署名，不参与可见范围判定。"""
    global _operator_fallback_count
    _operator_fallback_count += 1
    logger.warning(
        "开放 API Key 操作者回落 test_token：kind=%s，累计=%d",
        kind,
        _operator_fallback_count,
    )


def _max_keys(env: str, default: int) -> int:
    """读取某一层配额上限（每次现读，测试与运行期都可用环境变量调整）。

    语义写死：``0`` = 该层不限量；``<0`` 非法 → 回落默认（负值绝不能变成
    「不限量」）。缺失/空串/非法值同样回落默认并告警，由统一四态工具收敛。
    """
    return env_int(env, default, min_value=0, allow_zero=True, fail_closed=True)


def max_keys_per_tenant() -> int:
    """单租户开放 API Key 数量上限。"""
    return _max_keys(QUOTA_ENV, DEFAULT_MAX_KEYS_PER_TENANT)


def max_keys_per_space() -> int:
    """单个领域空间开放 API Key 数量上限。"""
    return _max_keys(SPACE_QUOTA_ENV, DEFAULT_MAX_KEYS_PER_SPACE)


#: 授权条数上限两维独立：服务授权与知识库授权分别配置。
#: 语义：``<=0`` 与非法值一律回落默认，**绝不**解释为「不限量」。
MAX_SERVICE_GRANTS_ENV = "OPEN_API_MAX_SERVICE_GRANTS"
DEFAULT_MAX_SERVICE_GRANTS = 500
MAX_KB_GRANTS_ENV = "OPEN_API_MAX_KB_GRANTS"
DEFAULT_MAX_KB_GRANTS = 5000


def _max_grants(env: str, default: int) -> int:
    """读取某个维度的授权条数上限（每次现读，测试与运行期都可用环境变量调整）。

    语义写死：缺失 / 显式空串 / 非法值 / ``<=0`` 一律回落默认并 warning，
    **不提供**「0 = 不限量」的语义（与 ``_max_keys`` 的配额口径不同）。
    整数变量不存在大小写变体，故无大小写分支；值两侧空白由 ``env_int`` 统一 trim。
    """
    return env_int(env, default, min_value=1, allow_zero=False, fail_closed=True)


def max_service_grants() -> int:
    """兼容投影服务授权展开条数上限（单 Key）。"""
    return _max_grants(MAX_SERVICE_GRANTS_ENV, DEFAULT_MAX_SERVICE_GRANTS)


def max_kb_grants() -> int:
    """兼容投影知识库授权展开条数上限（单 Key）。"""
    return _max_grants(MAX_KB_GRANTS_ENV, DEFAULT_MAX_KB_GRANTS)


#: 接口权限条数上限。语义同授权条数上限：缺失 / 显式空串 / 非法值 / ``<=0``
#: 一律回落默认 64（安全方向：不解释为「不限量」），每次现读环境变量。
MAX_PERMISSIONS_ENV = "OPEN_API_MAX_PERMISSIONS"
DEFAULT_MAX_PERMISSIONS = 64


def max_permissions() -> int:
    """单 Key 接口权限条数上限。"""
    return _max_grants(MAX_PERMISSIONS_ENV, DEFAULT_MAX_PERMISSIONS)


def effective_permissions(key: OpenApiKey, stored: Iterable[str]) -> list[str]:
    """解析 Key 的有效接口权限（管理读、自省、重建与幂等指纹共用）。

    - ``permissions_initialized`` 为真：以权限表存储集合为准（空集合=显式无权限）；
    - 为假（历史未初始化行）：按运行时兼容集合解析，保证滚动升级期旧 Key 仍可用。
    返回值按目录顺序稳定排列。
    """
    if getattr(key, "permissions_initialized", False):
        return order_permission_codes(stored)
    return list(RUNTIME_COMPAT_PERMISSION_CODES)

_KbRow = tuple[str, str, int]  # (service_id, knowledge_base_id, can_write)


class _OperatorIdentity(NamedTuple):
    """操作者解析结果。

    ``kind``：``absent``（无 Authorization）/ ``test_token``（dev 测试 token）/
    ``resolved``（真实用户）/ ``decode_error``（token 解码失败）/
    ``invalid_subject``（解出 token 但没有合法 ``sub``）。
    """

    kind: str
    username: Optional[str] = None
    user_id: Optional[int] = None


async def _fetch_live_service_kb_pairs(
    session: AsyncSession,
    tenant_id: str,
    service_ids: Iterable[str],
    kb_ids: Iterable[str],
) -> set[tuple[str, str]]:
    """服务**当前**真实关联的 ``(service_id, kb_id)``（实时，不看授权表）。

    授权表是创建/编辑时的快照；运行时检索、上传都会再用
    ``knowledge_base.service_knowledge_bases`` 做实时交集。管理端读取若直接回
    快照，会出现「服务已经解绑某个知识库，Key 详情仍显示该库」的误导，因此读取
    侧用同一口径过滤。

    跨 schema 只读：platform 容器不包含 knowledge_base 代码，必须用原始 SQL
    （与 ``_validate_kb_grants`` 同口径）。
    """
    service_list = sorted({sid for sid in service_ids if sid})
    kb_list = sorted({kb for kb in kb_ids if kb})
    if not service_list or not kb_list:
        return set()
    result = await session.execute(
        sa_text(
            "SELECT skb.service_id, skb.kb_id "
            "FROM knowledge_base.service_knowledge_bases skb "
            "JOIN knowledge_base.knowledge_info ki ON ki.id = skb.kb_id "
            "WHERE skb.tenant_id = :tid AND skb.service_id = ANY(:sids) "
            "AND skb.kb_id = ANY(:kb_ids) AND skb.is_deleted = 0 "
            "AND ki.tenant_id = :tid AND ki.is_deleted = 0"
        ),
        {"tid": tenant_id, "sids": service_list, "kb_ids": kb_list},
    )
    return {(row[0], row[1]) for row in result.fetchall()}


class OpenApiKeyService:
    """开放 API Key 管理服务。"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.key_repo = OpenApiKeyRepository(session)
        self.service_grant_repo = OpenApiServiceGrantRepository(session)
        self.kb_grant_repo = OpenApiKbGrantRepository(session)
        self.permission_repo = OpenApiPermissionRepository(session)
        self.resource_repo = OpenApiResourcePermissionRepository(session)
        self.user_auth = get_user_auth()

    # ---------------- 操作者与校验 ----------------

    def _parse_operator(
        self, authorization_header: str | None
    ) -> "_OperatorIdentity":
        """单次解析 Authorization，产出操作者名与数字用户 id 的统一来源。

        ``_operator`` 与 ``_operator_user_id`` 之前各写一套解析，解码失败时前者
        静默回落 ``test_token``、后者抛 403，两者可能对同一请求给出不同身份。
        这里只解析一次，两个入口共用结果。
        """
        if not authorization_header or not authorization_header.startswith("Bearer "):
            return _OperatorIdentity(kind="absent")
        token = authorization_header[7:].strip()
        if not token or token.startswith("jonex_test_"):
            return _OperatorIdentity(kind="test_token")
        try:
            payload = self.user_auth.decode_token(token)
        except Exception:
            logger.warning("开放 API Key 操作者身份解析失败", exc_info=True)
            return _OperatorIdentity(kind="decode_error")
        username = payload.get("username") or None
        try:
            user_id = int(payload.get("sub"))
        except (TypeError, ValueError):
            return _OperatorIdentity(kind="invalid_subject", username=username)
        return _OperatorIdentity(kind="resolved", username=username, user_id=user_id)

    def _resolve_operator(
        self, authorization_header: str | None
    ) -> "_OperatorIdentity":
        """请求内缓存解析结果，保证同一 header 只解析一次 token。"""
        cached = getattr(self, "_operator_identity", None)
        if cached is not None and cached[0] == authorization_header:
            return cached[1]
        identity = self._parse_operator(authorization_header)
        self._operator_identity = (authorization_header, identity)
        return identity

    def _operator(self, authorization_header: str | None) -> str:
        """从 Authorization 提取操作者名（审计署名）；降级路径显式标注并计数。

        返回值只用于 ``created_by`` / ``revoked_by`` 等审计字段，不参与可见范围
        计算 —— 可见范围由 :meth:`_operator_user_id` 的 ``None`` 语义决定。
        """
        identity = self._resolve_operator(authorization_header)
        if identity.kind == "resolved" and identity.username:
            return identity.username
        # 没有 header 属于内部链路，是预期路径，不计数；其余回落均为降级。
        if identity.kind != "absent":
            _bump_operator_fallback(identity.kind)
        return "test_token"

    async def _assert_name_available(
        self,
        tenant_id: str,
        space_id: str,
        name: str,
        exclude_key_id: Optional[str] = None,
    ) -> None:
        """同租户同空间内名称唯一（撤销的 Key 不占用名称）。"""
        if await self.key_repo.exists_by_name(
            tenant_id, space_id, name, exclude_id=exclude_key_id
        ):
            raise self._conflict(
                f"当前空间已存在同名 Key：{name}",
                "duplicate_name",
                name=name,
                space_id=space_id,
            )

    async def _auto_name(
        self, tenant_id: str, space_id: str, plaintext: str
    ) -> str:
        """未填名称时生成可辨识的默认名，并保证同空间唯一。

        取明文随机段（``yxa_`` 之后 8 位）做后缀，便于与 ``key_prefix`` 对照；
        极小概率撞名时追加随机尾号重试。
        """
        base = f"未命名-{plaintext[4:12]}"
        candidate = base
        for _ in range(5):
            if not await self.key_repo.exists_by_name(
                tenant_id, space_id, candidate
            ):
                return candidate
            candidate = f"{base}-{uuid.uuid4().hex[:4]}"
        raise InvalidParameterError(
            message="自动生成 Key 名称失败，请手动填写名称",
            details={"field": "name", "reason": "auto_name_exhausted"},
        )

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

    async def _validate_services_assignable(
        self, tenant_id: str, space_id: str, service_ids: Iterable[str]
    ) -> None:
        """校验服务处于**可授权态**：同租户、同空间、未软删、启用中（跨 schema 只读）。

        「启用中」谓词取自内核 :data:`SERVICE_SEARCHABLE_WHERE`（与知识检索闸门
        同源），**不在这里复制一份**：复制会出现「保存放行、运行时 3028」的错位。

        查不到行是确定性结论（不存在 / 跨租户 / 已软删 / 已停用），一律按不可授权
        处理（fail-closed）。``update`` 只对本次**新增**的服务调用，存量已停用的
        服务不应阻塞改名、改有效期等与授权无关的编辑。
        """
        service_ids = sorted(dict.fromkeys(sid for sid in service_ids if sid))
        if not service_ids:
            return
        # ⚠️ f-string 只插入内核静态常量 SERVICE_SEARCHABLE_WHERE（见
        # jonex_core/common/service_availability.py），禁止在这里拼接任何请求值；
        # 防漂移测试见 tests/unit/test_dynamic_sql_whitelist_lock.py。
        result = await self.session.execute(
            sa_text(
                "SELECT id FROM knowledge_base.services "
                f"WHERE id = ANY(:sids) AND space_id = :sid AND {SERVICE_SEARCHABLE_WHERE}"
            ),
            {"sids": service_ids, "t": tenant_id, "sid": space_id},
        )
        found = {row[0] for row in result.fetchall()}
        missing = sorted(set(service_ids) - found)
        if missing:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.service_not_assignable",
                    params={"service_ids": ", ".join(missing)},
                    fallback=(
                        "以下服务当前不可授权（未启用或不在指定空间内）: "
                        f"{', '.join(missing)}"
                    ),
                ),
                details={
                    "reason": "service_not_assignable",
                    "service_ids": missing,
                },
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

    async def _validate_kbs_in_space(
        self, tenant_id: str, space_id: str, kb_ids: Iterable[str]
    ) -> None:
        """校验知识库节点都属于指定空间且未软删（两层模型独立节点）。"""
        ids = sorted(dict.fromkeys(str(kb) for kb in kb_ids if kb))
        if not ids:
            return
        result = await self.session.execute(
            sa_text(
                "SELECT id FROM knowledge_base.knowledge_info "
                "WHERE id = ANY(:ids) AND tenant_id = :tid "
                "AND space_id = :sid AND is_deleted = 0"
            ),
            {"ids": ids, "tid": tenant_id, "sid": space_id},
        )
        found = {row[0] for row in result.fetchall()}
        missing = sorted(set(ids) - found)
        if missing:
            raise InvalidParameterError(
                message=f"以下 knowledge_base_id 不在指定空间内: {', '.join(missing)}",
                details={"space_id": space_id, "missing_knowledge_base_ids": missing},
            )

    @staticmethod
    def _assert_grant_cardinality(
        services: list[tuple[str, str]], kb_grants: list[_KbRow]
    ) -> None:
        """授权条数上限校验：服务维与知识库维各自独立，超限整单 400 拒绝。

        上限每次现读环境变量（见 :func:`max_service_grants` / :func:`max_kb_grants`）。
        **绝不截断**：截断会让「哪些授权生效」依赖遍历顺序，且与其余授权校验的
        「整单拒绝」口径不一致。
        """
        checks = (
            ("service_grants", len(services), max_service_grants()),
            ("kb_grants", len(kb_grants), max_kb_grants()),
        )
        for dimension, actual, limit in checks:
            if actual <= limit:
                continue
            if dimension == "service_grants":
                key = "err.open_api.service_grant_limit_exceeded"
                dimension_label = "服务授权"
            else:
                key = "err.open_api.kb_grant_limit_exceeded"
                dimension_label = "知识库授权"
            raise InvalidParameterError(
                message=translate(
                    key,
                    params={"actual": actual, "limit": limit},
                    fallback=(
                        f"{dimension_label}条数超过上限：提交 {actual} 条，"
                        f"最多 {limit} 条"
                    ),
                ),
                details={
                    "reason": "grant_limit_exceeded",
                    "dimension": dimension,
                    "limit": limit,
                    "actual": actual,
                },
            )

    @staticmethod
    def _assert_snapshot_resource_cardinality(snapshot: list[dict]) -> None:
        """两层资源快照条数上限：服务节点与知识库节点分别受各自上限约束。"""
        service_count = len({
            item.get("service_id") for item in snapshot
            if item.get("resource_type") == "service" and item.get("service_id")
        })
        kb_count = len({
            item.get("knowledge_base_id") for item in snapshot
            if item.get("resource_type") == "knowledge_base"
            and item.get("knowledge_base_id")
        })
        checks = (
            ("service_grants", service_count, max_service_grants()),
            ("kb_grants", kb_count, max_kb_grants()),
        )
        for dimension, actual, limit in checks:
            if actual <= limit:
                continue
            if dimension == "service_grants":
                key = "err.open_api.service_grant_limit_exceeded"
                dimension_label = "服务授权"
            else:
                key = "err.open_api.kb_grant_limit_exceeded"
                dimension_label = "知识库授权"
            raise InvalidParameterError(
                message=translate(
                    key,
                    params={"actual": actual, "limit": limit},
                    fallback=(
                        f"{dimension_label}条数超过上限：提交 {actual} 条，"
                        f"最多 {limit} 条"
                    ),
                ),
                details={
                    "reason": "grant_limit_exceeded",
                    "dimension": dimension,
                    "limit": limit,
                    "actual": actual,
                },
            )

    # ---------------- 操作者授权范围（fail-closed） ----------------

    def _operator_user_id(self, authorization_header: str | None) -> Optional[int]:
        """从 Authorization 解析操作者的数字用户 id（与 :meth:`_operator` 共用解析）。

        返回 ``None`` 表示**没有用户上下文**：请求未带 Authorization，或携带的是
        测试 token（``jonex_test_*``，生产由 ``require_test_token_allowed`` 拦截）。
        这两种情况只可能来自路由层已通过 ``require_permission`` 的调试 / 内部通道，
        授权范围校验跳过。

        ⚠️ 携带了真实 Bearer token 却解析不出 ``sub`` 时**必须拒绝**：
        否则伪造 / 异常 token 恰好绕过路由层时，会退化成「无用户 ⇒ 不校验」的提权路径。
        """
        identity = self._resolve_operator(authorization_header)
        if identity.kind in ("absent", "test_token"):
            return None
        if identity.kind == "decode_error":
            raise PermissionDeniedError(
                message="无法识别操作者身份，拒绝变更开放 API Key 授权",
                details={"reason": "operator_unresolved"},
            )
        if identity.kind == "invalid_subject":
            raise PermissionDeniedError(
                message="操作者身份缺少有效用户标识，拒绝变更开放 API Key 授权",
                details={"reason": "operator_invalid_subject"},
            )
        return identity.user_id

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
        return await load_operator_scope(self.session, tenant_id, user_id)

    async def _assert_grant_authority(
        self,
        tenant_id: str,
        operator_user_id: Optional[int],
        space_id: Optional[str],
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        *,
        extra_kb_ids: Iterable[str] = (),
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
            all_kb_ids = {kb for _sid, kb, _cw in kb_grants if kb}
            all_kb_ids.update(str(kb) for kb in extra_kb_ids if kb)
            out_of_scope_kbs = sorted(
                kb for kb in all_kb_ids if kb not in accessible
            )

        if out_of_scope_spaces or out_of_scope_services or out_of_scope_kbs:
            raise PermissionDeniedError(
                message=translate(
                    "err.open_api.grant_out_of_scope",
                    params={
                        "spaces": out_of_scope_spaces or "[]",
                        "services": out_of_scope_services or "[]",
                        "knowledge_bases": out_of_scope_kbs or "[]",
                    },
                    fallback=(
                        "存在超出操作者权限范围的授权项，已整单拒绝: "
                        f"spaces={out_of_scope_spaces or '[]'}, "
                        f"services={out_of_scope_services or '[]'}, "
                        f"knowledge_bases={out_of_scope_kbs or '[]'}"
                    ),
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

    @staticmethod
    def _assert_kb_can_write_consistent(kb_grants: list[_KbRow]) -> None:
        """同一知识库在**提交行内**的 ``can_write`` 必须一致（纯内存，无 SQL）。

        同一个库可以挂在多个服务节点下，但它的写权限是库的属性：各节点独立保存
        会留下「从 A 节点只读、从 B 节点可写」的提权路径。这里按
        ``knowledge_base_id`` 分组，组内取值去重后多于一个即整单拒绝。

        只要求提交行内一致，**不要求**该库在所有实时关联服务下都出现 —— 后者会
        破坏「按服务选择性授权」的既有语义。
        """
        values: dict[str, set[int]] = {}
        for _sid, kb_id, can_write in kb_grants:
            values.setdefault(kb_id, set()).add(int(can_write))
        conflicts = sorted(kb for kb, seen in values.items() if len(seen) > 1)
        if not conflicts:
            return
        raise InvalidParameterError(
            message=translate(
                "err.open_api.kb_can_write_inconsistent",
                params={"knowledge_base_ids": ", ".join(conflicts)},
                fallback=(
                    "同一知识库在不同服务下的可写设置不一致，请统一后再保存: "
                    f"{', '.join(conflicts)}"
                ),
            ),
            details={
                "reason": "kb_can_write_inconsistent",
                "conflicts": [
                    {
                        "knowledge_base_id": kb_id,
                        "services": sorted(
                            {sid for sid, row_kb, _cw in kb_grants if row_kb == kb_id}
                        ),
                    }
                    for kb_id in conflicts
                ],
            },
        )

    # ---------------- 授权归一化与校验管线（唯一入口） ----------------

    @staticmethod
    def _normalize_permissions(permissions: Iterable) -> list[str]:
        """校验并归一化接口权限：形状 → 去重 → 条数上限 → 未知/未实现 → 目录排序。

        条数上限每次现读 ``OPEN_API_MAX_PERMISSIONS``，超限整单拒绝、绝不截断；
        去重后超过上限时优先返回独立的 ``permission_limit_exceeded``（先于未知 /
        未实现校验），避免用未知码填满数组绕到 ``unknown_permission``。
        未知权限码整单拒绝；``permissions`` 为空列表是合法的「显式无权限」。
        """
        if isinstance(permissions, (str, bytes)) or not hasattr(
            permissions, "__iter__"
        ):
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.permissions_invalid_shape",
                    fallback="permissions 必须是权限码字符串数组",
                ),
                details={"field": "permissions", "reason": "permissions_invalid_shape"},
            )
        codes: list[str] = []
        for item in permissions:
            if not isinstance(item, str):
                raise InvalidParameterError(
                    message=translate(
                        "err.open_api.permissions_invalid_shape",
                        fallback="permissions 必须是权限码字符串数组",
                    ),
                    details={
                        "field": "permissions",
                        "reason": "permissions_invalid_shape",
                    },
                )
            code = item.strip()
            if not code:
                raise InvalidParameterError(
                    message=translate(
                        "err.open_api.permission_empty_code",
                        fallback="permissions 不能包含空权限码",
                    ),
                    details={
                        "field": "permissions",
                        "reason": "permission_empty_code",
                    },
                )
            codes.append(code)
        deduped = list(dict.fromkeys(codes))
        # 条数上限先于未知 / 未实现校验：提交超过上限时无论内容是否合法都按
        # 「超限」拒绝，否则恶意填充未知码会先命中 unknown_permission，让上限
        # 语义和独立 reason 不可达。形状与空码校验仍先于上限（无法计数的输入
        # 应报入参格式错误）。
        limit = max_permissions()
        if len(deduped) > limit:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.permission_limit_exceeded",
                    params={"actual": len(deduped), "limit": limit},
                    fallback=(
                        f"接口权限条数超过上限：提交 {len(deduped)} 条，"
                        f"最多 {limit} 条"
                    ),
                ),
                details={
                    "field": "permissions",
                    "reason": "permission_limit_exceeded",
                    "dimension": "permissions",
                    "limit": limit,
                    "actual": len(deduped),
                },
            )
        unknown = sorted({code for code in deduped if code not in PERMISSION_CODES})
        if unknown:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.unknown_permission",
                    params={"permissions": ", ".join(unknown)},
                    fallback=f"未知的接口权限: {', '.join(unknown)}",
                ),
                details={
                    "field": "permissions",
                    "reason": "unknown_permission",
                    "invalid_permissions": unknown,
                },
            )
        unimplemented = sorted(set(deduped) - IMPLEMENTED_PERMISSION_CODES)
        if unimplemented:
            raise InvalidParameterError(
                message=(
                    "暂不可新授予尚未实现的权限: "
                    f"{', '.join(unimplemented)}"
                ),
                details={
                    "field": "permissions",
                    "reason": "permission_not_implemented",
                    "permissions": unimplemented,
                },
            )
        return order_permission_codes(deduped)

    @staticmethod
    def _normalize_services(items) -> list[tuple[str, str]]:
        """把 DTO 列表或已归一化的 tuple 列表统一成 ``(service_id, level)``。"""
        if not items:
            return []
        normalized: list[tuple[str, str]] = []
        for item in items:
            if isinstance(item, tuple):
                service_id, permission_level = item
            else:
                service_id, permission_level = item.service_id, item.permission_level
            normalized.append((service_id, permission_level))
        return normalized

    @staticmethod
    def _normalize_kb_grants(items) -> list[_KbRow]:
        """把 DTO 列表或已归一化的 tuple 列表统一成 ``(service, kb, can_write)``。"""
        if not items:
            return []
        normalized: list[_KbRow] = []
        for item in items:
            if isinstance(item, tuple):
                service_id, kb_id, can_write = item
            else:
                service_id = item.service_id
                kb_id = item.knowledge_base_id
                can_write = item.can_write
            normalized.append((service_id, kb_id, int(can_write)))
        return normalized

    async def _normalize_and_validate_grants(
        self,
        tenant_id: str,
        space_id: str,
        services,
        kb_grants,
        *,
        operator_user_id: Optional[int],
        require_any: bool = True,
        empty_message: Optional[str] = None,
        empty_details: Optional[dict] = None,
        assert_kb_write_consistent: bool = True,
    ) -> tuple[list[tuple[str, str]], list[_KbRow]]:
        """create / update / review / recreate 共用的授权归一化 + 校验管线。

        顺序：归一化 → 非空 → 孤儿 KB → ``view`` 档无写 → 同库 ``can_write`` 一致 →
        服务 / 知识库归属 → 分配权 fail-closed。任何写路径都必须从这里进，避免各写
        一份校验骨架。

        ``assert_kb_write_consistent=False`` 只给 ``recreate`` 用：重建只继承存量
        授权，存量里若已有同库不一致的数据，重建路径不做拦截。
        """
        services = self._normalize_services(services)
        kb_grants = self._normalize_kb_grants(kb_grants)

        # 条数上限在归一化之后校验，create / update / review / recreate 全部覆盖；
        # 超限整单拒绝、绝不截断（上限从环境变量现读）。
        self._assert_grant_cardinality(services, kb_grants)

        if require_any and not services and not kb_grants:
            raise InvalidParameterError(
                message=(
                    empty_message
                    or "至少需要一个资源授权（resource_permissions）"
                ),
                details=empty_details or {"space_id": space_id},
            )
        granted_service_ids = {sid for sid, _pl in services}
        orphan_kbs = sorted({sid for sid, _kb, _cw in kb_grants} - granted_service_ids)
        if orphan_kbs:
            raise InvalidParameterError(
                message=f"知识库授权引用了未授权的服务: {', '.join(orphan_kbs)}",
                details={"service_ids": orphan_kbs},
            )
        self._assert_view_level_has_no_write(services, kb_grants)
        if assert_kb_write_consistent:
            self._assert_kb_can_write_consistent(kb_grants)
        await self._validate_services_in_space(
            tenant_id, space_id, granted_service_ids
        )
        await self._validate_kb_grants(tenant_id, space_id, kb_grants)
        await self._assert_grant_authority(
            tenant_id, operator_user_id, space_id, services, kb_grants
        )
        return services, kb_grants

    @staticmethod
    def _grants_payload(
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: Optional[list[str]] = None,
    ) -> dict:
        """审计内部兼容投影快照（JSON 形状固定，勿改字段名）。

        仅用于审计连续性；管理面 DTO 不再接收或返回旧授权字段。
        """
        payload = {
            "service_permissions": [
                {"service_id": sid, "permission_level": pl} for sid, pl in services
            ],
            "kb_grants": [
                {
                    "service_id": sid,
                    "knowledge_base_id": kb,
                    "can_write": int(can_write),
                }
                for sid, kb, can_write in kb_grants
            ],
        }
        if permissions is not None:
            payload["permissions"] = list(permissions)
        return payload

    @staticmethod
    def _grant_signature(
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: Optional[list[str]] = None,
        resource_signature: Optional[tuple] = None,
    ) -> tuple:
        """规范化有效授权签名：忽略顺序与重复，只反映授权集合本身。

        用于判断一次保存是否真的改了授权，避免「原样回传同样字段」产生误报
        ``grant_change`` 审计。``resource_signature`` 为每资源权限规范签名，
        legacy 模型可传其展开快照签名（保持前后同构）。
        """
        perm_tuple = tuple(sorted({str(code) for code in (permissions or [])}))
        if resource_signature is not None:
            # 有效授权以每资源快照为唯一权威：legacy 兼容投影在两层模型升级
            # 前后形状会变化（kb_grants 投影清空），不能把投影差异误报成授权变更。
            return (perm_tuple, resource_signature)
        return (
            tuple(sorted({(str(sid), str(pl)) for sid, pl in services})),
            tuple(
                sorted(
                    {(str(sid), str(kb), int(cw)) for sid, kb, cw in kb_grants}
                )
            ),
            perm_tuple,
        )

    @staticmethod
    def _grant_scale(
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        resource_snapshot: Optional[Iterable[dict]] = None,
    ) -> dict:
        """审计用的授权规模：去重服务数、去重知识库数、知识库授权明细行数。

        resource 模型两层快照按服务节点 / 知识库节点计数；legacy 模型沿用
        兼容投影计数。全量授权与逐项手选落库后完全一致，后端只能靠这份计数
        + ``grant_source`` 还原「本次授权是从哪来的、展开多大」。
        """
        if resource_snapshot is not None:
            entries = list(resource_snapshot)
            service_count = len({
                item.get("service_id")
                for item in entries
                if item.get("resource_type") == "service" and item.get("service_id")
            })
            kb_node_count = len({
                item.get("knowledge_base_id")
                for item in entries
                if item.get("resource_type") == "knowledge_base"
                and item.get("knowledge_base_id")
            })
            return {
                "service_count": service_count,
                "kb_count": kb_node_count,
                "kb_grant_rows": kb_node_count,
            }
        return {
            "service_count": len({sid for sid, _pl in services}),
            "kb_count": len({kb for _sid, kb, _cw in kb_grants}),
            "kb_grant_rows": len(kb_grants),
        }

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
        permissions: list[str],
        permission_model: str = resource_auth.MODEL_LEGACY,
        resource_permissions: Iterable[dict] = (),
    ) -> tuple:
        """幂等判定用指纹：同键请求的载荷必须逐字段一致。

        legacy 请求保持既有元组形状（兼容已落库旧指纹）；resource 模型追加
        模型版本与每资源权限规范签名（包含资源模式、忽略顺序）。
        """
        base = (
            name,
            note,
            space_id,
            cls._norm_dt(expires_at),
            tuple(sorted(services)),
            tuple(sorted(kb_grants)),
            tuple(permissions),
        )
        if permission_model == resource_auth.MODEL_RESOURCE:
            return base + (
                resource_auth.MODEL_RESOURCE,
                resource_auth.snapshot_signature(resource_permissions),
            )
        return base

    @classmethod
    def _fingerprint_of_request(
        cls,
        req: OpenApiKeyCreateRequest,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: list[str],
        permission_model: str = resource_auth.MODEL_LEGACY,
        resource_permissions: Iterable[dict] = (),
    ) -> tuple:
        """请求侧指纹：参数拼装只在这里做一次。"""
        return cls._fingerprint(
            name=(req.name or "").strip(),
            note=req.note,
            space_id=req.space_id,
            expires_at=req.expires_at,
            services=services,
            kb_grants=kb_grants,
            permissions=permissions,
            permission_model=permission_model,
            resource_permissions=resource_permissions,
        )

    @staticmethod
    def _fingerprint_hash(fingerprint: tuple) -> str:
        """把规范化指纹稳定序列化为 SHA-256 十六进制串，供持久化比较。"""
        canonical = json.dumps(
            fingerprint,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def _fingerprint_of_key(
        cls,
        key: OpenApiKey,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: list[str],
        permission_model: Optional[str] = None,
        resource_permissions: Iterable[dict] = (),
    ) -> tuple:
        """已落库 Key 的指纹：与请求侧逐字段同构，用于幂等重放判定。"""
        model = permission_model or (
            getattr(key, "permission_model", None) or resource_auth.MODEL_LEGACY
        )
        return cls._fingerprint(
            name=key.name or "",
            note=key.note,
            space_id=key.space_id,
            expires_at=key.expires_at,
            services=services,
            kb_grants=kb_grants,
            permissions=permissions,
            permission_model=model,
            resource_permissions=resource_permissions,
        )

    async def _replay_existing(
        self,
        existing: OpenApiKey,
        tenant_id: str,
        incoming: tuple,
        incoming_hash: Optional[str] = None,
    ) -> dict:
        """幂等重放：载荷一致返回原结果（无明文），不一致报 409。

        预查命中与并发唯一键冲突后的重读共用此实现，避免两处拼指纹 / 组响应。
        新行按持久化的请求指纹比较（自动命名不再导致重放 409）；旧行没有指纹时
        仍回退到存量字段指纹比较。
        """
        existing_services, existing_kbs = await self._grants_of(existing.id)
        existing_permissions = await self._permissions_of(existing)
        stored_hash = getattr(existing, "create_request_hash", None)
        if stored_hash:
            matched = stored_hash == incoming_hash
        else:
            model, existing_snapshot = await self._expand_or_load_snapshot(
                existing,
                existing_services,
                existing_kbs,
                existing_permissions,
            )
            matched = (
                self._fingerprint_of_key(
                    existing,
                    existing_services,
                    existing_kbs,
                    existing_permissions,
                    model,
                    existing_snapshot,
                )
                == incoming
            )
        if not matched:
            raise self._conflict(
                "同一 client_request_id 的请求载荷与已有 Key 不一致",
                "duplicate_request",
                client_request_id=existing.client_request_id,
            )
        model, existing_snapshot = await self._expand_or_load_snapshot(
            existing,
            existing_services,
            existing_kbs,
            existing_permissions,
        )
        replay = self._build_response(
            existing,
            existing_services,
            existing_kbs,
            existing_permissions,
            resource_snapshot=existing_snapshot,
        )
        return OpenApiKeyCreateResponse(
            **replay.dict(),
            plaintext=None,
            idempotent=True,
            quota=await self._quota(tenant_id),
        ).dict()

    @staticmethod
    def _permission_model_of(key: OpenApiKey) -> str:
        return getattr(key, "permission_model", None) or resource_auth.MODEL_LEGACY

    async def _resource_snapshot_of(
        self,
        key: OpenApiKey,
        permissions: Optional[list[str]] = None,
    ) -> list[dict]:
        """读取 resource 模型的每资源权限快照并解析继承态（legacy 返回空列表）。"""
        if self._permission_model_of(key) != resource_auth.MODEL_RESOURCE:
            return []
        rows = await self.resource_repo.get_permissions(key.id)
        resolved_permissions = (
            permissions
            if permissions is not None
            else await self._permissions_of(key)
        )
        return resource_auth.resolve_snapshot(
            resource_auth.rows_to_snapshot(rows), resolved_permissions
        )

    async def _expand_or_load_snapshot(
        self,
        key: OpenApiKey,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: list[str],
    ) -> tuple[str, list[dict]]:
        """返回 ``(permission_model, 已解析继承态的每资源快照)``。

        legacy 模型读时按旧三字段实时展开、不落库；resource 模型读落库快照，
        继承态按当前全局权限实时推导。
        """
        model = self._permission_model_of(key)
        if model == resource_auth.MODEL_RESOURCE:
            rows = await self.resource_repo.get_permissions(key.id)
            return model, resource_auth.resolve_snapshot(
                resource_auth.rows_to_snapshot(rows), permissions
            )
        return model, resource_auth.expand_legacy_snapshot(
            services, kb_grants, permissions
        )

    def _build_response(
        self,
        key: OpenApiKey,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
        permissions: Optional[list[str]] = None,
        created_by_name: Optional[str] = None,
        resource_snapshot: Optional[list[dict]] = None,
    ) -> OpenApiKeyResponse:
        resolved_permissions = list(permissions or [])
        model = self._permission_model_of(key)
        if resource_snapshot is None:
            if model == resource_auth.MODEL_RESOURCE:
                snapshot: list[dict] = []
            else:
                snapshot = resource_auth.expand_legacy_snapshot(
                    services, kb_grants, resolved_permissions
                )
        else:
            snapshot = list(resource_snapshot)
        response_resource_permissions = resource_auth.add_custom_flags(
            snapshot, resolved_permissions
        )
        return OpenApiKeyResponse(
            id=key.id,
            name=key.name or "",
            note=key.note,
            key_prefix=key.key_prefix or "",
            space_id=key.space_id,
            permissions=resolved_permissions,
            permissions_initialized=bool(
                getattr(key, "permissions_initialized", False)
            ),
            permission_model=model,
            resource_permissions=response_resource_permissions,
            status=OpenApiKey._derive_status(key),
            review_status=key.review_status or "normal",
            client_request_id=key.client_request_id,
            created_by=key.created_by,
            created_by_name=created_by_name,
            created_at=key.created_at,
            expires_at=key.expires_at,
            disabled_at=key.disabled_at,
            revoked_at=key.revoked_at,
            revoked_by=key.revoked_by,
            last_used_at=key.last_used_at,
            last_used_ip=key.last_used_ip,
        )

    async def _assert_quota(
        self, tenant_id: str, space_id: str, scope: str, limit: int
    ) -> None:
        """某一层配额校验；``limit==0`` 表示该层不限量，直接放行。

        负值不应再出现（``_max_keys`` 已把负值回落为默认）；万一调用方直接传
        负值，按「已超限」处理（fail-closed），而不是当作不限量放行。
        """
        if limit == 0:
            return
        used = await self.key_repo.count_quota_usage(
            tenant_id, None if scope == "tenant" else space_id
        )
        if used < limit:
            return
        key = (
            "err.open_api.tenant_key_quota_exceeded"
            if scope == "tenant"
            else "err.open_api.space_key_quota_exceeded"
        )
        fallback = (
            f"租户开放 API Key 已达数量上限（{used}/{limit}），请先撤销不再使用的 Key 再创建"
            if scope == "tenant"
            else f"当前领域空间开放 API Key 已达数量上限（{used}/{limit}），请先撤销不再使用的 Key 再创建"
        )
        raise QuotaExceededError(
            message=translate(
                key, params={"used": used, "limit": limit}, fallback=fallback
            ),
            details={"scope": scope, "limit": limit, "used": used, "remaining": 0},
        )

    async def _quota(
        self, tenant_id: str, space_id: Optional[str] = None
    ) -> OpenApiKeyQuota:
        """某一层配额快照；``limit<=0`` 时 ``remaining`` 为 -1（不限量）。

        ``space_id`` 为空统计租户整体，非空统计该领域空间。
        """
        limit = max_keys_per_tenant() if space_id is None else max_keys_per_space()
        used = await self.key_repo.count_quota_usage(tenant_id, space_id)
        remaining = -1 if limit <= 0 else max(limit - used, 0)
        return OpenApiKeyQuota(limit=limit, used=used, remaining=remaining)

    async def _grants_of(
        self, key_id: str
    ) -> tuple[list[tuple[str, str]], list[_KbRow]]:
        services = await self.service_grant_repo.get_grants(key_id)
        kb_grants = await self.kb_grant_repo.get_grants(key_id)
        return services, kb_grants

    async def _permissions_of(self, key: OpenApiKey) -> list[str]:
        """读取 Key 的有效接口权限（历史未初始化行按运行时兼容集合解析）。"""
        stored = await self.permission_repo.get_permissions(key.id)
        return effective_permissions(key, stored)

    async def _persist_permissions(
        self, key_id: str, permissions: list[str]
    ) -> None:
        """写入某一 Key 的接口权限（空列表即显式清空）。"""
        await self.permission_repo.set_permissions(key_id, permissions)

    async def _live_kb_grants(
        self, tenant_id: str, kb_grants: list[_KbRow]
    ) -> list[_KbRow]:
        """只保留服务当前仍关联的知识库授权（展示口径与开放运行时一致）。

        授权表保留历史行（便于服务重新绑定后恢复），但管理端展示必须反映
        「现在还能访问什么」——否则服务侧解绑 KB 后，Key 详情会继续显示该库。
        """
        if not kb_grants:
            return kb_grants
        live = await _fetch_live_service_kb_pairs(
            self.session,
            tenant_id,
            [sid for sid, _kb, _cw in kb_grants],
            [kb for _sid, kb, _cw in kb_grants],
        )
        return [row for row in kb_grants if (row[0], row[1]) in live]

    async def _issue_key_row(
        self,
        *,
        tenant_id: str,
        plaintext: str,
        name: str,
        note: Optional[str],
        space_id: str,
        client_request_id: Optional[str],
        created_by: str,
        expires_at: Optional[datetime],
        review_status: str,
        create_request_hash: Optional[str] = None,
        permission_model: str = resource_auth.MODEL_LEGACY,
    ) -> OpenApiKey:
        """插入 Key 行（create / recreate 共用）。

        使用 savepoint：并发同 ``client_request_id`` 撞唯一索引时只回滚本次插入，
        由调用方决定重放还是上抛。``recreate`` 的幂等键为 ``None``，不会触发该分支。
        新 Key 无论权限省略或显式提交，都标记 ``permissions_initialized=True``。
        """
        savepoint = await self.session.begin_nested()
        try:
            key = await self.key_repo.create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                name=name,
                note=note,
                key_prefix=plaintext[:8],
                key_hash=hash_mcp_key(plaintext),
                space_id=space_id,
                client_request_id=client_request_id,
                create_request_hash=create_request_hash,
                created_by=created_by,
                created_at=datetime.now(timezone.utc),
                expires_at=self._norm_dt(expires_at),
                review_status=review_status,
                permissions_initialized=True,
                permission_model=permission_model,
                is_deleted=0,
            )
            await savepoint.commit()
            return key
        except IntegrityError:
            await savepoint.rollback()
            raise

    async def _persist_grants(
        self,
        key_id: str,
        services: list[tuple[str, str]],
        kb_grants: list[_KbRow],
    ) -> None:
        """写入两个维度的授权（create / recreate 共用；空列表即清空）。"""
        await self.service_grant_repo.set_grants(key_id, services)
        await self._replace_kb_grants(key_id, kb_grants)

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

    async def _get_display_names_by_usernames(
        self, tenant_id: str, usernames: Iterable[str]
    ) -> dict[str, str]:
        """``{username: 展示名}``（跨 schema 只读 ``platform.users``）。

        展示名取 ``display_name``，为空回落 ``username``；只做展示用途，
        一律带 ``tenant_id`` 且只返回未软删用户，不跨租户查询。
        """
        names = sorted({u for u in usernames if u})
        if not names:
            return {}
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            sa_text(
                "SELECT username, display_name FROM platform.users "
                "WHERE tenant_id = :tid AND username = ANY(:names) "
                "AND is_deleted = 0"
            ),
            {"tid": tenant_id, "names": names},
        )
        return {
            username: (display_name or username)
            for username, display_name in result.fetchall()
        }

    async def _record_audit(
        self,
        *,
        tenant_id: str,
        action: str,
        key_id: str,
        operator: str,
        ip: str | None = None,
        request_params: dict | None = None,
        key_prefix: str | None = None,
    ) -> None:
        try:
            if key_prefix is None:
                try:
                    row = (
                        await self.session.execute(
                            select(OpenApiKey.key_prefix).where(
                                OpenApiKey.id == key_id,
                                OpenApiKey.tenant_id == tenant_id,
                            )
                        )
                    ).first()
                    key_prefix = row[0] if row else None
                except Exception:  # noqa: BLE001 - 前缀补全失败不阻塞审计
                    key_prefix = None
            await emit_audit(
                {
                    "tenant_id": tenant_id,
                    "log_type": "OPEN_API_KEY",
                    "action": action,
                    "outcome": "SUCCESS",
                    "service_name": "business_domain",
                    "resource": "open_api_key",
                    "resource_id": key_id,
                    "username": operator,
                    "ip": ip,
                    "request_params": request_params,
                    "key_id": key_id,
                    "key_prefix": key_prefix,
                },
                sync=True,
            )
        except Exception:
            logger.warning("开放 API Key 审计写入失败（不阻塞业务）action=%s", action)

    async def _count_in_flight_operations(self, tenant_id: str, key_id: str) -> Optional[int]:
        """撤销时统计该 Key 名下未完成的异步任务数（审计口径）。

        撤销**不中止**任务：跑完为止，对外查询 404。这里只统计
        撤销瞬间仍有多少在途，供事后追溯。统计失败返回 ``None``（审计里表示
        「未知」，而不是误报成 0），只告警、不阻塞撤销。
        """
        try:
            return await self.key_repo.count_in_flight_operations(tenant_id, key_id)
        except Exception:
            logger.warning(
                "统计开放 API Key 在途任务失败（不阻塞撤销）key_id=%s", key_id
            )
            return None

    async def _get_key_or_404(
        self, tenant_id: str, key_id: str, *, for_update: bool = False
    ) -> OpenApiKey:
        if for_update:
            key = await self.key_repo.get_for_update(key_id, tenant_id)
            # 行锁查询仓储不过滤软删；状态迁移仍须与普通读取同口径。
            if key is not None and key.is_deleted:
                key = None
        else:
            key = await self.key_repo.get_by_id(key_id, tenant_id)
        if key is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    params={"key_id": key_id},
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )
        return key

    async def _get_key_for_operator(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None,
        *,
        for_update: bool = False,
    ) -> OpenApiKey:
        """取 Key 并校验操作者对**它所属空间**有可见权限（领域空间隔离）。

        越权一律回 **404**，与「Key 不存在」同形：详情接口按 ``key_id`` 直取，
        若区分 403/404，就能靠状态码枚举出「这个 id 存在、只是我看不到」。
        这与知识库侧 ``require_space_visible`` 的防探测口径一致。

        操作者身份解析不出（无 ``Authorization``、dev 测试 token）时跳过空间校验，
        与 ``_operator_user_id`` 的既有语义一致 —— 这类调用没有真实用户 id，
        无法判定可见空间；生产入口由 ``require_test_token_allowed`` 拦截。

        ``for_update=True`` 时用 ``SELECT ... FOR UPDATE`` 读取，供启停等
        「读状态 → 写状态」的迁移串行化。
        """
        key = await self._get_key_or_404(
            tenant_id, key_id, for_update=for_update
        )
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
                    params={"key_id": key_id},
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

    # ---------------- 每资源权限模型（resource）辅助 ----------------

    @staticmethod
    def _has_field(req, field: str) -> bool:
        return field in getattr(req, "__fields_set__", set())

    def _assert_no_explicit_resource_null(self, req) -> None:
        if self._has_field(req, "resource_permissions") and req.resource_permissions is None:
            raise InvalidParameterError(
                message="resource_permissions 不接受显式 null；不修改请省略该字段",
                details={
                    "field": "resource_permissions",
                    "reason": "resource_permissions_null_not_allowed",
                },
            )

    def _normalize_resource_request(
        self,
        req,
        *,
        global_permissions: list[str],
        existing_snapshot: Iterable[dict] = (),
    ) -> list[dict]:
        return resource_auth.normalize_resource_snapshot(
            req.resource_permissions or [],
            normalize_codes=self._normalize_permissions,
            global_permissions=global_permissions,
            existing_snapshot=existing_snapshot,
            confirm_high_risk=bool(getattr(req, "confirm_high_risk", False)),
            confirm_write=bool(getattr(req, "confirm_write", False)),
        )

    @staticmethod
    def _assert_snapshot_confirmed(
        before: Iterable[dict],
        after: Iterable[dict],
        req,
    ) -> None:
        """全局权限变化联动继承态资源时，对新增高风险/写入权限要求显式确认。"""
        resource_auth.assert_confirmation_required(
            before,
            after,
            confirm_high_risk=bool(getattr(req, "confirm_high_risk", False)),
            confirm_write=bool(getattr(req, "confirm_write", False)),
        )

    async def _validate_resource_snapshot_grants(
        self,
        tenant_id: str,
        space_id: str,
        snapshot: list[dict],
        *,
        operator_user_id: Optional[int],
        empty_message: Optional[str] = None,
        empty_details: Optional[dict] = None,
        global_permissions: Iterable[str] = (),
    ) -> tuple[list[tuple[str, str]], list[_KbRow]]:
        """两层资源快照校验：形状 → 条数 → 空间归属 → 操作者分配权。

        服务节点与知识库节点各自独立校验归属；未关联服务的知识库允许保存
        （管理操作按知识库自身权限运行，文档/解析/本体/数据源等运行时再按
        实时服务-知识库绑定校验）。空间级权限（创建知识库/领域服务、任务等）
        不落资源节点，因此全局权限非空时允许空资源快照；全局权限与资源快照
        同时为空仍整单拒绝。返回 legacy 兼容投影（``kb_grants`` 为空）。
        """
        resource_auth.validate_resource_members(snapshot)
        if not snapshot and not set(global_permissions or ()):
            raise InvalidParameterError(
                message=empty_message or "至少需要一个资源授权（resource_permissions）",
                details=empty_details or {"space_id": space_id},
            )
        if not snapshot:
            return [], []
        self._assert_snapshot_resource_cardinality(snapshot)
        services, kb_grants = resource_auth.project_to_legacy(snapshot)
        service_ids = [sid for sid, _level in services]
        kb_ids = [
            str(item["knowledge_base_id"])
            for item in snapshot
            if item.get("resource_type") == "knowledge_base"
            and item.get("knowledge_base_id")
        ]
        await self._validate_services_in_space(tenant_id, space_id, service_ids)
        await self._validate_kbs_in_space(tenant_id, space_id, kb_ids)
        await self._assert_grant_authority(
            tenant_id,
            operator_user_id,
            space_id,
            services,
            kb_grants,
            extra_kb_ids=kb_ids,
        )
        return services, kb_grants

    @staticmethod
    def _resource_confirmation_audit(
        snapshot: Iterable[dict],
        req=None,
        *,
        permission_model: str = resource_auth.MODEL_RESOURCE,
    ) -> dict:
        """服务端计算的确认审计：高风险权限集合、写入知识库集合与确认标记。"""
        entries = list(snapshot)
        high_risk: set[str] = set()
        write_kbs: set[str] = set()
        for item in entries:
            codes = set(item.get("permissions") or [])
            high_risk.update(c for c in codes if c in HIGH_RISK_CONFIRMATION_CODES)
            if (
                item.get("knowledge_base_id")
                and codes & WRITE_CONFIRMATION_CODES
            ):
                write_kbs.add(item["knowledge_base_id"])
        return {
            "permission_model": permission_model,
            "resource_permissions": [
                {
                    "resource_type": item["resource_type"],
                    "service_id": item.get("service_id"),
                    "knowledge_base_id": item.get("knowledge_base_id"),
                    "permissions": list(item.get("permissions") or []),
                    **(
                        {"custom": bool(item["custom"])}
                        if "custom" in item
                        else {}
                    ),
                }
                for item in entries
            ],
            "high_risk_permissions": sorted(high_risk),
            "write_kb_ids": sorted(write_kbs),
            "confirm_high_risk": bool(getattr(req, "confirm_high_risk", False)),
            "confirm_write": bool(getattr(req, "confirm_write", False)),
        }

    async def _persist_resource_snapshot(
        self, key_id: str, snapshot: list[dict]
    ) -> None:
        await self.resource_repo.set_permissions(
            key_id, resource_auth.snapshot_to_rows(snapshot)
        )

    # ---------------- CRUD ----------------

    async def create(
        self,
        tenant_id: str,
        req: OpenApiKeyCreateRequest,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> dict:
        """创建 Key：编排顺序为 校验 → 幂等预查 → 租户锁内重查/名称/配额/签发 → 授权 → 审计。"""
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)

        await self._validate_space_id(tenant_id, req.space_id)
        self._assert_no_explicit_resource_null(req)
        permissions = (
            list(RUNTIME_COMPAT_PERMISSION_CODES)
            if req.permissions is None
            else self._normalize_permissions(req.permissions)
        )
        operator_user_id = self._operator_user_id(authorization_header)
        stored_snapshot = self._normalize_resource_request(
            req,
            global_permissions=permissions,
            existing_snapshot=(),
        )
        services, kb_grants = await self._validate_resource_snapshot_grants(
            tenant_id,
            req.space_id,
            stored_snapshot,
            operator_user_id=operator_user_id,
            global_permissions=permissions,
        )
        permission_model = resource_auth.MODEL_RESOURCE

        incoming = (
            self._fingerprint_of_request(
                req,
                services,
                kb_grants,
                permissions,
                permission_model,
                stored_snapshot,
            )
            if req.client_request_id
            else None
        )
        incoming_hash = (
            self._fingerprint_hash(incoming) if incoming is not None else None
        )
        # 幂等预查（锁外快路径）：重放不新建 Key，也不应触发后续状态校验。
        existing = await self.key_repo.get_by_client_request_id(
            tenant_id, req.client_request_id
        )
        if existing is not None:
            return await self._replay_existing(
                existing, tenant_id, incoming, incoming_hash
            )

        # 创建关键区必须同租户串行，且三件事共用同一把租户级事务咨询锁：
        #   ① 锁内重查 client_request_id（并发同键后到者重放原结果，而不是撞名）
        #   ② 名称唯一校验（不同幂等键并发同名只能一个成功，其余 duplicate_name）
        #   ③ 配额计数与插入（并发创建不能各自读到 limit-1 再各插一把）
        # 锁随事务提交/回滚释放。即便配额为「不限量」也必须拿锁：幂等与名称
        # 唯一性的串行化不依赖配额上限。
        await self.key_repo.lock_tenant_quota(tenant_id)

        existing = await self.key_repo.get_by_client_request_id(
            tenant_id, req.client_request_id
        )
        if existing is not None:
            return await self._replay_existing(
                existing, tenant_id, incoming, incoming_hash
            )

        # 可授权态校验放在幂等重查之后：重放命中直接返回原结果，不应因服务事后
        # 停用而失败（重放不是一次新的授权写入）。新增提交则必须全部启用中。
        await self._validate_services_assignable(
            tenant_id, req.space_id, [sid for sid, _pl in services]
        )

        # 名称已在 DTO 层归一化；空白表示自动命名。重名校验在锁内、幂等重查之后。
        supplied_name = req.name or None
        if supplied_name is not None:
            await self._assert_name_available(
                tenant_id, req.space_id, supplied_name
            )

        # 配额计数与插入同在租户锁内；重放已在上方返回，不会因上限被挡住。
        tenant_limit = max_keys_per_tenant()
        space_limit = max_keys_per_space()
        if tenant_limit > 0 or space_limit > 0:
            await self._assert_quota(tenant_id, req.space_id, "tenant", tenant_limit)
            await self._assert_quota(tenant_id, req.space_id, "space", space_limit)

        plaintext = generate_open_api_key()
        name = supplied_name or await self._auto_name(
            tenant_id, req.space_id, plaintext
        )
        try:
            key = await self._issue_key_row(
                tenant_id=tenant_id,
                plaintext=plaintext,
                name=name,
                note=req.note,
                space_id=req.space_id,
                client_request_id=req.client_request_id,
                created_by=operator,
                expires_at=req.expires_at,
                review_status=REVIEW_NORMAL,
                create_request_hash=incoming_hash,
                permission_model=permission_model,
            )
        except IntegrityError:
            # 并发同键创建：本次插入已回滚，重读后按幂等规则返回或报冲突。
            existing = await self.key_repo.get_by_client_request_id(
                tenant_id, req.client_request_id
            )
            if existing is None:
                raise
            return await self._replay_existing(
                existing, tenant_id, incoming, incoming_hash
            )

        await self._persist_grants(key.id, services, kb_grants)
        await self._persist_permissions(key.id, permissions)
        await self._persist_resource_snapshot(key.id, stored_snapshot)
        await invalidate_open_api_key_cache(getattr(key, "key_hash", None))

        logger.info("开放 API Key 已创建: id=%s, prefix=%s", key.id, key.key_prefix)
        audit_snapshot = stored_snapshot
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.create",
            key_id=key.id,
            operator=operator,
            ip=ip,
            request_params={
                "key_prefix": key.key_prefix,
                # 全量展开与逐项手选落库结果一致，来源只能由请求显式声明（默认 manual）
                "grant_source": req.grant_source or "manual",
                **self._grants_payload(services, kb_grants, permissions),
                **self._grant_scale(
                    services, kb_grants, resource_snapshot=stored_snapshot
                ),
                "permission_model": permission_model,
                **self._resource_confirmation_audit(
                    audit_snapshot, req, permission_model=permission_model
                ),
            },
        )

        response = self._build_response(
            key,
            services,
            kb_grants,
            permissions,
            resource_snapshot=stored_snapshot,
        )
        return OpenApiKeyCreateResponse(
            **response.dict(),
            plaintext=plaintext,
            idempotent=False,
            quota=await self._quota(tenant_id),
        ).dict()

    async def get_quota(self, tenant_id: str) -> OpenApiKeyQuota:
        """租户级配额快照（列表响应使用）。"""
        return await self._quota(require_tenant(tenant_id))

    async def get_quota_summary(
        self, tenant_id: str, space_id: Optional[str] = None
    ) -> dict:
        """租户与领域空间两级配额快照；未指定空间时 ``space`` 为 None。"""
        tenant_id = require_tenant(tenant_id)
        space_quota = await self._quota(tenant_id, space_id) if space_id else None
        return {
            "tenant": (await self._quota(tenant_id)).dict(),
            "space": space_quota.dict() if space_quota else None,
        }

    async def get_authorized_key_summary(
        self,
        tenant_id: str,
        operator_user_id: Optional[int],
        space_id: str,
        service_id: str,
    ) -> dict:
        """开放 API 自有的服务授权汇总：仅返回当前可用的开放 API Key 数量。

        空间隔离与开放 API 目录同口径：非租户管理员必须是该空间的
        ``space_manager``，且服务必须属于该空间；否则统一 404，不泄露空间或
        服务是否存在。数量口径复用 ``count_active_by_service``，与 MCP 原接口的
        ``open_api_key_count`` 一致；不返回 MCP Key 计数。
        """
        tenant_id = require_tenant(tenant_id)
        space_id = (space_id or "").strip()
        service_id = (service_id or "").strip()
        if not space_id:
            raise InvalidParameterError(
                details={"field": "space_id", "reason": "space_id_required"},
            )
        if not service_id:
            raise InvalidParameterError(
                details={"field": "service_id", "reason": "service_id_required"},
            )

        if operator_user_id is not None:
            writable, _visible, _accessible = await self._load_operator_scope(
                tenant_id, operator_user_id
            )
            if writable is not None and space_id not in writable:
                raise ResourceNotFoundError(
                    message=translate(
                        "err.space.not_found",
                        params={"space_id": space_id},
                        fallback=f"领域空间不存在: {space_id}",
                    ),
                    details={"space_id": space_id},
                )

        result = await self.session.execute(
            sa_text(
                "SELECT 1 FROM knowledge_base.services "
                "WHERE id = :service_id AND tenant_id = :tenant_id "
                "AND space_id = :space_id AND is_deleted = 0"
            ),
            {
                "service_id": service_id,
                "tenant_id": tenant_id,
                "space_id": space_id,
            },
        )
        if result.first() is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api.service_not_found",
                    fallback="领域服务不存在",
                ),
                details={"service_id": service_id, "space_id": space_id},
            )

        count = await self.key_repo.count_active_by_service(
            tenant_id, service_id
        )
        return {
            "service_id": service_id,
            "space_id": space_id,
            "open_api_key_count": count,
        }

    async def list_all(
        self,
        tenant_id: str,
        *,
        viewer_username: Optional[str] = None,
        viewer_user_id: Optional[int] = None,
        can_manage: bool = True,
        space_id: Optional[str] = None,
    ) -> list[OpenApiKeyResponse]:
        """租户下的 Key 元数据（含已撤销、已停用），不含哈希与明文。

        可见范围由**服务端**按调用方权限推导，不接受客户端指定，且是三道收敛的交集：

        1. 权限档位：有 ``openapi:key:manage`` → 全租户；只有查看权 → 仅本人创建的；
        2. 领域空间：调用方**看得见**的空间（``space_manager`` / ``member``，空间
           未删除且 active）。跨空间的 Key 一律不出现在列表里，与详情接口口径一致；
        3. 当前空间：``space_id`` 非空时进一步收敛到该空间（页面顶部空间切换器的
           选择）。它只能**缩小**第 2 道的可见集合，不能扩大：不可见空间命中空
           集合而不是绕过隔离。

        ``can_manage`` 为假且拿不到调用方身份时返回空列表（fail closed），
        绝不退化成「看不到身份就给你看全部」。

        ``viewer_user_id`` 为空（内部链路）或为 0（dev 测试 token）时不做可见空间
        计算：这两种身份没有真实的用户 id，无法计算可见空间；测试 token 仅
        ``ENV=dev`` 可达，生产侧由 ``require_test_token_allowed`` 拦截。此时若带了
        ``space_id``，仍收敛到该空间。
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

        if space_id:
            # 与可见空间求交集：None（管理员/内部链路）收敛为单空间，
            # 集合则取交集 —— 客户端无法借 space_id 扩大可见范围。
            space_ids = {space_id} if space_ids is None else space_ids & {space_id}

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
        permissions_map = await self.permission_repo.get_permissions_batch(key_ids)
        resource_key_ids = [
            k.id
            for k in keys
            if self._permission_model_of(k) == resource_auth.MODEL_RESOURCE
        ]
        resource_rows_map = (
            await self.resource_repo.get_permissions_batch(resource_key_ids)
            if resource_key_ids
            else {}
        )
        # 当页所有 Key 的 KB 授权一次查询实时间关联，避免逐 Key 查询（N+1）
        all_kb_rows = [row for rows in kb_map.values() for row in rows]
        live_pairs = await _fetch_live_service_kb_pairs(
            self.session,
            tenant_id,
            [sid for sid, _kb, _cw in all_kb_rows],
            [kb for _sid, kb, _cw in all_kb_rows],
        )
        # 创建人展示名：对当页 username 批量查一次，不做 N+1
        names = await self._get_display_names_by_usernames(
            tenant_id, [k.created_by for k in keys]
        )
        items = []
        for k in keys:
            services = services_map.get(k.id, [])
            kbs = [
                row
                for row in kb_map.get(k.id, [])
                if (row[0], row[1]) in live_pairs
            ]
            permissions = effective_permissions(k, permissions_map.get(k.id, []))
            snapshot = (
                resource_auth.filter_snapshot_live_pairs(
                    resource_auth.resolve_snapshot(
                        resource_auth.rows_to_snapshot(
                            resource_rows_map.get(k.id, [])
                        ),
                        permissions,
                    ),
                    live_pairs,
                )
                if self._permission_model_of(k) == resource_auth.MODEL_RESOURCE
                else None
            )
            items.append(
                self._build_response(
                    k,
                    services,
                    kbs,
                    permissions,
                    created_by_name=(
                        names.get(k.created_by) if k.created_by else None
                    ),
                    resource_snapshot=snapshot,
                )
            )
        for item in items:
            item.can_manage = can_manage
        return items

    async def get_by_id(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None = None,
        *,
        viewer_username: str | None = None,
        can_manage: bool = True,
    ) -> OpenApiKeyResponse:
        require_tenant(tenant_id)
        key = await self._get_key_for_operator(tenant_id, key_id, authorization_header)
        # 与列表同口径：仅 view 权限者只能看到本人创建的 Key，他人 Key 统一 404。
        if not can_manage and (
            not viewer_username or key.created_by != viewer_username
        ):
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    params={"key_id": key_id},
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )
        services, kb_grants = await self._grants_of(key_id)
        kb_grants = await self._live_kb_grants(tenant_id, kb_grants)
        permissions = await self._permissions_of(key)
        snapshot = (
            resource_auth.filter_snapshot_live_pairs(
                await self._resource_snapshot_of(key, permissions),
                {(sid, kb) for sid, kb, _cw in kb_grants},
            )
            if self._permission_model_of(key) == resource_auth.MODEL_RESOURCE
            else None
        )
        names = await self._get_display_names_by_usernames(
            tenant_id, [key.created_by]
        )
        return self._build_response(
            key,
            services,
            kb_grants,
            permissions,
            created_by_name=names.get(key.created_by) if key.created_by else None,
            resource_snapshot=snapshot,
        )

    async def update(
        self,
        tenant_id: str,
        key_id: str,
        req: OpenApiKeyUpdateRequest,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """原位编辑元数据与授权（不重置 Key、不返回明文）。

        只保留编排：状态守卫 → 元数据 → 授权维度合并 / 级联 → 统一校验 → 落库 →
        审计。授权校验不再在这里复制一份，统一走 ``_normalize_and_validate_grants``。
        """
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
        permissions_before = await self._permissions_of(key)
        before = {
            "name": key.name,
            "note": key.note,
            **self._grants_payload(services_before, kb_before, permissions_before),
        }

        if req.name is not None:
            # DTO 已 trim；清空/纯空白视为不修改（名称是列表里的可辨识标识）。
            name = req.name or None
            if name is not None:
                if name != (key.name or ""):
                    await self._assert_name_available(
                        tenant_id, key.space_id, name, exclude_key_id=key.id
                    )
                key.name = name
        if "note" in req.__fields_set__:
            # 显式传 null 表示清空备注；未传该键保持原值。
            key.note = req.note
        if "expires_at" in req.__fields_set__:
            key.expires_at = self._norm_dt(req.expires_at)

        self._assert_no_explicit_resource_null(req)
        current_model = self._permission_model_of(key)
        resource_submitted = (
            self._has_field(req, "resource_permissions")
            and req.resource_permissions is not None
        )
        permissions_submitted = (
            "permissions" in req.__fields_set__ and req.permissions is not None
        )
        current_model_snapshot = (
            await self._resource_snapshot_of(key, permissions_before)
            if current_model == resource_auth.MODEL_RESOURCE
            else resource_auth.expand_legacy_snapshot(
                services_before, kb_before, permissions_before
            )
        )
        before["permission_model"] = current_model
        before["resource_permissions"] = resource_auth.add_custom_flags(
            current_model_snapshot, permissions_before
        )
        before_grant_signature = self._grant_signature(
            services_before,
            kb_before,
            permissions_before,
            resource_auth.snapshot_signature(current_model_snapshot),
        )
        services_after = services_before
        kb_after = kb_before
        permissions_after = permissions_before
        snapshot_after = current_model_snapshot
        model_after = current_model
        persist_resource_snapshot = False

        if permissions_submitted:
            permissions_after = self._normalize_permissions(req.permissions)

        if resource_submitted:
            snapshot_after = self._normalize_resource_request(
                req,
                global_permissions=permissions_after,
                existing_snapshot=current_model_snapshot,
            )
            services_after, kb_after = await self._validate_resource_snapshot_grants(
                tenant_id,
                key.space_id,
                snapshot_after,
                operator_user_id=self._operator_user_id(authorization_header),
                empty_message="更新后至少需要保留一个服务授权或知识库授权",
                empty_details={"key_id": key_id},
                global_permissions=permissions_after,
            )
            added_service_ids = {sid for sid, _pl in services_after} - {
                sid for sid, _pl in services_before
            }
            await self._validate_services_assignable(
                tenant_id, key.space_id, added_service_ids
            )
            model_after = resource_auth.MODEL_RESOURCE
            persist_resource_snapshot = True
        elif current_model == resource_auth.MODEL_RESOURCE:
            # 元数据 / 全局权限编辑：资源快照仍是唯一权威；自定义节点随全局
            # 权限收缩裁剪，继承节点按新全局权限实时重算默认集合，任资源被
            # 裁空则整单拒绝。
            if permissions_submitted:
                global_set = set(permissions_after)
                recomputed: list[dict] = []
                for item in snapshot_after:
                    key_id_for_err = resource_auth.build_resource_key(
                        item["resource_type"],
                        item.get("service_id"),
                        item.get("knowledge_base_id"),
                    )
                    if item.get("custom") is False:
                        kept = resource_auth.default_permissions_for_resource_type(
                            item["resource_type"], permissions_after
                        )
                    else:
                        kept = [
                            code
                            for code in item.get("permissions") or []
                            if code in global_set
                        ]
                    if not kept:
                        raise InvalidParameterError(
                            message=(
                                f"全局接口权限调整后资源 {key_id_for_err} "
                                "将没有任何有效权限，请调整或移除该资源"
                            ),
                            details={
                                "field": "permissions",
                                "reason": "resource_permission_empty",
                                "resource_key": key_id_for_err,
                            },
                        )
                    recomputed.append({**item, "permissions": kept})
                self._assert_snapshot_confirmed(
                    current_model_snapshot, recomputed, req
                )
                snapshot_after = recomputed
                services_after, kb_after = (
                    await self._validate_resource_snapshot_grants(
                        tenant_id,
                        key.space_id,
                        snapshot_after,
                        operator_user_id=self._operator_user_id(authorization_header),
                        empty_message="更新后至少需要保留一个服务授权或知识库授权",
                        empty_details={"key_id": key_id},
                        global_permissions=permissions_after,
                    )
                )
                persist_resource_snapshot = True
            model_after = resource_auth.MODEL_RESOURCE

        if model_after == resource_auth.MODEL_LEGACY:
            snapshot_after = resource_auth.expand_legacy_snapshot(
                services_after, kb_after, permissions_after
            )
            resource_auth.assert_confirmation_required(
                current_model_snapshot,
                snapshot_after,
                confirm_high_risk=bool(getattr(req, "confirm_high_risk", False)),
                confirm_write=bool(getattr(req, "confirm_write", False)),
            )

        if permissions_submitted:
            # 显式提交（含空列表）即视为权限已初始化，清除历史未初始化标记。
            key.permissions_initialized = True
        key.permission_model = model_after
        await self.session.flush()

        grants_dirty = resource_submitted or (
            current_model == resource_auth.MODEL_RESOURCE and permissions_submitted
        )
        if grants_dirty:
            await self._persist_grants(key_id, services_after, kb_after)
        if permissions_submitted:
            await self._persist_permissions(key_id, permissions_after)
        if persist_resource_snapshot:
            await self._persist_resource_snapshot(key_id, snapshot_after)
        await invalidate_open_api_key_cache(getattr(key, "key_hash", None))

        logger.info("开放 API Key 已更新: id=%s", key_id)
        after = {
            "name": key.name,
            "note": key.note,
            **self._grants_payload(services_after, kb_after, permissions_after),
        }
        after["permission_model"] = model_after
        after["resource_permissions"] = resource_auth.add_custom_flags(
            snapshot_after, permissions_after
        )
        grant_changed = before_grant_signature != self._grant_signature(
            services_after,
            kb_after,
            permissions_after,
            resource_auth.snapshot_signature(snapshot_after),
        )
        grant_audit = {
            "before": before,
            "after": after,
            "grant_source": req.grant_source or "manual",
            **self._grant_scale(
                services_after, kb_after, resource_snapshot=snapshot_after
            ),
            "model_changed": current_model != model_after,
            **self._resource_confirmation_audit(
                snapshot_after, req, permission_model=model_after
            ),
        }
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.update",
            key_id=key_id,
            operator=operator,
            ip=ip,
            request_params=grant_audit,
        )
        if grant_changed:
            await self._record_audit(
                tenant_id=tenant_id,
                action="openapi_key.grant_change",
                key_id=key_id,
                operator=operator,
                ip=ip,
                request_params=grant_audit,
            )

        return self._build_response(
            key,
            services_after,
            kb_after,
            permissions_after,
            resource_snapshot=snapshot_after,
        )

    async def toggle(
        self,
        tenant_id: str,
        key_id: str,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """停用/启用（可逆）；已撤销不可切换。

        先 ``SELECT ... FOR UPDATE`` 锁行再决定目标状态，最后用仓储原子 UPDATE
        写入 —— 与 ``revoke`` 同一条写路径，并发启停不会出现「两次都读到停用、
        都写停用」的丢更新。
        """
        tenant_id = require_tenant(tenant_id)
        operator = self._operator(authorization_header)
        key = await self._get_key_for_operator(
            tenant_id, key_id, authorization_header, for_update=True
        )

        if key.revoked_at is not None:
            raise self._conflict(
                "已撤销的 Key 不可停用/启用",
                "invalid_state_transition",
                key_id=key_id,
            )

        if key.disabled_at is not None:
            new_disabled_at = None
            action = "openapi_key.enable"
        else:
            new_disabled_at = datetime.now(timezone.utc)
            action = "openapi_key.disable"

        await self.key_repo.set_disabled(key_id, tenant_id, new_disabled_at)
        # 让响应里的派生状态反映本次迁移（行锁内读到的 ORM 对象同步更新）。
        key.disabled_at = new_disabled_at
        await invalidate_open_api_key_cache(getattr(key, "key_hash", None))

        await self._record_audit(
            tenant_id=tenant_id, action=action, key_id=key_id, operator=operator, ip=ip
        )

        services, kb_grants = await self._grants_of(key_id)
        kb_grants = await self._live_kb_grants(tenant_id, kb_grants)
        permissions = await self._permissions_of(key)
        model, snapshot = await self._expand_or_load_snapshot(
            key, services, kb_grants, permissions
        )
        return self._build_response(
            key,
            services,
            kb_grants,
            permissions,
            resource_snapshot=snapshot
            if model == resource_auth.MODEL_RESOURCE
            else None,
        )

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
        key = await self._get_key_for_operator(tenant_id, key_id, authorization_header)

        if not await self.key_repo.revoke(key_id, tenant_id, revoked_by=operator):
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    params={"key_id": key_id},
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )

        logger.info("开放 API Key 已撤销: id=%s", key_id)
        await invalidate_open_api_key_cache(getattr(key, "key_hash", None))
        # 撤销后不会有新任务再以该 Key 提交，此刻统计到的在途数即撤权瞬间快照。
        in_flight = await self._count_in_flight_operations(tenant_id, key_id)
        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.revoke",
            key_id=key_id,
            operator=operator,
            ip=ip,
            request_params={"in_flight_operations": in_flight},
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
        """重新创建（仅过期态）：新 Key 生效、旧 Key 立即失效、授权继承。

        继承来的授权必须重新过一遍统一校验：服务可能已移出空间、知识库可能已解绑、
        操作者范围可能已缩小 —— 重建不能成为绕过这些校验的通道。

        配额语义：**按新建处理，加锁校验**。过期的旧 Key 本就不计入配额
        （``count_quota_usage`` 排除已过期），新建的 Key 会占一个名额，因此这里
        必须先取租户级 advisory lock 再校验两级上限，避免「用重建绕过配额」。
        """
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
        permissions = await self._permissions_of(old_key)
        inherit_model = self._permission_model_of(old_key)
        inherit_snapshot = (
            await self._resource_snapshot_of(old_key, permissions)
            if inherit_model == resource_auth.MODEL_RESOURCE
            else []
        )
        if inherit_model == resource_auth.MODEL_RESOURCE:
            services, kb_grants = await self._validate_resource_snapshot_grants(
                tenant_id,
                old_key.space_id,
                inherit_snapshot,
                operator_user_id=self._operator_user_id(authorization_header),
                empty_message="重建时继承的授权已为空，请重新分配后再试",
                empty_details={"key_id": key_id},
                global_permissions=permissions,
            )
        else:
            services, kb_grants = await self._normalize_and_validate_grants(
                tenant_id,
                old_key.space_id,
                services,
                kb_grants,
                operator_user_id=self._operator_user_id(authorization_header),
                empty_message="重建时继承的授权已为空，请重新分配后再试",
                empty_details={"key_id": key_id},
                # 只继承存量授权：存量若已有同库 can_write 不一致，重建时不拦截
                assert_kb_write_consistent=False,
            )

        new_expires_at = (
            expires_at
            if expires_at is not None
            else datetime.now(timezone.utc) + timedelta(days=DEFAULT_TTL_DAYS)
        )
        if name is not None:
            # recreate 接收裸字符串，必须复用 DTO 的唯一名称规则。
            new_name = normalize_key_name(name)
            if new_name is None:
                new_name = old_key.name or ""
            elif new_name != (old_key.name or ""):
                # 排除旧 Key：重建会把旧 Key 转成撤销态，名称随撤销释放
                await self._assert_name_available(
                    tenant_id, old_key.space_id, new_name, exclude_key_id=key_id
                )
        else:
            new_name = old_key.name or ""

        # 与 create 相同：两级计数与插入在同一把租户级锁内。
        tenant_limit = max_keys_per_tenant()
        space_limit = max_keys_per_space()
        if tenant_limit > 0 or space_limit > 0:
            await self.key_repo.lock_tenant_quota(tenant_id)
            await self._assert_quota(
                tenant_id, old_key.space_id, "tenant", tenant_limit
            )
            await self._assert_quota(
                tenant_id, old_key.space_id, "space", space_limit
            )

        plaintext = generate_open_api_key()
        new_key = await self._issue_key_row(
            tenant_id=tenant_id,
            plaintext=plaintext,
            name=new_name,
            note=old_key.note,
            space_id=old_key.space_id,
            client_request_id=None,
            created_by=operator,
            expires_at=new_expires_at,
            review_status=old_key.review_status or REVIEW_NORMAL,
            permission_model=inherit_model,
        )
        await self._persist_grants(new_key.id, services, kb_grants)
        await self._persist_permissions(new_key.id, permissions)
        if inherit_model == resource_auth.MODEL_RESOURCE:
            await self._persist_resource_snapshot(new_key.id, inherit_snapshot)

        # 旧 Key 立即失效（终态），避免新 Key 下发后旧凭据仍能调用
        await self.key_repo.revoke(key_id, tenant_id, revoked_by=operator)
        await invalidate_open_api_key_cache(getattr(old_key, "key_hash", None))
        await invalidate_open_api_key_cache(getattr(new_key, "key_hash", None))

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
            request_params={
                "replaces_key_id": key_id,
                "key_prefix": new_key.key_prefix,
                # 重建只继承存量：来源标 inherited，绝不冒充 full / manual
                "grant_source": "inherited",
                "inherited_service_count": len({sid for sid, _pl in services}),
                "inherited_kb_count": len({
                    item.get("knowledge_base_id")
                    for item in (
                        inherit_snapshot
                        if inherit_model == resource_auth.MODEL_RESOURCE
                        else []
                    )
                    if item.get("knowledge_base_id")
                }) if inherit_model == resource_auth.MODEL_RESOURCE else len({
                    kb for _sid, kb, _cw in kb_grants
                }),
                "inherited_permission_count": len(permissions),
                "permissions": list(permissions),
                "permission_model": inherit_model,
                "resource_permissions": resource_auth.add_custom_flags(
                    inherit_snapshot
                    if inherit_model == resource_auth.MODEL_RESOURCE
                    else resource_auth.expand_legacy_snapshot(
                        services, kb_grants, permissions
                    ),
                    permissions,
                ),
            },
        )

        response = self._build_response(
            new_key,
            services,
            kb_grants,
            permissions,
            resource_snapshot=inherit_snapshot
            if inherit_model == resource_auth.MODEL_RESOURCE
            else None,
        )
        return OpenApiKeyCreateResponse(
            **response.dict(),
            plaintext=plaintext,
            idempotent=False,
            quota=await self._quota(tenant_id),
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

    @staticmethod
    def _review_grant_field_null_error(key_id: str, field: str) -> InvalidParameterError:
        return InvalidParameterError(
            message=translate(
                "err.open_api.review_grant_field_null_not_allowed",
                fallback="复核请求中的授权字段不接受显式 null",
            ),
            details={
                "key_id": key_id,
                "field": field,
                "reason": "grant_field_null_not_allowed",
            },
        )

    def _validate_review_keep_payload(
        self,
        key_id: str,
        *,
        permissions,
        resource_permissions=_UNSET,
    ) -> None:
        """``keep`` 保留全部授权：拒绝任何授权字段（含显式 null）。"""
        if permissions is not _UNSET:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.review_keep_permissions_not_allowed",
                    fallback="keep 保留全部授权，不接受 permissions 载荷",
                ),
                details={
                    "key_id": key_id,
                    "field": "permissions",
                    "reason": "keep_permissions_not_allowed",
                },
            )
        if resource_permissions is not _UNSET:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.review_keep_grant_not_allowed",
                    fallback="keep 保留全部授权，不接受 resource_permissions 载荷",
                ),
                details={
                    "key_id": key_id,
                    "field": "resource_permissions",
                    "reason": "keep_grant_payload_not_allowed",
                },
            )

    def _validate_review_narrow_payload(
        self,
        key_id: str,
        permissions_before: list[str],
        current_snapshot: list[dict],
        *,
        permissions,
        resource_permissions=_UNSET,
    ) -> dict:
        """校验 ``narrow`` 提交的授权只减不增，并返回给 update 的载荷。

        - 未提交任何维度：要求至少一个维度；
        - 显式 null：按非法载荷拒绝；
        - 权限集合必须为当前集合子集：``permission_not_subset``；
        - 每资源权限必须为当前快照子集：``resource_permission_not_subset``。
        """
        dimensions = {
            "permissions": permissions,
            "resource_permissions": resource_permissions,
        }
        submitted = {
            name: value for name, value in dimensions.items() if value is not _UNSET
        }
        if not submitted:
            raise InvalidParameterError(
                message=translate(
                    "err.open_api.review_narrow_requires_dimension",
                    fallback="收窄授权必须提交 permissions 或 resource_permissions",
                ),
                details={"key_id": key_id},
            )
        for field, value in submitted.items():
            if value is None:
                raise self._review_grant_field_null_error(key_id, field)

        payload: dict = {}
        if "permissions" in submitted:
            normalized_permissions = self._normalize_permissions(
                submitted["permissions"]
            )
            extra = sorted(set(normalized_permissions) - set(permissions_before))
            if extra:
                raise InvalidParameterError(
                    message=translate(
                        "err.open_api.review_permission_not_subset",
                        params={"permissions": ", ".join(extra)},
                        fallback=(
                            "复核收窄的权限必须是当前权限集合的子集，"
                            f"以下权限不在当前集合中: {', '.join(extra)}"
                        ),
                    ),
                    details={
                        "key_id": key_id,
                        "field": "permissions",
                        "reason": "permission_not_subset",
                        "extra_permissions": extra,
                    },
                )
            payload["permissions"] = normalized_permissions

        if "resource_permissions" in submitted:
            global_after = payload.get("permissions", permissions_before)
            current_by_key: dict[str, set[str]] = {}
            for item in current_snapshot:
                rkey = resource_auth.build_resource_key(
                    item["resource_type"],
                    item.get("service_id"),
                    item.get("knowledge_base_id"),
                )
                current_by_key[rkey] = set(item.get("permissions") or [])
            extra_resources: list[str] = []
            extra_permissions: dict[str, list[str]] = {}
            seen_resource_keys: set[str] = set()
            for raw in submitted["resource_permissions"]:
                rtype = _grant_item_field(raw, "resource_type")
                sid = _grant_item_field(raw, "service_id")
                kb_id = _grant_item_field(raw, "knowledge_base_id")
                raw_perms = _grant_item_field(raw, "permissions")
                raw_custom = _grant_item_field(raw, "custom", True)
                is_custom = True if raw_custom is None else bool(raw_custom)
                rkey = resource_auth.build_resource_key(rtype, sid, kb_id)
                if rkey in seen_resource_keys:
                    raise InvalidParameterError(
                        message=f"每资源权限存在重复资源: {rkey}",
                        details={
                            "key_id": key_id,
                            "field": "resource_permissions",
                            "reason": "duplicate_resource",
                            "resource_key": rkey,
                        },
                    )
                seen_resource_keys.add(rkey)
                if not is_custom:
                    codes = resource_auth.default_permissions_for_resource_type(
                        rtype, global_after
                    )
                    provided = self._normalize_permissions(raw_perms or [])
                    if provided and set(provided) != set(codes):
                        raise InvalidParameterError(
                            message=translate(
                                "err.open_api.inherit_permissions_mismatch",
                                params={"resource_key": rkey},
                                fallback=(
                                    f"资源 {rkey} 选择沿用默认权限时，"
                                    "permissions 必须省略或与默认权限一致"
                                ),
                            ),
                            details={
                                "key_id": key_id,
                                "field": "resource_permissions",
                                "reason": "inherit_permissions_mismatch",
                                "resource_key": rkey,
                                "expected_permissions": codes,
                                "provided_permissions": provided,
                            },
                        )
                else:
                    codes = self._normalize_permissions(raw_perms or [])
                if not codes:
                    raise InvalidParameterError(
                        message=f"资源 {rkey} 至少需要保留一项有效权限",
                        details={
                            "key_id": key_id,
                            "field": "resource_permissions",
                            "reason": "resource_permission_empty",
                            "resource_key": rkey,
                        },
                    )
                if rkey not in current_by_key:
                    extra_resources.append(rkey)
                else:
                    extra_codes = sorted(set(codes) - current_by_key[rkey])
                    if extra_codes:
                        extra_permissions[rkey] = extra_codes
            if extra_resources or extra_permissions:
                raise InvalidParameterError(
                    message=translate(
                        "err.open_api.review_resource_permission_not_subset",
                        fallback="复核收窄的每资源权限必须是当前快照的子集",
                    ),
                    details={
                        "key_id": key_id,
                        "field": "resource_permissions",
                        "reason": "resource_permission_not_subset",
                        "extra_resource_keys": sorted(extra_resources),
                        "extra_permissions": extra_permissions,
                    },
                )
            payload["resource_permissions"] = submitted["resource_permissions"]

        return payload

    async def review(
        self,
        tenant_id: str,
        key_id: str,
        decision: str,
        *,
        permissions=_UNSET,
        resource_permissions=_UNSET,
        authorization_header: str | None = None,
        ip: str | None = None,
    ) -> OpenApiKeyResponse:
        """复核待复核 Key：``keep`` 保留全部授权，``narrow`` 收窄后重走保存校验。

        - 已撤销的 Key 是终态，``keep`` / ``narrow`` 一律 409 拒绝；
        - ``keep``：仅把 ``review_status`` 改回 ``normal``，不接受任何授权载荷
          （含显式 null）；
        - ``narrow``：必须提交至少一个授权维度（全局权限 / 每资源权限），复用
          :meth:`update` 的完整校验（含分配权 fail-closed）；提交内容只减不增，
          成功后改回 ``normal``。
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

        # 撤销是终态：已撤销的 Key 不允许再复核通过（keep / narrow 均拒绝），
        # 避免 revoked + needs_review 边缘态被「复核」改写回 normal。
        if key.revoked_at is not None:
            raise self._conflict(
                "已撤销的 Key 不可复核",
                "invalid_state_transition",
                key_id=key_id,
                review_status=key.review_status or REVIEW_NORMAL,
            )

        # 前置校验：只有待复核的 Key 才允许复核，避免对普通 Key 反复「复核」洗状态。
        if (key.review_status or REVIEW_NORMAL) != REVIEW_NEEDS_REVIEW:
            raise self._conflict(
                "仅待复核（needs_review）状态的 Key 可执行复核",
                "invalid_state_transition",
                key_id=key_id,
                review_status=key.review_status or REVIEW_NORMAL,
            )

        services_before, kb_before = await self._grants_of(key_id)
        permissions_before = await self._permissions_of(key)
        current_model = self._permission_model_of(key)
        current_snapshot = (
            await self._resource_snapshot_of(key, permissions_before)
            if current_model == resource_auth.MODEL_RESOURCE
            else resource_auth.expand_legacy_snapshot(
                services_before, kb_before, permissions_before
            )
        )
        if decision == "keep":
            self._validate_review_keep_payload(
                key_id,
                permissions=permissions,
                resource_permissions=resource_permissions,
            )
        else:
            payload = self._validate_review_narrow_payload(
                key_id,
                permissions_before,
                current_snapshot,
                permissions=permissions,
                resource_permissions=resource_permissions,
            )
            update_req = OpenApiKeyUpdateRequest(**payload)
            await self.update(
                tenant_id,
                key_id,
                update_req,
                authorization_header=authorization_header,
                ip=ip,
            )
            if "permissions" in payload:
                key.permissions_initialized = True

        # 复核状态迁移统一走仓储原子 UPDATE，不再直接改 ORM 对象。
        if not await self.key_repo.set_review_status(
            key_id, tenant_id, REVIEW_NORMAL
        ):
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api_key.not_found",
                    params={"key_id": key_id},
                    fallback=f"开放 API Key 不存在: {key_id}",
                ),
                details={"key_id": key_id, "tenant_id": tenant_id},
            )
        key.review_status = REVIEW_NORMAL
        await invalidate_open_api_key_cache(getattr(key, "key_hash", None))
        services_after, kb_after = await self._grants_of(key_id)
        kb_after = await self._live_kb_grants(tenant_id, kb_after)
        permissions_after = await self._permissions_of(key)
        model_after, snapshot_after = await self._expand_or_load_snapshot(
            key, services_after, kb_after, permissions_after
        )
        if model_after == resource_auth.MODEL_RESOURCE:
            snapshot_after = resource_auth.filter_snapshot_live_pairs(
                snapshot_after,
                {(sid, kb) for sid, kb, _cw in kb_after},
            )
        before = {
            "name": key.name,
            "note": key.note,
            **self._grants_payload(services_before, kb_before, permissions_before),
            "permission_model": current_model,
            "resource_permissions": resource_auth.add_custom_flags(
                current_snapshot, permissions_before
            ),
        }
        after = {
            "name": key.name,
            "note": key.note,
            **self._grants_payload(services_after, kb_after, permissions_after),
            "permission_model": model_after,
            "resource_permissions": resource_auth.add_custom_flags(
                snapshot_after, permissions_after
            ),
        }

        await self._record_audit(
            tenant_id=tenant_id,
            action="openapi_key.review",
            key_id=key_id,
            operator=operator,
            ip=ip,
            request_params={
                "decision": decision,
                "before": before,
                "after": after,
            },
        )
        return self._build_response(
            key,
            services_after,
            kb_after,
            permissions_after,
            resource_snapshot=snapshot_after
            if model_after == resource_auth.MODEL_RESOURCE
            else None,
        )
