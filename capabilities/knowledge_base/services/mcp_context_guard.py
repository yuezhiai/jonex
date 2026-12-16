"""MCP 调用上下文在业务层的可信化闸门。

Gateway 已校验 Key 归属与状态，但内部端点使用共享密钥、不区分调用方；
Sidecar 只对内部 API Key 透传 context，同样无法证明调用方持有 Key 明文
（转发只带 Key ID）。因此能力层不能仅凭 ``context.mcp_key_id`` 存在就跳过
空间判定，必须独立复核 Key 状态与授权范围。

判定顺序：上下文一致性 → Key 状态 → 目标空间/KB/服务授权。
认证类失败统一 401（不区分原因，避免枚举）；目标越权统一 403。
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from sqlalchemy import text

from jonex_core.common.audit import schedule_emit
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidApiKeyError, PermissionDeniedError
from jonex_core.common.tenant_status import get_mcp_key_authorization

logger = logging.getLogger(__name__)

#: 带 ``mcp_key_id`` 但省略 ``source="mcp"`` 的内部前置校验 action。
#: 与 Gateway ``_INTERNAL_CHECK_ACTIONS`` 同义：它们不是 MCP 工具调用，
#: 但仍必须复核 Key 状态与目标服务授权。
_INTERNAL_CHECK_ACTIONS = frozenset({"get_service"})

_KB_SINGLE_FIELDS = ("knowledge_base_id",)
_KB_LIST_FIELDS = ("knowledge_base_ids", "kb_ids")
_SPACE_FIELDS = ("space_id", "domain_space_id")


# ── 目标解析（模块级函数，便于单测替换） ──────────────────────────────


async def fetch_kb_space(tenant_id: str, kb_id: str) -> Optional[str]:
    """返回知识库所属空间；不存在 / 跨租户 / 软删返回 ``None``。"""
    async with get_db_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT space_id FROM knowledge_base.knowledge_info "
                    "WHERE id=:kb_id AND tenant_id=:tenant_id AND is_deleted=0"
                ),
                {"kb_id": kb_id, "tenant_id": tenant_id},
            )
        ).first()
    return row[0] if row else None


async def fetch_document_target(
    tenant_id: str, document_id: str
) -> Optional[tuple[str, str]]:
    """返回文档的 ``(knowledge_base_id, space_id)``；不可解析返回 ``None``。"""
    async with get_db_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT ki.id, ki.space_id FROM knowledge_base.knowledge_documents d "
                    "JOIN knowledge_base.knowledge_info ki ON ki.id = d.knowledge_base_id "
                    "  AND ki.is_deleted = 0 "
                    "WHERE d.id=:document_id AND d.tenant_id=:tenant_id "
                    "  AND d.is_deleted=0"
                ),
                {"document_id": document_id, "tenant_id": tenant_id},
            )
        ).first()
    return (row[0], row[1]) if row else None


async def fetch_service_space(tenant_id: str, service_id: str) -> Optional[str]:
    """返回领域服务所属空间；不存在 / 跨租户 / 软删返回 ``None``。"""
    async with get_db_session() as session:
        row = (
            await session.execute(
                text(
                    "SELECT space_id FROM knowledge_base.services "
                    "WHERE id=:service_id AND tenant_id=:tenant_id AND is_deleted=0"
                ),
                {"service_id": service_id, "tenant_id": tenant_id},
            )
        ).first()
    return row[0] if row else None


# ── 入口 ────────────────────────────────────────────────────────────


async def enforce_mcp_context(
    *,
    tenant_id: str,
    context: Optional[dict[str, Any]],
    action: str,
    data: dict[str, Any],
    is_write: bool,
) -> None:
    """校验 MCP 上下文；不通过抛 401/403。通过时无副作用。

    ``is_write`` 由调用方按 action 分组传入：写动作的目标 KB 还必须落在
    Key 的 ``write_grants``（``mode == "all"``）内。
    """
    context = context or {}
    mcp_key_id = context.get("mcp_key_id")
    source = context.get("source")

    if not mcp_key_id:
        if source == "mcp":
            _audit_denied(tenant_id, "", action, data, "missing_key")
            raise InvalidApiKeyError(message="认证失败")
        return

    key_id = str(mcp_key_id)
    if source != "mcp" and action not in _INTERNAL_CHECK_ACTIONS:
        _audit_denied(tenant_id, key_id, action, data, "source_mismatch")
        raise InvalidApiKeyError(message="认证失败")

    try:
        authz = await get_mcp_key_authorization(
            tenant_id=tenant_id, mcp_key_id=key_id
        )
    except Exception:  # noqa: BLE001 — 查询失败必须 fail-closed
        logger.warning(
            "MCP Key 授权查询失败，按拒绝处理: action=%s", action, exc_info=True
        )
        _audit_denied(tenant_id, key_id, action, data, "lookup_failed")
        raise InvalidApiKeyError(message="认证失败")

    if authz is None:
        _audit_denied(tenant_id, key_id, action, data, "key_unavailable")
        raise InvalidApiKeyError(message="认证失败")

    key_space_id = authz.get("space_id")
    if not key_space_id:
        # 存量 Key 无法证明空间边界：一律 fail-closed，不做白名单回落。
        _audit_denied(tenant_id, key_id, action, data, "key_space_missing")
        raise PermissionDeniedError(message="MCP Key 未绑定领域空间")

    try:
        targets = await _resolve_targets(tenant_id, data)
    except Exception:  # noqa: BLE001 — 目标解析失败同样 fail-closed
        logger.warning(
            "MCP 目标解析失败，按拒绝处理: action=%s", action, exc_info=True
        )
        _audit_denied(tenant_id, key_id, action, data, "target_lookup_failed")
        raise PermissionDeniedError(message="无法确认 MCP 调用的目标知识库")

    _assert_scope(
        authz=authz,
        targets=targets,
        is_write=is_write,
        tenant_id=tenant_id,
        mcp_key_id=key_id,
        action=action,
        data=data,
    )


# ── 内部实现 ────────────────────────────────────────────────────────


async def _resolve_targets(
    tenant_id: str, data: dict[str, Any]
) -> dict[str, Any]:
    """把请求里的目标标识解析成 (KB → space, service → space, 显式 space)。"""
    kb_ids: set[str] = set()
    for field in _KB_SINGLE_FIELDS:
        value = data.get(field)
        if isinstance(value, str) and value:
            kb_ids.add(value)
    for field in _KB_LIST_FIELDS:
        value = data.get(field)
        if isinstance(value, list):
            kb_ids.update(item for item in value if isinstance(item, str) and item)

    spaces: set[str] = set()
    for field in _SPACE_FIELDS:
        value = data.get(field)
        if isinstance(value, str) and value:
            spaces.add(value)

    service_ids: set[str] = set()
    service_value = data.get("service_id")
    if isinstance(service_value, str) and service_value:
        service_ids.add(service_value)

    kb_spaces: dict[str, Optional[str]] = {}
    for kb_id in sorted(kb_ids):
        kb_spaces[kb_id] = await fetch_kb_space(tenant_id, kb_id)

    unresolved = False
    document_id = data.get("document_id")
    if isinstance(document_id, str) and document_id:
        document_target = await fetch_document_target(tenant_id, document_id)
        if document_target is None:
            unresolved = True
        else:
            kb_id, space_id = document_target
            # 空间判定统一走 KB 分支，避免同一目标被重复归因成 cross_space。
            kb_spaces.setdefault(kb_id, space_id)

    service_spaces: dict[str, Optional[str]] = {}
    for service_id in sorted(service_ids):
        service_spaces[service_id] = await fetch_service_space(tenant_id, service_id)

    return {
        "kb_spaces": kb_spaces,
        "service_spaces": service_spaces,
        "spaces": spaces,
        "unresolved": unresolved,
    }


def _assert_scope(
    *,
    authz: dict[str, Any],
    targets: dict[str, Any],
    is_write: bool,
    tenant_id: str,
    mcp_key_id: str,
    action: str,
    data: dict[str, Any],
) -> None:
    key_space_id = authz["space_id"]
    allowed_kb_ids = set(authz.get("allowed_kb_ids") or [])
    write_kb_ids = set(authz.get("write_kb_ids") or [])
    service_permissions = authz.get("service_permissions") or {}

    def deny(reason: str, *, kb_id: str = "") -> None:
        _audit_denied(tenant_id, mcp_key_id, action, data, reason, kb_id=kb_id)
        raise PermissionDeniedError(message="MCP 调用超出 Key 授权范围")

    if targets["unresolved"]:
        deny("unresolved_target")

    if (
        not targets["kb_spaces"]
        and not targets["service_spaces"]
        and not targets["spaces"]
    ):
        # 没有任何可解析目标：无法证明授权边界，fail-closed。
        deny("missing_target")

    for space_id in targets["spaces"]:
        if space_id != key_space_id:
            deny("cross_space")

    for service_id, service_space in targets["service_spaces"].items():
        if service_id not in service_permissions:
            deny("service_not_granted")
        if service_space is None or service_space != key_space_id:
            deny("service_space_mismatch")

    for kb_id, kb_space in targets["kb_spaces"].items():
        if kb_space is None or kb_space != key_space_id:
            deny("kb_space_mismatch", kb_id=kb_id)
        if allowed_kb_ids and kb_id not in allowed_kb_ids:
            deny("kb_not_whitelisted", kb_id=kb_id)
        if is_write and kb_id not in write_kb_ids:
            deny("kb_not_writable", kb_id=kb_id)


# ── 审计 ────────────────────────────────────────────────────────────


def _kb_ids_for_audit(data: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    single = data.get("knowledge_base_id")
    if isinstance(single, str) and single:
        ids.append(single)
    for field in _KB_LIST_FIELDS:
        value = data.get(field)
        if isinstance(value, list):
            ids.extend(item for item in value if isinstance(item, str) and item)
    return sorted(set(ids))


def _audit_denied(
    tenant_id: str,
    mcp_key_id: str,
    action: str,
    data: dict[str, Any],
    reason: str,
    *,
    kb_id: str = "",
) -> None:
    """记录一次 MCP 越权/认证失败；审计失败不得影响拒绝本身。"""
    kb_ids = _kb_ids_for_audit(data)
    try:
        schedule_emit(
            {
                "tenant_id": tenant_id,
                "log_type": "OPERATION",
                "action": "mcp.access_denied",
                "outcome": "FAILED",
                "service_name": "knowledge-base",
                "resource": "knowledge_base",
                "resource_id": kb_id or (kb_ids[0] if kb_ids else ""),
                "request_params": {
                    "mcp_key_id": mcp_key_id,
                    "action": action,
                    "reason": reason,
                    "knowledge_base_ids": kb_ids,
                    "space_id": str(
                        data.get("space_id") or data.get("domain_space_id") or ""
                    ),
                },
            }
        )
    except Exception:  # noqa: BLE001 — 审计是旁路，不能反噬拒绝
        logger.warning("MCP 越权审计写入失败（已吞）: action=%s", action)
