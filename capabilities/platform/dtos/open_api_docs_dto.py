"""开放 API 接入文档响应 DTO。

字段面只包含前端渲染「API 接入文档」所需内容：版本、更新时间、当前语言、
对外基址、统一前缀、认证方式、响应格式、5 条端点元数据与错误码表。
不包含任何内部路由信息。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

try:
    from pydantic.v1 import BaseModel
except ImportError:  # pragma: no cover - pydantic v2 兼容
    from pydantic import BaseModel


class OpenApiDocsResponse(BaseModel):
    """开放 API 接入文档响应（已按 locale 本地化）。"""

    version: str
    updated_at: str
    locale: str
    #: 对外公开 origin；所有来源均不可用时为 null，前端回落相对路径。
    base_url: Optional[str] = None
    #: 开放 API 统一路径前缀（/open/v1）。
    prefix: str
    auth: Dict[str, Any]
    response_format: Dict[str, Any]
    endpoints: List[Dict[str, Any]]
    error_codes: List[Dict[str, Any]]
