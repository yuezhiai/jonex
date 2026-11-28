"""开放 API 运行时（``/open/v1``）网关路由。

职责刻意收得很窄：

* 路径 → ``{capability_id, action, data}`` 的静态映射；
* 透传 ``Authorization`` 与 ``X-Request-ID``（**不读**客户端 ``X-Tenant-ID``，
  租户只由 Sidecar 从 ``yxa_`` Key 解析）；
* 把内部整数错误码换成对外字符串码（``jonex_core/common/open_api_errors.py``）；
* 在入口加一层按 IP 的粗限流，压住未认证随机 Key 探测（Sidecar 的限流在认证
  之后，挡不住「每个不同 Key 都打一次自省」的放大）。

不查库、不拼业务、不解析用户身份；用户 JWT 打到 ``/open/v1`` 由 Sidecar 的
``_assert_open_api_dispatch`` 按 401 拒绝，网关不重复判。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from jonex_core.common import get_config, get_logger, transmit_locale_header
from jonex_core.common.i18n import translate
from jonex_core.common.object_storage import build_staging_key, get_object_storage
from jonex_core.common.open_api_contract import (
    GET_OPERATION_PATH,
    LIST_KNOWLEDGE_BASES_PATH,
    REQUEST_UPLOAD_PATH,
    SEARCH_PATH,
    SUBMIT_DOCUMENT_PATH,
    with_prefix,
)
from jonex_core.common.open_api_errors import error_body, map_internal_code

logger = get_logger("api_gateway.open_api")

router = APIRouter()

CAPABILITY_ID = "business.knowledge_base.v1"

#: 单文件上限（base64 后仍是内存里的一次拷贝；默认与能力侧 50 MiB 对齐）。
_MAX_UPLOAD_BYTES = int(os.getenv("OPEN_API_MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))

#: 网关按 IP 的粗限流（每分钟请求数；<=0 关闭）。只做「挡住随机 Key 探测」，
#: 不是业务配额 —— 每 Key 的精确限流在 Sidecar。
_IP_RATE_LIMIT = int(os.getenv("OPEN_API_IP_RATE_LIMIT_PER_MINUTE", "120"))
_IP_RATE_WINDOW_SECONDS = 60


class _OpenApiError(Exception):
    """网关自身的对外错误（与 Sidecar / 能力侧错误走同一响应形状）。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        #: 需要原样带给调用方的响应头（目前只有限流场景的 ``Retry-After``）。
        self.headers = headers or {}


class _IpRateLimiter:
    """进程内滑动窗口。多 worker 时是「每 worker 一份」，仍是有效粗限流。"""

    def __init__(self) -> None:
        self._hits: dict[str, list[float]] = {}
        self._lock = asyncio.Lock()

    async def allow(self, ip: str, limit: int) -> bool:
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - _IP_RATE_WINDOW_SECONDS
        async with self._lock:
            hits = [ts for ts in self._hits.get(ip, []) if ts > cutoff]
            if len(hits) >= limit:
                self._hits[ip] = hits
                return False
            hits.append(now)
            self._hits[ip] = hits
            # 顺带清理其它过期条目，避免长期运行时字典无界增长。
            if len(self._hits) > 10_000:
                self._hits = {
                    key: [ts for ts in values if ts > cutoff]
                    for key, values in self._hits.items()
                    if any(ts > cutoff for ts in values)
                }
        return True


_ip_limiter = _IpRateLimiter()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else "unknown"


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "")


def _error_response(
    status: int,
    code: str,
    message: str,
    request_id: str = "",
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=error_body(code, message, request_id),
        headers=headers or None,
    )


def _raise_gateway_error(
    status: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
) -> None:
    raise _OpenApiError(status, code, message, headers)


async def _enforce_rate_limit(request: Request) -> None:
    """双桶粗限流：按声明客户端 + 按 TCP 对端。

    ``X-Forwarded-For`` 可被调用方伪造，单看它会让人换头就绕开；但生产入口
    在 Nginx 后面，只看 TCP 对端又会把所有客户端并成一个桶。两桶一起：
    每客户端 120/分（公平），每对端 10 倍上限（挡住换头探测；Nginx 场景下
    相当于整条开放 API 的总闸）。
    """
    peer = request.client.host if request.client else "unknown"
    claimed = _client_ip(request)
    peer_ok = await _ip_limiter.allow(f"peer:{peer}", _IP_RATE_LIMIT * 10)
    client_ok = await _ip_limiter.allow(f"client:{claimed}", _IP_RATE_LIMIT)
    if not (peer_ok and client_ok):
        _raise_gateway_error(
            429,
            "RATE_LIMITED",
            translate("err.open_api.rate_limited", fallback="请求过于频繁，请稍后重试"),
            headers={"Retry-After": str(_IP_RATE_WINDOW_SECONDS)},
        )


def _sidecar_timeout(action: str) -> float:
    default = "60" if action in ("open_api_get_operation", "open_api_list_knowledge_bases") else "300"
    return float(os.getenv("OPEN_API_SIDECAR_TIMEOUT", default))


async def _invoke(request: Request, action: str, data: dict[str, Any]) -> dict[str, Any]:
    """经 Sidecar ``/invoke`` 调能力；错误统一翻译成对外码后抛出。"""
    config = get_config()
    request_id = _request_id(request)
    headers = {
        "X-API-Key": config.GATEWAY_API_KEY,
        "X-Request-ID": request_id,
        # 只报 TCP 对端，不把客户端可伪造的 X-Forwarded-For 原样往上带
        # （Sidecar 用它写 Key 的 last_used_ip）。
        "X-Forwarded-For": request.client.host if request.client else "",
    }
    authorization = request.headers.get("Authorization")
    if authorization:
        headers["Authorization"] = authorization
    # 只透传 X-Lang：message 的本地化在能力侧完成。
    transmit_locale_header(headers)

    payload = {
        "capability_id": CAPABILITY_ID,
        "payload": {"action": action, "data": data},
    }
    try:
        async with httpx.AsyncClient(timeout=_sidecar_timeout(action)) as client:
            response = await client.post(
                f"{config.SIDECAR_URL}/invoke", json=payload, headers=headers,
            )
    except httpx.TimeoutException:
        _raise_gateway_error(
            504,
            "TIMEOUT",
            translate("err.open_api.upstream_timeout", fallback="上游服务响应超时"),
        )
    except httpx.TransportError as exc:
        logger.error("开放 API 调用 Sidecar 失败 action=%s: %s", action, exc)
        _raise_gateway_error(
            503,
            "SERVICE_UNAVAILABLE",
            translate("err.open_api.upstream_unavailable", fallback="服务暂时不可用"),
        )

    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or not isinstance(body, dict) or not body.get(
        "success", False
    ):
        code, status = map_internal_code(
            body.get("code") if isinstance(body, dict) else None,
            http_status=response.status_code,
        )
        message = (
            (body.get("message") if isinstance(body, dict) else None)
            or translate("err.open_api.upstream_error", fallback="服务处理失败")
        )
        # 限流等响应头要原样带给调用方，否则 429 没有 Retry-After。
        retry_after = response.headers.get("Retry-After")
        _raise_gateway_error(
            status,
            code,
            str(message),
            headers={"Retry-After": retry_after} if retry_after else None,
        )

    return body.get("data") or {}


def _error_for(exc: _OpenApiError, request: Request) -> JSONResponse:
    return _error_response(
        exc.status,
        exc.code,
        exc.message,
        request_id=_request_id(request),
        headers=exc.headers,
    )


def _json_error(request: Request, message: str) -> JSONResponse:
    return _error_response(
        400, "INVALID_ARGUMENT", message, request_id=_request_id(request),
    )


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------
@router.post(SEARCH_PATH, summary="开放 API 检索")
async def open_api_search(request: Request, service_id: str):
    try:
        await _enforce_rate_limit(request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return _json_error(request, "请求体必须是合法 JSON")
        if not isinstance(body, dict):
            return _json_error(request, "请求体必须是 JSON 对象")

        data: dict[str, Any] = {
            "service_id": service_id,
            "query": body.get("query"),
            "top_k": body.get("top_k", 10),
            "with_answer": body.get("with_answer", False),
        }
        if body.get("knowledge_base_ids") is not None:
            data["knowledge_base_ids"] = body.get("knowledge_base_ids")
        result = await _invoke(request, "open_api_search", data)
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


_HASH_CHUNK_BYTES = 1024 * 1024


async def _stage_upload(
    upload: UploadFile, file_name: str, content_type: str | None
) -> dict[str, Any] | None:
    """把上传体落到对象存储的暂存前缀，返回键、字节数与内容摘要。

    为什么不直接落到规范键位：``/open/v1`` 的租户只由 Sidecar 从 ``yxa_`` Key
    解析，网关本身不知道租户，构造不出 ``{prefix}/kb/{tenant}/...``。暂存键不含
    租户信息，由能力层复制到规范键位后再删除。

    大文件走「磁盘临时文件 → SDK 流式上传」，只有小于 Starlette spool 阈值的
    小文件才整体进内存，避免一条 50 MiB 的上传在网关里变成多份副本。
    """
    await upload.seek(0)
    spooled = upload.file
    path = getattr(spooled, "name", None)
    storage = get_object_storage()
    upload_id = uuid4().hex
    staging_key = build_staging_key(upload_id, file_name)
    digest = hashlib.sha256()

    if isinstance(path, str):
        def _hash_file() -> int:
            total = 0
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(_HASH_CHUNK_BYTES), b""):
                    digest.update(chunk)
                    total += len(chunk)
            return total

        file_size = await asyncio.to_thread(_hash_file)
        if file_size == 0:
            return None
        await storage.put_from_path(path, staging_key, content_type=content_type)
    else:
        content = await upload.read()
        if not content:
            return None
        file_size = len(content)
        digest.update(content)
        await storage.put_bytes(staging_key, content, content_type=content_type)

    return {
        "staging_key": staging_key,
        "file_size": file_size,
        "content_sha256": digest.hexdigest(),
    }


async def _discard_staging(staging_key: str) -> None:
    """丢弃暂存对象；失败只告警 —— 孤儿由对象存储生命周期规则兜底清理。"""
    try:
        await get_object_storage().delete(staging_key)
    except Exception as exc:  # noqa: BLE001 - 清理失败不能影响对外响应
        logger.warning("删除暂存对象失败 key=%s: %s", staging_key, exc)


async def _submit_staged_document(
    request: Request, service_id: str
) -> JSONResponse:
    """预签名直传的确认入口：请求体是 JSON，字节已在暂存区。

    与 multipart 分支共用同一个 ``open_api_submit_document`` 能力动作，只是内容
    来源不同。暂存对象不是网关写的，所以这里不做清理 —— 转正与失败清理都在
    能力层（``OpenApiService.submit_document``）。
    """
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非 JSON 属于调用方错误
        return _json_error(request, "请求必须是 JSON 对象")
    if not isinstance(body, dict):
        return _json_error(request, "请求体必须是 JSON 对象")

    data: dict[str, Any] = {"service_id": service_id}
    for key in (
        "knowledge_base_id",
        "file_name",
        "staging_key",
        "content_sha256",
        "file_size",
        "mime_type",
    ):
        if body.get(key) is not None:
            data[key] = body.get(key)
    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key:
        data["idempotency_key"] = idempotency_key

    result = await _invoke(request, "open_api_submit_document", data)
    operation_id = result.get("operation_id") or ""
    return JSONResponse(
        status_code=202,
        content=result,
        headers={
            "Operation-Location": with_prefix(f"/operations/{operation_id}"),
            "Retry-After": "5",
        },
    )


@router.post(REQUEST_UPLOAD_PATH, summary="开放 API 申请预签名上传地址")
async def open_api_request_upload(request: Request, service_id: str):
    """返回一次性 PUT 地址，调用方把字节直接写对象存储，网关不碰文件体。"""
    try:
        await _enforce_rate_limit(request)
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - 非 JSON 属于调用方错误
            return _json_error(request, "请求必须是 application/json")
        if not isinstance(body, dict):
            return _json_error(request, "请求体必须是 JSON 对象")

        data: dict[str, Any] = {"service_id": service_id}
        for key in ("knowledge_base_id", "file_name", "file_size", "mime_type"):
            if body.get(key) is not None:
                data[key] = body.get(key)

        result = await _invoke(request, "open_api_request_upload", data)
        if not result.get("upload_url"):
            # local 后端不支持预签名直传：明确让调用方改走 multipart，
            # 而不是回一个空地址让人猜。
            return _error_response(
                501,
                "UPLOAD_MODE_UNSUPPORTED",
                "当前部署未启用对象存储直传，请改用 multipart 上传",
                request_id=_request_id(request),
            )
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


@router.post(SUBMIT_DOCUMENT_PATH, summary="开放 API 提交文档")
async def open_api_submit_document(request: Request, service_id: str):
    # 已写入的暂存对象键；提交被拒时顺手清掉，避免每次都等生命周期规则兜底。
    staged_key: str | None = None
    try:
        await _enforce_rate_limit(request)
        if request.headers.get("content-type", "").startswith("application/json"):
            return await _submit_staged_document(request, service_id)
        # 早退：声明体积就超限时不必解析 multipart（Starlette 会先把 body 落进
        # 临时文件），省掉一次无用的落盘。
        declared = request.headers.get("content-length")
        if declared:
            try:
                declared_bytes = int(declared)
            except ValueError:
                declared_bytes = -1
            if declared_bytes > _MAX_UPLOAD_BYTES:
                return _error_response(
                    413,
                    "PAYLOAD_TOO_LARGE",
                    translate(
                        "err.open_api.payload_too_large",
                        fallback="文件超过开放接口大小上限",
                    ),
                    request_id=_request_id(request),
                )
        try:
            form = await request.form()
        except Exception:  # noqa: BLE001 - 非法 multipart 属于调用方错误
            return _json_error(request, "请求必须是 multipart/form-data")

        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            return _json_error(request, "缺少文件字段 file")
        knowledge_base_id = str(form.get("knowledge_base_id") or "").strip()
        if not knowledge_base_id:
            return _json_error(request, "缺少 knowledge_base_id")

        file_name = upload.filename or "unnamed"
        mime_type = form.get("mime_type") or upload.content_type
        staged = await _stage_upload(upload, file_name, mime_type)
        if staged is None:
            return _json_error(request, "上传文件不能为空")
        if staged["file_size"] > _MAX_UPLOAD_BYTES:
            await _discard_staging(staged["staging_key"])
            return _error_response(
                413,
                "PAYLOAD_TOO_LARGE",
                translate("err.open_api.payload_too_large", fallback="文件超过开放接口大小上限"),
                request_id=_request_id(request),
            )

        staged_key = staged["staging_key"]
        data = {
            "service_id": service_id,
            "knowledge_base_id": knowledge_base_id,
            "file_name": file_name,
            "mime_type": mime_type,
            "staging_key": staged_key,
            "content_sha256": staged["content_sha256"],
            "file_size": staged["file_size"],
        }
        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key:
            data["idempotency_key"] = idempotency_key

        result = await _invoke(request, "open_api_submit_document", data)
        # 能力层受理后会把暂存对象复制走并删除；这里不再碰它。
        staged_key = None
        operation_id = result.get("operation_id") or ""
        return JSONResponse(
            status_code=202,
            content=result,
            headers={
                "Operation-Location": with_prefix(f"/operations/{operation_id}"),
                "Retry-After": "5",
            },
        )
    except _OpenApiError as exc:
        if staged_key:
            await _discard_staging(staged_key)
        return _error_for(exc, request)


@router.get(GET_OPERATION_PATH, summary="开放 API 查询任务")
async def open_api_get_operation(request: Request, operation_id: str):
    try:
        await _enforce_rate_limit(request)
        result = await _invoke(
            request, "open_api_get_operation", {"operation_id": operation_id},
        )
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


@router.get(LIST_KNOWLEDGE_BASES_PATH, summary="开放 API 列知识库")
async def open_api_list_knowledge_bases(request: Request, service_id: str):
    try:
        await _enforce_rate_limit(request)
        query = request.query_params
        data: dict[str, Any] = {"service_id": service_id}
        if query.get("page_size") is not None:
            data["page_size"] = query.get("page_size")
        if query.get("cursor"):
            data["cursor"] = query.get("cursor")
        result = await _invoke(request, "open_api_list_knowledge_bases", data)
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


__all__ = ["router"]
