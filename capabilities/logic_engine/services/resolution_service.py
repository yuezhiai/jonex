"""scope-aware 解析与解析结果版本（R4）。

两个入口：

- `compute_ruleset_resolution()`：纯计算。只读同一 `(tenant, KB, scope)` 下 **enabled binding**
  指向的 release —— 不再"扫所有已发布规制"。未裁决冲突产出 `blocked` 结果，
  该结果可以持久化用于界面展示，但**不得被批次选中**。
- `get_or_create_resolved_release()`：把计算结果落成不可变版本。内容 / 来源集合 / 解析口径
  三个 hash 全同则复用现有 published，否则新增并 supersede 旧的。回滚永远新增 row。

身份口径（重要）：`source_manifest_hash` **不含 release 行 id**。内容一字未改的重新发布
只换 release 行、不换解析身份，否则每次发布都在制造新的可执行版本，快照与裁决跟着抖。
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError, ResourceNotFoundError
from jonex_core.common.tenant import TenantContext, require_tenant

from ..models.resolved_ruleset_release import (
    STATUS_BLOCKED,
    STATUS_PUBLISHED,
    LogicResolvedRulesetRelease,
)
from ..regulation_metadata import DEFAULT_APPLICABILITY, applicability_hash, rule_metadata_hash
from ..repository.logic_config_repository import RegulationRepository
from ..repository.regulation_release_repository import RegulationReleaseRepository
from ..repository.resolved_ruleset_repository import ResolvedRulesetRepository
from ..repository.rule_selection_repository import RuleSelectionRepository
from ..repository.rule_source_binding_repository import RuleSourceBindingRepository
from ..ruleset_resolution import merge_source_payloads


def _release_identity(computed: dict) -> tuple:
    """release 的身份：内容 hash + 来源集合 hash + 解析摘要 hash，三样全同才算同一个版本。"""
    return (
        str(computed.get("ruleset_hash") or ""),
        str(computed.get("source_manifest_hash") or ""),
        str(computed.get("resolution_hash") or ""),
    )


@asynccontextmanager
async def _session_scope(session, session_cm):
    """给定 session 就复用它（提交交给调用方），否则自己开一个。

    发布与回滚要把"换 release"和"换 applicability revision"放进同一个事务，
    所以这两个落库函数都得能接受外部事务。
    """
    if session is not None:
        yield session, False
        return
    async with session_cm() as own:
        yield own, True



logger = logging.getLogger(__name__)

def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def source_manifest_hash(sources: list[dict]) -> str:
    """来源集合指纹：只含身份与内容指纹，**不含 release 行 id**。"""
    rows = sorted(
        "{}:{}:{}:{}".format(
            source.get("regulation_id", ""),
            source.get("ruleset_hash", ""),
            source.get("rule_metadata_hash", ""),
            source.get("scope", ""),
        )
        for source in sources
    )
    return hashlib.sha256("|".join(rows).encode("utf-8")).hexdigest()


async def compute_ruleset_resolution(
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    *,
    session_cm=get_db_session,
    operator: str = "",
) -> dict:
    """按 scope 的 enabled binding 计算可执行规则集（纯计算，不写库）。"""
    tenant_id = require_tenant(tenant_id)
    scope = str(scope or "")
    if not scope:
        raise ResourceNotFoundError(
            message="缺少 scope：解析必须按 (知识库, scope) 进行",
            details={"knowledge_base_id": knowledge_base_id},
        )

    async with session_cm() as session:
        bindings = await RuleSourceBindingRepository(session).list_by_scope(
            tenant_id, knowledge_base_id, scope, enabled_only=True,
        )
        selections = await RuleSelectionRepository(session).list_by_kb(
            tenant_id, knowledge_base_id, scope=scope,
        )
        chosen = {item.rule_id: item for item in selections}
        releases = []
        orphans: list[dict] = []
        regulation_names: dict[str, str] = {}
        release_repo = RegulationReleaseRepository(session)
        regulation_repo = RegulationRepository(session)
        for binding in bindings:
            regulation = await regulation_repo.get_by_id(binding.regulation_id, tenant_id=tenant_id)
            if regulation is None:
                # 规制行被删了、binding 还在：历史 release 是 append-only 留下的。
                # 不静默计入来源（那会把"已删除的规制"继续执行），也不让整份解析失败，
                # 而是记进 manifest 的 ignored 里，界面上能看见"有个来源没了"。
                orphans.append({
                    "regulation_id": binding.regulation_id,
                    "release_id": binding.regulation_release_id,
                    "reason": "orphan_binding",
                })
                continue
            regulation_names[binding.regulation_id] = getattr(regulation, "name", "") or binding.regulation_id
            release = await release_repo.get_by_id(
                binding.regulation_release_id, tenant_id=tenant_id,
            )
            if release is None:
                # binding 指向的 release 被删了：宁可报错也不要静默少一批规则
                raise ResourceNotFoundError(
                    message=f"来源 binding 指向的 release 不存在: {binding.regulation_release_id}",
                    details={"regulation_id": binding.regulation_id, "scope": scope},
                )
            releases.append(release)

    rejected: list[dict] = []
    sources_pool: list[dict] = []
    source_rows: list[dict] = []
    for release in releases:
        if (release.scope or "") != scope:
            # 解析来源必须同 scope：跨 scope 的 release 一旦混入，规则口径会串
            rejected.append({
                "regulation_id": release.regulation_id,
                "release_id": release.id,
                "release_scope": release.scope or "",
                "reason": "scope_mismatch",
            })
            continue
        sources_pool.append({
            "source_id": release.id,
            "regulation_id": release.regulation_id,
            "name": regulation_names.get(release.regulation_id) or release.regulation_id,
            "payload": release.ruleset_payload or {},
        })
        source_rows.append({
            "regulation_id": release.regulation_id,
            "release_id": release.id,
            "ruleset_hash": release.ruleset_hash or "",
            "rule_metadata_hash": release.rule_metadata_hash or rule_metadata_hash({}),
            "regulation_applicability_hash": (
                release.regulation_applicability_hash or applicability_hash(DEFAULT_APPLICABILITY)
            ),
            "scope": release.scope or "",
        })

    if not sources_pool:
        # 全部来源都被拒（跨 scope）时不能报成"没有来源"——那会让执行侧静默回退旧口径，
        # 口径就偷偷变了。这里如实写明被拒的原因。
        reason = "scope_mismatch" if rejected else "no_enabled_source"
        return {
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "status": STATUS_BLOCKED,
            "reason": reason,
            "payload": {},
            "ruleset_hash": "",
            "source_manifest": [],
            "source_manifest_hash": source_manifest_hash([]),
            "resolution_manifest": {
                "scope": scope,
                "rejected": rejected,
                "reason": reason,
            },
            "resolution_hash": _sha256({"scope": scope, "reason": reason, "rejected": rejected}),
            "governance_manifest": {"sources": []},
            "rule_metadata_hash": rule_metadata_hash({}),
            "rule_count": 0,
            "regulation_count": 0,
            "conflicts": [],
            "unresolved": [],
        }

    merged = merge_source_payloads(
        sources_pool,
        chosen,
        knowledge_base_id=knowledge_base_id,
        scope=scope,
        allow_conflicts=True,
    )

    unresolved = list(merged.get("unresolved") or [])
    # scope 不匹配必须阻断（口径会串）；orphan binding 只记警告 —— 规制已删，
    # 它的历史 release 还躺在 append-only 表里，不该让它继续参与执行。
    status = STATUS_BLOCKED if unresolved or rejected else STATUS_PUBLISHED
    resolution_manifest = {
        "scope": scope,
        "ir_version": (merged.get("payload") or {}).get("ir_version", ""),
        # 注意：**不能**把 operator / 时间放进来。resolution_hash 是 release 身份的一部分，
        # 一旦掺进"谁解析的"，换个人发布就会造一个新版本（实测：UI 发布与 worker 捕获的
        # operator 不同，同内容也会各造一条 release，线上口径被无谓地 supersede）。
        # 谁发布的记在 release 行的 created_by / published_by 上，不参与身份。
        "source_count": len(source_rows),
        "rule_count": int(merged.get("rule_count") or 0),
        "deduplicated": sum(1 for item in merged.get("sources") or [] if item.get("deduplicated")),
        "human_selected": sum(
            1 for item in merged.get("sources") or [] if item.get("resolved_by") == "human_selection"
        ),
        "unresolved": unresolved,
        # 跨规制 ID 重名被改成 {原ID}@{来源}：记下来，审核要知道"这条规则的 id 为什么变了"
        "renamed": [
            {
                "original_rule_id": item.get("original_rule_id"),
                "new_rule_id": item.get("new_rule_id"),
                "regulation_id": item.get("regulation_id"),
            }
            for item in merged.get("renamed") or []
        ],
        "ignored": orphans,
        "conflicts": [
            {
                "rule_id": item.get("rule_id"),
                "candidates": len(item.get("candidates") or []),
                "resolved": bool(item.get("resolved")),
            }
            for item in merged.get("conflicts") or []
        ],
        "rejected": rejected,
    }
    governance_manifest = {
        "sources": [
            {
                "regulation_id": row["regulation_id"],
                "rule_metadata_hash": row["rule_metadata_hash"],
                "regulation_applicability_hash": row["regulation_applicability_hash"],
            }
            for row in sorted(source_rows, key=lambda item: item["regulation_id"])
        ],
    }
    return {
        "tenant_id": tenant_id,
        "knowledge_base_id": knowledge_base_id,
        "scope": scope,
        "status": status,
        "reason": "unresolved_conflicts" if unresolved else ("scope_mismatch" if rejected else ""),
        "payload": merged.get("payload") or {},
        "ruleset_hash": merged.get("ruleset_hash") or "",
        "source_manifest": source_rows,
        "source_manifest_hash": source_manifest_hash(source_rows),
        "resolution_manifest": resolution_manifest,
        "resolution_hash": _sha256(resolution_manifest),
        "ignored": orphans,
        "governance_manifest": governance_manifest,
        "rule_metadata_hash": rule_metadata_hash(
            {row["regulation_id"]: {"rule_kinds": [], "review_flags": []} for row in source_rows}
        ),
        "rule_count": int(merged.get("rule_count") or 0),
        "regulation_count": int(merged.get("regulation_count") or 0),
        "conflicts": merged.get("conflicts") or [],
        "unresolved": unresolved,
        # 规则级来源明细（每条规则来自哪份规制/哪个 release）—— 裁决工作台按它统计
        # "每个规制最终贡献了几条规则"
        "sources": merged.get("sources") or [],
    }


async def get_or_create_resolved_release(
    computed: dict,
    *,
    operator: str = "",
    session_cm=get_db_session,
    rollback_of_id: Optional[str] = None,
    session: Optional[object] = None,
) -> dict:
    """把解析结果落成不可变版本：身份全同复用，否则新增并 supersede 旧的。

    blocked 结果同样落库（供界面展示解析状态），但**不 supersede** 现有 published ——
    否则一次未裁决冲突就会把正在执行的版本踢掉。

    `session` 由调用方给定时不自己开事务、也不提交：发布与回滚要把"换 release"和
    "换 applicability revision"放进同一个事务，两个指针不能只动一个。
    """
    async with _session_scope(session, session_cm) as (s, owns_session):
        return await _write_resolved_release(
            computed, session=s, operator=operator, rollback_of_id=rollback_of_id,
            owns_session=owns_session, identity=_release_identity(computed),
            status=str(computed.get("status") or STATUS_PUBLISHED),
        )


async def _write_resolved_release(
    computed: dict,
    *,
    session,
    operator: str,
    rollback_of_id: Optional[str],
    owns_session: bool,
    identity: tuple,
    status: str,
) -> dict:
    """落 release 行（不提交，事务由调用方管）：身份全同复用，否则 supersede 旧行并插新行。"""
    tenant_id = require_tenant(computed.get("tenant_id") or TenantContext.get())
    kb_id = str(computed.get("knowledge_base_id") or "")
    scope = str(computed.get("scope") or "")
    if not kb_id or not scope:
        raise ResourceNotFoundError(
            message="解析结果缺少知识库或 scope", details={"scope": scope, "knowledge_base_id": kb_id},
        )
    repo = ResolvedRulesetRepository(session)
    if status == STATUS_PUBLISHED:
        current = await repo.get_published(tenant_id, kb_id, scope)
        if current is not None and current.identity() == identity:
            return {"reused": True, "release": current.to_dict(), "status": current.status}
        await repo.supersede_published(tenant_id, kb_id, scope)
    else:
        latest = await repo.list_by_scope(tenant_id, kb_id, scope, limit=1)
        if latest and (latest[0].resolution_hash or "") == identity[2]:
            return {"reused": True, "release": latest[0].to_dict(), "status": latest[0].status}

    now = datetime.now()
    row = LogicResolvedRulesetRelease(
        id=uuid.uuid4().hex,
        tenant_id=tenant_id,
        knowledge_base_id=kb_id,
        scope=scope,
        status=status,
        ruleset_payload=computed.get("payload") or {},
        ruleset_hash=identity[0],
        source_manifest=computed.get("source_manifest") or [],
        source_manifest_hash=identity[1],
        resolution_manifest=computed.get("resolution_manifest") or {},
        resolution_hash=identity[2],
        governance_manifest=computed.get("governance_manifest") or {},
        rule_metadata_hash=str(computed.get("rule_metadata_hash") or ""),
        rollback_of_id=rollback_of_id,
        created_by=operator,
        published_by=operator,
        published_at=now if status == STATUS_PUBLISHED else None,
    )
    session.add(row)
    if owns_session:
        await session.commit()
    return {"reused": False, "release": row.to_dict(), "status": row.status}


def compare_resolutions(legacy: dict, scoped: dict) -> dict:
    """双算比对：口径不同就说清哪里不同，迁移期用来判断能不能开开关。"""
    legacy_rules = {
        rule.get("id") for rule in (legacy.get("payload") or {}).get("rules") or []
    }
    scoped_rules = {
        rule.get("id") for rule in (scoped.get("payload") or {}).get("rules") or []
    }
    return {
        "ruleset_hash_equal": (legacy.get("ruleset_hash") or "") == (scoped.get("ruleset_hash") or ""),
        "legacy_ruleset_hash": legacy.get("ruleset_hash") or "",
        "scoped_ruleset_hash": scoped.get("ruleset_hash") or "",
        "rule_count_legacy": len(legacy_rules),
        "rule_count_scoped": len(scoped_rules),
        "only_in_legacy": sorted(legacy_rules - scoped_rules)[:20],
        "only_in_scoped": sorted(scoped_rules - legacy_rules)[:20],
        "legacy_source_count": int(legacy.get("regulation_count") or 0),
        "scoped_source_count": int(scoped.get("regulation_count") or 0),
        "scoped_status": scoped.get("status") or "",
    }


async def resolve_for_execution(
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    *,
    session_cm=get_db_session,
    operator: str = "",
) -> dict:
    """执行侧唯一入口：**只按 binding 解析**，没有就拒绝（R10 收口，不再回退旧口径）。

    为什么不留开关、也不留回退：半开的解析口径比没有更危险 —— 同一个 KB 会因为一个
    环境变量或"有没有 binding"评出两套结论，而快照里看不出当时用的是哪套。

    现在只有两条出路：
    - 有 binding 且解析成功 → `resolution_source="binding"`，调用方把结果冻进快照；
    - 没有可用 binding / 解析出未裁决冲突 → 抛资源冲突，并带上"缺什么"的细节。
    """
    scoped: dict = {}
    unavailable = ""
    try:
        scoped = await compute_ruleset_resolution(
            tenant_id, knowledge_base_id, scope, session_cm=session_cm, operator=operator,
        )
    except ResourceNotFoundError as exc:
        unavailable = getattr(exc, "message", str(exc))

    if scoped and scoped.get("status") == STATUS_BLOCKED:
        if (scoped.get("reason") or "") != "no_enabled_source":
            raise ResourceConflictError(
                message="规则解析被阻断：存在未裁决冲突或跨 scope 来源",
                details={
                    "knowledge_base_id": knowledge_base_id,
                    "scope": scope,
                    "unresolved": (scoped.get("unresolved") or [])[:50],
                    "rejected": (scoped.get("resolution_manifest") or {}).get("rejected") or [],
                },
            )
        unavailable = "no_enabled_source"

    if scoped and scoped.get("status") == STATUS_PUBLISHED:
        return {
            "resolution_source": "binding",
            "warnings": [],
            "diff": None,
            "scoped": scoped,
            "payload": scoped.get("payload") or {},
            "ruleset_hash": scoped.get("ruleset_hash") or "",
            "ruleset_id": f"kb:{knowledge_base_id}",
            "scope": scope,
            "regulation_count": scoped.get("regulation_count") or 0,
            "rule_count": scoped.get("rule_count") or 0,
            "conflicts": scoped.get("conflicts") or [],
            "unresolved": [],
            "sources": scoped.get("source_manifest") or [],
            "ignored": scoped.get("ignored") or [],
            "resolved_release": await get_or_create_resolved_release(
                scoped, operator=operator, session_cm=session_cm,
            ),
        }

    # 收口（R10）：不再回退旧口径。没有可用 binding 就是没配好，直接拒绝并说清怎么补，
    # 否则"改完规制没发布/没回填 binding"会静默按另一套口径执行。
    raise ResourceConflictError(
        message=(
            "该知识库还没有可用的规则来源 binding，无法解析可执行规则集"
            "（已不再回退到扫描全部已发布规制的旧口径）"
        ),
        details={
            "code": "source_binding_missing",
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "reason": unavailable or "no_binding",
            "status": (scoped or {}).get("status") or "",
        },
    )


__all__ = [
    "compare_resolutions",
    "compute_ruleset_resolution",
    "get_or_create_resolved_release",
    "resolve_for_execution",
    "source_manifest_hash",
]
