"""开放 API 接口权限目录响应 DTO。

目录结构与 ``jonex_core.common.open_api_permissions`` 的 6 类 26 项一一对应：
每个分类与权限项都同时携带当前语言展示名 ``name`` 与双语映射 ``names``，
前端可直接渲染并按需切换语言。
"""
from __future__ import annotations

from typing import Dict, List, Literal

try:
    from pydantic.v1 import BaseModel, Field
except ImportError:  # pragma: no cover - pydantic v2 兼容
    from pydantic import BaseModel, Field


class OpenApiPermissionCatalogItem(BaseModel):
    """单个接口权限项（26 项之一）。"""

    code: str
    #: 当前 locale 的展示名。
    name: str
    #: 双语展示名（zh-CN / en-US）。
    names: Dict[str, str]
    name_key: str
    category_code: str
    order: int
    #: 关联的运行时动作列表（无关联时为空列表）。
    #: 保留字段，等价于 ``runtime_actions``，供旧前端兼容读取。
    actions: List[str] = Field(default_factory=list)
    #: 是否可被授权：按权限目录实现状态计算。
    selectable: bool = True
    #: 允许作用的资源范围，按 ``RESOURCE_SCOPE_ORDER`` 顺序输出。
    resource_scopes: List[str] = Field(default_factory=list)
    #: 风险级：normal 只读/检索/分析，high 删除/管理/写入/执行/同步等。
    risk_level: Literal["normal", "high"] = "normal"
    #: 管理面确认分类标记（唯一事实源）：high_risk / write / destructive。
    confirmation_flags: List[
        Literal["high_risk", "write", "destructive"]
    ] = Field(default_factory=list)
    #: 当前是否已有可运行的对外动作。
    implemented: bool = False
    #: 关联的运行时动作列表（与 ``actions`` 同值，顺序稳定）。
    runtime_actions: List[str] = Field(default_factory=list)
    #: 当前是否可新授予（服务端按实现状态计算）。
    grantable: bool = False


class OpenApiPermissionCatalogCategory(BaseModel):
    """接口权限分类（6 类之一）。"""

    code: str
    #: 当前 locale 的展示名。
    name: str
    #: 双语展示名（zh-CN / en-US）。
    names: Dict[str, str]
    order: int
    count: int
    items: List[OpenApiPermissionCatalogItem]


class OpenApiPermissionCatalogResponse(BaseModel):
    """开放 API 接口权限目录响应。"""

    total: int
    locale: str
    categories: List[OpenApiPermissionCatalogCategory]
