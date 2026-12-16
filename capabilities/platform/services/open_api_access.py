"""MCP 服务详情侧的 API 接入信息适配器。

把 ``open_api_access_parts.build_access_payload`` 产出的纯字段装配成
``McpServiceService`` 使用的 ``ApiAccessInfo``。开放 API 服务目录使用自己的
DTO 适配器（``open_api_catalog_access``），两者共享同一份端点元数据与基址
解析规则。
"""
from __future__ import annotations

from typing import Optional

from capabilities.platform.dtos.mcp_service_dto import (
    ApiAccessInfo,
    ApiEndpointInfo,
)
from capabilities.platform.services.open_api_access_parts import (
    build_access_payload,
)


def build_api_access_info(
    service_id: str,
    *,
    base_url: Optional[str] = None,
    current_locale: Optional[str] = None,
) -> ApiAccessInfo:
    """构造 MCP 服务详情使用的 API 接入信息。"""
    payload = build_access_payload(
        service_id,
        base_url=base_url,
        current_locale=current_locale,
    )
    return ApiAccessInfo(
        endpoint=payload["endpoint"],
        method=payload["method"],
        auth=payload["auth"],
        auth_header=payload["auth_header"],
        sample_payload=payload["sample_payload"],
        endpoints=[ApiEndpointInfo(**endpoint) for endpoint in payload["endpoints"]],
        base_url=payload["base_url"],
    )


__all__ = ["build_api_access_info"]
