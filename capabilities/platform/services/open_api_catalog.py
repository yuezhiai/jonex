"""开放 API 专用服务目录服务。

与 MCP 服务目录的区别：
- 只读：不调用 ``ensure_publish_stubs``，不产生任何写副作用；
- 权限入口是 ``openapi:key:*``，不复用 ``mcp:service:view``；
- 不依赖 MCP 服务模型/仓储/DTO，直接读底层业务表并产出开放 API 自有结构；
- 按操作者可管理空间收窄，不可见/跨租户统一 404；
- 响应自包含：一次返回可授权空间 ``spaces``、指定空间的服务、成对 ``kbs``
  与开放 API 自有接入信息 ``access``。
"""
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.dtos.open_api_catalog_dto import (
    OpenApiCatalogItem,
    OpenApiCatalogKb,
    OpenApiCatalogResponse,
    OpenApiCatalogSpace,
)
from capabilities.platform.repository.open_api_catalog_repository import (
    OpenApiCatalogRepository,
)
from capabilities.platform.services.open_api_catalog_access import (
    build_open_api_access_info,
)
from capabilities.platform.services.open_api_scope import load_operator_scope
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_base_url import resolve_open_api_base_url
from jonex_core.common.tenant import require_tenant


class OpenApiCatalogService:
    """开放 API 资源授权页的只读目录。"""

    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = OpenApiCatalogRepository(session)

    async def list_catalog(
        self,
        tenant_id: str,
        operator_user_id: Optional[int],
        space_id: str,
        request_base_url: Optional[str] = None,
    ) -> OpenApiCatalogResponse:
        """返回指定空间下可被开放 API Key 授权的领域服务与可授权空间。

        ``operator_user_id`` 为 ``None`` 表示租户管理员（不受空间限制）。
        非管理员必须是该空间的 ``space_manager``；否则统一 404，不泄露
        空间或服务是否存在。

        ``request_base_url`` 为网关透传的当前请求公开基址（请求头
        ``X-Open-Api-Public-Base-Url``），仅作为配置缺失时的最低优先级回落。
        """
        tenant_id = require_tenant(tenant_id)
        space_id = (space_id or "").strip()
        if not space_id:
            raise InvalidParameterError(
                details={"field": "space_id", "reason": "space_id is required"},
            )

        writable = await self._resolve_writable_spaces(tenant_id, operator_user_id)
        self._assert_space_writable(space_id, writable)

        spaces_rows = await self.repo.list_spaces(
            tenant_id, space_ids=writable
        )
        base_url = resolve_open_api_base_url(request_base_url)
        rows = await self.repo.list_services(tenant_id, space_id=space_id)
        items = [self._to_item(row, base_url=base_url) for row in rows]
        return OpenApiCatalogResponse(
            space_id=space_id,
            base_url=base_url,
            spaces=[
                OpenApiCatalogSpace(id=row["id"], name=row["name"])
                for row in spaces_rows
            ],
            items=items,
            total=len(items),
        )

    async def _resolve_writable_spaces(
        self, tenant_id: str, operator_user_id: Optional[int]
    ) -> Optional[set[str]]:
        """解析操作者可管理空间集合；``None`` 表示租户管理员不受限。"""
        if operator_user_id is None:
            return None

        writable, _visible, _accessible = await load_operator_scope(
            self.session, tenant_id, operator_user_id
        )
        return writable

    @staticmethod
    def _assert_space_writable(
        space_id: str, writable: Optional[set[str]]
    ) -> None:
        """非租户管理员必须是该空间的管理者（writable）。"""
        if writable is not None and space_id not in writable:
            raise ResourceNotFoundError(
                message=translate(
                    "err.space.not_found",
                    params={"space_id": space_id},
                    fallback=f"领域空间不存在: {space_id}",
                ),
                details={"space_id": space_id},
            )

    @staticmethod
    def _to_item(
        row: dict,
        *,
        base_url: Optional[str] = None,
    ) -> OpenApiCatalogItem:
        service_id = row.get("id") or ""
        raw_kbs = row.get("kbs") or []
        kbs = [
            OpenApiCatalogKb(
                id=item.get("id") or "",
                name=item.get("name") or "",
            )
            for item in raw_kbs
            if isinstance(item, dict) and item.get("id")
        ]
        service_status = row.get("service_status") or "active"
        enabled = int(row["enabled"]) if row.get("enabled") is not None else 1

        access = None
        if service_id:
            access = build_open_api_access_info(service_id, base_url=base_url)

        return OpenApiCatalogItem(
            id=service_id,
            name=row.get("name") or "",
            space_id=row.get("space_id") or "",
            space_name=row.get("space_name") or "",
            enabled=enabled,
            service_status=service_status,
            selectable=service_status == "active" and enabled != 0,
            kbs=kbs,
            access=access,
        )
