"""开放 API（``/open/v1``）对外错误码映射。

开放运行时把内部整数错误码（``JonexException.code``）换成对外**稳定**的字符串码。
约束：

* **不改** ``JonexException`` 基类，也**不改**全局 ``error_response`` 行为 ——
  内部接口继续用整数码；本模块只在 ``/open/v1`` 网关出口做一层翻译。
* ``code`` 是外部契约的一部分，**永不变形**：同一内部错误无论从哪条链路
  （能力信封 / Sidecar 异常 / 网关自身校验）冒出来，都映射到同一个字符串码。
* ``message`` 不做二次翻译：能力侧已经按 ``X-Lang`` 用 ``localized_message()``
  产出过本地化文案，这里原样透出；只有网关自身的校验错误才用本模块的兜底文案。
* 未登记的码按 HTTP 状态兜底；状态也没有时一律 ``INTERNAL_ERROR``/500 ——
  fail closed，绝不把未知错误伪装成 4xx。

``http_status`` 与内部 ``status_code`` **故意不完全一致**：例如内部
``ServiceNotSearchableError``（3028）是 403，但对开放调用方应表达为
``SERVICE_UNAVAILABLE``/503 —— 它描述的是资源不可用，不是调用方没权限。
"""
from __future__ import annotations

from typing import Optional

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

#: 对外可能出现的全部字符串码（测试与文档的单一事实来源）。
EXTERNAL_CODES = frozenset(code for code, _ in INTERNAL_TO_EXTERNAL.values()) | {
    "PAYLOAD_TOO_LARGE",
}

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

#: 兜底 HTTP 状态（字符串码自身没有携带状态）。
_EXTERNAL_TO_STATUS: dict[str, int] = {
    "INVALID_ARGUMENT": 400,
    "UNAUTHENTICATED": 401,
    "SCOPE_DENIED": 403,
    "RESOURCE_NOT_FOUND": 404,
    "OPERATION_NOT_SUPPORTED": 405,
    "RESOURCE_ALREADY_EXISTS": 409,
    "DUPLICATE_REQUEST": 409,
    "QUOTA_EXCEEDED": 409,
    "PAYLOAD_TOO_LARGE": 413,
    "RATE_LIMITED": 429,
    "INTERNAL_ERROR": 500,
    "MISCONFIGURED": 500,
    "UPLOAD_MODE_UNSUPPORTED": 501,
    "UPSTREAM_ERROR": 502,
    "SERVICE_UNAVAILABLE": 503,
    "TIMEOUT": 504,
}


def map_internal_code(
    code: Optional[int], *, http_status: Optional[int] = None
) -> tuple[str, int]:
    """内部码 → ``(对外码, HTTP 状态)``。

    `http_status` 是调用点已知的 HTTP 状态（例如 Sidecar 原样返回的响应码），
    仅在内部码未登记时用作兜底；两边都没有时回 ``INTERNAL_ERROR``/500。
    """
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
    if http_status is not None:
        external = _STATUS_TO_EXTERNAL.get(int(http_status))
        if external is not None:
            return external, int(http_status) if 400 <= http_status < 600 else 500
    return "INTERNAL_ERROR", 500


def status_for_external(external_code: str) -> int:
    """对外字符串码 → HTTP 状态（仅网关自身构造错误时用）。"""
    return _EXTERNAL_TO_STATUS.get(external_code, 500)


def error_body(
    code: str, message: str, request_id: str = ""
) -> dict:
    """统一的外部错误响应体（不含 HTTP 状态）。"""
    body: dict = {"error": {"code": code, "message": message}}
    if request_id:
        body["error"]["request_id"] = request_id
    return body


__all__ = [
    "EXTERNAL_CODES",
    "INTERNAL_TO_EXTERNAL",
    "error_body",
    "map_internal_code",
    "status_for_external",
]
