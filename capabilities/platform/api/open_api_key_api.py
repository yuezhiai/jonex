"""开放 API Key 管理端点（platform 容器内部，经 Gateway/Sidecar 代理调用）。

路由层只做三件事：解析/校验路径参数、`require_permission` 准入、把租户与操作者
上下文传给 service。所有业务判定（状态机、幂等、授权替换）都在 service 层。

权限拆分：查看用 ``openapi:key:view``；创建/编辑涉及授权配置，要求
``openapi:key:manage`` **且** ``openapi:key:grant``；启停/撤销/重建沿用 manage。
"""

import re

from fastapi import APIRouter, Body, Depends, Path, Query, Request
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
from jonex_core.common.exceptions import InvalidParameterError, PermissionDeniedError
from jonex_core.common.i18n import translate
from jonex_core.common.response import success_response
from jonex_core.common.tenant import extract_tenant_id
from jonex_core.security import permission as permission_module
from jonex_core.security.permission import require_permission

router = APIRouter()

# 用 fullmatch 而非 match：``$`` 允许末尾换行（``"a"*32 + "\n"`` 会误通过）。
KEY_ID_PATTERN = re.compile(r"[0-9a-f]{32}")


def _validate_key_id(key_id: str) -> str:
    if not KEY_ID_PATTERN.fullmatch(key_id):
        raise InvalidParameterError(
            message=translate(
                "err.invalid_parameter",
                fallback=f"无效的 key_id 格式: {key_id}，需为 32 字符 hex 字符串",
            ),
            details={"key_id": key_id},
        )
    return key_id


def _client_ip(request: Request) -> str | None:
    # Sidecar 透传的 X-Forwarded-For 优先（网关已按受信代理口径解析为真实客户端 IP），
    # 缺失时回落到直连对端地址。
    forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
    if forwarded:
        return forwarded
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
    perms = await permission_module.get_user_permissions(
        tenant_id, user["user_id"]
    )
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
    result["can_manage"] = await _can_manage_keys(_manage, tenant_id)
    return success_response(
        data=OpenApiKeyCreateResponse(**result).dict(),
        message="开放 API Key 已创建",
    )


@router.get("/open-api-keys")
async def list_open_api_keys(
    request: Request,
    space_id: str | None = Query(
        None, description="按当前领域空间收敛；只能缩小调用方可见空间，不能扩大"
    ),
    db: AsyncSession = Depends(get_db),
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """列出开放 API Key（含已撤销），响应不含哈希与明文。

    可见范围由服务端按权限推导：有 ``openapi:key:manage`` 看全租户，只有
    ``openapi:key:view`` 只看本人创建的；``space_id`` 只做交集收敛，
    客户端无法通过参数扩大范围。
    """
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    can_manage = await _can_manage_keys(_view, tenant_id)
    items = await svc.list_all(
        tenant_id,
        viewer_username=_view.get("username"),
        viewer_user_id=_view.get("user_id"),
        can_manage=can_manage,
        space_id=space_id,
    )
    payload = [item.dict() for item in items]
    quota = await svc.get_quota(tenant_id)
    return success_response(
        data=OpenApiKeyListResponse(
            items=payload, total=len(payload), quota=quota
        ).dict(),
        message="查询成功",
    )


@router.get("/open-api-keys/quota")
async def get_open_api_key_quota(
    request: Request,
    space_id: str | None = Query(
        None, description="领域空间 ID；传入时同时返回该空间的配额"
    ),
    db: AsyncSession = Depends(get_db),
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """租户与领域空间两级配额快照（创建前校验用）。

    必须注册在 ``/open-api-keys/{key_id}`` 之前，否则 ``quota`` 会被当成 key_id。
    """
    tenant_id = extract_tenant_id(request)
    svc = OpenApiKeyService(db)
    return success_response(
        data=await svc.get_quota_summary(tenant_id, space_id),
        message="查询成功",
    )


@router.get("/open-api-keys/authorized-key-summary")
async def get_open_api_authorized_key_summary(
    request: Request,
    space_id: str = Query(
        ..., min_length=1, max_length=64, description="领域空间 ID"
    ),
    service_id: str = Query(
        ..., min_length=1, max_length=64, description="领域服务 ID"
    ),
    db: AsyncSession = Depends(get_db),
    _view: dict = Depends(require_permission("openapi:key:view")),
):
    """开放 API 自有的服务授权汇总（仅返回开放 API Key 数量）。

    必须注册在 ``/open-api-keys/{key_id}`` 之前，否则 ``authorized-key-summary``
    会被当成 key_id 解析。空间隔离与目录同口径，越权/服务不在空间统一 404。
    ``space_id`` / ``service_id`` 缺失由 FastAPI 参数校验拒绝（经 Gateway 统一
    映射为 HTTP 400，直连 platform 为 422）。
    """
    tenant_id = extract_tenant_id(request)
    user_id = _view.get("user_id")
    if user_id is None:
        raise PermissionDeniedError(
            message="操作者身份缺少有效用户标识，拒绝查询开放 API 授权汇总",
            details={"reason": "operator_invalid_subject"},
        )
    # 测试 token（user_id=0，role=admin）视为租户管理员，跳过空间收窄。
    operator_user_id = (
        None
        if user_id == 0 and _view.get("role") == "admin"
        else int(user_id)
    )
    svc = OpenApiKeyService(db)
    result = await svc.get_authorized_key_summary(
        tenant_id, operator_user_id, space_id, service_id
    )
    return success_response(data=result, message="查询成功")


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
    can_manage = await _can_manage_keys(_view, tenant_id)
    dto = await svc.get_by_id(
        tenant_id,
        key_id,
        authorization_header=request.headers.get("Authorization"),
        viewer_username=_view.get("username"),
        can_manage=can_manage,
    )
    dto.can_manage = can_manage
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
    result.can_manage = await _can_manage_keys(_manage, tenant_id)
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
    result.can_manage = await _can_manage_keys(_manage, tenant_id)
    return success_response(data=result.dict(), message="开放 API Key 状态已切换")


@router.post("/open-api-keys/{key_id}/revoke")
async def revoke_open_api_key(
    key_id: str = Path(..., description="Key ID（32 字符 hex）"),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    _manage: dict = Depends(require_permission("openapi:key:manage")),
):
    """撤销（终态、幂等）。撤销后该 Key 在认证侧约 5 秒内失效（`OPEN_API_KEY_CACHE_TTL` 可配）。"""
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
    result["can_manage"] = await _can_manage_keys(_manage, tenant_id)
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
    # 只传请求里显式出现的授权字段：服务层用 sentinel 区分「未提交」与「显式 null」。
    review_kwargs = {}
    for field in (
        "service_permissions",
        "kb_grants",
        "permissions",
        "resource_permissions",
    ):
        if field in req.__fields_set__:
            review_kwargs[field] = getattr(req, field)
    result = await svc.review(
        tenant_id,
        key_id,
        req.decision,
        authorization_header=request.headers.get("Authorization"),
        ip=_client_ip(request),
        **review_kwargs,
    )
    result.can_manage = await _can_manage_keys(_manage, tenant_id)
    return success_response(data=result.dict(), message="开放 API Key 复核完成")
