"""开放 API 专用服务目录 API（platform 容器内部）。

由 Sidecar 代理调用，经网关 ``GET /api/v1/platform/open-api-catalog`` 暴露给
浏览器。只读、自包含（可授权空间 + 服务 + 知识库配对 + 开放 API 接入信息），
不产生写副作用。
"""
from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.services.open_api_catalog import OpenApiCatalogService
from jonex_core.common.database import get_db
from jonex_core.common.exceptions import PermissionDeniedError
from jonex_core.common.open_api_base_url import OPEN_API_PUBLIC_BASE_URL_HEADER
from jonex_core.common.response import success_response
from jonex_core.common.tenant import extract_tenant_id
from jonex_core.security.permission import require_permission

router = APIRouter()


@router.get("/open-api-catalog")
async def get_open_api_catalog(
    request: Request,
    # 领域空间隔离：与 MCP 目录一致，space_id 必填；缺失由 FastAPI 参数校验拒绝
    # （经 Gateway 统一映射为 HTTP 400，直连 platform 为 422）。
    space_id: str = Query(..., min_length=1, max_length=64),
    db: AsyncSession = Depends(get_db),
    operator: dict = Depends(
        require_permission(
            "openapi:key:view",
            "openapi:key:manage",
            "openapi:key:grant",
        )
    ),
):
    """返回可授权空间与指定空间下可被开放 API Key 授权的领域服务、知识库配对及接入信息。"""
    tenant_id = extract_tenant_id(request)

    user_id = operator.get("user_id")
    if user_id is None:
        raise PermissionDeniedError(
            message="操作者身份缺少有效用户标识，拒绝读取开放 API 服务目录",
            details={"reason": "operator_invalid_subject"},
        )
    # 测试 token（user_id=0，role=admin）视为租户管理员，不做空间收窄。
    operator_user_id = (
        None
        if user_id == 0 and operator.get("role") == "admin"
        else int(user_id)
    )

    svc = OpenApiCatalogService(db)
    result = await svc.list_catalog(
        tenant_id,
        operator_user_id,
        space_id,
        request_base_url=request.headers.get(OPEN_API_PUBLIC_BASE_URL_HEADER),
    )
    return success_response(
        data=result.dict(),
        message="查询成功",
    )
