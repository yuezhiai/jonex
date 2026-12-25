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
import re
import time
from typing import Any
from uuid import uuid4

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from jonex_core.common import get_config, get_logger, transmit_locale_header
from api_gateway.client_ip import get_client_ip
from jonex_core.common.env_config import env_float, env_int
from jonex_core.common.i18n import translate
from jonex_core.common.object_storage import (
    build_staging_key,
    discard_staging,
    get_object_storage,
)
from jonex_core.common.open_api_contract import (
    ARCHIVE_DOCUMENT_PATH,
    ASK_DATA_PATH,
    DATA_SOURCES_PATH,
    DATA_SOURCE_SYNC_PATH,
    DOCUMENT_DETAIL_PATH,
    COMPILE_KNOWLEDGE_PATH,
    DOCUMENT_RESULT_PATH,
    GET_OPERATION_PATH,
    INTENTS_PATH,
    LIST_DOCUMENTS_PATH,
    COMPILE_ASSETS_PATH,
    COMPILE_ASSET_DETAIL_PATH,
    DATA_ASSETS_PATH,
    DATA_ASSET_DETAIL_PATH,
    DATA_ASSET_COLUMNS_PATH,
    DATA_ASSET_LINEAGE_PATH,
    DATA_ASSET_PROFILE_PATH,
    DATA_ASSET_MANAGE_PATH,
    DATA_ASSET_DELETE_PATH,
    DATA_ASSET_PUBLISH_PATH,
    DATA_ASSET_ARCHIVE_PATH,
    TRACKING_SEARCH_FEEDBACK_PATH,
    TRACKING_SEARCH_FEEDBACK_STATS_PATH,
    TRACKING_SEARCH_FEEDBACK_ADOPT_PATH,
    TRACKING_SEARCH_FEEDBACK_DETAIL_PATH,
    TRACKING_ANSWER_FEEDBACK_PATH,
    TRACKING_ANSWER_FEEDBACK_STATS_PATH,
    TRACKING_ANSWER_FEEDBACK_ADOPT_PATH,
    TRACKING_ANSWER_FEEDBACK_DETAIL_PATH,
    LIST_KNOWLEDGE_BASES_PATH,
    MANAGE_DATA_SOURCE_PATH,
    MANAGE_KNOWLEDGE_BASE_PATH,
    MANAGE_SERVICE_PATH,
    ONTOLOGY_ACTION_EXECUTE_PATH,
    ONTOLOGY_INSTANCES_PATH,
    ONTOLOGY_MODEL_PATH,
    ONTOLOGY_PATH,
    ONTOLOGY_REASONING_PATH,
    PARSE_DOCUMENT_PATH,
    REQUEST_UPLOAD_PATH,
    RESTORE_DOCUMENT_PATH,
    SEARCH_PATH,
    SERVICE_DETAIL_PATH,
    SUBMIT_DOCUMENT_PATH,
    TASK_EXECUTE_PATH,
    TASK_READ_PATH,
    capability_for_runtime_action,
    runtime_action_spec,
    with_prefix,
)
from jonex_core.common.open_api_errors import error_body, map_internal_code
from jonex_core.common.open_api_intent import HEADER_NAME as INTENT_HEADER_NAME

logger = get_logger("api_gateway.open_api")

router = APIRouter()

#: 单文件上限（base64 后仍是内存里的一次拷贝；默认与能力侧 50 MiB 对齐）。
#: 缺失/空串/非法/``<=0`` 回落默认 50 MiB（``<=0`` 会把所有上传挡死，属误配置）。
_MAX_UPLOAD_BYTES = env_int(
    "OPEN_API_MAX_UPLOAD_BYTES",
    50 * 1024 * 1024,
    min_value=1,
    allow_zero=False,
    fail_closed=True,
)

#: 网关按 IP 的粗限流（每分钟请求数）。只做「挡住随机 Key 探测」，不是业务配额
#: —— 每 Key 的精确限流在 Sidecar。
#: 语义：``0`` = 显式关闭（启动 warning，fail-open）；``<0`` = 非法，回落默认 120。
#: 安全开关方向：非法值绝不回落到 0（关闭防护）。
_IP_RATE_LIMIT = env_int(
    "OPEN_API_IP_RATE_LIMIT_PER_MINUTE",
    120,
    min_value=0,
    allow_zero=True,
    fail_closed=True,
)
_IP_RATE_WINDOW_SECONDS = 60

if _IP_RATE_LIMIT == 0:
    logger.warning(
        "OPEN_API_IP_RATE_LIMIT_PER_MINUTE=0，网关按 IP 的粗限流已显式关闭；"
        "未认证随机 Key 探测将失去这一层保护，仅应在受信任入口（如独立内网）配置"
    )


class _OpenApiError(Exception):
    """网关自身的对外错误（与 Sidecar / 能力侧错误走同一响应形状）。"""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
        details: dict | None = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        #: 需要原样带给调用方的响应头（目前只有限流场景的 ``Retry-After``）。
        self.headers = headers or {}
        #: 可选结构化错误详情（如 IntentToken 的 ``reason``）。
        self.details = details if isinstance(details, dict) and details else None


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
    return get_client_ip(request) or "unknown"


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", "")


def _error_response(
    status: int,
    code: str,
    message: str,
    request_id: str = "",
    headers: dict[str, str] | None = None,
    details: dict | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content=error_body(code, message, request_id, details=details),
        headers=headers or None,
    )


def _raise_gateway_error(
    status: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
    details: dict | None = None,
) -> None:
    raise _OpenApiError(status, code, message, headers, details=details)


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
    """Sidecar 调用超时（秒）：查询类默认 60，其余 300；非法值回落对应默认。"""
    default = (
        60.0
        if action in (
            "open_api_get_operation",
            "open_api_list_knowledge_bases",
            "open_api_list_documents",
            "open_api_list_compile_assets",
            "open_api_get_compile_asset",
            "open_api_list_data_assets",
            "open_api_get_data_asset",
            "open_api_get_data_asset_columns",
            "open_api_get_data_asset_lineage",
            "open_api_get_data_asset_profile",
            "open_api_list_search_feedback",
            "open_api_get_search_feedback_stats",
            "open_api_list_answer_feedback",
            "open_api_get_answer_feedback_stats",
        )
        else 300.0
    )
    return env_float("OPEN_API_SIDECAR_TIMEOUT", default, min_value=0.1)


async def _invoke(request: Request, action: str, data: dict[str, Any]) -> dict[str, Any]:
    """经 Sidecar ``/invoke`` 调能力；错误统一翻译成对外码后抛出。"""
    config = get_config()
    request_id = _request_id(request)
    headers = {
        "X-API-Key": config.GATEWAY_API_KEY,
        "X-Request-ID": request_id,
        # 经受信前置代理时取真实客户端 IP；伪造的转发头不会被无条件采信
        # （Sidecar 用它写 Key 的 last_used_ip）。
        "X-Forwarded-For": get_client_ip(request),
    }
    authorization = request.headers.get("Authorization")
    if authorization:
        headers["Authorization"] = authorization
    # 调用来源归因头（仅审计用，非授权依据）；白名单清洗由 Sidecar 统一执行。
    integration_name = request.headers.get("X-Integration-Name")
    if integration_name:
        headers["X-Integration-Name"] = integration_name
    # 只透传 X-Lang：message 的本地化在能力侧完成。
    transmit_locale_header(headers)

    try:
        capability_id = capability_for_runtime_action(action)
    except KeyError:
        # 网关只调用契约登记过的动作；未登记属于部署/代码不一致，fail-closed。
        logger.error("开放 API 动作未在契约登记: %s", action)
        raise _OpenApiError(
            500,
            "INTERNAL_ERROR",
            translate("err.open_api.upstream_error", fallback="服务处理失败"),
        )

    payload = {
        "capability_id": capability_id,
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
        raw_details = None
        if isinstance(body, dict):
            # 能力信封字段为 details；Sidecar 全局异常处理器返回 StandardResponse
            # 时字段名是 error_details。两种都要读取，否则越权/参数失败的 reason
            # 会在网关侧静默丢失。
            raw_details = body.get("details")
            if raw_details is None:
                raw_details = body.get("error_details")
        _raise_gateway_error(
            status,
            code,
            str(message),
            headers={"Retry-After": retry_after} if retry_after else None,
            details=raw_details if isinstance(raw_details, dict) else None,
        )

    return body.get("data") or {}


def _error_for(exc: _OpenApiError, request: Request) -> JSONResponse:
    return _error_response(
        exc.status,
        exc.code,
        exc.message,
        request_id=_request_id(request),
        headers=exc.headers,
        details=exc.details,
    )


def _json_error(request: Request, message: str) -> JSONResponse:
    return _error_response(
        400, "INVALID_ARGUMENT", message, request_id=_request_id(request),
    )


def _forward_explicit_space_id(data: dict[str, Any], source: Any) -> None:
    """旧式服务端点：仅透传调用方显式传入的 space_id，供能力层做空间冲突校验。

    未传时不注入，保持按 ``service_id`` 解析空间的既有行为。``source`` 可以是
    JSON body / form / query params，只要支持 ``.get`` 即可。
    """
    if source is None:
        return
    space_id = source.get("space_id")
    if space_id is not None:
        data["space_id"] = space_id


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
            return _json_error(
                request,
                translate(
                    "err.open_api.invalid_json_body",
                    fallback="请求体必须是合法 JSON",
                ),
            )
        if not isinstance(body, dict):
            return _json_error(
                request,
                translate(
                    "err.open_api.json_object_required",
                    fallback="请求体必须是 JSON 对象",
                ),
            )

        # 开放 API 不提供流式检索；请求体出现 stream 字段即明确拒绝，
        # 不静默忽略（避免调用方误认为流式已生效）。
        if "stream" in body:
            raise _OpenApiError(
                400,
                "INVALID_ARGUMENT",
                translate(
                    "err.open_api.stream_not_supported",
                    fallback="开放 API 不支持流式返回，请移除 stream 参数",
                ),
                details={"field": "stream", "reason": "stream_not_supported"},
            )

        data: dict[str, Any] = {
            "service_id": service_id,
            "query": body.get("query"),
            "top_k": body.get("top_k", 10),
            "with_answer": body.get("with_answer", False),
        }
        if body.get("knowledge_base_ids") is not None:
            data["knowledge_base_ids"] = body.get("knowledge_base_ids")
        _forward_explicit_space_id(data, body)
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
        return _json_error(
            request,
            translate(
                "err.open_api.request_json_object_required",
                fallback="请求必须是 JSON 对象",
            ),
        )
    if not isinstance(body, dict):
        return _json_error(
            request,
            translate(
                "err.open_api.json_object_required",
                fallback="请求体必须是 JSON 对象",
            ),
        )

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
    _forward_explicit_space_id(data, body)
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
            return _json_error(
                request,
                translate(
                    "err.open_api.json_content_type_required",
                    fallback="请求必须是 application/json",
                ),
            )
        if not isinstance(body, dict):
            return _json_error(
                request,
                translate(
                    "err.open_api.json_object_required",
                    fallback="请求体必须是 JSON 对象",
                ),
            )

        data: dict[str, Any] = {"service_id": service_id}
        for key in ("knowledge_base_id", "file_name", "file_size", "mime_type"):
            if body.get(key) is not None:
                data[key] = body.get(key)
        _forward_explicit_space_id(data, body)

        result = await _invoke(request, "open_api_request_upload", data)
        if not result.get("upload_url"):
            # local 后端不支持预签名直传：明确让调用方改走 multipart，
            # 而不是回一个空地址让人猜。
            return _error_response(
                501,
                "UPLOAD_MODE_UNSUPPORTED",
                translate(
                    "err.open_api.upload_mode_unsupported",
                    fallback="当前部署未启用对象存储直传，请改用 multipart 上传",
                ),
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
            return _json_error(
                request,
                translate(
                    "err.open_api.multipart_required",
                    fallback="请求必须是 multipart/form-data",
                ),
            )

        upload = form.get("file")
        if not isinstance(upload, UploadFile):
            return _json_error(
                request,
                translate(
                    "err.open_api.file_field_required",
                    fallback="缺少文件字段 file",
                ),
            )
        knowledge_base_id = str(form.get("knowledge_base_id") or "").strip()
        if not knowledge_base_id:
            return _json_error(
                request,
                translate(
                    "err.open_api.kb_id_required",
                    fallback="缺少 knowledge_base_id",
                ),
            )

        file_name = upload.filename or "unnamed"
        mime_type = form.get("mime_type") or upload.content_type
        staged = await _stage_upload(upload, file_name, mime_type)
        if staged is None:
            return _json_error(
                request,
                translate(
                    "err.open_api.empty_file",
                    fallback="上传文件不能为空",
                ),
            )
        if staged["file_size"] > _MAX_UPLOAD_BYTES:
            await discard_staging(
                staged["staging_key"], storage=get_object_storage(),
            )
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
        _forward_explicit_space_id(data, form)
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
            await discard_staging(
                staged_key, storage=get_object_storage(),
            )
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
        _forward_explicit_space_id(data, query)
        result = await _invoke(request, "open_api_list_knowledge_bases", data)
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


async def _read_json_object(request: Request) -> dict[str, Any] | None:
    """读取 JSON 对象请求体；非法 JSON 或非对象返回 ``None``（由调用方回 400）。"""
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - 非 JSON 属于调用方错误
        return None
    return body if isinstance(body, dict) else None


def _inject_intent_token(
    data: dict[str, Any],
    request: Request,
    body_token: Any = None,
) -> None:
    """注入意图令牌：显式请求体值优先，其次 ``X-Intent-Token`` 头，均不覆盖已有值。

    能力层 ``CapabilityRequest`` 不携带请求头，令牌必须随 ``data`` 下传；
    令牌原文不写日志。``intent_payload_hash`` 忽略顶层 ``intent_token``，
    因此注入不改变载荷哈希语义。
    """
    if body_token and not data.get("intent_token"):
        data["intent_token"] = body_token
    header_token = request.headers.get(INTENT_HEADER_NAME)
    if header_token and not data.get("intent_token"):
        data["intent_token"] = header_token


@router.post(ARCHIVE_DOCUMENT_PATH, summary="开放 API 归档文档")
async def open_api_archive_document(
    request: Request, service_id: str, document_id: str
):
    try:
        await _enforce_rate_limit(request)
        body = await _read_json_object(request)
        if body is None:
            return _json_error(
                request,
                translate(
                    "err.open_api.json_object_required",
                    fallback="请求体必须是 JSON 对象",
                ),
            )
        data: dict[str, Any] = {
            "service_id": service_id,
            "document_id": document_id,
        }
        if body.get("knowledge_base_id") is not None:
            data["knowledge_base_id"] = body.get("knowledge_base_id")
        _forward_explicit_space_id(data, body)
        _inject_intent_token(data, request, body.get("intent_token"))
        result = await _invoke(request, "open_api_archive_document", data)
        return JSONResponse(status_code=200, content=result)
    except _OpenApiError as exc:
        return _error_for(exc, request)


@router.post(RESTORE_DOCUMENT_PATH, summary="开放 API 恢复已归档文档")
async def open_api_restore_document(
    request: Request, service_id: str, document_id: str
):
    try:
        await _enforce_rate_limit(request)
        body = await _read_json_object(request)
        if body is None:
            return _json_error(
                request,
                translate(
                    "err.open_api.json_object_required",
                    fallback="请求体必须是 JSON 对象",
                ),
            )
        data: dict[str, Any] = {
            "service_id": service_id,
            "document_id": document_id,
        }
        if body.get("knowledge_base_id") is not None:
            data["knowledge_base_id"] = body.get("knowledge_base_id")
        _forward_explicit_space_id(data, body)
        idempotency_key = request.headers.get("Idempotency-Key")
        if idempotency_key:
            data["idempotency_key"] = idempotency_key
        _inject_intent_token(data, request, body.get("intent_token"))
        result = await _invoke(request, "open_api_restore_document", data)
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
        return _error_for(exc, request)


# ---------------------------------------------------------------------------
# 扩展端点（表驱动；业务校验与授权都在能力层完成）
# ---------------------------------------------------------------------------
_PATH_PARAM_RE = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _json_object_error(request: Request) -> JSONResponse:
    return _json_error(
        request,
        translate(
            "err.open_api.json_object_required",
            fallback="请求体必须是 JSON 对象",
        ),
    )


def _make_route_handler(action: str, method: str, path: str):
    path_params = tuple(_PATH_PARAM_RE.findall(path))

    async def _handler(request: Request):
        try:
            await _enforce_rate_limit(request)
            data: dict[str, Any] = {}
            if method == "GET":
                for name in path_params:
                    data[name] = request.path_params.get(name)
                for key, value in request.query_params.items():
                    data.setdefault(key, value)
                _inject_intent_token(data, request)
            else:
                body_optional = method == "DELETE" or action in (
                    "open_api_toggle_search_feedback_adopted",
                    "open_api_toggle_answer_feedback_adopted",
                    "open_api_publish_data_asset",
                    "open_api_archive_data_asset",
                )
                raw_body = await request.body() if body_optional else b""
                if body_optional and not raw_body.strip():
                    body = {}
                else:
                    body = await _read_json_object(request)
                    if body is None:
                        return _json_object_error(request)
                data.update(body)
                # 路径参数是资源的权威定位，不允许 body 覆盖。
                for name in path_params:
                    data[name] = request.path_params.get(name)
                idempotency_key = request.headers.get("Idempotency-Key")
                if idempotency_key and not data.get("idempotency_key"):
                    data["idempotency_key"] = idempotency_key
                _inject_intent_token(data, request)

            result = await _invoke(request, action, data)
            if runtime_action_spec(action).async_operation:
                operation_id = result.get("operation_id") or ""
                return JSONResponse(
                    status_code=202,
                    content=result,
                    headers={
                        "Operation-Location": with_prefix(
                            f"/operations/{operation_id}"
                        ),
                        "Retry-After": "5",
                    },
                )
            return JSONResponse(status_code=200, content=result)
        except _OpenApiError as exc:
            return _error_for(exc, request)

    _handler.__name__ = f"open_api_route_{action}"
    return _handler


_EXTENDED_ROUTES: tuple[tuple[str, str, str], ...] = (
    ("open_api_list_documents", "GET", LIST_DOCUMENTS_PATH),
    ("open_api_list_compile_assets", "GET", COMPILE_ASSETS_PATH),
    ("open_api_get_compile_asset", "GET", COMPILE_ASSET_DETAIL_PATH),
    ("open_api_list_data_assets", "GET", DATA_ASSETS_PATH),
    ("open_api_get_data_asset", "GET", DATA_ASSET_DETAIL_PATH),
    ("open_api_get_data_asset_columns", "GET", DATA_ASSET_COLUMNS_PATH),
    ("open_api_get_data_asset_lineage", "GET", DATA_ASSET_LINEAGE_PATH),
    ("open_api_get_data_asset_profile", "GET", DATA_ASSET_PROFILE_PATH),
    ("open_api_manage_data_asset", "POST", DATA_ASSET_MANAGE_PATH),
    ("open_api_delete_data_asset", "DELETE", DATA_ASSET_DELETE_PATH),
    ("open_api_publish_data_asset", "POST", DATA_ASSET_PUBLISH_PATH),
    ("open_api_archive_data_asset", "POST", DATA_ASSET_ARCHIVE_PATH),
    ("open_api_list_search_feedback", "GET", TRACKING_SEARCH_FEEDBACK_PATH),
    ("open_api_get_search_feedback_stats", "GET", TRACKING_SEARCH_FEEDBACK_STATS_PATH),
    ("open_api_toggle_search_feedback_adopted", "POST", TRACKING_SEARCH_FEEDBACK_ADOPT_PATH),
    ("open_api_delete_search_feedback", "DELETE", TRACKING_SEARCH_FEEDBACK_DETAIL_PATH),
    ("open_api_list_answer_feedback", "GET", TRACKING_ANSWER_FEEDBACK_PATH),
    ("open_api_get_answer_feedback_stats", "GET", TRACKING_ANSWER_FEEDBACK_STATS_PATH),
    ("open_api_toggle_answer_feedback_adopted", "POST", TRACKING_ANSWER_FEEDBACK_ADOPT_PATH),
    ("open_api_delete_answer_feedback", "DELETE", TRACKING_ANSWER_FEEDBACK_DETAIL_PATH),
    ("open_api_get_document", "GET", DOCUMENT_DETAIL_PATH),
    ("open_api_parse_document", "POST", PARSE_DOCUMENT_PATH),
    ("open_api_get_document_result", "GET", DOCUMENT_RESULT_PATH),
    ("open_api_manage_knowledge_base", "POST", MANAGE_KNOWLEDGE_BASE_PATH),
    ("open_api_read_ontology", "GET", ONTOLOGY_PATH),
    ("open_api_manage_ontology_model", "POST", ONTOLOGY_MODEL_PATH),
    ("open_api_manage_ontology_instance", "POST", ONTOLOGY_INSTANCES_PATH),
    ("open_api_ontology_reasoning", "POST", ONTOLOGY_REASONING_PATH),
    ("open_api_execute_ontology_action", "POST", ONTOLOGY_ACTION_EXECUTE_PATH),
    ("open_api_list_data_sources", "GET", DATA_SOURCES_PATH),
    ("open_api_manage_data_source", "POST", MANAGE_DATA_SOURCE_PATH),
    ("open_api_sync_data_source", "POST", DATA_SOURCE_SYNC_PATH),
    ("open_api_get_service", "GET", SERVICE_DETAIL_PATH),
    ("open_api_manage_service", "POST", MANAGE_SERVICE_PATH),
    ("open_api_ask_data", "POST", ASK_DATA_PATH),
    ("open_api_compile_knowledge", "POST", COMPILE_KNOWLEDGE_PATH),
    ("open_api_task_read", "GET", TASK_READ_PATH),
    ("open_api_task_execute", "POST", TASK_EXECUTE_PATH),
    ("open_api_issue_intent", "POST", INTENTS_PATH),
)

for _action, _method, _path in _EXTENDED_ROUTES:
    router.add_api_route(
        _path,
        _make_route_handler(_action, _method, _path),
        methods=[_method],
        summary=f"开放 API {_action}",
    )


__all__ = ["router"]
