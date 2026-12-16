"""开放 API 接口权限目录 API（platform 容器内部，经 Gateway/Sidecar 代理调用）。

只读接口，复用开放 API Key 查看权限 ``openapi:key:view``；按当前请求
locale（``X-Lang``）返回 6 类 23 项接口权限及其双语展示名。
"""
from fastapi import APIRouter, Depends

from capabilities.platform.services.open_api_permission_catalog import (
    OpenApiPermissionCatalogService,
)
from jonex_core.common.i18n import get_current_locale
from jonex_core.common.response import success_response
from jonex_core.security.permission import require_permission

router = APIRouter()


@router.get("/open-api-permissions/catalog")
async def get_open_api_permission_catalog(
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """获取开放 API 接口权限目录（6 类 23 项，含双语展示名与关联动作）。"""
    svc = OpenApiPermissionCatalogService()
    data = svc.build_catalog(locale=get_current_locale())
    return success_response(data=data, message="查询成功")
