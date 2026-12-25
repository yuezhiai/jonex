"""开放 API 情况追踪（空间 + 知识库作用域，普通 Key / 超管 Key 共用）。

对外暴露知识库维度的情况追踪能力，覆盖搜索反馈与回答反馈：

* 查看反馈列表（支持反馈类型、来源筛选与分页）；
* 查看统计（总数 / 点赞 / 点踩，统计口径与现役一致，不随来源筛选变化）；
* 切换采纳标记；
* 删除反馈（回答反馈软删除；搜索反馈按现役取消行为物理删除）。

资源授权走 ``knowledge.tracking``（第 26 项权限）：普通 Key 必须在目标知识库
节点拥有该权限且绑定空间一致；超管 Key 按最高档直通但仍校验空间、知识库与
密级。输出对租户/用户/会话/MCP Key 等标识做不可逆引用脱敏，不返回原始内部 ID。
"""
from __future__ import annotations

from typing import Any

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.crypto import hmac_reference_digest
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_space_scope import validate_resource_id

from . import open_api_service as runtime
from .kb_type_service import get_kb_type

_LIST_OBJECT = "tracking_feedback_list"
_ITEM_OBJECT = "tracking_feedback"
_STATS_OBJECT = "tracking_stats"
_DELETE_OBJECT = "tracking_feedback_delete"
_SCHEMA_VERSION = "1.0"
_PERMISSION = "knowledge.tracking"
_FEEDBACK_TYPES = frozenset({"like", "dislike"})
_SOURCES = frozenset({"web", "mcp"})


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


def _ref(prefix: str, value: Any, tenant_id: str = "") -> str | None:
    """把内部标识转成稳定不可逆引用，避免暴露用户/会话/Key 原始 ID。

    使用带盐 HMAC 摘要并混入租户 ID，避免无盐 SHA-256 被穷举反推以及
    跨租户相同原始值产生可关联摘要。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    payload = f"{tenant_id}:{text}" if tenant_id else text
    digest = hmac_reference_digest(payload)[:12]
    return f"{prefix}_{digest}"


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    return runtime._clamp_int(value, default=default, low=low, high=high)


def _parse_feedback_type(raw: Any) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    value = str(raw).strip().lower()
    if value not in _FEEDBACK_TYPES:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.tracking_filter_invalid",
                "feedback_type 仅支持 like 或 dislike",
            ),
            details={"field": "feedback_type", "reason": "invalid_feedback_type"},
        )
    return value


def _parse_source(raw: Any) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    value = str(raw).strip().lower()
    if value not in _SOURCES:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.tracking_filter_invalid",
                "source 仅支持 web 或 mcp",
            ),
            details={"field": "source", "reason": "invalid_source"},
        )
    return value


def _make_search_feedback_service():
    from .search_feedback_service import SearchFeedbackService

    return SearchFeedbackService()


def _make_answer_feedback_service():
    from .answer_feedback_service import AnswerFeedbackService

    return AnswerFeedbackService()


async def _kb_type(tenant_id: str, kb_id: str) -> str:
    return await get_kb_type(tenant_id, kb_id)


async def _scope(
    service: "runtime.OpenApiService",
    request: CapabilityRequest,
    data: dict[str, Any],
    action: str,
) -> tuple[str, str, str, str]:
    """空间 + 知识库作用域授权；返回 ``(tenant_id, space_id, kb_id, kb_type)``。"""
    tenant_id, _key_id, space_id, kb_id, _grants = (
        await service._require_kb_only_action_scope(
            request,
            data,
            action=action,
            permission=_PERMISSION,
        )
    )
    kb_type = await _kb_type(tenant_id, kb_id)
    return tenant_id, space_id, kb_id, kb_type


async def _require_answer_feedback_all_kbs(
    service: "runtime.OpenApiService",
    request: CapabilityRequest,
    data: dict[str, Any],
    *,
    tenant_id: str,
    kb_id: str,
    feedback_id: str,
    action: str,
) -> dict[str, Any]:
    """回答反馈可能关联多个知识库：写入前要求调用方对所有关联库均有权限。

    先读出反馈记录的 ``knowledge_base_ids``，再逐个知识库复用
    ``_require_kb_only_action_scope`` 做空间、密级、实时服务绑定与
    ``knowledge.tracking`` 授权；任一关联库不满足即拒绝，避免只靠请求路径
    上的单个知识库权限就改动跨库反馈。
    """
    feedback = await _make_answer_feedback_service().get_feedback(
        tenant_id, feedback_id
    )
    not_found = ResourceNotFoundError(
        message=translate("err.feedback.not_found", fallback="反馈记录不存在")
    )
    if not feedback:
        raise not_found
    raw_kb_ids = feedback.get("knowledge_base_ids")
    kb_ids = (
        [str(item).strip() for item in raw_kb_ids if item and str(item).strip()]
        if isinstance(raw_kb_ids, list)
        else []
    )
    if kb_id not in kb_ids:
        raise not_found
    for associated_kb_id in dict.fromkeys(kb_ids):
        if associated_kb_id == kb_id:
            continue
        await service._require_kb_only_action_scope(
            request,
            {**data, "knowledge_base_id": associated_kb_id},
            action=action,
            permission=_PERMISSION,
        )
    return feedback


def _envelope(
    *,
    object_name: str,
    space_id: str,
    kb_id: str,
    kb_type: str,
    kind: str,
) -> dict[str, Any]:
    return {
        "object": object_name,
        "schema_version": _SCHEMA_VERSION,
        "space_id": space_id,
        "knowledge_base_id": kb_id,
        "kb_type": kb_type,
        "kind": kind,
    }


def _public_search_feedback(item: Any, kb_id: str, tenant_id: str) -> dict[str, Any]:
    record = item if isinstance(item, dict) else {}
    return {
        "id": record.get("id"),
        "query": record.get("query"),
        "answer_preview": record.get("answer_preview"),
        "knowledge_base_id": kb_id,
        "knowledge_base_name": record.get("knowledge_base_name"),
        "feedback_type": record.get("feedback_type"),
        "adopted": bool(record.get("adopted")),
        "channel": "web",
        "user_ref": _ref("usr", record.get("user_id"), tenant_id),
        "session_ref": _ref("ses", record.get("session_id"), tenant_id),
        "searched_at": record.get("searched_at"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _public_answer_feedback(item: Any, kb_id: str, tenant_id: str) -> dict[str, Any]:
    record = item if isinstance(item, dict) else {}
    kb_ids = record.get("knowledge_base_ids")
    kb_ids = kb_ids if isinstance(kb_ids, list) else []
    is_mcp = bool(record.get("mcp_key_id"))
    return {
        "id": record.get("id"),
        "query": record.get("query"),
        "answer": record.get("answer"),
        "feedback_type": record.get("feedback_type"),
        "feedback_reason": record.get("feedback_reason"),
        "feedback_comment": record.get("feedback_comment"),
        "knowledge_base_id": kb_id,
        "knowledge_scope_count": len(kb_ids),
        "source": record.get("source"),
        "mode": record.get("mode"),
        "source_missing_reason": record.get("source_missing_reason"),
        "channel": "mcp" if is_mcp else "web",
        "adopted": bool(record.get("adopted")),
        "version": int(record.get("version") or 0),
        "user_ref": _ref("usr", record.get("user_id"), tenant_id),
        "history_ref": _ref("hist", record.get("history_id"), tenant_id),
        "request_ref": _ref("req", record.get("request_id"), tenant_id),
        "mcp_key_ref": _ref("mcp", record.get("mcp_key_id"), tenant_id),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def _page_params(data: dict[str, Any]) -> tuple[int, int]:
    page = _clamp_int(data.get("page"), default=1, low=1, high=100000)
    page_size = _clamp_int(data.get("page_size"), default=50, low=1, high=100)
    return page, page_size


def _satisfaction_rate(total: int, like_count: int) -> float | None:
    if total <= 0:
        return None
    return round(like_count / total, 4)


async def list_search_feedback(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_list_search_feedback"
    )
    feedback_type = _parse_feedback_type(data.get("feedback_type"))
    page, page_size = _page_params(data)
    result = await _make_search_feedback_service().list_feedback(
        tenant_id,
        {
            "knowledge_base_id": kb_id,
            "feedback_type": feedback_type,
            "page": page,
            "page_size": page_size,
        },
    )
    items = [
        _public_search_feedback(item, kb_id, tenant_id)
        for item in (result or {}).get("items") or []
    ]
    total = int((result or {}).get("total") or 0)
    out = _envelope(
        object_name=_LIST_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="search_feedback",
    )
    out.update({
        "items": items,
        "total": total,
        "like_count": int((result or {}).get("like_count") or 0),
        "dislike_count": int((result or {}).get("dislike_count") or 0),
        "page": page,
        "page_size": page_size,
        "has_more": page * page_size < total,
    })
    return out


async def get_search_feedback_stats(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_get_search_feedback_stats"
    )
    stats = await _make_search_feedback_service().get_stats(
        tenant_id, {"knowledge_base_id": kb_id}
    ) or {}
    total = int(stats.get("total") or 0)
    like_count = int(stats.get("like_count") or 0)
    out = _envelope(
        object_name=_STATS_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="search_feedback",
    )
    out.update({
        "total": total,
        "like_count": like_count,
        "dislike_count": int(stats.get("dislike_count") or 0),
        "satisfaction_rate": _satisfaction_rate(total, like_count),
    })
    return out


async def toggle_search_feedback_adopted(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_toggle_search_feedback_adopted"
    )
    feedback_id = validate_resource_id(data.get("feedback_id"), field="feedback_id")
    record = await _make_search_feedback_service().toggle_adopted(
        tenant_id,
        {"feedback_id": feedback_id, "knowledge_base_id": kb_id},
    )
    item = _public_search_feedback(record, kb_id, tenant_id)
    out = _envelope(
        object_name=_ITEM_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="search_feedback",
    )
    out.update({"item": item, "adopted": item["adopted"]})
    return out


async def delete_search_feedback(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_delete_search_feedback"
    )
    feedback_id = validate_resource_id(data.get("feedback_id"), field="feedback_id")
    await _make_search_feedback_service().delete_feedback(
        tenant_id,
        {"feedback_id": feedback_id, "knowledge_base_id": kb_id},
    )
    out = _envelope(
        object_name=_DELETE_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="search_feedback",
    )
    out.update({"feedback_id": feedback_id, "deleted": True})
    return out


async def list_answer_feedback(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_list_answer_feedback"
    )
    feedback_type = _parse_feedback_type(data.get("feedback_type"))
    source = _parse_source(data.get("source"))
    page, page_size = _page_params(data)
    result = await _make_answer_feedback_service().list_feedback(
        tenant_id,
        {
            "knowledge_base_id": kb_id,
            "feedback_type": feedback_type,
            "source": source,
            "page": page,
            "page_size": page_size,
        },
    )
    items = [
        _public_answer_feedback(item, kb_id, tenant_id)
        for item in (result or {}).get("items") or []
    ]
    total = int((result or {}).get("total") or 0)
    out = _envelope(
        object_name=_LIST_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="answer_feedback",
    )
    out.update({
        "items": items,
        "total": total,
        "like_count": int((result or {}).get("like_count") or 0),
        "dislike_count": int((result or {}).get("dislike_count") or 0),
        "page": page,
        "page_size": page_size,
        "has_more": page * page_size < total,
    })
    return out


async def get_answer_feedback_stats(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_get_answer_feedback_stats"
    )
    stats = await _make_answer_feedback_service().get_stats(
        tenant_id, {"knowledge_base_id": kb_id}
    ) or {}
    total = int(stats.get("total") or 0)
    like_count = int(stats.get("like_count") or 0)
    out = _envelope(
        object_name=_STATS_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="answer_feedback",
    )
    out.update({
        "total": total,
        "like_count": like_count,
        "dislike_count": int(stats.get("dislike_count") or 0),
        "satisfaction_rate": _satisfaction_rate(total, like_count),
    })
    return out


async def toggle_answer_feedback_adopted(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_toggle_answer_feedback_adopted"
    )
    feedback_id = validate_resource_id(data.get("feedback_id"), field="feedback_id")
    await _require_answer_feedback_all_kbs(
        service,
        request,
        data,
        tenant_id=tenant_id,
        kb_id=kb_id,
        feedback_id=feedback_id,
        action="open_api_toggle_answer_feedback_adopted",
    )
    record = await _make_answer_feedback_service().toggle_adopted(
        tenant_id,
        {"feedback_id": feedback_id, "knowledge_base_id": kb_id},
    )
    item = _public_answer_feedback(record, kb_id, tenant_id)
    out = _envelope(
        object_name=_ITEM_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="answer_feedback",
    )
    out.update({"item": item, "adopted": item["adopted"]})
    return out


async def delete_answer_feedback(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id, kb_id, kb_type = await _scope(
        service, request, data, "open_api_delete_answer_feedback"
    )
    feedback_id = validate_resource_id(data.get("feedback_id"), field="feedback_id")
    await _require_answer_feedback_all_kbs(
        service,
        request,
        data,
        tenant_id=tenant_id,
        kb_id=kb_id,
        feedback_id=feedback_id,
        action="open_api_delete_answer_feedback",
    )
    result = await _make_answer_feedback_service().delete(
        tenant_id,
        {"feedback_id": feedback_id, "knowledge_base_id": kb_id},
    )
    if not (result or {}).get("deleted"):
        raise ResourceNotFoundError(
            message=translate("err.feedback.not_found", fallback="反馈记录不存在")
        )
    out = _envelope(
        object_name=_DELETE_OBJECT,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        kind="answer_feedback",
    )
    out.update({"feedback_id": feedback_id, "deleted": True})
    return out


__all__ = [
    "delete_answer_feedback",
    "delete_search_feedback",
    "get_answer_feedback_stats",
    "get_search_feedback_stats",
    "list_answer_feedback",
    "list_search_feedback",
    "toggle_answer_feedback_adopted",
    "toggle_search_feedback_adopted",
]
