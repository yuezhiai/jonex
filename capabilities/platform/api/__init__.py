"""
platform 能力 API 路由
"""
from fastapi import APIRouter


def create_platform_router() -> APIRouter:
    router = APIRouter()

    from capabilities.platform.api.auth import router as auth_router
    router.include_router(auth_router, prefix="/auth", tags=["认证"])

    from capabilities.platform.api.platform_crud import router as platform_router
    router.include_router(platform_router, prefix="/platform", tags=["平台管理"])

    from capabilities.platform.api.audit_logs import router as audit_router
    router.include_router(audit_router, prefix="/platform", tags=["审计日志"])

    from capabilities.platform.api.mcp_key_api import router as mcp_router
    router.include_router(mcp_router, prefix="/platform", tags=["MCP Key 管理"])

    from capabilities.platform.api.mcp_service_api import router as mcp_svc_router
    router.include_router(mcp_svc_router, prefix="/platform", tags=["MCP 服务目录"])

    from capabilities.platform.api.open_api_key_api import router as open_api_key_router
    router.include_router(
        open_api_key_router, prefix="/platform", tags=["开放 API Key 管理"]
    )

    from capabilities.platform.api.open_api_introspect_api import (
        router as open_api_introspect_router,
    )
    router.include_router(
        open_api_introspect_router, prefix="/platform", tags=["开放 API Key 自省"]
    )

    from capabilities.platform.api.open_api_catalog_api import (
        router as open_api_catalog_router,
    )
    router.include_router(
        open_api_catalog_router, prefix="/platform", tags=["开放 API 服务目录"]
    )

    from capabilities.platform.api.open_api_docs_api import (
        router as open_api_docs_router,
    )
    router.include_router(
        open_api_docs_router, prefix="/platform", tags=["开放 API 接入文档"]
    )

    from capabilities.platform.api.open_api_permission_api import (
        router as open_api_permission_router,
    )
    router.include_router(
        open_api_permission_router, prefix="/platform", tags=["开放 API 接口权限"]
    )

    from capabilities.platform.api.identity_integration_config import (
        router as identity_config_router,
    )
    router.include_router(
        identity_config_router, prefix="/platform", tags=["企业身份集成配置"]
    )

    from capabilities.platform.api.identity_integration_sync import (
        router as identity_sync_router,
    )
    router.include_router(
        identity_sync_router, prefix="/platform", tags=["企业身份同步"]
    )

    from capabilities.platform.api.monitor import router as monitor_router
    router.include_router(monitor_router, prefix="/platform", tags=["平台监控"])

    return router
