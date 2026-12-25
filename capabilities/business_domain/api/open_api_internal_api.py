"""开放 API Key 内部管理端点（仅 platform 能力调用）。

平台在用户停用/删除、MCP 服务授权汇总等链路中需要开放 API Key 的计数与
待复核标记；Key 归属 ecosystem_management schema 后，这些跨能力调用统一收敛
到本文件的内部 REST 端点，由内部服务 JWT 准入且服务名必须是 ``platform``。
"""

from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

try:
    from pydantic.v1 import BaseModel, Field
except ImportError:  # pragma: no cover
    from pydantic import BaseModel, Field

from capabilities.business_domain.models.open_api_key import OpenApiKey
from capabilities.business_domain.repository.open_api_key_repository import (
    OpenApiKeyRepository,
)
from capabilities.business_domain.services.open_api_key_service import (
    OpenApiKeyService,
)
from jonex_core.common.database import get_db
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.response import success_response
from jonex_core.common.tenant import require_tenant
from jonex_core.security.internal_auth import verify_internal_service

router = APIRouter()

#: 允许调用内部管理端点的服务名（内部 JWT 的 ``service`` 声明）
_PLATFORM_SERVICE_NAME = "platform"


class OpenApiKeyMarkReviewRequest(BaseModel):
    """用户停用 / 删除 / 角色变更后标记其创建 Key 待复核的请求。"""

    tenant_id: str = Field(..., min_length=1, max_length=64)
    username: Optional[str] = Field(default=None, max_length=128)


class OpenApiKeyAuthorizedSummaryRequest(BaseModel):
    """开放 API 授权汇总请求（内部调用，无用户身份）。

    ``space_id`` / ``operator_user_id`` 为可选扩展字段：只给 ``tenant_id`` +
    ``service_id`` 时由服务所属空间反查，语义与 ``OpenApiKeyService.get_authorized_key_summary``
    一致。
    """

    tenant_id: str = Field(..., min_length=1, max_length=64)
    service_id: str = Field(..., min_length=1, max_length=64)
    space_id: Optional[str] = Field(default=None, max_length=64)
    operator_user_id: Optional[int] = None


async def require_platform_internal(
    service_name: str = Depends(verify_internal_service),
) -> str:
    """内部认证之上再限服务名：内部管理端点只允许 platform 发起。"""
    if service_name != _PLATFORM_SERVICE_NAME:
        raise PermissionDeniedError(
            message=f"开放 API Key 内部管理仅允许 {_PLATFORM_SERVICE_NAME} 调用",
            details={"service": service_name},
        )
    return service_name


@router.post(
    "/internal/open-api-keys:mark-review",
    summary="内部：把用户的开放 API Key 标记待复核",
    dependencies=[Depends(require_platform_internal)],
)
async def mark_open_api_keys_review(
    req: OpenApiKeyMarkReviewRequest,
    db: AsyncSession = Depends(get_db),
):
    """平台用户停用 / 软删 / 角色变更后调用，标记该用户创建的 Key 待复核。"""
    count = await OpenApiKeyService(db).mark_operator_keys_needs_review(
        req.tenant_id, req.username or ""
    )
    return success_response(data={"marked": count}, message="已标记待复核")


@router.get(
    "/internal/open-api-keys:count",
    summary="内部：统计可用开放 API Key 数量",
    dependencies=[Depends(require_platform_internal)],
)
async def count_open_api_keys(
    tenant_id: str = Query(..., min_length=1, max_length=64),
    service_id: Optional[str] = Query(default=None, max_length=64),
    db: AsyncSession = Depends(get_db),
):
    """统计当前可用（未软删/未撤销/未停用/未过期）的开放 API Key 数量。

    传入 ``service_id`` 时按服务授权维度统计（口径与
    ``OpenApiKeyRepository.count_active_by_service`` 一致）；未传时统计租户下
    全部可用 Key。
    """
    tenant_id = require_tenant(tenant_id)
    repo = OpenApiKeyRepository(db)
    if service_id:
        count = await repo.count_active_by_service(tenant_id, service_id)
    else:
        keys = await repo.list_by_tenant(tenant_id, space_ids=None)
        count = sum(
            1 for key in keys if OpenApiKey._derive_status(key) == "active"
        )
    return success_response(data={"count": count}, message="查询成功")


@router.post(
    "/internal/open-api-keys:authorized-summary",
    summary="内部：开放 API 授权汇总",
    dependencies=[Depends(require_platform_internal)],
)
async def open_api_authorized_summary(
    req: OpenApiKeyAuthorizedSummaryRequest,
    db: AsyncSession = Depends(get_db),
):
    """返回与原 ``OpenApiKeyService.get_authorized_key_summary`` 相同结构。

    仅提供 ``tenant_id`` + ``service_id`` 时，先按服务反查其所属领域空间，再复用
    原服务方法的空间 / 服务校验与计数口径。
    """
    tenant_id = require_tenant(req.tenant_id)
    space_id = (req.space_id or "").strip()
    service_id = (req.service_id or "").strip()
    if not service_id:
        raise InvalidParameterError(
            message="缺少必填参数: service_id",
            details={"field": "service_id", "reason": "required"},
        )
    if not space_id:
        result = await db.execute(
            text(
                "SELECT space_id FROM knowledge_base.services "
                "WHERE id = :service_id AND tenant_id = :tenant_id "
                "AND is_deleted = 0"
            ),
            {"service_id": service_id, "tenant_id": tenant_id},
        )
        row = result.first()
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.open_api.service_not_found",
                    fallback="领域服务不存在",
                ),
                details={"service_id": service_id},
            )
        space_id = row[0]

    data = await OpenApiKeyService(db).get_authorized_key_summary(
        tenant_id, req.operator_user_id, space_id, service_id
    )
    return success_response(data=data, message="查询成功")
