"""基于契约元数据生成开放 API（``/open/v1``）的 OpenAPI 3.x 规范。

本模块只消费 ``open_api_doc_metadata`` / ``open_api_contract`` /
``open_api_errors`` 的既有事实，不复制端点、参数、状态码或错误码定义；
规范仅包含契约登记的对外运行时路径，不暴露任何内部路由。

输出使用 OpenAPI 3.0.3：元数据 schema 采用 ``nullable`` 表达可空字段，
生成时把 JSON Schema 的 ``const`` 规范化为等价的单值 ``enum``，并剥离
不属于 OpenAPI 组件的 ``$schema`` 关键字。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from jonex_core.common.i18n import get_default_locale, normalize_locale
from jonex_core.common.open_api_contract import ALL_PATHS, with_prefix
from jonex_core.common.open_api_doc_metadata import (
    DOC_AUTH,
    DOC_ENDPOINTS,
    DOC_LOCALES,
    DOC_RESPONSE_FORMAT,
    DOC_UPDATED_AT,
    DOC_VERSION,
    localize_doc,
)
from jonex_core.common.open_api_errors import (
    ERROR_RESPONSE_SCHEMA,
    error_catalog,
)

#: 本模块生成的 OpenAPI 规范版本。
OPENAPI_SPEC_VERSION: str = "3.0.3"

#: 统一错误响应体的组件引用路径。
ERROR_SCHEMA_REF: str = "#/components/schemas/ErrorResponse"

#: 安全方案名称（全局 ``security`` 与操作级 ``security`` 共用）。
SECURITY_SCHEME_NAME: str = "bearerAuth"

_DOC_LOCALE_KEYS = frozenset(DOC_LOCALES)

_TITLE_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "Jonex开放 API",
    "en-US": "Jonex Open API",
}

_SERVER_DESCRIPTION_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "所有路径均相对于当前部署的开放 API 基址（例如网关对外地址）；租户由 API Key 解析。",
    "en-US": "All paths are relative to this deployment's Open API base URL (the gateway public address); the tenant is resolved from the API key.",
}

_PERMISSION_LABEL_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "所需接口权限：",
    "en-US": "Required interface permission: ",
}

_ERROR_SCHEMA_NOTE_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "所有开放 API 错误响应的统一结构；error.code 为对外稳定字符串错误码。",
    "en-US": "Uniform error response structure for all Open API endpoints; error.code is a stable external string code.",
}

_ERROR_CODE_DESCRIPTION_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "对外稳定的字符串错误码，由错误映射层统一转换。",
    "en-US": "Stable external string error code translated by the error mapping layer.",
}

_ERROR_MESSAGE_DESCRIPTION_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "错误说明，按请求语言返回本地化文案。",
    "en-US": "Error message localized according to the request locale.",
}

_REQUEST_ID_DESCRIPTION_BY_LOCALE: Dict[str, str] = {
    "zh-CN": "可选请求追踪 ID；仅当网关能取得请求 ID 时出现。",
    "en-US": "Optional request trace ID, present when the gateway can resolve one.",
}


def _resolve_locale(locale: Optional[str]) -> str:
    """归一化 locale；非法或不支持时沿用元数据本地化的回落规则。"""
    if isinstance(locale, str) and locale.strip():
        normalized = normalize_locale(locale)
        if normalized in _DOC_LOCALE_KEYS:
            return normalized
    try:
        default = get_default_locale()
    except Exception:  # noqa: BLE001 - 规范生成不应因配置异常失败
        default = "zh-CN"
    if default in _DOC_LOCALE_KEYS:
        return default
    return "zh-CN"


def _pick(locale: str, mapping: Dict[str, str]) -> str:
    return mapping.get(locale, mapping["zh-CN"])


def _normalize_schema(value: Any) -> Any:
    """把元数据中的 JSON Schema 规范化为 OpenAPI 3.0 可消费结构。"""
    if isinstance(value, dict):
        normalized: Dict[str, Any] = {}
        for key, item in value.items():
            if key == "$schema":
                continue
            if key == "const":
                normalized["enum"] = [item]
                continue
            normalized[key] = _normalize_schema(item)
        return normalized
    if isinstance(value, list):
        return [_normalize_schema(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_schema(item) for item in value]
    return value


def _build_parameter(param: Dict[str, Any]) -> Dict[str, Any]:
    schema: Dict[str, Any] = {"type": param.get("type", "string")}
    mappings: Tuple[Tuple[str, str], ...] = (
        ("default", "default"),
        ("minimum", "minimum"),
        ("maximum", "maximum"),
        ("max_length", "maxLength"),
        ("pattern", "pattern"),
        ("format", "format"),
        ("enum", "enum"),
    )
    for meta_key, schema_key in mappings:
        if param.get(meta_key) is not None:
            schema[schema_key] = _normalize_schema(param[meta_key])

    built: Dict[str, Any] = {
        "name": param["name"],
        "in": param["in"],
        "required": bool(param.get("required")),
        "description": param.get("description", ""),
        "schema": schema,
    }
    if param.get("example") is not None:
        built["example"] = param["example"]
    if param.get("clamp"):
        built["x-clamp"] = True
        if param.get("clamp_behavior"):
            built["x-clamp-behavior"] = param["clamp_behavior"]
    return built


def _build_header(header: Dict[str, Any]) -> Dict[str, Any]:
    built: Dict[str, Any] = {
        "description": header.get("description", ""),
        "schema": _normalize_schema(header.get("schema", {"type": "string"})),
    }
    if header.get("example") is not None:
        built["example"] = header["example"]
    return built


def _build_response(response: Dict[str, Any]) -> Dict[str, Any]:
    media: Dict[str, Any] = {"schema": _normalize_schema(response["schema"])}
    if response.get("example") is not None:
        media["example"] = _normalize_schema(response["example"])
    return {
        "description": response.get("description", ""),
        "headers": {
            name: _build_header(header)
            for name, header in response.get("headers", {}).items()
        },
        "content": {"application/json": media},
    }


def _build_request_body(request_body: Dict[str, Any]) -> Dict[str, Any]:
    content: Dict[str, Any] = {}
    modes = request_body.get("modes")
    for content_type in request_body.get("content_types", []):
        if modes and content_type in modes:
            mode = modes[content_type]
            schema = mode.get("schema", {})
            example = mode.get("example")
        else:
            schema = request_body.get("schema", {})
            example = request_body.get("example")
        media: Dict[str, Any] = {"schema": _normalize_schema(schema)}
        if example is not None:
            media["example"] = _normalize_schema(example)
        content[content_type] = media

    built: Dict[str, Any] = {"required": True, "content": content}
    if request_body.get("limits"):
        built["x-limits"] = request_body["limits"]
    return built


def _build_operation(
    endpoint: Dict[str, Any], resolved_locale: str
) -> Dict[str, Any]:
    localized = localize_doc(endpoint, resolved_locale)
    description_parts: List[str] = [localized["description"]]
    permission_code = localized.get("permission_code")
    if permission_code is not None:
        permission_label = _pick(resolved_locale, _PERMISSION_LABEL_BY_LOCALE)
        description_parts.append(f"{permission_label}{permission_code}")
    for note in localized.get("notes", []) or []:
        if note:
            description_parts.append(str(note))

    operation: Dict[str, Any] = {
        "operationId": localized["action"],
        "summary": localized["summary"],
        "description": "\n\n".join(description_parts),
        "tags": [localized["group_name"]],
        "parameters": [
            _build_parameter(param) for param in localized.get("parameters", [])
        ],
        "responses": {
            response["status"]: _build_response(response)
            for response in localized.get("responses", [])
        },
        "security": [{SECURITY_SCHEME_NAME: []}],
        "x-group": localized["group"],
        "x-permission-code": permission_code,
    }
    if localized.get("resource_authorization") is not None:
        operation["x-resource-authorization"] = localized["resource_authorization"]
    if localized.get("operation_permission_codes"):
        operation["x-operation-permission-codes"] = localized[
            "operation_permission_codes"
        ]
    if localized.get("key_scope") is not None:
        operation["x-jonex-key-scope"] = localized["key_scope"]
    if localized.get("request_body") is not None:
        operation["requestBody"] = _build_request_body(localized["request_body"])
    return operation


def _build_paths(resolved_locale: str) -> Dict[str, Any]:
    paths: Dict[str, Any] = {}
    for endpoint in DOC_ENDPOINTS:
        full_path = with_prefix(endpoint["path"])
        paths.setdefault(full_path, {})[endpoint["method"].lower()] = (
            _build_operation(endpoint, resolved_locale)
        )
    return paths


def _build_tags(resolved_locale: str) -> List[Dict[str, str]]:
    tags: List[Dict[str, str]] = []
    seen: set[str] = set()
    for endpoint in DOC_ENDPOINTS:
        localized = localize_doc(endpoint, resolved_locale)
        name = localized["group_name"]
        if name not in seen:
            seen.add(name)
            tags.append({"name": name, "x-group": localized["group"]})
    return tags


def _build_error_response_schema(resolved_locale: str) -> Dict[str, Any]:
    schema = _normalize_schema(ERROR_RESPONSE_SCHEMA)
    schema["description"] = _pick(
        resolved_locale, _ERROR_SCHEMA_NOTE_BY_LOCALE
    )
    error_props = schema["properties"]["error"]["properties"]
    error_props["code"]["description"] = _pick(
        resolved_locale, _ERROR_CODE_DESCRIPTION_BY_LOCALE
    )
    error_props["message"]["description"] = _pick(
        resolved_locale, _ERROR_MESSAGE_DESCRIPTION_BY_LOCALE
    )
    error_props["request_id"]["description"] = _pick(
        resolved_locale, _REQUEST_ID_DESCRIPTION_BY_LOCALE
    )
    return schema


def _build_info(resolved_locale: str) -> Dict[str, Any]:
    auth = localize_doc(DOC_AUTH, resolved_locale)
    response_format = localize_doc(DOC_RESPONSE_FORMAT, resolved_locale)
    sections = [
        auth["description"],
        auth["key_format"],
        auth["tenant_resolution"],
        response_format["success"],
        response_format["error"],
    ]
    return {
        "title": _pick(resolved_locale, _TITLE_BY_LOCALE),
        "version": DOC_VERSION,
        "description": "\n\n".join(
            section for section in sections if section
        ),
        "x-updated-at": DOC_UPDATED_AT,
        "x-locales": list(DOC_LOCALES),
    }


def _build_security_scheme(resolved_locale: str) -> Dict[str, Any]:
    auth = localize_doc(DOC_AUTH, resolved_locale)
    description = "\n\n".join(
        section
        for section in (
            auth["description"],
            auth["key_format"],
            auth["key_source"],
        )
        if section
    )
    return {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": auth["key_prefix"],
        "description": description,
    }


def build_open_api_spec(locale: str = "zh-CN") -> Dict[str, Any]:
    """生成开放 API 的 OpenAPI 3.0.3 文档（JSON 可序列化）。

    仅暴露 ``open_api_contract.ALL_PATHS`` 中的对外路径；描述、
    参数、错误说明按 ``locale`` 本地化，非法 locale 回落规则与
    ``localize_doc`` 一致。
    """
    resolved_locale = _resolve_locale(locale)
    spec: Dict[str, Any] = {
        "openapi": OPENAPI_SPEC_VERSION,
        "info": _build_info(resolved_locale),
        "servers": [
            {
                "url": "/",
                "description": _pick(
                    resolved_locale, _SERVER_DESCRIPTION_BY_LOCALE
                ),
            }
        ],
        "tags": _build_tags(resolved_locale),
        "paths": _build_paths(resolved_locale),
        "security": [{SECURITY_SCHEME_NAME: []}],
        "components": {
            "securitySchemes": {
                SECURITY_SCHEME_NAME: _build_security_scheme(resolved_locale)
            },
            "schemas": {
                "ErrorResponse": _build_error_response_schema(resolved_locale)
            },
        },
        "x-error-catalog": error_catalog(resolved_locale),
    }
    return spec


__all__ = [
    "ERROR_SCHEMA_REF",
    "OPENAPI_SPEC_VERSION",
    "SECURITY_SCHEME_NAME",
    "build_open_api_spec",
]
