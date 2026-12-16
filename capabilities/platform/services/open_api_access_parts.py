"""开放 API 接入信息的共享纯数据构造器。

只依赖开放 API 内核契约与文档元数据（``jonex_core.common``），不依赖任何
MCP DTO。MCP 服务详情与开放 API 服务目录各自用适配器把这里产出的字段
装配成自己的 DTO：

- MCP 适配器：``open_api_access.build_api_access_info``；
- 开放 API 适配器：``open_api_catalog_access.build_open_api_access_info``。

端点元数据唯一来源是 ``jonex_core.common.open_api_doc_metadata.DOC_ENDPOINTS``；
公开基址解析唯一来源是 ``jonex_core.common.open_api_base_url``。不要在调用方
重复拼路径或拼基址。
"""
from __future__ import annotations

from typing import Any, Optional

from jonex_core.common.i18n import get_current_locale
from jonex_core.common.open_api_base_url import resolve_open_api_base_url
from jonex_core.common.open_api_contract import (
    AUTH_HEADER_TEMPLATE,
    AUTH_SCHEME,
    SEARCH_PATH,
    with_prefix,
)
from jonex_core.common.open_api_doc_metadata import DOC_ENDPOINTS, localize_doc

#: ``{operation_id}`` 占位的来源说明（双语文案，经 localize_doc 本地化）。
_OPERATION_ID_PLACEHOLDER_NOTE = {
    "zh-CN": (
        "路径中的 {operation_id} 需替换为提交文档响应头 Operation-Location "
        "中的任务 ID（该响应头形如 /open/v1/operations/{operation_id}）。"
    ),
    "en-US": (
        "Replace {operation_id} in the path with the operation ID from the "
        "Operation-Location response header returned by document submission "
        "(the header has the form /open/v1/operations/{operation_id})."
    ),
}

#: 兼容旧前端与既有测试的检索端点示例载荷（每次调用返回新字典）。
_DEFAULT_SAMPLE_PAYLOAD: dict[str, Any] = {
    "query": "...",
    "top_k": 10,
    "with_answer": False,
}


def _instantiate_path(path_template: str, service_id: str) -> str:
    """实例化路径模板并拼上 ``/open/v1`` 前缀。

    含 ``{service_id}`` 的模板替换为真实服务 ID；任务查询端点不含 service_id，
    保留 ``{operation_id}`` 占位由调用方从提交响应取值。
    """
    if "{service_id}" in path_template:
        # 只替换服务占位符，保留 {operation_id}/{document_id} 等由调用方填充的占位符。
        path_template = path_template.replace("{service_id}", service_id)
    return with_prefix(path_template)


def _build_endpoint_payload(
    endpoint_meta: dict[str, Any],
    service_id: str,
    locale: str,
) -> dict[str, Any]:
    """把一条文档元数据转换为端点接入字段字典（已本地化）。"""
    localized = localize_doc(endpoint_meta, locale)
    is_operation_path = "{operation_id}" in endpoint_meta["path"]
    notes = list(localized.get("notes") or [])
    if is_operation_path:
        notes.append(localize_doc(_OPERATION_ID_PLACEHOLDER_NOTE, locale))

    return {
        "key": endpoint_meta["action"],
        "title": localized.get("title"),
        "method": endpoint_meta["method"],
        "path": _instantiate_path(endpoint_meta["path"], service_id),
        "summary": localized.get("summary") or "",
        "description": localized.get("description") or "",
        "permission_code": endpoint_meta.get("permission_code"),
        "resource_authorization": localized.get("resource_authorization"),
        "notes": notes,
        "operation_id_placeholder": is_operation_path,
    }


def build_access_payload(
    service_id: str,
    *,
    base_url: Optional[str] = None,
    current_locale: Optional[str] = None,
) -> dict[str, Any]:
    """构造服务接入信息的字段字典（与具体 DTO 无关）。

    ``base_url`` 是请求侧候选基址（通常是网关头 ``X-Open-Api-Public-Base-Url``），
    内部仍按统一优先级解析：显式配置优先于它，非法/空值自动回落；最终输出
    归一化后的 origin 或 ``None``。
    """
    locale = current_locale or get_current_locale()
    endpoints = [
        _build_endpoint_payload(meta, service_id, locale)
        for meta in DOC_ENDPOINTS
    ]
    resolved_base_url = resolve_open_api_base_url(base_url)
    return {
        "endpoint": with_prefix(SEARCH_PATH.format(service_id=service_id)),
        "method": "POST",
        "auth": AUTH_SCHEME,
        "auth_header": AUTH_HEADER_TEMPLATE,
        "sample_payload": dict(_DEFAULT_SAMPLE_PAYLOAD),
        "endpoints": endpoints,
        "base_url": resolved_base_url,
    }


__all__ = ["build_access_payload"]
