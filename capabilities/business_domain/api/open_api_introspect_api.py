"""开放 API Key 自省端点（内部 REST，仅 Sidecar 调用）。

本端点准入是 :func:`verify_internal_service`（内部服务 JWT）+ 服务名白名单
``sidecar``，**而不是**用户权限码 —— 外部调用方手里只有 ``yxa_...``，没有
用户 JWT。

路径刻意写成 ``open-api-keys:introspect``（与 ``audit-logs:ingest`` 同风格），
避免被同前缀的路径参数路由先匹配。
"""

from typing import Optional

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

try:
    from pydantic.v1 import BaseModel, Field
except ImportError:  # pragma: no cover
    from pydantic import BaseModel, Field

from capabilities.business_domain.repository.open_api_key_repository import (
    OpenApiKeyRepository,
)
from capabilities.business_domain.repository.open_api_tenant_super_key_repository import (
    OpenApiTenantSuperKeyRepository,
)
from capabilities.business_domain.services.open_api_introspection import (
    introspect_api_key,
)
from jonex_core.common.database import get_db
from jonex_core.common.exceptions import PermissionDeniedError
from jonex_core.common.logger import get_logger
from jonex_core.common.response import success_response
from jonex_core.security.internal_auth import verify_internal_service

logger = get_logger("business_domain")

router = APIRouter()

#: 允许调用自省的内部服务名（内部 JWT 的 ``service`` 声明）
_SIDECAR_SERVICE_NAME = "sidecar"


class OpenApiKeyIntrospectRequest(BaseModel):
    """自省请求：只接受哈希，绝不接受明文。"""

    key_hash: Optional[str] = Field(default=None, max_length=128)
    #: 调用方 IP（Sidecar 从 X-Forwarded-For 取），用于刷新 last_used_ip
    ip: Optional[str] = Field(default=None, max_length=64)


async def require_sidecar_internal(
    service_name: str = Depends(verify_internal_service),
) -> str:
    """内部认证之上再限服务名：自省只允许 Sidecar 发起。

    该端点能凭一个哈希反查出 Key 所属租户与授权摘要，放开给任意内部服务
    等于给每个容器一个「Key 存在性 + 租户」探针。
    """
    if service_name != _SIDECAR_SERVICE_NAME:
        raise PermissionDeniedError(
            message=f"开放 API Key 自省仅允许 {_SIDECAR_SERVICE_NAME} 调用",
            details={"service": service_name},
        )
    return service_name


@router.post(
    "/open-api-keys:introspect",
    summary="内部：开放 API Key 自省",
    dependencies=[Depends(require_sidecar_internal)],
)
async def introspect_open_api_key(
    req: OpenApiKeyIntrospectRequest,
    db: AsyncSession = Depends(get_db),
):
    """按哈希返回 Key 判定结果、所属空间与授权摘要。

    active 结果含 ``space_id``（Key 所属领域空间），供 Sidecar 做运行时空间隔离；
    响应不含哈希、明文与授权明细全文。
    """
    data = await introspect_api_key(db, req.key_hash)
    # 顺带刷新最近使用时间/IP。缓存命中时不会调用本端点（默认每 5s 才可能一次，
    # `OPEN_API_KEY_CACHE_TTL` 可配），这个粒度足够；写失败不能影响认证判定 ——
    # Sidecar 侧是 fail-closed 的，这里抛错会把一次正常的 Key 调用变成 503。
    if data.get("status") == "active" and data.get("key_id"):
        try:
            if data.get("key_kind") == "tenant_super_admin":
                await OpenApiTenantSuperKeyRepository(db).touch_last_used(
                    data["key_id"], req.ip
                )
            else:
                await OpenApiKeyRepository(db).touch_last_used(
                    data["key_id"], req.ip
                )
        except Exception:  # noqa: BLE001 - 使用痕迹刷新失败不阻断认证
            logger.warning(
                "开放 API Key 最近使用时间刷新失败: key_id=%s", data["key_id"]
            )
    return success_response(data=data, message="自省完成")
