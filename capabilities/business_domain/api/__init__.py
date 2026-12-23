"""business_domain 能力的内部服务端点（开放 API Key 自省与平台内部联动）。

这些端点**不是**对外业务 REST 层，仅由内部服务 JWT 准入且按服务名白名单限制：

* ``POST /open-api-keys:introspect`` — 仅 Sidecar（开放 API Key 认证自省）；
* ``POST /internal/open-api-keys:mark-review`` — 仅 platform（用户停用/删除后
  把其创建的 Key 标记待复核）；
* ``GET /internal/open-api-keys:count`` — 仅 platform（按服务/租户统计可用 Key 数）；
* ``POST /internal/open-api-keys:authorized-summary`` — 仅 platform（开放 API
  授权汇总）。

由 ``BusinessDomainCapability.register_routes`` 挂在 ``/api/v1/business-domain`` 前缀下。
"""

from fastapi import APIRouter


def create_business_domain_internal_router() -> APIRouter:
    """组装 business_domain 的内部服务路由（不含外层 ``/api/v1`` 前缀）。"""
    router = APIRouter()

    from capabilities.business_domain.api.open_api_introspect_api import (
        router as introspect_router,
    )

    router.include_router(introspect_router, tags=["开放 API Key 自省"])

    from capabilities.business_domain.api.open_api_internal_api import (
        router as internal_router,
    )

    router.include_router(internal_router, tags=["开放 API Key 内部管理"])

    return router


__all__ = ["create_business_domain_internal_router"]
