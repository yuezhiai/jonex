"""开放 API（``/open/v1``）对外错误码映射与错误码目录。

开放运行时把内部整数错误码（``JonexException.code``）换成对外**稳定**的字符串码。
约束：

* **不改** ``JonexException`` 基类，也**不改**全局 ``error_response`` 行为 ——
  内部接口继续用整数码；本模块只在 ``/open/v1`` 网关出口做一层翻译。
* ``code`` 是外部契约的一部分，**永不变形**：同一内部错误无论从哪条链路
  （能力信封 / Sidecar 异常 / 网关自身校验）冒出来，都映射到同一个字符串码。
* ``ERROR_CATALOG`` 是对外错误码的唯一事实源：每个码的 HTTP 状态、分类、
  可重试标记与说明/默认文案键都在此登记；``EXTERNAL_CODES`` 与
  ``_EXTERNAL_TO_STATUS`` 均从目录派生。
* ``message`` 不做二次翻译：能力侧已经按 ``X-Lang`` 用 ``localized_message()``
  产出过本地化文案，这里原样透出；只有网关自身的校验错误才用本模块的兜底文案。
* 未登记的码按 HTTP 状态兜底；状态也没有时一律 ``INTERNAL_ERROR``/500 ——
  fail closed，绝不把未知错误伪装成 4xx。

``http_status`` 与内部 ``status_code`` **故意不完全一致**：例如内部
``ServiceNotSearchableError``（3028）是 403，但对开放调用方应表达为
``SERVICE_UNAVAILABLE``/503 —— 它描述的是资源不可用，不是调用方没权限。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Optional

from jonex_core.common.i18n import translate


@dataclass(frozen=True)
class ErrorCodeMeta:
    """单个对外错误码的元数据。"""

    code: str
    http_status: int
    category: str
    retryable: bool
    description_key: str
    message_key: str


#: 对外错误码目录（顺序即文档与 ``error_catalog()`` 的输出顺序）。
#: category 取值：invalid_argument / authentication / authorization / not_found /
#: conflict / quota / payload / rate_limit / internal / unsupported / upstream /
#: unavailable。
_CATALOG_ENTRIES: tuple[ErrorCodeMeta, ...] = (
    ErrorCodeMeta(
        code="INVALID_ARGUMENT",
        http_status=400,
        category="invalid_argument",
        retryable=False,
        description_key="err.open_api.code.invalid_argument",
        message_key="err.open_api.invalid_argument",
    ),
    ErrorCodeMeta(
        code="UNAUTHENTICATED",
        http_status=401,
        category="authentication",
        retryable=False,
        description_key="err.open_api.code.unauthenticated",
        message_key="err.open_api.unauthenticated",
    ),
    ErrorCodeMeta(
        code="SCOPE_DENIED",
        http_status=403,
        category="authorization",
        retryable=False,
        description_key="err.open_api.code.scope_denied",
        message_key="err.open_api.scope_denied",
    ),
    ErrorCodeMeta(
        code="RESOURCE_NOT_FOUND",
        http_status=404,
        category="not_found",
        retryable=False,
        description_key="err.open_api.code.resource_not_found",
        message_key="err.open_api.resource_not_found",
    ),
    ErrorCodeMeta(
        code="OPERATION_NOT_SUPPORTED",
        http_status=405,
        category="unsupported",
        retryable=False,
        description_key="err.open_api.code.operation_not_supported",
        message_key="err.open_api.operation_not_supported",
    ),
    ErrorCodeMeta(
        code="RESOURCE_ALREADY_EXISTS",
        http_status=409,
        category="conflict",
        retryable=False,
        description_key="err.open_api.code.resource_already_exists",
        message_key="err.open_api.resource_already_exists",
    ),
    ErrorCodeMeta(
        code="DUPLICATE_REQUEST",
        http_status=409,
        category="conflict",
        retryable=False,
        description_key="err.open_api.code.duplicate_request",
        message_key="err.open_api.duplicate_request",
    ),
    ErrorCodeMeta(
        code="QUOTA_EXCEEDED",
        http_status=409,
        category="quota",
        retryable=False,
        description_key="err.open_api.code.quota_exceeded",
        message_key="err.open_api.quota_exceeded",
    ),
    ErrorCodeMeta(
        code="PAYLOAD_TOO_LARGE",
        http_status=413,
        category="payload",
        retryable=False,
        description_key="err.open_api.code.payload_too_large",
        message_key="err.open_api.payload_too_large",
    ),
    ErrorCodeMeta(
        code="RATE_LIMITED",
        http_status=429,
        category="rate_limit",
        retryable=True,
        description_key="err.open_api.code.rate_limited",
        message_key="err.open_api.rate_limited",
    ),
    ErrorCodeMeta(
        code="INTERNAL_ERROR",
        http_status=500,
        category="internal",
        retryable=False,
        description_key="err.open_api.code.internal_error",
        message_key="err.open_api.internal_error",
    ),
    ErrorCodeMeta(
        code="MISCONFIGURED",
        http_status=500,
        category="internal",
        retryable=False,
        description_key="err.open_api.code.misconfigured",
        message_key="err.open_api.misconfigured",
    ),
    ErrorCodeMeta(
        code="UPLOAD_MODE_UNSUPPORTED",
        http_status=501,
        category="unsupported",
        retryable=False,
        description_key="err.open_api.code.upload_mode_unsupported",
        message_key="err.open_api.upload_mode_unsupported",
    ),
    ErrorCodeMeta(
        code="UPSTREAM_ERROR",
        http_status=502,
        category="upstream",
        retryable=True,
        description_key="err.open_api.code.upstream_error",
        message_key="err.open_api.upstream_error",
    ),
    ErrorCodeMeta(
        code="SERVICE_UNAVAILABLE",
        http_status=503,
        category="unavailable",
        retryable=True,
        description_key="err.open_api.code.service_unavailable",
        message_key="err.open_api.upstream_unavailable",
    ),
    ErrorCodeMeta(
        code="TIMEOUT",
        http_status=504,
        category="upstream",
        retryable=True,
        description_key="err.open_api.code.timeout",
        message_key="err.open_api.upstream_timeout",
    ),
)

#: 对外错误码目录（只读，唯一事实源）。
ERROR_CATALOG: Mapping[str, ErrorCodeMeta] = MappingProxyType(
    {meta.code: meta for meta in _CATALOG_ENTRIES}
)

#: 内部整数码 → ``(对外字符串码, HTTP 状态码)``。
#: 分组与 ``jonex_core/common/exceptions.py`` 的码段一致。
INTERNAL_TO_EXTERNAL: dict[int, tuple[str, int]] = {
    # 1xxx 通用
    1000: ("INTERNAL_ERROR", 500),
    1001: ("INVALID_ARGUMENT", 400),
    1002: ("RESOURCE_NOT_FOUND", 404),
    1003: ("DUPLICATE_REQUEST", 409),
    1004: ("OPERATION_NOT_SUPPORTED", 405),
    1005: ("INVALID_ARGUMENT", 400),
    1006: ("RESOURCE_ALREADY_EXISTS", 409),
    1007: ("INVALID_ARGUMENT", 400),
    1008: ("MISCONFIGURED", 500),
    1009: ("PAYLOAD_TOO_LARGE", 413),
    # 2xxx 能力
    2000: ("INTERNAL_ERROR", 500),
    2001: ("RESOURCE_NOT_FOUND", 404),
    2002: ("SERVICE_UNAVAILABLE", 503),
    2003: ("TIMEOUT", 504),
    2004: ("INVALID_ARGUMENT", 400),
    2005: ("INVALID_ARGUMENT", 400),
    # 3xxx 认证 / 授权
    3000: ("UNAUTHENTICATED", 401),
    3001: ("UNAUTHENTICATED", 401),
    3002: ("UNAUTHENTICATED", 401),
    3003: ("UNAUTHENTICATED", 401),
    3004: ("SCOPE_DENIED", 403),
    3005: ("RESOURCE_NOT_FOUND", 404),  # 跨租户：不泄露存在性
    3006: ("SCOPE_DENIED", 403),
    3007: ("RATE_LIMITED", 429),
    3008: ("UNAUTHENTICATED", 401),
    3009: ("SCOPE_DENIED", 403),
    3028: ("SERVICE_UNAVAILABLE", 503),
    3029: ("SERVICE_UNAVAILABLE", 503),
    # 4xxx 数据
    4004: ("QUOTA_EXCEEDED", 409),
    # 5xxx 服务
    5000: ("SERVICE_UNAVAILABLE", 503),
    5001: ("SERVICE_UNAVAILABLE", 503),
    5002: ("SERVICE_UNAVAILABLE", 503),
    5003: ("UPSTREAM_ERROR", 502),
    5004: ("TIMEOUT", 504),
    5005: ("UPSTREAM_ERROR", 502),
    5006: ("UPSTREAM_ERROR", 502),
}

#: 对外可能出现的全部字符串码（与 ``ERROR_CATALOG`` 双向一致）。
EXTERNAL_CODES = frozenset(ERROR_CATALOG)

#: HTTP 状态 → 兜底字符串码（内部码未登记时用）。
_STATUS_TO_EXTERNAL: dict[int, str] = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "SCOPE_DENIED",
    404: "RESOURCE_NOT_FOUND",
    405: "OPERATION_NOT_SUPPORTED",
    409: "DUPLICATE_REQUEST",
    413: "PAYLOAD_TOO_LARGE",
    429: "RATE_LIMITED",
    502: "UPSTREAM_ERROR",
    503: "SERVICE_UNAVAILABLE",
    504: "TIMEOUT",
}

#: 对外字符串码 → 兜底 HTTP 状态（由错误码目录派生）。
_EXTERNAL_TO_STATUS: dict[str, int] = {
    code: meta.http_status for code, meta in ERROR_CATALOG.items()
}

#: 错误响应体的 JSON-schema 风格结构（对外文档消费的唯一来源）。
#: ``error.code`` / ``error.message`` 必填，``error.request_id`` 可选。
ERROR_RESPONSE_SCHEMA: dict = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "OpenApiErrorResponse",
    "type": "object",
    "required": ["error"],
    "properties": {
        "error": {
            "type": "object",
            "required": ["code", "message"],
            "properties": {
                "code": {
                    "type": "string",
                    "enum": list(ERROR_CATALOG),
                },
                "message": {"type": "string"},
                "request_id": {"type": "string"},
                "details": {
                    "type": "object",
                    "additionalProperties": True,
                },
            },
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def map_internal_code(
    code: Optional[int], *, http_status: Optional[int] = None
) -> tuple[str, int]:
    """内部码 → ``(对外码, HTTP 状态)``。

    `http_status` 是调用点已知的 HTTP 状态（例如 Sidecar 原样返回的响应码）。
    ``http_status == 413`` 优先返回 ``PAYLOAD_TOO_LARGE``/413：真实 HTTP 语义
    表明是体积超限，即使抛出的内部码仍沿用 ``1001``（``PayloadTooLargeError``）
    或为空/未登记。其余情况内部码已登记时以内部映射为准；未登记时按
    `http_status` 兜底；两边都没有时回 ``INTERNAL_ERROR``/500。
    """
    status_hint: Optional[int] = None
    if http_status is not None:
        try:
            status_hint = int(http_status)
        except (TypeError, ValueError):
            status_hint = None
        if status_hint == 413:
            return "PAYLOAD_TOO_LARGE", 413
    if code is not None:
        try:
            numeric = int(code)
        except (TypeError, ValueError):
            numeric = None
        mapped = INTERNAL_TO_EXTERNAL.get(numeric) if numeric is not None else None
        if mapped is not None:
            return mapped
        # 框架层有几处直接返回 HTTP 语义的整数码（例如
        # ``BaseCapability.__call__`` 参数校验失败回 ``code=400``），不在
        # ``JonexException`` 的 1xxx~5xxx 码段里。不认它就会被兜底成
        # INTERNAL_ERROR/500 —— 调用方会把「少传参数」当成服务端故障去重试。
        if numeric is not None and 400 <= numeric < 600:
            external = _STATUS_TO_EXTERNAL.get(numeric)
            if external is not None:
                return external, numeric
            return "INTERNAL_ERROR", 500
    if status_hint is not None:
        external = _STATUS_TO_EXTERNAL.get(status_hint)
        if external is not None:
            return external, status_hint if 400 <= status_hint < 600 else 500
    return "INTERNAL_ERROR", 500


def status_for_external(external_code: str) -> int:
    """对外字符串码 → HTTP 状态（仅网关自身构造错误时用）。"""
    return _EXTERNAL_TO_STATUS.get(external_code, 500)


def error_body(
    code: str,
    message: str,
    request_id: str = "",
    details: Optional[dict] = None,
) -> dict:
    """统一的外部错误响应体（不含 HTTP 状态）。

    ``details`` 为可选结构化错误详情（例如 ``SCOPE_DENIED`` 的稳定 ``reason`` 枚举）；
    未提供时不输出该键，保持旧响应形状。
    """
    body: dict = {"error": {"code": code, "message": message}}
    if request_id:
        body["error"]["request_id"] = request_id
    if isinstance(details, dict) and details:
        body["error"]["details"] = details
    return body


def error_catalog(locale: Optional[str] = None) -> list[dict]:
    """按目录顺序返回对外错误码清单（说明与默认文案按 ``locale`` 本地化）。

    ``locale`` 为空时使用当前 locale 上下文（未设置则回落 ``DEFAULT_LOCALE``）。
    """
    return [
        {
            "code": meta.code,
            "http_status": meta.http_status,
            "category": meta.category,
            "retryable": meta.retryable,
            "description": translate(meta.description_key, locale=locale),
            "message": translate(meta.message_key, locale=locale),
        }
        for meta in ERROR_CATALOG.values()
    ]


__all__ = [
    "ERROR_CATALOG",
    "ERROR_RESPONSE_SCHEMA",
    "EXTERNAL_CODES",
    "INTERNAL_TO_EXTERNAL",
    "ErrorCodeMeta",
    "error_body",
    "error_catalog",
    "map_internal_code",
    "status_for_external",
]
