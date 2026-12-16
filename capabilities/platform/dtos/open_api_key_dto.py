"""开放 API Key 管理面 DTO。

约束：项目使用 pydantic<2.0.0，字段类型一律写 ``Optional[...]`` / ``list[...]``，
不要用 ``X | None`` 的参数化泛型（Pydantic v1 解析会失败）。
"""

import re
from datetime import datetime
from typing import Literal, Optional

from jonex_core.common.exceptions import InvalidParameterError

try:
    from pydantic.v1 import BaseModel, Field, root_validator, validator
except ImportError:
    from pydantic import BaseModel, Field, root_validator, validator

VALID_PERMISSION_LEVELS = {"call", "view"}
VALID_RESOURCE_TYPES = frozenset({"service", "knowledge_base", "service_kb"})

#: 授权来源（只进审计，不落库、不返回、不进幂等指纹）。
#: ``full_readonly`` / ``full_with_write_confirm`` 与旧 ``full`` / ``manual`` 并存。
GRANT_SOURCES = frozenset(
    {"manual", "full", "full_readonly", "full_with_write_confirm"}
)

#: Key 名称业务上限（唯一权威源）。DTO 输入校验与服务层（recreate 直接收裸字符串）
#: 都调用 :func:`normalize_key_name`，不要在别处再写一份长度规则。
MAX_KEY_NAME_LENGTH = 64

#: 名称禁止的控制字符（换行、制表、NUL 等会造成展示与检索错乱）。
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def normalize_key_name(raw: Optional[str]) -> Optional[str]:
    """Key 名称唯一权威实现：trim、长度、控制字符。

    空白输入返回 ``None``，由调用方决定自动命名或保持原值。非空白名称在 DTO
    构造阶段即校验（pydantic v1 会原样传播 ``InvalidParameterError``），服务层
    ``recreate`` 收到的是裸字符串，也必须复用本函数，避免出现两套长度规则。
    """
    name = (raw or "").strip()
    if not name:
        return None
    if len(name) > MAX_KEY_NAME_LENGTH:
        raise InvalidParameterError(
            message=f"Key 名称不能超过 {MAX_KEY_NAME_LENGTH} 个字符",
            details={
                "field": "name",
                "reason": "name_too_long",
                "max_length": MAX_KEY_NAME_LENGTH,
            },
        )
    if _CONTROL_CHARS.search(name):
        raise InvalidParameterError(
            message="Key 名称包含非法控制字符",
            details={"field": "name", "reason": "name_invalid_chars"},
        )
    return name


def _normalize_name_field(value: Optional[str]) -> Optional[str]:
    """DTO 字段校验适配：空白归一为 ``""``（保持字段类型，服务层视为未命名）。"""
    if value is None:
        return None
    return normalize_key_name(value) or ""


def _validate_unique(items: list, key_fields: tuple[str, ...], label: str) -> list:
    """维度内去重；授权条数上限由服务层按环境变量校验（见 open_api_key_service）。"""
    seen: set = set()
    for item in items:
        key = tuple(getattr(item, f) for f in key_fields)
        if key in seen:
            raise ValueError(f"{label} 重复: {key}")
        seen.add(key)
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


class ResourcePermissionItem(BaseModel):
    """单条每资源权限（resource 模型授权快照的权威项）。"""

    resource_type: str = Field(...)
    service_id: Optional[str] = Field(default=None, max_length=64)
    knowledge_base_id: Optional[str] = Field(default=None, max_length=64)
    #: 该资源有效权限码集合；服务端归一化后按目录顺序稳定排序。
    permissions: list[str] = Field(default_factory=list)
    #: 授权模式：true=自定义（保存完整权限快照）；false=沿用默认（读取时按
    #: 全局权限与资源适用范围的交集实时推导，permissions 省略或与默认一致）。
    custom: bool = True

    @validator("resource_type")
    def _check_resource_type(cls, v):
        normalized = (v or "").strip()
        if normalized not in VALID_RESOURCE_TYPES:
            raise ValueError(
                "resource_type 仅支持 service / knowledge_base / service_kb"
            )
        return normalized

    @validator("service_id", "knowledge_base_id")
    def _strip_optional_id(cls, v):
        if v is None:
            return None
        stripped = v.strip()
        return stripped or None

    @validator("permissions", pre=True)
    def _check_permissions_shape(cls, v):
        if not isinstance(v, list):
            raise ValueError("permissions 必须是权限码字符串数组")
        return v

    @root_validator(skip_on_failure=True)
    def _check_id_shape(cls, values):
        resource_type = values.get("resource_type")
        service_id = values.get("service_id")
        kb_id = values.get("knowledge_base_id")
        if resource_type == "service":
            if not service_id or kb_id is not None:
                raise ValueError("service 节点必须且只能提供 service_id")
        elif resource_type == "knowledge_base":
            if not kb_id or service_id is not None:
                raise ValueError(
                    "knowledge_base 节点必须且只能提供 knowledge_base_id"
                )
        elif resource_type == "service_kb":
            if not service_id or not kb_id:
                raise ValueError(
                    "service_kb 节点必须同时提供 service_id 与 knowledge_base_id"
                )
        return values

    class Config:
        extra = "forbid"


class OpenApiKeyCreateRequest(BaseModel):
    """创建开放 API Key。

    ``client_request_id`` 为必填幂等键：同租户内同键同载荷重放原结果，
    不同载荷返回 409 ``DUPLICATE_REQUEST``。
    """

    name: str = Field(default="")
    note: Optional[str] = Field(default=None, max_length=512)
    space_id: str = Field(..., max_length=64)
    service_permissions: list[ServiceGrantItem] = Field(default=[])
    kb_grants: list[KbGrantItem] = Field(default=[])
    #: 接口权限码列表：None=兼容集合（新 Key 兼容旧前端）、[]=显式空（fail-closed）、
    #: 非空=全量替换。权限码校验与条数上限在服务层结合环境变量执行。
    permissions: Optional[list[str]] = Field(default=None)
    expires_at: Optional[datetime] = None
    client_request_id: str = Field(..., max_length=64)
    #: 每资源权限完整快照（resource 模型唯一请求权威）；未传走 legacy 兼容路径。
    resource_permissions: Optional[list[ResourcePermissionItem]] = Field(
        default=None
    )
    #: 本次授权来源：``manual`` 逐项手选 / ``full`` 按空间全量展开。
    #: 只进审计，不落库、不返回、不参与幂等指纹（展开后两者落库结果完全一致）。
    grant_source: Optional[Literal[
        "manual", "full", "full_readonly", "full_with_write_confirm"
    ]] = Field(default=None)
    #: 新增高风险 / 写入权限时的显式确认（只用于校验与审计，不落库、不进指纹）。
    confirm_high_risk: bool = False
    confirm_write: bool = False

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
    def _normalize_name(cls, v):
        return _normalize_name_field(v)

    @validator("service_permissions")
    def _dedupe_services(cls, v):
        return _validate_unique(v, ("service_id",), "service_permissions")

    @validator("kb_grants")
    def _dedupe_kb_grants(cls, v):
        return _validate_unique(v, ("service_id", "knowledge_base_id"), "kb_grants")

    @validator("resource_permissions")
    def _dedupe_resources(cls, v):
        if v is None:
            return v
        seen: set = set()
        for item in v:
            key = (item.resource_type, item.service_id, item.knowledge_base_id)
            if key in seen:
                raise ValueError(f"resource_permissions 重复: {key}")
            seen.add(key)
        return v

    class Config:
        extra = "forbid"


class OpenApiKeyUpdateRequest(BaseModel):
    """编辑开放 API Key（所有字段可选，未传保持原值）。

    ``service_permissions`` / ``kb_grants`` / ``permissions`` 显式传入时**全量替换**
    该维度授权；传空列表表示清空。``permissions`` 未传或为 null 时保持现状。
    ``expires_at`` 显式传 null 表示永不过期。
    """

    name: Optional[str] = Field(default=None)
    note: Optional[str] = Field(default=None, max_length=512)
    service_permissions: Optional[list[ServiceGrantItem]] = Field(default=None)
    kb_grants: Optional[list[KbGrantItem]] = Field(default=None)
    #: None=保持现状、[]=清空、非空=全量替换。
    permissions: Optional[list[str]] = Field(default=None)
    expires_at: Optional[datetime] = None
    #: 每资源权限完整快照：显式提交才升级/保持 resource 模型；显式 null 非法。
    resource_permissions: Optional[list[ResourcePermissionItem]] = Field(
        default=None
    )
    #: 本次授权来源：同创建请求，只进审计、不落库、不返回。
    grant_source: Optional[Literal[
        "manual", "full", "full_readonly", "full_with_write_confirm"
    ]] = Field(default=None)
    #: 新增高风险 / 写入权限时的显式确认（只用于校验与审计，不落库、不进指纹）。
    confirm_high_risk: bool = False
    confirm_write: bool = False

    @validator("name")
    def _normalize_name(cls, v):
        return _normalize_name_field(v)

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

    @validator("resource_permissions")
    def _dedupe_resources(cls, v):
        if v is None:
            return v
        seen: set = set()
        for item in v:
            key = (item.resource_type, item.service_id, item.knowledge_base_id)
            if key in seen:
                raise ValueError(f"resource_permissions 重复: {key}")
            seen.add(key)
        return v

    class Config:
        extra = "forbid"


class OpenApiKeyReviewRequest(BaseModel):
    """复核待复核（``needs_review``）的 Key。

    ``decision``：``keep`` 保留全部授权（仅改回 ``normal``），不接受权限载荷；
    ``narrow`` 收窄授权，需提交至少一个授权维度（服务 / 知识库 / 权限），
    重新走保存校验；提交的 ``permissions`` 必须是当前权限集合的子集。
    """

    decision: str = Field(..., max_length=16)
    service_permissions: Optional[list[ServiceGrantItem]] = Field(default=None)
    kb_grants: Optional[list[KbGrantItem]] = Field(default=None)
    #: ``narrow`` 可提交权限子集；``keep`` 不接受权限载荷。
    permissions: Optional[list[str]] = Field(default=None)
    #: ``narrow`` 可提交每资源权限子集（只减不增）；``keep`` 不接受。
    resource_permissions: Optional[list[ResourcePermissionItem]] = Field(
        default=None
    )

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

    @validator("resource_permissions")
    def _dedupe_resources(cls, v):
        if v is None:
            return v
        seen: set = set()
        for item in v:
            key = (item.resource_type, item.service_id, item.knowledge_base_id)
            if key in seen:
                raise ValueError(f"resource_permissions 重复: {key}")
            seen.add(key)
        return v

    class Config:
        extra = "forbid"


class OpenApiKeyRecreateRequest(BaseModel):
    """重新创建（仅过期态可用）：新 Key 立即生效，旧 Key 立即失效，授权继承。"""

    expires_at: Optional[datetime] = None
    name: Optional[str] = Field(default=None)

    @validator("name")
    def _normalize_name(cls, v):
        return _normalize_name_field(v)


class OpenApiKeyResponse(BaseModel):
    """Key 元数据响应（不含 key_hash、不含明文）。"""

    id: str
    name: str = ""
    note: Optional[str] = None
    key_prefix: str = ""
    space_id: Optional[str] = None
    service_permissions: list[dict] = Field(default=[])
    kb_grants: list[dict] = Field(default=[])
    #: 有效接口权限集合（按目录顺序稳定排序）。
    permissions: list[str] = Field(default=[])
    #: 权限是否已初始化；False 表示历史未初始化行（有效集合按运行时兼容集合解析）。
    permissions_initialized: bool = False
    #: 资源授权模型（只读）：legacy=旧三字段语义，resource=每资源权限快照。
    permission_model: str = "legacy"
    #: 每资源有效权限视图（legacy Key 读时展开；resource Key 为落库快照）。
    resource_permissions: list[dict] = Field(default=[])
    status: str = "active"
    review_status: str = "normal"
    client_request_id: Optional[str] = None
    created_by: Optional[str] = None
    #: 创建人展示名（display_name 优先、为空回落 username）；由列表/详情接口填充，
    #: ``created_by`` 原值保留供审计追溯。
    created_by_name: Optional[str] = None
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    disabled_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    last_used_at: Optional[datetime] = None
    last_used_ip: Optional[str] = None
    #: 调用方能否管理该 Key（= 持有 ``openapi:key:manage``）。列表与单条响应
    #: （创建/详情/更新/启停/复核/重建）均填充，前端据此决定启停/撤销/重建
    #: 按钮是否可点，不必自己重新判权限。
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
