"""能力层空间权限门：读要空间可见、写要空间管理、确认分类额外要权限码。

为什么在这里判，而不 import knowledge_base 的服务层：
`data_governance` 曾经为了一个布尔判定 import KB，连带把 TBox/reasoner 拉进镜像、
启动即崩。跨能力依赖的代价是真实的，所以这里只做两件最小的事 ——

1. 用 `knowledge_base.knowledge_info` 把 KB 反查成 space_id（只读两列）；
2. 用 `knowledge_base.space_permissions` 查调用者在该空间的角色。

角色语义与 KB 保持一致：租户管理员（内核 `is_tenant_admin`）豁免；其余按
`member < space_manager` 排序。**不新增**任何角色概念。

不设灰度开关：半开的权限门等于没有。判定失败一律抛 403，拒绝原因放在
`details.reason` 里（missing_user_id / space_not_found / not_space_member /
space_manager_required / confirm_permission_required / internal_action_user_forbidden），
排查时按 reason 分布看是哪一类调用方出了问题。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy import text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import PermissionDeniedError
from jonex_core.common.tenant import require_tenant
from jonex_core.common.tenant_admin import is_tenant_admin

logger = logging.getLogger(__name__)

LEVEL_READ = "read"
LEVEL_WRITE = "write"
LEVEL_CONFIRM = "confirm"

CONFIRM_PERMISSION_CODE = "logic:classification:confirm"

SPACE_MEMBER = "member"
SPACE_MANAGER = "space_manager"
_ROLE_RANK = {SPACE_MEMBER: 0, SPACE_MANAGER: 1}

#: 不需要用户上下文的动作：worker 领取/心跳/收尾、内部执行与探活。
#: 这些调用带的是内部服务身份，不是用户 JWT；对它们做空间权限判定只会误伤。
INTERNAL_ACTIONS = frozenset({
    "capability_info",
    "ping",
    "claim_logic_review_job",
    "heartbeat_logic_review_job",
    "finish_logic_review_job",
    "execute_logic_review_job",
    "capture_logic_review_snapshot",
    "apply_logic_snapshot_retention",
})

#: 平台共享对象（审查方案 / 原领域包）的读写：不属于任何 KB，没有空间可判。
#: 两套动作名并存：package_* 是切换期别名，review_profile_* 是新口径。
SHARED_ACTIONS = frozenset({
    "list_logic_domain_packages",
    "list_logic_domain_package_versions",
    "get_logic_domain_package",
    "create_logic_domain_package",
    "save_logic_domain_package_version",
    "set_logic_domain_package_enabled",
    "delete_logic_domain_package",
    "import_logic_domain_package",
    "list_logic_review_profiles",
    "list_logic_review_profile_versions",
    "get_logic_review_profile",
    "create_logic_review_profile",
    "save_logic_review_profile_version",
    "list_logic_review_profile_regulations",
    "add_logic_review_profile_regulation",
    "delete_logic_review_profile_regulation",
    "materialize_logic_review_profile_regulations",
    "set_logic_review_profile_template",
})

#: 只读动作。未列出的动作一律按写处理 —— 漏标一个的后果是"少判一次"，
#: 而不是"误放行"，这是刻意选的失败方向。
READ_ACTIONS = frozenset({
    "list_logic_domains",
    "get_logic_domain_binding",
    "get_logic_kb_constants",
    "list_logic_regulations",
    "get_logic_regulation",
    "get_logic_regulation_content",
    "list_logic_rules",
    "get_logic_regulation_preview",
    "list_logic_regulation_releases",
    "get_logic_kb_ruleset",
    "get_logic_effective_ruleset",
    "check_logic_regulation_publishable",
    "get_logic_rule_extraction_assessment",
    "list_logic_source_scopes",
    "get_logic_current_ruleset_state",
    "get_logic_applicability_revision",
    "list_logic_applicability_revision_events",
    "list_logic_document_categories",
    "get_logic_document_classification",
    "list_logic_batches",
    "get_logic_materials_summary",
    "list_logic_review_jobs",
    "preview_logic_document_rule_plan",
    "list_logic_document_plan_states",
    "get_logic_document_plan_state",
    "get_logic_resolved_ruleset_release",
    "get_logic_ontology_enrichment_config",
    "list_logic_ontology_enrichments",
    "list_logic_rule_sources",
    "list_logic_documents",
    "get_logic_document",
    "preview_logic_resolved_release_update",
    "get_logic_review_job",
    "get_logic_snapshot",
    "get_logic_batch_report",
    "get_logic_run_report",
    "list_logic_review_runs",
    "get_logic_document_text",
    "get_logic_document_file",
    "get_logic_document_spans",
    "list_logic_assertions",
    "get_logic_assertion",
    "list_logic_decisions",
    "replay_logic_review_run",
    "compare_logic_graph_projection",
    "suggest_logic_rule_samples",
})

#: 需要「空间管理 AND logic:classification:confirm」的动作（R6 落地时使用）。
CONFIRM_ACTIONS = frozenset({
    "confirm_logic_document_categories",
})

#: 动作 → 从哪个业务对象反查 KB（按顺序取第一个命中的字段）。
_KB_LOOKUP: dict[str, tuple[str, str]] = {
    "regulation_id": ("logic_regulations", "id"),
    "batch_id": ("logic_batches", "id"),
    "job_id": ("logic_review_jobs", "id"),
    "snapshot_id": ("logic_review_snapshots", "id"),
    "assertion_id": ("logic_review_assertions", "id"),
    "run_id": ("logic_review_runs", "id"),
    "revision_id": ("logic_applicability_revisions", "id"),
    # 历史解析版本：只给 release_id 也要能反查到 KB（R9 规则集页按 id 读历史对象）
    "release_id": ("logic_resolved_ruleset_releases", "id"),
    # 规则引擎自己的文件表（R11）：按 doc_id 也要能反查到 KB
    "doc_id": ("knowledge_documents", "id"),
}


def is_internal_action(action: str) -> bool:
    return action in INTERNAL_ACTIONS


def level_for(action: str) -> Optional[str]:
    """动作 → 权限级别；None 表示"不需要用户空间权限"。"""
    if action in INTERNAL_ACTIONS or action in SHARED_ACTIONS:
        return None
    if action in CONFIRM_ACTIONS:
        return LEVEL_CONFIRM
    if action in READ_ACTIONS:
        return LEVEL_READ
    return LEVEL_WRITE


@dataclass
class AccessDecision:
    action: str
    level: Optional[str] = None
    allowed: bool = True
    reason: str = ""
    kb_id: str = ""
    space_id: str = ""
    role: str = ""
    would_deny: bool = False
    details: dict[str, Any] = field(default_factory=dict)


async def _kb_scope_of(session, tenant_id: str, action: str, data: dict) -> tuple[str, str]:
    """返回 (knowledge_base_id, space_id)；拿不到 KB 时两者都为空。"""
    kb_id = str(data.get("knowledge_base_id") or "")
    if not kb_id:
        for key, (table, column) in _KB_LOOKUP.items():
            value = data.get(key)
            if not value:
                continue
            row = (
                await session.execute(
                    text(
                        f"SELECT knowledge_base_id FROM logic_engine.{table} "
                        f"WHERE {column} = :value AND tenant_id = :tenant LIMIT 1"
                    ),
                    {"value": str(value), "tenant": tenant_id},
                )
            ).first()
            if row and row[0]:
                kb_id = str(row[0])
                break
    if not kb_id:
        return "", ""
    row = (
        await session.execute(
            text(
                "SELECT space_id FROM knowledge_base.knowledge_info "
                "WHERE id = :kb AND tenant_id = :tenant LIMIT 1"
            ),
            {"kb": kb_id, "tenant": tenant_id},
        )
    ).first()
    return kb_id, (str(row[0]) if row and row[0] else "")


async def get_space_role(session, tenant_id: str, space_id: str, user_id: str) -> str:
    """该用户在这个空间的最高角色（member / space_manager），无授权返回空串。"""
    result = await session.execute(
        text(
            "SELECT role FROM knowledge_base.space_permissions "
            "WHERE tenant_id = :tenant AND space_id = :space AND user_id = :user "
            "  AND is_deleted = 0"
        ),
        {"tenant": tenant_id, "space": space_id, "user": user_id},
    )
    roles = [row[0] for row in result.all() if row[0] in _ROLE_RANK]
    if not roles:
        return ""
    return max(roles, key=lambda role: _ROLE_RANK[role])


async def check_action_access(
    tenant_id: str,
    user_id: Optional[str],
    action: str,
    data: dict,
    *,
    session_cm=get_db_session,
) -> AccessDecision:
    """判定这次调用是否允许（不抛异常；enforce_action_access 在其上抛 403）。"""
    decision = AccessDecision(action=action, level=level_for(action))
    if decision.level is None:
        # 平台共享对象（领域包）对用户开放；但 worker 内部动作（领取/收尾/执行）
        # 只接受服务身份 —— 带着用户 JWT 调它们等于让浏览器驱动队列，
        # 能抢别人的 job、伪造收尾。缺 user_id 才是服务身份。
        if is_internal_action(action) and str(user_id or "").strip():
            decision.allowed = False
            decision.would_deny = True
            decision.reason = "internal_action_user_forbidden"
        return decision

    tenant_id = require_tenant(tenant_id)
    user = str(user_id or "").strip()
    if not user:
        # 缺 user_id 一律拒绝：has_permission 的历史"无 user 放行"语义不用于本能力。
        decision.allowed = False
        decision.would_deny = True
        decision.reason = "missing_user_id"
        return decision

    async with session_cm() as session:
        kb_id, space_id = await _kb_scope_of(session, tenant_id, action, data)
        decision.kb_id, decision.space_id = kb_id, space_id
        if not space_id:
            decision.allowed = False
            decision.would_deny = True
            decision.reason = "space_not_found"
            return decision
        if await is_tenant_admin(tenant_id, user):
            decision.role = "tenant_admin"
            return decision
        role = await get_space_role(session, tenant_id, space_id, user)
        decision.role = role
        if not role:
            decision.allowed = False
            decision.would_deny = True
            decision.reason = "not_space_member"
            return decision
        if decision.level == LEVEL_WRITE and _ROLE_RANK[role] < _ROLE_RANK[SPACE_MANAGER]:
            decision.allowed = False
            decision.would_deny = True
            decision.reason = "space_manager_required"
            return decision
        if decision.level == LEVEL_CONFIRM:
            from jonex_core.security.permission import has_permission

            if _ROLE_RANK[role] < _ROLE_RANK[SPACE_MANAGER]:
                decision.allowed = False
                decision.would_deny = True
                decision.reason = "space_manager_required"
                return decision
            try:
                granted = int(user)
            except (TypeError, ValueError):
                granted = 0
            if not granted or not await has_permission(tenant_id, granted, CONFIRM_PERMISSION_CODE):
                decision.allowed = False
                decision.would_deny = True
                decision.reason = "confirm_permission_required"
                return decision
    return decision


async def enforce_action_access(
    tenant_id: str,
    user_id: Optional[str],
    action: str,
    data: dict,
    *,
    session_cm=get_db_session,
) -> AccessDecision:
    """判定并执行：不允许即抛 403（不设灰度开关 —— 半开的权限门等于没有）。

    需要观测时看 403 的 `details.reason`：`missing_user_id` / `space_not_found` /
    `not_space_member` / `space_manager_required` / `confirm_permission_required` /
    `internal_action_user_forbidden`。
    """
    decision = await check_action_access(
        tenant_id, user_id, action, data, session_cm=session_cm,
    )
    if decision.allowed:
        return decision
    raise PermissionDeniedError(
        message="无权执行该操作",
        details={
            "action": action,
            "level": decision.level,
            "knowledge_base_id": decision.kb_id,
            "space_id": decision.space_id,
            "reason": decision.reason,
        },
    )


__all__ = [
    "AccessDecision",
    "CONFIRM_PERMISSION_CODE",
    "LEVEL_CONFIRM",
    "LEVEL_READ",
    "LEVEL_WRITE",
    "check_action_access",
    "enforce_action_access",
    "level_for",
]
