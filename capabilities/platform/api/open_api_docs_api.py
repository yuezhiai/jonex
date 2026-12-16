"""开放 API 接入文档 API（platform 容器内部，经 Gateway/Sidecar 代理调用）。

只读接口，复用开放 API Key 查看权限 ``openapi:key:view``；内容按当前请求
locale（``X-Lang``）本地化，对外基址由统一解析器按优先级得出。
"""
from fastapi import APIRouter, Depends, Request

from capabilities.platform.services.open_api_docs_service import OpenApiDocsService
from jonex_core.common.i18n import get_current_locale
from jonex_core.common.open_api_base_url import OPEN_API_PUBLIC_BASE_URL_HEADER
from jonex_core.common.response import success_response
from jonex_core.security.permission import require_permission

router = APIRouter()


@router.get("/open-api-docs")
async def get_open_api_docs(
    request: Request,
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """获取开放 API 接入文档（版本、端点、认证、响应格式、错误码表）。"""
    svc = OpenApiDocsService()
    data = svc.get_document(
        locale=get_current_locale(),
        request_base_url=request.headers.get(OPEN_API_PUBLIC_BASE_URL_HEADER),
    )
    return success_response(data=data, message="查询成功")
