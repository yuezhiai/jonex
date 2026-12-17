"""DocumentRulePlan：把"每条规则对这份文档是什么状态"算出来并落成权威记录（R7）。

三态（设计 §6.2）：

```text
executed                            通用规则，或分类已确认且与规则范围有交集
not_applicable                      分类已确认，但规则范围与文档分类无交集
blocked_by_missing_classification   规则要特定分类，但文档分类是 missing / suggested
```

两条硬约束：

1. **plan 与 snapshot 必须同事务创建**，且快照里的 `plan_set_hash` 与 plan 行必须对得上；
   读取时（执行与回放）还要再校验一次 —— 只写时校验的话，事后删掉一行 plan 就能让
   这次执行静默"少跑几条规则"。
2. **分类未确认不得向上吞掉结论**：`attention_required` 仍要执行全部 executed 规则，
   否则已执行规则的 `reject` 会被计划级 `manual_review` 盖掉。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Iterable, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError

from ..models.document_classification import STATUS_CONFIRMED
from ..models.document_rule_plan import (
    PLAN_ATTENTION,
    PLAN_NO_APPLICABLE,
    PLAN_READY,
    STATUS_BLOCKED,
    STATUS_EXECUTED,
    STATUS_NOT_APPLICABLE,
    LogicDocumentRulePlan,
)
from ..regulation_metadata import DEFAULT_APPLICABILITY

SNAPSHOT_CORRUPT = "snapshot_corrupt"


def _canonical(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(payload: object) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _effective_applicability(
    rule_id: str, applicability_snapshot: dict,
) -> tuple[str, list[str]]:
    """规则的有效适用范围：规则级显式分类优先，否则继承规制级。"""
    rules = (applicability_snapshot or {}).get("rules") or {}
    entry = rules.get(rule_id) or {}
    def _codes(raw: object) -> list[str]:
        return sorted({str(code) for code in raw or [] if str(code)})

    if entry and not entry.get("inherit_regulation", True):
        return str(entry.get("mode") or "categories"), _codes(entry.get("document_category_codes"))
    mode = str(entry.get("mode") or "")
    if mode:
        return mode, _codes(entry.get("document_category_codes"))
    return "general", []


def build_entries(
    ruleset_payload: dict,
    applicability_snapshot: dict,
    classification: dict,
    *,
    include_general: bool = True,
) -> list[dict]:
    """按分类与适用范围为每条规则定状态。纯计算，便于单测。"""
    classification_status = str((classification or {}).get("status") or "")
    document_codes = {
        str(code) for code in (classification or {}).get("category_codes") or [] if str(code)
    }
    confirmed = classification_status == STATUS_CONFIRMED

    entries: list[dict] = []
    for rule in (ruleset_payload or {}).get("rules") or []:
        rule_id = str(rule.get("id") or "")
        if not rule_id:
            continue
        mode, codes = _effective_applicability(rule_id, applicability_snapshot)
        entry = {"rule_id": rule_id, "title": str(rule.get("title") or "")}
        if mode == "general":
            if include_general or not confirmed:
                entries.append({**entry, "status": STATUS_EXECUTED, "reason": "general"})
            else:
                entries.append({
                    **entry, "status": STATUS_NOT_APPLICABLE,
                    "reason": "general_rule_excluded_by_plan",
                })
            continue
        if not confirmed:
            entries.append({
                **entry,
                "status": STATUS_BLOCKED,
                "reason": f"classification_{classification_status or 'missing'}",
                "required_category_codes": codes,
            })
            continue
        if set(codes) & document_codes:
            entries.append({
                **entry, "status": STATUS_EXECUTED, "reason": "category_matched",
                "matched_category_codes": sorted(set(codes) & document_codes),
            })
        else:
            entries.append({
                **entry, "status": STATUS_NOT_APPLICABLE,
                "reason": "category_not_matched",
                "required_category_codes": codes,
                "document_category_codes": sorted(document_codes),
            })
    return entries


def plan_status_of(entries: Iterable[dict]) -> str:
    statuses = [str((entry or {}).get("status") or "") for entry in entries]
    if not statuses:
        return PLAN_NO_APPLICABLE
    if STATUS_BLOCKED in statuses:
        return PLAN_ATTENTION
    if all(status == STATUS_NOT_APPLICABLE for status in statuses):
        return PLAN_NO_APPLICABLE
    return PLAN_READY


def plan_hash_of(
    entries: list[dict],
    *,
    document_id: str,
    document_version_no: int,
    resolved_release_id: str,
    applicability_revision_id: str,
    classification: dict,
    include_general: bool = True,
) -> str:
    """计划指纹：规则状态 + 冻结的解析/适用范围版本 + 分类 + 开关。"""
    payload = {
        "document_id": document_id,
        "document_version_no": int(document_version_no or 0),
        "resolved_ruleset_release_id": resolved_release_id,
        "applicability_revision_id": applicability_revision_id,
        "classification": {
            "status": str((classification or {}).get("status") or ""),
            "category_codes": sorted(
                {str(code) for code in (classification or {}).get("category_codes") or [] if str(code)}
            ),
        },
        "include_general": bool(include_general),
        "entries": [
            {"rule_id": entry.get("rule_id"), "status": entry.get("status")}
            for entry in sorted(entries, key=lambda item: str(item.get("rule_id") or ""))
        ],
    }
    return _sha256(payload)


def plan_set_hash_of(plans: Iterable[dict]) -> str:
    """计划集合指纹：按 document_id 排序的 (document_id, plan_id, plan_hash)。"""
    rows = sorted(
        (str(plan.get("document_id") or ""), str(plan.get("id") or ""), str(plan.get("plan_hash") or ""))
        for plan in plans
    )
    return _sha256([list(row) for row in rows])


def build_plans(
    *,
    snapshot_id: str,
    tenant_id: str,
    knowledge_base_id: str,
    scope: str,
    ruleset_payload: dict,
    applicability_snapshot: dict,
    applicability_revision: dict,
    resolved_release: dict,
    classifications: list[dict],
    include_general: bool = True,
) -> list[dict]:
    """为快照里的每个文档生成一条 plan（内存对象，未落库）。"""
    plans: list[dict] = []
    for classification in classifications or []:
        document_id = str(classification.get("document_id") or "")
        if not document_id:
            continue
        entries = build_entries(
            ruleset_payload, applicability_snapshot, classification,
            include_general=include_general,
        )
        version_no = int(classification.get("version_no") or 0)
        resolved_release_id = str((resolved_release or {}).get("id") or "")
        revision_id = str((applicability_revision or {}).get("id") or "")
        plan_id = uuid.uuid4().hex
        plans.append({
            "id": plan_id,
            "snapshot_id": snapshot_id,
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "document_id": document_id,
            "document_version_no": version_no,
            "resolved_ruleset_release_id": resolved_release_id,
            "resolved_ruleset_hash": str((resolved_release or {}).get("ruleset_hash") or ""),
            "applicability_revision_id": revision_id,
            "applicability_revision_hash": str(
                (applicability_revision or {}).get("applicability_revision_hash") or ""
            ),
            "applicability_snapshot": applicability_snapshot or {},
            "classification_snapshot": {
                "status": str(classification.get("status") or ""),
                "category_codes": sorted(
                    {str(code) for code in classification.get("category_codes") or [] if str(code)}
                ),
                "source": str(classification.get("source") or ""),
                "version_no": version_no,
            },
            "entries": entries,
            "plan_hash": plan_hash_of(
                entries,
                document_id=document_id,
                document_version_no=version_no,
                resolved_release_id=resolved_release_id,
                applicability_revision_id=revision_id,
                classification=classification,
                include_general=include_general,
            ),
            "plan_status": plan_status_of(entries),
        })
    return plans


def plan_rows(plans: list[dict]) -> list[LogicDocumentRulePlan]:
    """把内存 plan 转成 ORM 行（与 snapshot 同事务插入）。"""
    return [
        LogicDocumentRulePlan(
            id=plan["id"],
            snapshot_id=plan["snapshot_id"],
            tenant_id=plan["tenant_id"],
            knowledge_base_id=plan["knowledge_base_id"],
            scope=plan["scope"],
            document_id=plan["document_id"],
            document_version_no=plan["document_version_no"],
            resolved_ruleset_release_id=plan["resolved_ruleset_release_id"],
            resolved_ruleset_hash=plan["resolved_ruleset_hash"],
            applicability_revision_id=plan["applicability_revision_id"],
            applicability_revision_hash=plan["applicability_revision_hash"],
            applicability_snapshot=plan["applicability_snapshot"],
            classification_snapshot=plan["classification_snapshot"],
            entries_json=plan["entries"],
            plan_hash=plan["plan_hash"],
            plan_status=plan["plan_status"],
        )
        for plan in plans
    ]


def verify_plan_set(manifest: dict, plans: list[dict]) -> None:
    """复核 manifest 里的 plan 集合与库里的 plan 行是否一致（执行与回放都调）。

    不一致就拒绝执行/回放并标记 `snapshot_corrupt`：plan 行被删或改过，
    继续跑等于用一份残缺的计划评结论。
    """
    ruleset = (manifest or {}).get("ruleset") or {}
    plan_count = ruleset.get("plan_count")
    plan_ids = set(ruleset.get("plan_ids") or [])
    expected_hash = str(ruleset.get("plan_set_hash") or "")
    actual_ids = {str(plan.get("id") or "") for plan in plans}
    actual_hash = plan_set_hash_of(plans)

    problems: list[str] = []
    if plan_count is not None and int(plan_count) != len(plans):
        problems.append(f"plan_count {plan_count} != rows {len(plans)}")
    if plan_ids and plan_ids != actual_ids:
        problems.append(
            f"plan_ids mismatch: missing={sorted(plan_ids - actual_ids)} "
            f"extra={sorted(actual_ids - plan_ids)}"
        )
    if expected_hash and expected_hash != actual_hash:
        problems.append("plan_set_hash mismatch")
    if problems:
        raise ResourceConflictError(
            message="快照的规则计划与库中记录不一致，已拒绝执行（snapshot_corrupt）",
            details={"code": SNAPSHOT_CORRUPT, "problems": problems},
        )


async def load_plans(snapshot_id: str, *, session_cm=get_db_session) -> list[dict]:
    from ..repository.document_rule_plan_repository import DocumentRulePlanRepository

    async with session_cm() as session:
        rows = await DocumentRulePlanRepository(session).list_by_snapshot(snapshot_id)
    return [row.to_dict(with_entries=True) for row in rows]


def document_outcome(plan: dict, decisions: dict[str, str]) -> str:
    """单文档结论优先级（设计 §6.2）：executed 的 reject/manual_review 优先于计划级 manual_review。"""
    entries = plan.get("entries") or []
    executed = [entry for entry in entries if entry.get("status") == STATUS_EXECUTED]
    if any(decisions.get(entry["rule_id"]) == "reject" for entry in executed):
        return "reject"
    if any(decisions.get(entry["rule_id"]) == "manual_review" for entry in executed):
        return "manual_review"
    if any(entry.get("status") == STATUS_BLOCKED for entry in entries):
        return "manual_review"
    if any(decisions.get(entry["rule_id"]) == "pass" for entry in executed):
        return "pass"
    if entries and all(entry.get("status") == STATUS_NOT_APPLICABLE for entry in entries):
        return "not_applicable"
    return "empty"


__all__ = [
    "SNAPSHOT_CORRUPT",
    "build_entries",
    "build_plans",
    "document_outcome",
    "load_plans",
    "plan_hash_of",
    "plan_rows",
    "plan_set_hash_of",
    "plan_status_of",
    "verify_plan_set",
]
