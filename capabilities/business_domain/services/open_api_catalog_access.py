"""开放 API 服务目录侧的接入信息适配器。

把 ``open_api_access_parts.build_access_payload`` 产出的纯字段装配成开放 API
自有 DTO（``OpenApiAccessInfo`` / ``OpenApiEndpointInfo``），不依赖 MCP DTO。
公开基址由调用方统一解析后传入，本适配器不再二次解析。
"""
from __future__ import annotations

from typing import Optional

from capabilities.business_domain.dtos.open_api_catalog_dto import (
    OpenApiAccessInfo,
    OpenApiEndpointInfo,
)
from jonex_core.common.open_api_access_parts import build_access_payload


def build_open_api_access_info(
    service_id: str,
    *,
    base_url: Optional[str] = None,
    current_locale: Optional[str] = None,
) -> OpenApiAccessInfo:
    """构造开放 API 目录项的接入信息。"""
    payload = build_access_payload(
        service_id,
        base_url=base_url,
        current_locale=current_locale,
    )
    return OpenApiAccessInfo(
        endpoint=payload["endpoint"],
        method=payload["method"],
        auth=payload["auth"],
        auth_header=payload["auth_header"],
        sample_payload=payload["sample_payload"],
        endpoints=[
            OpenApiEndpointInfo(**endpoint) for endpoint in payload["endpoints"]
        ],
        base_url=payload["base_url"],
    )


__all__ = ["build_open_api_access_info"]
