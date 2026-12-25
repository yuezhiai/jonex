"""租户超管 API Key 管理面 DTO。

兼容 pydantic v1：字段类型一律使用 ``Optional[...]`` / ``list[...]``。
永不包含 secret 明文的响应模型除一次性响应外不暴露 secret / key_hash。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

try:
    from pydantic.v1 import BaseModel, Field, validator
except ImportError:  # pragma: no cover
    from pydantic import BaseModel, Field, validator

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def _clean_optional_text(value: Optional[str], *, field: str, max_length: int):
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > max_length:
        raise ValueError(f"{field} 不能超过 {max_length} 个字符")
    if _CONTROL_CHARS.search(text):
        raise ValueError(f"{field} 包含非法控制字符")
    return text


class TenantSuperKeyCreateRequest(BaseModel):
    name: Optional[str] = Field(default=None)
    note: Optional[str] = Field(default=None)
    #: 不传默认 +365 天；显式 null = 永不过期（需 confirm_never_expire + purpose + owner）
    expires_at: Optional[datetime] = Field(default=None)
    confirm_never_expire: bool = Field(default=False)
    purpose: Optional[str] = Field(default=None)
    owner: Optional[str] = Field(default=None)

    @validator("name", pre=True)
    def _v_name(cls, v):
        return _clean_optional_text(v, field="name", max_length=255)

    @validator("note", pre=True)
    def _v_note(cls, v):
        return _clean_optional_text(v, field="note", max_length=512)

    @validator("purpose", pre=True)
    def _v_purpose(cls, v):
        return _clean_optional_text(v, field="purpose", max_length=255)

    @validator("owner", pre=True)
    def _v_owner(cls, v):
        return _clean_optional_text(v, field="owner", max_length=128)

    class Config:
        extra = "forbid"


class TenantSuperKeyUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None)
    note: Optional[str] = Field(default=None)
    expires_at: Optional[datetime] = Field(default=None)
    confirm_never_expire: bool = Field(default=False)
    purpose: Optional[str] = Field(default=None)
    owner: Optional[str] = Field(default=None)

    @validator("name", pre=True)
    def _v_name(cls, v):
        return _clean_optional_text(v, field="name", max_length=255)

    @validator("note", pre=True)
    def _v_note(cls, v):
        return _clean_optional_text(v, field="note", max_length=512)

    @validator("purpose", pre=True)
    def _v_purpose(cls, v):
        return _clean_optional_text(v, field="purpose", max_length=255)

    @validator("owner", pre=True)
    def _v_owner(cls, v):
        return _clean_optional_text(v, field="owner", max_length=128)

    class Config:
        extra = "forbid"


class TenantSuperKeyResetRequest(BaseModel):
    immediate: bool = Field(default=False)

    class Config:
        extra = "forbid"


class TenantSuperKeyToggleRequest(BaseModel):
    enabled: bool = Field(...)

    class Config:
        extra = "forbid"


class TenantSuperKeyWarning(BaseModel):
    code: str
    message: str


class TenantSuperKeyResponse(BaseModel):
    id: str
    key_kind: str = "tenant_super_admin"
    name: str = ""
    note: Optional[str] = None
    key_prefix: str
    status: str
    purpose: Optional[str] = None
    owner: Optional[str] = None
    created_by: str
    created_at: datetime
    updated_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    disabled_at: Optional[datetime] = None
    disabled_reason: Optional[str] = None
    revoked_at: Optional[datetime] = None
    revoked_by: Optional[str] = None
    last_used_at: Optional[datetime] = None
    secret_version: int = 1
    retiring_until: Optional[datetime] = None
    can_manage: bool = True
    warnings: list[TenantSuperKeyWarning] = Field(default_factory=list)


class TenantSuperKeyGetResponse(BaseModel):
    key: Optional[TenantSuperKeyResponse] = None


class TenantSuperKeyCreateResponse(BaseModel):
    key: TenantSuperKeyResponse
    #: 仅创建成功时一次性返回；后续任何接口不再返回
    secret: str


class TenantSuperKeyResetResponse(BaseModel):
    key: TenantSuperKeyResponse
    #: 仅重置成功时一次性返回
    secret: str
    retiring_until: Optional[datetime] = None
