"""开放 API 运行时（``/open/v1``）的四个动作。

这一层只做**授权收敛 + 资源实时校验 + 复用既有业务服务**：

* 授权摘要来自 Sidecar 构造的 ``context["open_api_grants"]``（不是客户端可写
  body，也不在请求时回查 Key 表）；
* 服务 / 知识库的存在性、租户、软删、停用状态**实时查库**，不信任授权表快照
  （授权表只回答「授过没有」，不回答「资源现在还能不能用」）；
* 检索复用 ``SearchService``、入库复用 ``DocumentService``、operation 表由
  ``OpenApiOperationRepository`` 读写（KB 镜像不含 platform 代码，见该仓储注释）。

安全口径：

* 未授权的服务 / 知识库 / operation 一律 ``RESOURCE_NOT_FOUND``（不泄露存在性）；
* 有授权但档位不够（``view`` 调检索、只读库写入）→ ``SCOPE_DENIED``；
* 机器身份密级 fail closed：取租户默认等级（= 最低启用等级），KB 内最高生效
  等级超出即拒绝；显式请求的 KB 超密级直接拒绝，默认范围则静默剔除。
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    JonexException,
    PermissionDeniedError,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_errors import map_internal_code
from jonex_core.common.object_storage import (
    build_object_key,
    build_staging_key,
    get_object_storage,
)
from jonex_core.common.tenant import require_tenant
from jonex_core.security import classification_access as policy

from ..models import DocStatus, KnowledgeInfo, ServiceKnowledgeBase
from ..repository.document_repository import KnowledgeDocumentRepository
from ..repository.open_api_operation_repository import (
    OpenApiOperation,
    OpenApiOperationRepository,
)
from .service_availability import require_service_searchable

logger = logging.getLogger(__name__)

CONTEXT_SOURCE = "open_api"

#: 对外 operation 状态（与内部 task 状态映射，见 `_map_document_status`）。
OP_PENDING = OpenApiOperation.STATUS_PENDING
OP_RUNNING = OpenApiOperation.STATUS_RUNNING
OP_SUCCEEDED = OpenApiOperation.STATUS_SUCCEEDED
OP_FAILED = OpenApiOperation.STATUS_FAILED
OP_CANCELLED = OpenApiOperation.STATUS_CANCELLED
_TERMINAL_STATUSES = frozenset({OP_SUCCEEDED, OP_FAILED, OP_CANCELLED})

#: operation 保留 30 天（对外契约）。
OPERATION_TTL_DAYS = 30

#: ``Idempotency-Key`` 重放窗口：24 小时内同键同载荷回原结果。
IDEMPOTENCY_TTL = timedelta(hours=24)

#: 暂存对象允许的最大字节数，同时也是预签名直传的单文件上限。
#: 字节不经网关，上限只受对象存储单次上传能力约束（COS/S3 预签名 PUT 均为
#: 5 GB），默认取 1 GiB。multipart 入口的 50 MiB 上限由网关侧
#: ``OPEN_API_MAX_UPLOAD_BYTES`` 单独执行，两者互不覆盖。
_MAX_PRESIGNED_BYTES = int(
    os.getenv("OPEN_API_MAX_PRESIGNED_BYTES", str(1024 * 1024 * 1024))
)

#: 预签名 URL 有效期（秒）。行业共识是分钟级：签名 URL 本身就是 bearer 凭证。
_PRESIGN_EXPIRES_SECONDS = 300


def _public_kb(row: KnowledgeInfo) -> dict[str, Any]:
    """公共知识库字段（不要把内部配置/凭据带出去；时间统一 ISO）。"""
    return {
        "id": row.id,
        "name": row.name,
        "description": row.description,
        "space_id": row.space_id,
        "kb_type": row.kb_type,
        "document_count": row.document_count,
        "status": row.status,
        "created_at": _iso(row.created_at),
    }


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


#: 对外错误文案表：``error.code`` → (i18n 键, 兜底文案)。
#:
#: ``open_api_operations.error_message`` 存的是内部排障原文（可能含对象存储
#: 路径、上游 requestId），**绝不能**回传给外部调用方；出口一律按稳定错误码
#: 取这里的固定文案。
_PUBLIC_ERROR_MESSAGES: dict[str, tuple[str, str]] = {
    "UPSTREAM_ERROR": ("err.open_api.document_failed", "文档处理失败"),
    "RESOURCE_NOT_FOUND": ("err.open_api.document_missing", "文档已不存在"),
    "INVALID_ARGUMENT": ("err.open_api.submit_invalid", "文档参数不合法"),
    "DUPLICATE_REQUEST": (
        "err.open_api.duplicate_content",
        "同一知识库中已存在内容完全相同的文档",
    ),
    "SCOPE_DENIED": ("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
    "PAYLOAD_TOO_LARGE": ("err.open_api.payload_too_large", "文件超过开放接口大小上限"),
}

#: 检索服务无命中时的内部兜底文案标记；命中即视为「没有答案」，不下发。
_INTERNAL_ANSWER_MARKERS = ("[no-context]",)


def _public_error_message(code: str) -> str:
    key, fallback = _PUBLIC_ERROR_MESSAGES.get(
        code, ("err.open_api.document_failed", "文档处理失败")
    )
    return translate(key, fallback=fallback)


def _is_internal_fallback_answer(answer: str) -> bool:
    return any(marker in answer for marker in _INTERNAL_ANSWER_MARKERS)


# ---------------------------------------------------------------------------
# context / 授权摘要
# ---------------------------------------------------------------------------
def _require_context(request: CapabilityRequest) -> dict[str, Any]:
    """取出 Sidecar 构造的开放 API 上下文；缺失即拒绝（fail closed）。

    Sidecar 的 ``_assert_open_api_dispatch`` 已经保证「只有开放 Key 能调这四个
    动作」，这里再校验一次上下文来源，防的是绕过 Sidecar 的直连（例如本地调试
    直接 POST 能力 ``/invoke``）。
    """
    context = request.context or {}
    if context.get("source") != CONTEXT_SOURCE:
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    if not context.get("open_api_key_id"):
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    return context


def _grants(context: dict[str, Any]) -> dict[str, Any]:
    grants = context.get("open_api_grants")
    return grants if isinstance(grants, dict) else {}


def _service_level(grants: dict[str, Any], service_id: str) -> Optional[str]:
    services = grants.get("services")
    if not isinstance(services, dict):
        return None
    level = services.get(service_id)
    return str(level) if level else None


def _kb_grant(
    grants: dict[str, Any], service_id: str, kb_id: str
) -> Optional[dict[str, Any]]:
    by_service = grants.get("knowledge_bases")
    if not isinstance(by_service, dict):
        return None
    mapping = by_service.get(service_id)
    if not isinstance(mapping, dict):
        return None
    grant = mapping.get(kb_id)
    return grant if isinstance(grant, dict) else None


def _granted_kb_ids(grants: dict[str, Any], service_id: str) -> list[str]:
    by_service = grants.get("knowledge_bases")
    if not isinstance(by_service, dict):
        return []
    mapping = by_service.get(service_id)
    return list(mapping) if isinstance(mapping, dict) else []


def _require_service_grant(
    grants: dict[str, Any], service_id: str, *, level: str = "call"
) -> None:
    """服务授权：没授 → 404（不泄露存在性）；授了但档位不足 → 403。"""
    granted = _service_level(grants, service_id)
    if granted is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.service_not_found", "领域服务不存在")
        )
    if level == "call" and granted != "call":
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
        )


def _require_kb_grant(
    grants: dict[str, Any], service_id: str, kb_id: str, *, write: bool = False
) -> dict[str, Any]:
    grant = _kb_grant(grants, service_id, kb_id)
    if grant is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.kb_not_found", "知识库不存在")
        )
    if write and not grant.get("can_write"):
        raise PermissionDeniedError(
            message=_err("err.open_api.kb_write_denied", "该开放 API Key 无写入权限")
        )
    return grant


# ---------------------------------------------------------------------------
# 资源实时校验 / 密级
# ---------------------------------------------------------------------------
async def _service_space_id(tenant_id: str, service_id: str) -> Optional[str]:
    """服务所属空间（实时）；服务不存在时返回 ``None``（由可用性闸门报错）。"""
    from sqlalchemy import text

    async with get_db_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT space_id FROM knowledge_base.services "
                    "WHERE id = :sid AND tenant_id = :tid AND is_deleted = 0"
                ),
                {"sid": service_id, "tid": tenant_id},
            )
        ).first()
    return row[0] if row and row[0] else None


async def _assert_service_available(tenant_id: str, service_id: str) -> None:
    """服务必须存在/同租户/未删/已发布且未停用；否则 3028 → 外部 503。

    服务可用之后再看**所在空间**：空间被禁用或删除时，服务即使仍标 active
    也不该继续对外提供服务（与「禁用空间不产出业务数据」同口径）。
    """
    await require_service_searchable(tenant_id, service_id)
    space_id = await _service_space_id(tenant_id, service_id)
    if space_id:
        from .space_permission_service import require_space_active

        try:
            await require_space_active(tenant_id, space_id)
        except PermissionDeniedError:
            # 空间停用属于「资源当前不可用」，不是「调用方没权限」：对外必须
            # 表达为 503，否则集成方会误以为是 Key 授权配置问题去改授权。
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.space_disabled", "领域空间已停用"
                )
            )


async def _service_kb_ids(tenant_id: str, service_id: str) -> set[str]:
    """服务当前真实关联的知识库（实时，不看授权表）。"""
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(ServiceKnowledgeBase.kb_id)
                .join(
                    KnowledgeInfo,
                    (ServiceKnowledgeBase.kb_id == KnowledgeInfo.id)
                    & (KnowledgeInfo.is_deleted == 0),
                )
                .where(
                    ServiceKnowledgeBase.service_id == service_id,
                    ServiceKnowledgeBase.tenant_id == tenant_id,
                    ServiceKnowledgeBase.is_deleted == 0,
                )
            )
        ).all()
    return {row[0] for row in rows}


async def _load_kbs(
    tenant_id: str, kb_ids: Iterable[str]
) -> dict[str, KnowledgeInfo]:
    ids = [str(k) for k in kb_ids if k]
    if not ids:
        return {}
    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(KnowledgeInfo).where(
                    KnowledgeInfo.id.in_(ids),
                    KnowledgeInfo.tenant_id == tenant_id,
                    KnowledgeInfo.is_deleted == 0,
                )
            )
        ).scalars().all()
    return {row.id: row for row in rows}


async def _machine_rank(tenant_id: str) -> int:
    """机器身份可读最高等级 = 租户默认（最低启用）等级，fail closed。"""
    async with get_db_session() as session:
        rank = await policy.get_user_max_rank(
            session, tenant_id, None, is_tenant_admin=False,
        )
    return int(rank or 0)


async def _kb_ranks(tenant_id: str, kb_ids: list[str]) -> dict[str, int]:
    if not kb_ids:
        return {}
    async with get_db_session() as session:
        return await policy.kb_max_level_rank(session, tenant_id, kb_ids)


def _filter_by_clearance(
    kb_ids: list[str], ranks: dict[str, int], machine_rank: int
) -> tuple[list[str], list[str]]:
    """返回 ``(allowed, over_ranked)``；rank 0（未分级）恒放行。"""
    allowed: list[str] = []
    over: list[str] = []
    for kb_id in kb_ids:
        if ranks.get(kb_id, 0) > machine_rank:
            over.append(kb_id)
        else:
            allowed.append(kb_id)
    return allowed, over


# ---------------------------------------------------------------------------
# 对外形状
# ---------------------------------------------------------------------------
def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _public_operation(op: OpenApiOperation) -> dict[str, Any]:
    error = None
    if op.error_code or op.error_message:
        code = op.error_code or "UPSTREAM_ERROR"
        # 只回固定文案：op.error_message 是内部排障原文，不能透给调用方。
        error = {"code": code, "message": _public_error_message(code)}
    return {
        "operation_id": op.operation_id,
        "service_id": op.service_id,
        "status": op.status,
        "progress": int(op.progress or 0),
        "result": op.result_json,
        "error": error,
        "created_at": _iso(op.created_at),
        "updated_at": _iso(op.updated_at),
        "finished_at": _iso(op.finished_at),
        "expires_at": _iso(op.expires_at),
    }


def _map_document_status(document_status: str) -> str:
    """内部文档状态 → 对外 operation 状态（对外契约的状态映射）。

    ``pending → pending``、``running → running``、``completed → succeeded``、
    ``failed → failed``、``stopped → cancelled``。文档链路里的
    ``parsing / ingesting`` 属运行中，``ready`` 属完成；``archived / deleted /
    deleting`` 视为被取消（不会再产出新结果）。
    """
    if document_status == DocStatus.PENDING.value:
        return OP_PENDING
    if document_status in (DocStatus.PARSING.value, DocStatus.INGESTING.value):
        return OP_RUNNING
    if document_status == DocStatus.READY.value:
        return OP_SUCCEEDED
    if document_status == DocStatus.FAILED.value:
        return OP_FAILED
    return OP_CANCELLED


_PROGRESS = {
    OP_PENDING: 0,
    OP_RUNNING: 50,
    OP_SUCCEEDED: 100,
    OP_FAILED: 100,
    OP_CANCELLED: 100,
}


def _location_key(loc: dict[str, Any]) -> tuple:
    return (
        loc.get("type"),
        loc.get("page_no"),
        loc.get("page_end"),
        loc.get("chunk_index"),
        loc.get("row_start"),
        loc.get("row_end"),
        loc.get("image_idx"),
        loc.get("time_start"),
        loc.get("char_start"),
    )


def _items_from_references(
    references: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """引用（按文档聚合）→ 对外 items（按命中位置展开）。

    开放契约里 ``items[]`` 每条带一个 ``location``，所以按 location 展开比按
    文档聚合更贴近调用方预期；同一条引用内多个位置按原顺序保留。
    """
    items: list[dict[str, Any]] = []
    seen: set[tuple] = set()
    for ref in references or []:
        if not isinstance(ref, dict):
            continue
        locations = ref.get("locations") or []
        if not locations:
            locations = [{"type": "document"}]
        for loc in locations:
            key = (ref.get("doc_id"), _location_key(loc))
            if key in seen:
                continue
            seen.add(key)
            score = loc.get("score")
            items.append({
                "doc_id": ref.get("doc_id"),
                "kb_id": ref.get("kb_id"),
                "file_name": ref.get("file_name"),
                "media_type": ref.get("media_type"),
                "content": loc.get("text") or "",
                "score": score if score is not None else ref.get("score"),
                "location": loc,
                "raw_url": ref.get("raw_url"),
            })
    items.sort(key=lambda it: (it["score"] is None, -(it["score"] or 0.0)))
    return items


def _require_staging_key(value: Any, tenant_id: str) -> str:
    """校验暂存对象键的来源，只接受两种前缀。

    - ``{prefix}/staging/``：multipart 入口，网关不知道租户，用全局暂存前缀
    - ``{prefix}/kb/{本租户}/_staging/``：预签名入口，租户内暂存（STS 临时密钥
      的 policy 只覆盖租户前缀，写不到全局暂存区）

    能力层随后会把对象复制到规范键位，若不限定前缀，调用方就能借 ``storage_key``
    让平台去「复制」任意已有对象（跨租户越权读取的变体）。前缀校验是这条链路唯一
    可用的来源证明，因此租户内前缀还要逐字比对租户段。
    """
    if not isinstance(value, str) or not value:
        raise InvalidParameterError(
            message=_err("err.open_api.content_required", "缺少暂存文件 staging_key")
        )
    prefix = os.getenv("COS_KEY_PREFIX", "jonex").strip("/")
    global_prefix = f"{prefix}/staging/"
    tenant_prefix = f"{prefix}/kb/{tenant_id}/_staging/"
    if ".." in value:
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_staging_key", "staging_key 不合法")
        )
    if value.startswith(global_prefix) or value.startswith(tenant_prefix):
        return value
    raise InvalidParameterError(
        message=_err("err.open_api.invalid_staging_key", "staging_key 不合法")
    )


async def _discard_staging(staging_key: str) -> None:
    """尽力删除暂存对象；失败只告警 —— 孤儿由对象存储生命周期规则兜底。"""
    try:
        await get_object_storage().delete(staging_key)
    except Exception as exc:  # noqa: BLE001 - 清理失败不能影响对外响应
        logger.warning("删除暂存对象失败 key=%s: %s", staging_key, exc)


def _request_hash(
    *, service_id: str, kb_id: str, file_name: str,
    mime_type: Optional[str], content_sha256: str,
) -> str:
    payload = {
        "service_id": service_id,
        "knowledge_base_id": kb_id,
        "file_name": file_name,
        "mime_type": mime_type or "",
        "content_sha256": content_sha256,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, parsed))


def _cursor_encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")


def _cursor_decode(value: str) -> str:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(padded.encode()).decode()
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise InvalidParameterError(
            message=_err("err.open_api.invalid_cursor", "cursor 无效")
        )


# ---------------------------------------------------------------------------
# 四个动作
# ---------------------------------------------------------------------------
class OpenApiService:
    """开放 API 运行时动作。"""

    async def search(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        service_id = str(data.get("service_id") or "").strip()
        query = str(data.get("query") or "").strip()
        if not service_id or not query:
            raise InvalidParameterError(
                message=_err("err.open_api.search_args", "缺少 service_id 或 query")
            )
        if len(query) > 2000:
            raise InvalidParameterError(
                message=_err("err.open_api.query_too_long", "query 超过 2000 字符")
            )

        _require_service_grant(grants, service_id, level="call")
        await _assert_service_available(tenant_id, service_id)

        top_k = _clamp_int(data.get("top_k"), default=10, low=1, high=50)
        with_answer = data.get("with_answer") is True

        granted = _granted_kb_ids(grants, service_id)
        explicit = data.get("knowledge_base_ids")
        if explicit is not None and not isinstance(explicit, list):
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.kb_ids_not_array", "knowledge_base_ids 必须是数组"
                )
            )
        if explicit:
            kb_ids = [str(k).strip() for k in explicit if str(k).strip()]
            missing_grant = [k for k in kb_ids if k not in set(granted)]
            if missing_grant:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
        else:
            kb_ids = granted

        real_ids = await _service_kb_ids(tenant_id, service_id)
        if explicit:
            missing_real = [k for k in kb_ids if k not in real_ids]
            if missing_real:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.kb_not_found", "知识库不存在")
                )
        else:
            kb_ids = [k for k in kb_ids if k in real_ids]

        kb_ids = list(dict.fromkeys(kb_ids))
        if not kb_ids:
            return {
                "service_id": service_id,
                "query": query,
                "items": [],
                "total": 0,
                "kb_count": 0,
            }

        machine_rank = await _machine_rank(tenant_id)
        ranks = await _kb_ranks(tenant_id, kb_ids)
        allowed, over = _filter_by_clearance(kb_ids, ranks, machine_rank)
        if explicit and over:
            raise PermissionDeniedError(
                message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
            )
        kb_ids = allowed
        if not kb_ids:
            return {
                "service_id": service_id,
                "query": query,
                "items": [],
                "total": 0,
                "kb_count": 0,
                "answer": "" if with_answer else None,
            }

        from .search_service import SearchService

        search = SearchService()

        async def _search_kb(kb_id: str) -> Optional[dict]:
            try:
                return await search.search(
                    tenant_id,
                    "open_api",
                    {
                        "knowledge_base_id": kb_id,
                        "query": query,
                        "mode": "hybrid",
                        "top_k": top_k,
                        "save_history": False,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 单库失败降级，不拖垮整次检索
                logger.warning(
                    "开放 API 检索：KB %s 失败（service=%s）: %s",
                    kb_id, service_id, exc,
                )
                return None

        results = await _gather([_search_kb(k) for k in kb_ids])
        successes = [r for r in results if isinstance(r, dict)]
        if not successes:
            raise ServiceUnavailableError(
                message=_err("err.open_api.search_all_failed", "检索服务暂时不可用")
            )

        references = SearchService._merge_references(
            *[r.get("references") or [] for r in successes]
        )
        items = _items_from_references(references)[:top_k]
        payload: dict[str, Any] = {
            "service_id": service_id,
            "query": query,
            "items": items,
            "total": len(items),
            "kb_count": len(kb_ids),
        }
        if len(successes) < len(kb_ids):
            payload["degraded"] = True
        if with_answer:
            # 检索服务无命中时会返回内部兜底串（含 ``[no-context]`` 标记），
            # 不能原样透给外部调用方；过滤后无答案就是空串。
            answers = [
                str(answer)
                for answer in (r.get("answer") for r in successes)
                if answer and not _is_internal_fallback_answer(str(answer))
            ]
            payload["answer"] = "\n\n".join(answers)
        return payload

    async def _require_document_write_scope(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> tuple[str, str, str, str]:
        """文档写入两条入口（multipart 提交 / 申请预签名）共用的授权与资源校验。

        返回 ``(tenant_id, key_id, service_id, kb_id, file_name)`` 的前四项之外，
        调用方仍需自行校验文件名字段。授权口径刻意逐字一致：申请上传地址也要求
        「服务 call 授权 + 该 KB 写入授权」，否则调用方能骗到一张写别家 KB 的 URL。
        """
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        key_id = str(context["open_api_key_id"])
        service_id = str(data.get("service_id") or "").strip()
        kb_id = str(data.get("knowledge_base_id") or "").strip()
        file_name = str(data.get("file_name") or "").strip()
        if not service_id or not kb_id or not file_name:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.submit_args",
                    "缺少 service_id、knowledge_base_id 或 file_name",
                )
            )
        if len(file_name) > 512:
            raise InvalidParameterError(
                message=_err("err.open_api.file_name_too_long", "file_name 超过 512 字符")
            )

        _require_service_grant(grants, service_id, level="call")
        _require_kb_grant(grants, service_id, kb_id, write=True)
        await _assert_service_available(tenant_id, service_id)

        real_ids = await _service_kb_ids(tenant_id, service_id)
        if kb_id not in real_ids:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        kbs = await _load_kbs(tenant_id, [kb_id])
        if kb_id not in kbs:
            raise ResourceNotFoundError(
                message=_err("err.open_api.kb_not_found", "知识库不存在")
            )
        machine_rank = await _machine_rank(tenant_id)
        ranks = await _kb_ranks(tenant_id, [kb_id])
        if ranks.get(kb_id, 0) > machine_rank:
            raise PermissionDeniedError(
                message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作")
            )
        return tenant_id, key_id, service_id, kb_id, file_name

    async def request_upload(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        """申请预签名上传地址：字节由调用方直接写对象存储，不过网关。

        key 落暂存前缀（不含租户信息），确认时再由 :meth:`submit_document`
        复制到规范键位 —— 与 multipart 入口共用同一条转正链路。
        """
        tenant_id, _key_id, _service_id, _kb_id, file_name = (
            await self._require_document_write_scope(request, data)
        )
        raw_size = data.get("file_size")
        try:
            file_size = int(raw_size)
        except (TypeError, ValueError):
            raise InvalidParameterError(
                message=_err("err.open_api.file_size_required", "缺少合法的 file_size")
            )
        if file_size <= 0:
            raise InvalidParameterError(
                message=_err("err.open_api.file_size_required", "file_size 必须大于 0")
            )
        if file_size > _MAX_PRESIGNED_BYTES:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.payload_too_large", "文件超过开放接口大小上限"
                )
            )
        mime_type = str(data.get("mime_type") or "").strip() or None
        if mime_type and len(mime_type) > 128:
            raise InvalidParameterError(
                message=_err("err.open_api.mime_type_too_long", "mime_type 超过 128 字符")
            )

        upload_id = uuid4().hex
        # 租户内暂存：STS 临时密钥的 policy 只覆盖 {prefix}/kb/{tenant}/*，
        # 写到全局 staging/ 会被 COS 403。
        staging_key = build_staging_key(upload_id, file_name, tenant_id)
        # 把 Content-Length 纳入签名：客户端必须上传这个精确字节数，签名 URL 因此
        # 不能被拿去传一个任意大的文件（local 后端返回空串，由网关转成明确报错）。
        upload_url = await get_object_storage().presigned_put_url(
            staging_key,
            tenant_id=tenant_id,
            expires=_PRESIGN_EXPIRES_SECONDS,
            content_length=file_size,
        )
        headers = {"Content-Length": str(file_size)}
        if mime_type:
            headers["Content-Type"] = mime_type
        return {
            "upload_id": upload_id,
            "storage_key": staging_key,
            "upload_url": upload_url,
            "expires_in": _PRESIGN_EXPIRES_SECONDS,
            "headers": headers,
            "file_size": file_size,
        }

    async def submit_document(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id, key_id, service_id, kb_id, file_name = (
            await self._require_document_write_scope(request, data)
        )

        staging_key = _require_staging_key(data.get("staging_key"), tenant_id)
        mime_type = str(data.get("mime_type") or "").strip() or None
        if mime_type and len(mime_type) > 128:
            raise InvalidParameterError(
                message=_err("err.open_api.mime_type_too_long", "mime_type 超过 128 字符")
            )
        idempotency_key = str(data.get("idempotency_key") or "").strip() or None
        if idempotency_key and len(idempotency_key) > 128:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.idempotency_key_too_long", "Idempotency-Key 超过 128 字符"
                )
            )
        content_sha256 = str(data.get("content_sha256") or "").strip().lower()
        if len(content_sha256) != 64 or any(
            c not in "0123456789abcdef" for c in content_sha256
        ):
            raise InvalidParameterError(
                message=_err("err.open_api.content_hash_required", "缺少 content_sha256")
            )
        req_hash = _request_hash(
            service_id=service_id, kb_id=kb_id, file_name=file_name,
            mime_type=mime_type, content_sha256=content_sha256,
        )

        if idempotency_key:
            existing = await self._resolve_idempotent(
                tenant_id, key_id, idempotency_key, req_hash,
            )
            if existing is not None:
                # 重放不落库，但网关这次仍然写了一份新的暂存对象：必须顺手删掉，
                # 否则每次重放都留一个孤儿等生命周期规则兜底。
                await _discard_staging(staging_key)
                return _public_operation(existing)

        op_id = uuid4().hex
        expires_at = datetime.now(timezone.utc) + timedelta(days=OPERATION_TTL_DAYS)
        # try 必须包住 `async with`：IntegrityError 之后事务已失效，若在上下文
        # 内部吞掉异常，退出时 commit 会再抛 PendingRollbackError。
        try:
            async with get_db_session() as session:
                await OpenApiOperationRepository(session).create(
                    operation_id=op_id,
                    tenant_id=tenant_id,
                    service_id=service_id,
                    key_id=key_id,
                    idempotency_key=idempotency_key,
                    request_hash=req_hash,
                    status=OP_PENDING,
                    progress=0,
                    expires_at=expires_at,
                )
        except IntegrityError:
            # 并发下同键同载荷：唯一索引兜底，回读已存在的那条。
            existing = await self._resolve_idempotent(
                tenant_id, key_id, idempotency_key or "", req_hash,
            )
            if existing is not None:
                await _discard_staging(staging_key)
                return _public_operation(existing)
            # 只可能是「过期键刚被释放」：再试一次；仍冲突就按并发重复拒掉。
            try:
                async with get_db_session() as retry_session:
                    await OpenApiOperationRepository(retry_session).create(
                        operation_id=op_id,
                        tenant_id=tenant_id,
                        service_id=service_id,
                        key_id=key_id,
                        idempotency_key=idempotency_key,
                        request_hash=req_hash,
                        status=OP_PENDING,
                        progress=0,
                        expires_at=expires_at,
                    )
            except IntegrityError:
                raise ResourceConflictError(
                    message=_err(
                        "err.open_api.idempotency_conflict",
                        "同一 Idempotency-Key 已用于不同的请求载荷",
                    )
                )

        doc_id = uuid4().hex
        storage_backend = (
            os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local"
        ).strip().lower()
        storage_key = build_object_key(tenant_id, kb_id, doc_id, file_name)
        copied = False

        try:
            storage = get_object_storage()
            # 先按存储元数据复核真实字节数：网关的声明不可全信，且此时还没复制，
            # 超限可直接拒掉，不会留下规范键位上的大对象。
            file_size = await storage.head_object_size(staging_key)
            if file_size is None:
                raise ServiceUnavailableError(
                    message=_err(
                        "err.open_api.staging_missing", "暂存文件不存在或已被清理"
                    )
                )
            # 暂存对象可能来自 multipart（网关已按 50 MiB 挡过）或预签名直传，
            # 这里按两者中更宽的那个兜底，真正的上限判定各自入口已做过。
            if file_size > _MAX_PRESIGNED_BYTES:
                raise InvalidParameterError(
                    message=_err(
                        "err.open_api.payload_too_large", "文件超过开放接口大小上限"
                    )
                )
            # 暂存 → 规范键位：对象存储内部复制，字节不经本进程搬运。
            await storage.copy_object(staging_key, storage_key)
            copied = True
            await storage.delete(staging_key)
            from .document_service import DocumentService

            doc = await DocumentService().upload_document(
                tenant_id,
                {
                    "knowledge_base_id": kb_id,
                    "doc_id": doc_id,
                    "file_name": file_name,
                    "file_size": file_size,
                    "mime_type": mime_type,
                    "storage_key": storage_key,
                    "storage_backend": storage_backend,
                    "file_path": storage_key,
                },
                user_id=None,
                username="open_api",
                ip=request.ip,
            )
        except Exception as exc:  # noqa: BLE001 - 失败要落 operation 再上抛
            logger.exception("开放 API 提交文档失败: op=%s doc=%s", op_id, doc_id)
            if not copied:
                # 还没复制就失败：暂存对象没人会再碰，当场清掉。
                await _discard_staging(staging_key)
            # 失败原因只落库供排障；对外文案由 _public_error_message 按错误码生成。
            # 业务错误走统一映射表，不在这里粗分类：硬编码 INVALID_ARGUMENT 会让
            # 同一次失败在同步响应（原样上抛，按码表得 DUPLICATE_REQUEST/409）与
            # operation 记录里出现两种说法。
            if isinstance(exc, JonexException) and 400 <= exc.status_code < 500:
                error_code = map_internal_code(
                    exc.code, http_status=exc.status_code
                )[0]
            else:
                error_code = "UPSTREAM_ERROR"
            await self._mark_operation(
                op_id,
                status=OP_FAILED,
                progress=100,
                error_code=error_code,
                error_message=str(exc)[:2000],
                finished=True,
            )
            # 受理没成功就必须释放幂等键：否则同键重放只会拿到这条 failed，
            # 调用方无法用原键重试（失败记录本身保留，供审计与排障）。
            await self._clear_idempotency_key(op_id)
            if isinstance(exc, JonexException):
                # 业务异常自带 4xx/5xx 语义，原样上抛由能力层映射。
                raise
            # 存储 / 数据库 / 网络等未知故障属于瞬时失败，对外统一 503。
            raise ServiceUnavailableError(
                message=_err(
                    "err.open_api.submit_unavailable", "文档提交暂时失败，请稍后重试"
                ),
                cause=exc,
            )

        status = _map_document_status(str(doc.get("status") or ""))
        result = {
            "document_id": doc.get("id") or doc_id,
            "file_name": doc.get("file_name") or file_name,
            "status": doc.get("status"),
        }
        await self._mark_operation(
            op_id,
            status=status,
            progress=_PROGRESS.get(status, 0),
            result_json=result if status != OP_PENDING else None,
            internal_task_id=doc.get("rag_task_id") or doc.get("id") or doc_id,
            document_id=doc.get("id") or doc_id,
            finished=status in _TERMINAL_STATUSES,
        )
        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(op_id, tenant_id)
        if op is None:  # pragma: no cover - 同事务刚写入，正常不会发生
            raise ServiceUnavailableError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        return _public_operation(op)

    async def get_operation(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        key_id = str(context["open_api_key_id"])
        operation_id = str(data.get("operation_id") or "").strip()
        if not operation_id:
            raise InvalidParameterError(
                message=_err("err.open_api.operation_args", "缺少 operation_id")
            )

        async with get_db_session() as session:
            op = await OpenApiOperationRepository(session).get(
                operation_id, tenant_id,
            )
        if op is None or op.key_id != key_id:
            # 跨租户 / 别人的 operation / 不存在，统一 404，不泄露存在性。
            raise ResourceNotFoundError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )
        now = datetime.now(timezone.utc)
        expires = op.expires_at
        if expires is not None:
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            if expires < now:
                raise ResourceNotFoundError(
                    message=_err("err.open_api.operation_not_found", "任务不存在")
                )
        # 授权被撤销后不再能看到该服务下的任务（与资源实时校验同口径）。
        # 但**不**在这里判服务可用性：任务查询是提交方查看自己 task 状态的唯一
        # 通道，服务临时停用/重建时把它一并 503 掉，等于让在途结果永远读不到。
        if _service_level(grants, op.service_id) is None:
            raise ResourceNotFoundError(
                message=_err("err.open_api.operation_not_found", "任务不存在")
            )

        if op.status not in _TERMINAL_STATUSES and op.document_id:
            await self._refresh_from_document(op)
            async with get_db_session() as session:
                refreshed = await OpenApiOperationRepository(session).get(
                    operation_id, tenant_id,
                )
            if refreshed is not None:
                op = refreshed
        return _public_operation(op)

    async def list_knowledge_bases(
        self, request: CapabilityRequest, data: dict[str, Any]
    ) -> dict[str, Any]:
        tenant_id = require_tenant(request.tenant_id)
        context = _require_context(request)
        grants = _grants(context)
        service_id = str(data.get("service_id") or "").strip()
        if not service_id:
            raise InvalidParameterError(
                message=_err("err.open_api.service_required", "缺少 service_id")
            )

        # 列表只要求「有这个服务的授权」，view 档也允许。
        _require_service_grant(grants, service_id, level="view")
        await _assert_service_available(tenant_id, service_id)

        real_ids = await _service_kb_ids(tenant_id, service_id)
        granted = [k for k in _granted_kb_ids(grants, service_id) if k in real_ids]
        granted = list(dict.fromkeys(granted))
        kbs = await _load_kbs(tenant_id, granted)
        ordered = [kbs[k] for k in sorted(kbs) if k in kbs]

        machine_rank = await _machine_rank(tenant_id)
        ranks = await _kb_ranks(tenant_id, [row.id for row in ordered])
        allowed, _ = _filter_by_clearance(
            [row.id for row in ordered], ranks, machine_rank,
        )
        allowed_set = set(allowed)
        ordered = [row for row in ordered if row.id in allowed_set]

        page_size = _clamp_int(data.get("page_size"), default=20, low=1, high=100)
        cursor = str(data.get("cursor") or "").strip()
        start = 0
        if cursor:
            last_id = _cursor_decode(cursor)
            start = next(
                (i + 1 for i, row in enumerate(ordered) if row.id == last_id),
                len(ordered),
            )

        page = ordered[start:start + page_size]
        has_more = start + page_size < len(ordered)
        return {
            "items": [_public_kb(row) for row in page],
            "next_cursor": _cursor_encode(page[-1].id) if has_more and page else None,
            "total": len(ordered),
        }

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------
    async def _get_idempotent_operation(
        self, tenant_id: str, idempotency_key: str
    ) -> Optional[OpenApiOperation]:
        if not idempotency_key:
            return None
        async with get_db_session() as session:
            return await OpenApiOperationRepository(session).get_by_idempotency_key(
                tenant_id, idempotency_key,
            )

    async def _resolve_idempotent(
        self, tenant_id: str, key_id: str, idempotency_key: str, req_hash: str,
    ) -> Optional[OpenApiOperation]:
        """幂等键解析：可重放 → 返回原 operation；不同载荷 → 409；过期 → 释放。

        * 唯一索引是 ``(tenant_id, idempotency_key)``，**不是按 Key** —— 同租户
          另一个 Key 撞了同一个幂等键时不能把对方的 operation 明细回出去，
          按 ``DUPLICATE_REQUEST`` 拒绝。
        * 重放窗口 24 小时：过期后释放该键，本次按新提交处理。
        """
        if not idempotency_key:
            return None
        existing = await self._get_idempotent_operation(tenant_id, idempotency_key)
        if existing is None:
            return None
        if existing.key_id != key_id:
            raise ResourceConflictError(
                message=_err(
                    "err.open_api.idempotency_conflict",
                    "同一 Idempotency-Key 已用于不同的请求载荷",
                )
            )
        created = existing.created_at
        if created is not None:
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created < datetime.now(timezone.utc) - IDEMPOTENCY_TTL:
                await self._clear_idempotency_key(existing.operation_id)
                return None
        if existing.request_hash == req_hash:
            return existing
        raise ResourceConflictError(
            message=_err(
                "err.open_api.idempotency_conflict",
                "同一 Idempotency-Key 已用于不同的请求载荷",
            )
        )

    async def _clear_idempotency_key(self, operation_id: str) -> None:
        try:
            async with get_db_session() as session:
                await OpenApiOperationRepository(session).clear_idempotency_key(
                    operation_id,
                )
        except Exception:  # noqa: BLE001 - 释放失败最多导致后续按冲突拒绝
            logger.exception("开放 API 释放幂等键失败: %s", operation_id)

    async def _mark_operation(
        self,
        operation_id: str,
        *,
        status: str,
        progress: int,
        result_json: Optional[dict] = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        internal_task_id: Optional[str] = None,
        document_id: Optional[str] = None,
        finished: bool = False,
    ) -> None:
        finished_at = datetime.now(timezone.utc) if finished else None
        try:
            async with get_db_session() as session:
                await OpenApiOperationRepository(session).update_status(
                    operation_id,
                    status,
                    progress=progress,
                    result_json=result_json,
                    error_code=error_code,
                    error_message=error_message,
                    internal_task_id=internal_task_id,
                    document_id=document_id,
                    finished_at=finished_at,
                )
        except Exception:  # noqa: BLE001 - 状态回写在主流程之后，失败只告警
            logger.exception("开放 API operation 状态回写失败: %s", operation_id)

    async def _refresh_from_document(self, op: OpenApiOperation) -> None:
        """从文档行刷新 operation 状态（惰性刷新，不额外起轮询任务）。"""
        tenant_id = require_tenant(op.tenant_id)
        async with get_db_session() as session:
            docs = await KnowledgeDocumentRepository(session).get_by_ids(
                [op.document_id], tenant_id,
            )
        if not docs:
            await self._mark_operation(
                op.operation_id,
                status=OP_FAILED,
                progress=100,
                error_code="RESOURCE_NOT_FOUND",
                error_message=_err(
                    "err.open_api.document_missing", "文档已不存在",
                ),
                finished=True,
            )
            return
        doc = docs[0]
        status = _map_document_status(str(doc.status or ""))
        result = {
            "document_id": doc.id,
            "file_name": doc.file_name,
            "status": doc.status,
        }
        error_code = "UPSTREAM_ERROR" if status == OP_FAILED else None
        error_message = (
            (doc.error_message or _err(
                "err.open_api.document_failed", "文档处理失败",
            ))[:2000]
            if status == OP_FAILED else None
        )
        await self._mark_operation(
            op.operation_id,
            status=status,
            progress=_PROGRESS.get(status, op.progress or 0),
            result_json=result,
            error_code=error_code,
            error_message=error_message,
            finished=status in _TERMINAL_STATUSES,
        )


async def _gather(coros: list) -> list:
    """``asyncio.gather(..., return_exceptions=True)`` 的小包装。"""
    import asyncio

    return await asyncio.gather(*coros, return_exceptions=True)


__all__ = [
    "CONTEXT_SOURCE",
    "OpenApiService",
    "OPERATION_TTL_DAYS",
]
