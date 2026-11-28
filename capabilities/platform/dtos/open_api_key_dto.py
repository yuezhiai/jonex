"""开放 API Key 管理面 DTO。

约束：项目使用 pydantic<2.0.0，字段类型一律写 ``Optional[...]`` / ``list[...]``，
不要用 ``X | None`` 的参数化泛型（Pydantic v1 解析会失败）。
"""

from datetime import datetime
from typing import Optional

try:
    from pydantic.v1 import BaseModel, Field, validator
except ImportError:
    from pydantic import BaseModel, Field, validator

VALID_PERMISSION_LEVELS = {"call", "view"}
MAX_GRANTS = 200


def _validate_unique(items: list, key_fields: tuple[str, ...], label: str) -> list:
    seen: set = set()
    for item in items:
        key = tuple(getattr(item, f) for f in key_fields)
        if key in seen:
            raise ValueError(f"{label} 重复: {key}")
        seen.add(key)
    if len(items) > MAX_GRANTS:
        raise ValueError(f"{label} 最多 {MAX_GRANTS} 条")
    return items


class ServiceGrantItem(BaseModel):
    """单条服务授权。

    ``permission_level``：``call`` 可检索/可写入（按知识库授权收敛）；
    ``view`` 只能列知识库、查自己提交的任务，不能检索。
    """

    service_id: str = Field(..., max_length=64)
    permission_level: str = Field(default="call")

    @validator("service_id")
    def _strip_service_id(cls, v):
        if not v or not v.strip():
            raise ValueError("service_id 不能为空")
        return v.strip()

    @validator("permission_level")
    def _check_level(cls, v):
        if v not in VALID_PERMISSION_LEVELS:
            raise ValueError(
                f"无效权限级别: {v}，仅支持 {', '.join(sorted(VALID_PERMISSION_LEVELS))}"
            )
        return v


class KbGrantItem(BaseModel):
    """单条知识库授权（服务 × 知识库 × 可写）。

    知识库必须属于同一服务关联的知识库；``can_write`` 为 1 表示允许写入文档。
    """

    service_id: str = Field(..., max_length=64)
    knowledge_base_id: str = Field(..., max_length=64)
    can_write: int = Field(default=0, ge=0, le=1)

    @validator("service_id")
    def _strip_service_id(cls, v):
        if not v or not v.strip():
            raise ValueError("service_id 不能为空")
        return v.strip()

    @validator("knowledge_base_id")
    def _strip_kb_id(cls, v):
        if not v or not v.strip():
            raise ValueError("knowledge_base_id 不能为空")
        return v.strip()


class OpenApiKeyCreateRequest(BaseModel):
    """创建开放 API Key。

    ``client_request_id`` 为必填幂等键：同租户内同键同载荷重放原结果，
    不同载荷返回 409 ``DUPLICATE_REQUEST``。
    """

    name: str = Field(default="", max_length=255)
    note: Optional[str] = Field(default=None, max_length=512)
    space_id: str = Field(..., max_length=64)
    service_permissions: list[ServiceGrantItem] = Field(default=[])
    kb_grants: list[KbGrantItem] = Field(default=[])
    expires_at: Optional[datetime] = None
    client_request_id: str = Field(..., max_length=64)

    @validator("space_id")
    def _strip_space_id(cls, v):
        if not v or not v.strip():
            raise ValueError("space_id 不能为空")
        return v.strip()

    @validator("client_request_id")
    def _strip_request_id(cls, v):
        if not v or not v.strip():
            raise ValueError("client_request_id 不能为空")
        return v.strip()

    @validator("name")
    def _strip_name(cls, v):
        return v.strip() if isinstance(v, str) else v

    @validator("service_permissions")
    def _dedupe_services(cls, v):
        return _validate_unique(v, ("service_id",), "service_permissions")

    @validator("kb_grants")
    def _dedupe_kb_grants(cls, v):
        return _validate_unique(v, ("service_id", "knowledge_base_id"), "kb_grants")


class OpenApiKeyUpdateRequest(BaseModel):
    """编辑开放 API Key（所有字段可选，未传保持原值）。

    ``service_permissions`` / ``kb_grants`` 显式传入时**全量替换**该维度授权；
    传空列表表示清空。``expires_at`` 显式传 null 表示永不过期。
    """

    name: Optional[str] = Field(default=None, max_length=255)
    note: Optional[str] = Field(default=None, max_length=512)
    service_permissions: Optional[list[ServiceGrantItem]] = Field(default=None)
    kb_grants: Optional[list[KbGrantItem]] = Field(default=None)
    expires_at: Optional[datetime] = None

    @validator("name")
    def _strip_name(cls, v):
        return v.strip() if isinstance(v, str) else v

    @validator("service_permissions")
    def _dedupe_services(cls, v):
        return v if v is None else _validate_unique(v, ("service_id",), "service_permissions")

    @validator("kb_grants")
    def _dedupe_kb_grants(cls, v):
        return (
            v
            if v is None
            else _validate_unique(v, ("service_id", "knowledge_base_id"), "kb_grants")
        )


class OpenApiKeyReviewRequest(BaseModel):
    """复核待复核（``needs_review``）的 Key。

    ``decision``：``keep`` 保留全部授权（仅改回 ``normal``）；
    ``narrow`` 收窄授权，需提交至少一个授权维度，重新走保存校验。
    """

    decision: str = Field(..., max_length=16)
    service_permissions: Optional[list[ServiceGrantItem]] = Field(default=None)
    kb_grants: Optional[list[KbGrantItem]] = Field(default=None)

    @validator("decision")
    def _check_decision(cls, v):
        normalized = (v or "").strip().lower()
        if normalized not in {"keep", "narrow"}:
            raise ValueError("decision 仅支持 keep / narrow")
        return normalized

    @validator("service_permissions")
    def _dedupe_services(cls, v):
        return v if v is None else _validate_unique(v, ("service_id",), "service_permissions")

    @validator("kb_grants")
    def _dedupe_kb_grants(cls, v):
        return (
            v
            if v is None
            else _validate_unique(v, ("service_id", "knowledge_base_id"), "kb_grants")
        )


class OpenApiKeyRecreateRequest(BaseModel):
    """重新创建（仅过期态可用）：新 Key 立即生效，旧 Key 立即失效，授权继承。"""

    expires_at: Optional[datetime] = None
    name: Optional[str] = Field(default=None, max_length=255)

    @validator("name")
    def _strip_name(cls, v):
        return v.strip() if isinstance(v, str) else v


class OpenApiKeyResponse(BaseModel):
    """Key 元数据响应（不含 key_hash、不含明文）。"""

    id: str
    name: str = ""
    note: Optional[str] = None
    key_prefix: str = ""
    space_id: Optional[str] = None
    service_permissions: list[dict] = Field(default=[])
    kb_grants: list[dict] = Field(default=[])
    status: str = "active"
    review_status: str = "normal"
    client_request_id: Optional[str] = None
    created_by: Optional[str] = None
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    disabled_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    last_used_at: Optional[datetime] = None
    last_used_ip: Optional[str] = None
    #: 调用方能否管理该 Key（= 持有 ``openapi:key:manage``）。仅在列表响应填充，
    #: 前端据此决定启停/撤销/重建按钮是否可点，不必自己重新判权限。
    can_manage: Optional[bool] = None


class OpenApiKeyQuota(BaseModel):
    """租户开放 API Key 配额快照。

    ``limit`` 为 0 表示不限量，此时 ``remaining`` 恒为 -1（不是"没有额度"）。
    计额口径：未软删 + 未撤销 + 未过期；**停用仍占额**（停用可逆）。
    """

    limit: int
    used: int
    remaining: int


class OpenApiKeyCreateResponse(OpenApiKeyResponse):
    """创建/重建响应：``plaintext`` 只在此出现一次。

    幂等重放（同键同载荷）时 ``plaintext`` 为 None、``idempotent`` 为 True。
    """

    plaintext: Optional[str] = None
    idempotent: bool = False
    quota: Optional[OpenApiKeyQuota] = None


class OpenApiKeyListResponse(BaseModel):
    items: list[OpenApiKeyResponse]
    total: int
    quota: Optional[OpenApiKeyQuota] = None
