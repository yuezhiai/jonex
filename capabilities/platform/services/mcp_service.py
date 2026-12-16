"""
MCP 服务目录 Service —— 业务逻辑层。

提供 6 个业务方法：
- list_services：跨 schema 聚合查询服务列表
- publish / unpublish：管理发布状态
- test_call：通过 Sidecar invoke 调用知识库 RAG 检索
- get_authorized_keys：查询已授权 Key 列表
- sync：从 knowledge_base.services 同步服务到 platform.mcp_service_publish
"""
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.dtos.mcp_service_dto import (
    AuthorizedKeyItem,
    AuthorizedKeyListResponse,
    AuthorizedKeySummaryResponse,
    McpAccessInfo,
    McpServiceDetailResponse,
    McpServiceListRequest,
    McpServiceListResponse,
    McpServiceResponse,
    ServiceAccessInfo,
    ToolConfigRequest,
)
from capabilities.platform.models.mcp_key import McpKey
from capabilities.platform.repository.mcp_key_repository import (
    McpKeyServiceMappingRepository,
)
from capabilities.platform.repository.open_api_key_repository import OpenApiKeyRepository
from capabilities.platform.repository.mcp_service_repository import (
    McpServiceRepository,
    SYSTEM_SERVICE_DESCRIPTION,
    SYSTEM_SERVICE_ID,
    SYSTEM_SERVICE_NAME,
    SYSTEM_SERVICE_TOOL,
)
from capabilities.platform.services.open_api_access import build_api_access_info
from capabilities.platform.services.tool_description_policy import (
    ToolDescriptionViolation,
    validate_tool_description,
)
from jonex_core.common import get_config
from jonex_core.common.exceptions import (
    InvalidParameterError,
    OperationNotSupportedError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.mcp_tool_names import MCP_PUBLIC_TOOL_NAMES
from jonex_core.common.open_api_base_url import resolve_open_api_base_url
from jonex_core.common.tenant import require_tenant
from jonex_core.security.user_auth import get_user_auth

logger = logging.getLogger(__name__)

#: 描述违规原因的兜底文案；正式文案在 messages/{locale}.yaml 的
#: ``err.mcp_service.tool_description_*`` 键，这里只防消息文件缺项。
_TOOL_DESCRIPTION_FALLBACKS = {
    ToolDescriptionViolation.IMPERATIVE: "Tool 描述不能包含指令式文案",
    ToolDescriptionViolation.TENANT_ID: "Tool 描述不能包含租户标识",
}


class McpServiceService:
    """MCP 服务目录业务逻辑服务"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = McpServiceRepository(session)
        self.user_auth = get_user_auth()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _extract_username(self, authorization_header: str | None) -> str:
        """从 Authorization Header 提取用户名，处理所有边界情况。

        边界处理（按优先级）：
        1. authorization_header is None → "test_token"
        2. authorization_header 是空字符串 → "test_token"
        3. authorization_header 不以 "Bearer " 开头 → "test_token"
        4. 提取 token = authorization_header[7:]（去掉 "Bearer " 前缀）
        5. token 以 "jonex_test_" 开头 → "test_token"（测试 token 无法 JWT 解码）
        6. decode_token(token) → payload.get("username")
        7. username 为 None 或空字符串 → "test_token"
        8. decode_token 抛出任何异常 → "test_token"
        9. 否则返回 username（正常 JWT 解码结果）

        最低可辨识值为 "test_token"（非空字符串）。
        """
        if not authorization_header:
            return "test_token"

        if not authorization_header.startswith("Bearer "):
            return "test_token"

        token = authorization_header[7:]  # 去掉 "Bearer " 前缀
        if not token:
            return "test_token"

        if token.startswith("jonex_test_"):
            return "test_token"

        try:
            payload = self.user_auth.decode_token(token)
            username = payload.get("username")
            if not username:
                return "test_token"
            return username
        except Exception as e:
            logger.warning("JWT decode failed in _extract_username, falling back to test_token: %s", e)
            return "test_token"

    @staticmethod
    def _derive_publish_status(is_published: bool, stopped_at) -> str:
        """派生发布态（published/unpublished/stopped）——响应 status 字段唯一语义。

        与 Repository 的 status_filter 语义一致：
        - is_published 假 → unpublished（未发布）
        - is_published 真且 stopped_at 非空 → stopped（已停用）
        - 其余 → published（已发布运行中）
        """
        if not is_published:
            return "unpublished"
        if stopped_at is not None:
            return "stopped"
        return "published"

    def _build_system_service_item(self, row) -> McpServiceResponse:
        """构造系统服务目录条目（固定 tool + 抽象描述 + 发布状态恒 published）。"""
        return McpServiceResponse(
            id=SYSTEM_SERVICE_ID,
            name=SYSTEM_SERVICE_NAME,
            description=None,
            domain_type=None,
            space_id="",
            space_name="",
            status="published",
            enabled=1,
            kb_count=0,
            kb_names=[],
            is_published=True,
            published_at=None,
            published_by=None,
            # 系统写服务同样由 MCP 工具调用打点（mcp_server 归因到固定 service_id）
            last_call_at=getattr(row, "last_call_at", None),
            created_at=row.created_at,
            tool=SYSTEM_SERVICE_TOOL,
            tool_description=SYSTEM_SERVICE_DESCRIPTION,
            service_type="system",
            capability_type="write",
            source="platform",
            default_scope="by_key",
        )

    async def _assert_service_exists(self, tenant_id: str, service_id: str) -> None:
        """校验 service 在 knowledge_base.services 中存在且属于当前租户。

        不存在时抛出 ResourceNotFoundError。
        """
        domain_services = await self.repo.get_domain_services(tenant_id)
        if service_id not in domain_services:
            raise ResourceNotFoundError(
                message=translate(
                    "err.mcp_service.not_found",
                    fallback="MCP 领域服务不存在: {service_id}",
                    params={"service_id": service_id},
                ),
                details={"service_id": service_id},
            )

    # ------------------------------------------------------------------
    # Business methods
    # ------------------------------------------------------------------

    @staticmethod
    def _require_space_id(space_id: str | None) -> str:
        """空间隔离兜底校验：列表与详情都必须限定领域空间。

        API 层已把 space_id 声明为必填 Query，正常请求不会走到这里；本校验
        覆盖内部直接调用 service 的场景，缺失时抛 400（JonexException 子类），
        不使用裸 ValueError。
        """
        if not space_id:
            # 用异常类的默认文案（按 1001 错误码翻译），不新增 i18n 键。
            raise InvalidParameterError(
                details={"field": "space_id", "reason": "space_id is required"},
            )
        return space_id

    async def list_services(
        self, tenant_id: str, req: McpServiceListRequest
    ) -> McpServiceListResponse:
        """查询服务目录列表（跨 schema 聚合）。

        筛选参数通过 req.search / req.space_id / req.capability_type / req.source /
        req.status 传入。``space_id`` 为空间隔离的必填维度，只返回该空间下的领域
        服务；平台内置「知识写入」系统条目在空间隔离下不再展示（include_system
        恒 False）。领域服务条目赋 capability_type='domain'、source=领域空间名。
        """
        tenant_id = require_tenant(tenant_id)
        capability_type = getattr(req, "capability_type", None)
        source = getattr(req, "source", None)
        space_id = self._require_space_id(getattr(req, "space_id", None))
        status_filter = getattr(req, "status", None)

        items: list[McpServiceResponse] = []

        # 领域服务：capability_type='write'（仅知识写入）或 source='platform'
        # （仅平台内置）时跳过领域聚合查询。
        include_domain = capability_type != "write" and source != "platform"
        if include_domain:
            rows = await self.repo.list_services(
                tenant_id,
                search=req.search,
                space_id=space_id,
                source=source,
                status_filter=status_filter,
            )

            # DS-05 / K10：列表时兜底 upsert stub。对 knowledge_base 存在但发布表
            # 无桩记录的服务，补齐 is_published=0 桩，保证前端移除「同步服务」按钮后
            # 未发布服务仍可见且可被 publish/unpublish 命中改写。
            service_ids = [row.get("id") for row in rows if row.get("id")]
            await self.repo.ensure_publish_stubs(tenant_id, service_ids)

            for row in rows:
                # ⚠️ LEFT JOIN 软删除空间/脏数据时 sp.name、s.space_id 等可能为 NULL。
                # dict.get(key, default) 只在 key 不存在时回退，key 存在但值为 None 仍返回 None。
                # 必填 str 字段（如 space_id/name/status）收到 None 会触发 Pydantic 校验 → 500。
                # 用 `or` 同时兜底缺失 key 和 None 值。
                item = McpServiceResponse(
                    id=row.get("id") or "",
                    name=row.get("name") or "",
                    description=row.get("description"),
                    domain_type=row.get("domain_type"),
                    space_id=row.get("space_id") or "",
                    space_name=row.get("space_name") or "",
                    status=self._derive_publish_status(
                        bool(row.get("is_published") or 0), row.get("stopped_at")
                    ),
                    # NULL 与运行时谓词 COALESCE(enabled,1) 同口径：视为启用（与详情接口一致）
                    enabled=int(row["enabled"]) if row.get("enabled") is not None else 1,
                    service_status=row.get("service_status") or "active",
                    kb_count=row.get("kb_count") or 0,
                    kb_names=row.get("kb_names") or [],
                    # 仓储 SQL 已聚合出 kb_ids，这里直接映射，不再逐服务拉详情（N+1）。
                    kb_ids=row.get("kb_ids") or [],
                    is_published=bool(row.get("is_published") or 0),
                    published_at=row.get("published_at"),
                    published_by=row.get("published_by"),
                    stopped_at=row.get("stopped_at"),
                    stopped_by=row.get("stopped_by"),
                    last_call_at=row.get("last_call_at"),
                    created_at=row.get("created_at"),
                    tool=row.get("tool"),
                    tool_description=row.get("tool_description"),
                    service_type=row.get("service_type") or "domain",
                    capability_type="domain",
                    source=row.get("space_name") or "",
                    default_scope=f"{row.get('kb_count') or 0} 个知识库",
                )
                items.append(item)

        # 空间隔离（产品决策）：列表恒定只展示指定领域空间下的服务，
        # 不再追加平台内置「知识写入」系统条目（include_system 恒 False），
        # 也不再懒 seed 该条目。capability_type / source / status 仍照常过滤
        # 领域服务；capability_type='write' 或 source='platform' 时结果为空。
        return McpServiceListResponse(items=items, total=len(items))

    async def get_service_detail(
        self,
        tenant_id: str,
        service_id: str,
        space_id: str,
        request_base_url: str | None = None,
    ) -> McpServiceDetailResponse:
        """查询单个领域服务详情（跨 schema 聚合）。

        空间隔离：服务必须属于当前租户且位于 ``space_id`` 指定的领域空间，
        否则统一抛 ResourceNotFoundError（404），不泄露服务是否存在于其它空间。

        平台内置「知识写入」系统条目不在 ``knowledge_base.services`` 中，空间
        隔离下同样按「不存在」处理（404），不再走特殊路由。

        ``request_base_url`` 为网关透传的当前请求公开基址（请求头
        ``X-Open-Api-Public-Base-Url``），仅作为配置缺失时的最低优先级回落。
        """
        tenant_id = require_tenant(tenant_id)
        space_id = self._require_space_id(space_id)
        base_url = resolve_open_api_base_url(request_base_url)

        row = await self.repo.get_service_detail(tenant_id, service_id, space_id)
        if not row:
            raise ResourceNotFoundError(
                message=translate(
                    "err.mcp_service.not_found",
                    fallback="MCP 领域服务不存在: {service_id}",
                    params={"service_id": service_id},
                ),
                details={"service_id": service_id},
            )

        return McpServiceDetailResponse(
            id=row.get("id") or "",
            name=row.get("name") or "",
            description=row.get("description"),
            domain_type=row.get("domain_type"),
            space_id=row.get("space_id") or "",
            space_name=row.get("space_name") or "",
            status=self._derive_publish_status(
                bool(row.get("is_published") or 0), row.get("stopped_at")
            ),
            kb_count=row.get("kb_count") or 0,
            kb_names=row.get("kb_names") or [],
            kb_ids=row.get("kb_ids") or [],
            is_published=bool(row.get("is_published") or 0),
            published_at=row.get("published_at"),
            published_by=row.get("published_by"),
            stopped_at=row.get("stopped_at"),
            stopped_by=row.get("stopped_by"),
            last_call_at=row.get("last_call_at"),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
            enabled=int(row.get("enabled")) if row.get("enabled") is not None else 1,
            service_status=row.get("service_status") or "active",
            tool=row.get("tool"),
            tool_description=row.get("tool_description"),
            service_type=row.get("service_type") or "domain",
            access=ServiceAccessInfo(
                api=build_api_access_info(service_id, base_url=base_url),
                mcp=McpAccessInfo(
                    transport="streamable-http",
                    tool_name=row.get("tool"),
                    auth_scheme="bearer",
                    server_url=get_config().MCP_SERVER_PUBLIC_URL,
                ),
            ),
        )

    async def get_authorized_keys(
        self, tenant_id: str, service_id: str
    ) -> AuthorizedKeyListResponse:
        """查询领域服务已授权的 MCP Key 列表。

        - 系统服务（knowledge_document_write）：写能力由 write_grants（KB 级）授权，
          不走 service_permissions 映射，本端点天然无数据 → 返回空列表，不打 404。
        - 领域服务：join mcp_keys + mcp_key_service_mappings，仅未软删、当前租户的 Key，
          status 派生 active/revoked/expired/disabled。
        """
        tenant_id = require_tenant(tenant_id)

        if service_id == SYSTEM_SERVICE_ID:
            return AuthorizedKeyListResponse(items=[], total=0)

        await self._assert_service_exists(tenant_id, service_id)

        rows = await self.repo.get_authorized_keys(tenant_id, service_id)
        items = [
            AuthorizedKeyItem(
                key_id=key.id,
                key_name=key.name,
                key_prefix=key.key_prefix,
                permission_level=permission_level,
                key_status=McpKey._derive_status(key),
                expires_at=key.expires_at,
                created_at=key.created_at,
            )
            for key, permission_level in rows
        ]

        # 当前服务是否可调用（disabled / stopped / unpublished）；判定与
        # mcp_server/auth.py::service_block_reason 同源，用跨 schema SQL 重写。
        block_reasons = await McpKeyServiceMappingRepository(
            self.session
        ).get_service_block_reasons(tenant_id, [service_id])
        return AuthorizedKeyListResponse(
            items=items,
            total=len(items),
            service_block_reason=block_reasons.get(service_id),
        )

    async def get_authorized_key_summary(
        self, tenant_id: str, service_id: str
    ) -> AuthorizedKeySummaryResponse:
        """统计领域服务当前可用的已授权 Key 数量（MCP Key 与开放 API Key 分开计）。

        与 ``get_authorized_keys`` 的口径差异是有意的：列表返回全量（含已撤销，
        供审计与重建），数量只统计当前可用的那些，回答的是「现在有几个调用方
        在用这个服务」。两者分开计才能让调用方一眼看出授权来自哪套接入方式。
        """
        tenant_id = require_tenant(tenant_id)

        if service_id == SYSTEM_SERVICE_ID:
            # 系统服务的写能力走 KB 级 write_grants，两套 Key 都不以服务维度授权。
            return AuthorizedKeySummaryResponse(
                mcp_key_count=0, open_api_key_count=0, total=0
            )

        await self._assert_service_exists(tenant_id, service_id)

        rows = await self.repo.get_authorized_keys(tenant_id, service_id)
        mcp_count = sum(
            1 for key, _level in rows if McpKey._derive_status(key) == "active"
        )
        open_api_count = await OpenApiKeyRepository(
            self.session
        ).count_active_by_service(tenant_id, service_id)
        return AuthorizedKeySummaryResponse(
            mcp_key_count=mcp_count,
            open_api_key_count=open_api_count,
            total=mcp_count + open_api_count,
        )

    async def save_tool_config(
        self, tenant_id: str, service_id: str, req: ToolConfigRequest
    ) -> dict:
        """保存领域服务的 MCP Tool 配置（DS-03）。

        1. 校验 service 在 knowledge_base.services 中存在且属于当前租户
        2. tool_description 允许为空；非空时不含指令式文案与租户标识，落库前 strip
        3. Tool 名不得与 MCP 公开工具（25 个）重名，否则拒绝（命名空间守卫）
        4. 同租户内 Tool 名唯一性校验（跨租户同名不冲突）
        5. 落库 platform.mcp_service_publish（tool / tool_description）
        """
        tenant_id = require_tenant(tenant_id)
        if service_id == SYSTEM_SERVICE_ID:
            raise OperationNotSupportedError(
                message=translate(
                    "err.mcp_service.system_tool_immutable",
                    fallback="系统服务 Tool 不可编辑",
                    params={"service_id": service_id},
                ),
                details={"service_id": service_id},
            )

        normalized_description, violation = validate_tool_description(
            req.tool_description, tenant_id
        )
        if violation is not None:
            raise InvalidParameterError(
                message=translate(
                    f"err.mcp_service.tool_description_{violation.value}",
                    fallback=_TOOL_DESCRIPTION_FALLBACKS[violation],
                ),
                details={"field": "tool_description", "reason": violation.value},
            )

        await self._assert_service_exists(tenant_id, service_id)

        # 命名空间守卫：平台发布的 tool 不得与 MCP 公开工具重名。
        # 运行时 MCP Server 不消费 platform.mcp_service_publish.tool，
        # 但两个名字出现在同一产品界面，重名会让管理员误以为服务覆盖了内置工具。
        if req.tool in MCP_PUBLIC_TOOL_NAMES:
            raise ResourceConflictError(
                message=translate(
                    "err.mcp_service.tool_reserved",
                    fallback="Tool 名称与 MCP 内置工具冲突: {tool}",
                    params={"tool": req.tool},
                ),
                details={"tool": req.tool},
            )

        existing = await self.repo.get_by_tool(tenant_id, req.tool)
        if existing is not None and existing.service_id != service_id:
            raise ResourceConflictError(
                message=translate(
                    "err.mcp_service.tool_conflict",
                    fallback="Tool 名称已存在: {tool}",
                    params={"tool": req.tool},
                ),
                details={"tool": req.tool, "service_id": existing.service_id},
            )

        record = await self.repo.save_tool_config(
            tenant_id, service_id, req.tool, normalized_description
        )
        await self.session.flush()

        return {
            "service_id": service_id,
            "tool": record.tool,
            "tool_description": record.tool_description,
        }

    async def publish(
        self, tenant_id: str, service_id: str, authorization_header: str | None = None
    ) -> dict:
        """发布领域服务。

        1. 校验 service 在 knowledge_base.services 中存在且属于该租户
        2. 校验该 service 已保存 Tool 配置（tool 非空），否则拒绝发布（ResourceConflictError 409）
        3. upsert platform.mcp_service_publish（is_published=1）
        """
        tenant_id = require_tenant(tenant_id)
        await self._assert_service_exists(tenant_id, service_id)

        publish_record = await self.repo.get_publish_status(tenant_id, service_id)
        if publish_record is None or not publish_record.tool:
            raise ResourceConflictError(
                message=translate(
                    "err.mcp_service.tool_not_saved",
                    fallback="请先保存 Tool 配置",
                ),
                details={"service_id": service_id},
            )

        username = self._extract_username(authorization_header)
        record = await self.repo.upsert_publish(
            tenant_id, service_id, published_by=username, is_published=1
        )
        await self.session.flush()

        logger.info("MCP service published: service_id=%s, by=%s", service_id, username)

        return {
            "service_id": service_id,
            "is_published": True,
            "published_at": record.published_at,
            "published_by": username,
        }

    async def unpublish(
        self, tenant_id: str, service_id: str, authorization_header: str | None = None
    ) -> dict:
        """取消发布领域服务。

        1. 校验 service 在 knowledge_base.services 中存在且属于该租户
        2. upsert platform.mcp_service_publish（is_published=0）
        3. 若为 stopped 态一并清 stopped_at/stopped_by（PRD §5.1）
        """
        tenant_id = require_tenant(tenant_id)
        await self._assert_service_exists(tenant_id, service_id)

        username = self._extract_username(authorization_header)
        record = await self.repo.upsert_publish(
            tenant_id, service_id, published_by=username, is_published=0
        )
        if record.stopped_at is not None:
            record.stopped_at = None
            record.stopped_by = None
        await self.session.flush()

        logger.info("MCP service unpublished: service_id=%s, by=%s", service_id, username)

        return {"service_id": service_id, "is_published": False}

    async def stop(
        self, tenant_id: str, service_id: str, authorization_header: str | None = None
    ) -> dict:
        """停用已发布服务（仅 published 态可用）。

        1. 校验 service 在 knowledge_base.services 中存在且属于该租户
        2. 置 stopped_at/stopped_by；未发布/已停用 → ResourceConflictError(409)
        """
        tenant_id = require_tenant(tenant_id)
        await self._assert_service_exists(tenant_id, service_id)

        username = self._extract_username(authorization_header)
        record = await self.repo.stop_service(tenant_id, service_id, stopped_by=username)
        if record is None:
            raise ResourceConflictError(
                message=translate(
                    "err.mcp_service.stop_conflict",
                    fallback="仅已发布服务可停用",
                ),
                details={"service_id": service_id},
            )
        await self.session.flush()

        logger.info("MCP service stopped: service_id=%s, by=%s", service_id, username)

        return {
            "service_id": service_id,
            "is_published": True,
            "stopped": True,
            "stopped_at": record.stopped_at,
            "stopped_by": record.stopped_by,
        }

    async def start(
        self, tenant_id: str, service_id: str, authorization_header: str | None = None
    ) -> dict:
        """启用已停用服务（仅 stopped 态可用）。

        1. 校验 service 在 knowledge_base.services 中存在且属于该租户
        2. 清 stopped_at/stopped_by；未停用/未发布 → ResourceConflictError(409)
        """
        tenant_id = require_tenant(tenant_id)
        await self._assert_service_exists(tenant_id, service_id)

        record = await self.repo.start_service(tenant_id, service_id)
        if record is None:
            raise ResourceConflictError(
                message=translate(
                    "err.mcp_service.start_conflict",
                    fallback="仅已停用服务可启用",
                ),
                details={"service_id": service_id},
            )
        await self.session.flush()

        logger.info("MCP service started: service_id=%s", service_id)

        return {
            "service_id": service_id,
            "is_published": True,
            "stopped": False,
            "stopped_at": None,
            "stopped_by": None,
        }
