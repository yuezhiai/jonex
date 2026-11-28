"""开放 API Key 管理端点（platform 容器内部，经 Gateway/Sidecar 代理调用）。

路由层只做三件事：解析/校验路径参数、`require_permission` 准入、把租户与操作者
上下文传给 service。所有业务判定（状态机、幂等、授权替换）都在 service 层。

权限拆分：查看用 ``openapi:key:view``；创建/编辑涉及授权配置，要求
``openapi:key:manage`` **且** ``openapi:key:grant``；启停/撤销/重建沿用 manage。
"""

import re

from fastapi import APIRouter, Body, Depends, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.dtos.open_api_key_dto import (
    OpenApiKeyCreateRequest,
    OpenApiKeyCreateResponse,
    OpenApiKeyListResponse,
    OpenApiKeyRecreateRequest,
    OpenApiKeyReviewRequest,
    OpenApiKeyUpdateRequest,
)
from capabilities.platform.services.open_api_key_service import OpenApiKeyService
from jonex_core.common.database import get_db
from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.i18n import translate
from jonex_core.common.response import success_response
from jonex_core.common.tenant import extract_tenant_id
from jonex_core.security.permission import get_user_permissions, require_permission

router = APIRouter()

KEY_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")


def _validate_key_id(key_id: str) -> str:
    if not KEY_ID_PATTERN.match(key_id):
        raise InvalidParameterError(
            message=translate(
                "err.invalid_parameter",
                fallback=f"无效的 key_id 格式: {key_id}，需为 32 字符 hex 字符串",
            ),
            details={"key_id": key_id},
        )
    return key_id


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _can_manage_keys(user: dict, tenant_id: str) -> bool:
    """调用方是否具备 ``openapi:key:manage``（决定列表可见范围）。

    与路由上的 ``require_permission`` 不同，这里是**不抛错**的判定：只有查看权
    的调用方要能正常拿到自己的 Key，而不是被 403 挡在门外。
    """
    if user.get("user_id") == 0 and user.get("role") == "admin":
        # 测试 token：本地调试通道，与 require_permission 的放行口径一致
        return True
    if user.get("impersonated"):
        return "openapi:key:manage" in set(user.get("perms") or [])
    perms = await get_user_permissions(tenant_id, user["user_id"])
    return "openapi:key:manage" in perms


# ==================== 开放 API Key 管理 ====================


@router.post("/open-api-keys")
async def create_open_api_key(
    request: Request,
    req: OpenApiKeyCreateRequest,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
    _grant: dict = Depends(require_permission("openapi:key:grant")),
):
    """创建开放 API Key，明文 ``yxa_...`` 仅在此响应中出现一次。"""
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.create(
        tenant_id,
        req,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
    )
    return success_response(
        data=OpenApiKeyCreateResponse(**result).dict(),
        message="开放 API Key 已创建",
    )


@router.get("/open-api-keys")
async def list_open_api_keys(
    request: Request,
    db: AsyncSession = Depends(get_db),
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """列出开放 API Key（含已撤销），响应不含哈希与明文。

    可见范围由服务端按权限推导：有 ``openapi:key:manage`` 看全租户，只有
    ``openapi:key:view`` 只看本人创建的；客户端无法通过参数扩大范围。
    """
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    can_manage = await _can_manage_keys(_view, tenant_id)
    items = await svc.list_all(
        tenant_id,
        viewer_username=_view.get("username"),
        viewer_user_id=_view.get("user_id"),
        can_manage=can_manage,
    )
    payload = [item.dict() for item in items]
    quota = await svc.get_quota(tenant_id)
    return success_response(
        data=OpenApiKeyListResponse(
            items=payload, total=len(payload), quota=quota
        ).dict(),
        message="查询成功",
    )


@router.get("/open-api-keys/{key_id}")
async def get_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """查看单个开放 API Key 的元数据与授权。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    dto = await svc.get_by_id(
        tenant_id, key_id, authorization_header=request.headers.get("Authorization")
    )
    return success_response(data=dto.dict(), message="查询成功")


@router.put("/open-api-keys/{key_id}")
async def update_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    req: OpenApiKeyUpdateRequest = Body(..., description="编辑字段——所有字段可选"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
    _grant: dict = Depends(require_permission("openapi:key:grant")),
):
    """编辑元数据与授权（不重置 Key、不返回明文）。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.update(
        tenant_id,
        key_id,
        req,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
    )
    return success_response(data=result.dict(), message="开放 API Key 已更新")


@router.post("/open-api-keys/{key_id}/toggle")
async def toggle_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
):
    """停用/启用（可逆，key_id 不变）。已撤销 Key 返回 409。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.toggle(
        tenant_id,
        key_id,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
    )
    return success_response(data=result.dict(), message="开放 API Key 状态已切换")


@router.post("/open-api-keys/{key_id}/revoke")
async def revoke_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
):
    """撤销（终态、幂等）。撤销后该 Key 在认证侧最多 30 秒内失效。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.revoke(
        tenant_id,
        key_id,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
    )
    return success_response(data=result, message="开放 API Key 已撤销")


@router.post("/open-api-keys/{key_id}/recreate")
async def recreate_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    request: Request = None,
    body: OpenApiKeyRecreateRequest | None = Body(
        None, description="可选：覆盖新 Key 的 expires_at / name"
    ),
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
):
    """重新创建（仅过期态）：旧 Key 立即失效，新 Key 继承授权并返回一次性明文。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.recreate(
        tenant_id,
        key_id,
        authorization_header=request.headers.get("Authorization"),
        expires_at=body.expires_at if body else None,
        name=body.name if body else None,
        ip=_client_ip(request),
    )
    return success_response(
        data=OpenApiKeyCreateResponse(**result).dict(),
        message="开放 API Key 已重新创建",
    )


@router.post("/open-api-keys/{key_id}/review")
async def review_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    req: OpenApiKeyReviewRequest = Body(..., description="复核决定与可选的新授权"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
    _grant: dict = Depends(require_permission("openapi:key:grant")),
):
    """复核待复核 Key：``keep`` 保留授权，``narrow`` 收窄后重走保存校验。"""
    _validate_key_id(key_id)
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    result = await svc.review(
        tenant_id,
        key_id,
        req.decision,
        service_permissions=req.service_permissions,
        kb_grants=req.kb_grants,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
    )
    return success_response(data=result.dict(), message="开放 API Key 复核完成")
