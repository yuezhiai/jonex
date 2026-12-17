"""规则治理元数据：技术标签（rule_kinds）、抽取质量、审阅标记与适用范围。

设计约束（见 docs/ontology/jonex-logic-rule-confidence-and-classification-design.md）：

- **不进 IR payload**：`ruleset_hash` 是 IR v1 全量 payload 的哈希，元数据一旦进 payload
  会让已发布 release、快照和冲突裁决的 `candidate_set_hash` 全部对不上。
- **不用 release 行 id 当身份**：技术标签/抽取质量的改动不产生新的可执行版本。
- **技术标签有基线**：由 `check` 树推导，人工可以加；要抹掉基线标签必须留下理由。
- **抽取质量不是运行真值**：它只驱动审阅提示与质量报告，绝不参与谓词求值。

本模块只做纯计算（不碰数据库、不依赖 ORM），便于单测锁住不变量。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable

#: 首期受控技术标签。`boolean_value` 单独列出：布尔判定的取值真假与"格式"无关，
#: 归到 format 会让"按技术类型筛选"失真。
RULE_KINDS: tuple[str, ...] = (
    "format",
    "entity_match",
    "numeric",
    "date_validity",
    "boolean_value",
    "semantic",
    "vision",
    "ledger",
)

#: 谓词 → 自动基线标签。组合谓词取子检查标签的并集。
PREDICATE_KINDS: dict[str, tuple[str, ...]] = {
    "exists": ("format",),
    "missing": ("format",),
    "boolean": ("boolean_value",),
    "equals": ("entity_match",),
    "not_equals": ("entity_match",),
    "contains": ("entity_match",),
    "gt": ("numeric",),
    "gte": ("numeric",),
    "lt": ("numeric",),
    "lte": ("numeric",),
    "range": ("numeric",),
    "date_before": ("date_validity",),
    "date_after": ("date_validity",),
    "manual_review": (),
}

MISSING_FACT_POLICIES = ("manual_review", "pass", "fail")
ASSESSMENT_SOURCES = ("llm", "manual")
APPLICABILITY_MODES = ("general", "categories")

DEFAULT_APPLICABILITY: dict[str, Any] = {"mode": "general", "document_category_codes": []}

#: 治理元数据 hash 的字段白名单（顺序无关，规范化后排序）
_METADATA_HASH_KEYS = (
    "rule_kinds",
    "rule_kind_overrides",
    "extraction_assessment",
    "review_flags",
    "applicability",
)


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def baseline_rule_kinds(check: Any) -> list[str]:
    """按 `check` 树推导技术标签基线。

    参数可以是 IR 的 `Check` 对象，也可以是 release payload 里的 dict —— 两种形态都要能用
    （发布时校验走 dict，求值时走对象）。
    """
    kinds: set[str] = set()

    def visit(node: Any) -> None:
        if node is None:
            return
        predicate = (
            node.get("predicate") if isinstance(node, dict) else getattr(node, "predicate", "")
        ) or ""
        kinds.update(PREDICATE_KINDS.get(predicate, ()))
        children: Iterable[Any] = (
            node.get("checks") if isinstance(node, dict) else getattr(node, "checks", ())
        ) or ()
        for child in children:
            visit(child)

    visit(check)
    return sorted(kinds)


def normalize_rule_metadata(raw: Any) -> dict[str, dict]:
    """把任意来源的元数据整理成「rule_id → 规范化条目」。未知键直接丢弃。"""
    if not isinstance(raw, dict):
        return {}
    normalized: dict[str, dict] = {}
    for rule_id, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {
            "rule_kinds": sorted({str(kind) for kind in entry.get("rule_kinds") or [] if str(kind)}),
            "rule_kind_overrides": [
                {
                    "kind": str(override.get("kind") or ""),
                    "reason": str(override.get("reason") or ""),
                    "by": str(override.get("by") or ""),
                    "at": str(override.get("at") or ""),
                }
                for override in entry.get("rule_kind_overrides") or []
                if isinstance(override, dict)
            ],
            "review_flags": sorted({str(flag) for flag in entry.get("review_flags") or [] if str(flag)}),
        }
        assessment = entry.get("extraction_assessment")
        if isinstance(assessment, dict):
            item["extraction_assessment"] = {
                "source": str(assessment.get("source") or "manual"),
                "confidence": assessment.get("confidence"),
                "extractor_version": assessment.get("extractor_version"),
            }
        applicability = entry.get("applicability")
        if isinstance(applicability, dict):
            item["applicability"] = {
                "inherit_regulation": bool(applicability.get("inherit_regulation", True)),
                "document_category_codes": sorted(
                    {str(code) for code in applicability.get("document_category_codes") or [] if str(code)}
                ),
            }
        normalized[str(rule_id)] = item
    return normalized


def rule_metadata_drift(ruleset_payload: dict, metadata: dict[str, dict]) -> dict[str, dict]:
    """已发布规则与它自己的基线标签对不上时返回漂移明细（R9 规则页/当前态用）。

    基线是**从 check 结构推出来的**（`baseline_rule_kinds`），不是人填的；所以"漂移"指的是
    规则本体能推出的标签与元数据里存的标签不一致 —— 要么有人抑制了基线标签（必须带理由），
    要么元数据多出了规则结构里没有的标签。发布前的 `validate_rule_metadata` 只管
    "理由有没有填"，管不了"发布之后又对不对"，这里补上读侧判定。
    """
    rules = {
        str(rule.get("id")): rule
        for rule in (ruleset_payload or {}).get("rules") or []
        if isinstance(rule, dict)
    }
    drift: dict[str, dict] = {}
    for rule_id, rule in rules.items():
        baseline = baseline_rule_kinds(rule.get("check") or {})
        stored = list((metadata or {}).get(rule_id, {}).get("rule_kinds") or [])
        if sorted(baseline) == sorted(stored):
            continue
        drift[rule_id] = {
            "drift_fields": ["rule_kinds"],
            "baseline_rule_kinds": sorted(baseline),
            "stored_rule_kinds": sorted(stored),
            "suppressed_rule_kinds": sorted(set(baseline) - set(stored)),
            "added_rule_kinds": sorted(set(stored) - set(baseline)),
        }
    return drift


def validate_rule_metadata(
    metadata: dict[str, dict], ruleset_payload: dict, *, review_threshold: float = 0.8,
) -> list[dict]:
    """发布前校验：未知标签、缺失基线标签的抑制理由、非法抽取评估都拒绝。

    返回问题列表（空 = 通过）；每条都带 rule_id / code / message，与规则门禁同一形态。
    """
    issues: list[dict] = []
    rules = {str(rule.get("id")): rule for rule in (ruleset_payload or {}).get("rules") or []}
    for rule_id, entry in (metadata or {}).items():
        rule = rules.get(rule_id)
        if rule is None:
            issues.append({
                "code": "metadata_orphan",
                "rule_id": rule_id,
                "message": "元数据指向的规则不存在",
            })
            continue

        kinds = list(entry.get("rule_kinds") or [])
        unknown = [kind for kind in kinds if kind not in RULE_KINDS]
        if unknown:
            issues.append({
                "code": "rule_kind_unknown",
                "rule_id": rule_id,
                "message": f"未知技术标签: {', '.join(sorted(unknown))}",
            })

        baseline = baseline_rule_kinds(rule.get("check") or {})
        removed = [kind for kind in baseline if kind not in kinds]
        if removed:
            reasons = {
                str(override.get("kind")): str(override.get("reason") or "").strip()
                for override in entry.get("rule_kind_overrides") or []
            }
            missing_reason = [kind for kind in removed if not reasons.get(kind)]
            if missing_reason:
                issues.append({
                    "code": "rule_kind_override_reason_missing",
                    "rule_id": rule_id,
                    "message": f"抑制基线标签必须给理由: {', '.join(sorted(missing_reason))}",
                })

        assessment = entry.get("extraction_assessment")
        if isinstance(assessment, dict):
            source = str(assessment.get("source") or "")
            if source not in ASSESSMENT_SOURCES:
                issues.append({
                    "code": "extraction_assessment_source_invalid",
                    "rule_id": rule_id,
                    "message": f"抽取来源非法: {source or '(空)'}",
                })
            confidence = assessment.get("confidence")
            if confidence is not None and not (isinstance(confidence, (int, float)) and 0 <= float(confidence) <= 1):
                issues.append({
                    "code": "extraction_assessment_confidence_invalid",
                    "rule_id": rule_id,
                    "message": "抽取置信度必须是 [0,1] 或 null",
                })
    return issues


def applicability_issues(applicability: Any) -> list[dict]:
    """适用范围校验：mode 受控；categories 模式至少要一个分类 code。"""
    if not isinstance(applicability, dict):
        return [{"code": "applicability_invalid", "message": "适用范围必须是对象"}]
    mode = str(applicability.get("mode") or "")
    codes = [str(code) for code in applicability.get("document_category_codes") or [] if str(code)]
    issues: list[dict] = []
    if mode not in APPLICABILITY_MODES:
        issues.append({"code": "applicability_mode_invalid", "message": f"适用范围模式非法: {mode or '(空)'}"})
    if mode == "categories" and not codes:
        issues.append({"code": "applicability_codes_required", "message": "categories 模式必须给出文档分类"})
    if mode == "general" and codes:
        issues.append({"code": "applicability_codes_ignored", "message": "general 模式不应带分类 code"})
    return issues


def rule_metadata_hash(metadata: Any) -> str:
    """治理元数据指纹：只覆盖白名单字段，且不含 release 行 id。"""
    normalized = normalize_rule_metadata(metadata)
    payload = {
        rule_id: {key: normalized[rule_id].get(key) for key in _METADATA_HASH_KEYS if key in normalized[rule_id]}
        for rule_id in sorted(normalized)
    }
    return _sha256(payload)


def applicability_hash(applicability: Any) -> str:
    data = applicability if isinstance(applicability, dict) else {}
    payload = {
        "mode": str(data.get("mode") or "general"),
        "document_category_codes": sorted(
            {str(code) for code in data.get("document_category_codes") or [] if str(code)}
        ),
    }
    return _sha256(payload)


def execution_fingerprint_of(rule: Any) -> str:
    """单条规则的执行指纹（与解析入口同一口径），用于判断元数据是否需要重置。"""
    from .ruleset_resolution import execution_fingerprint

    return execution_fingerprint(rule)


def _check_of(rule: Any) -> Any:
    """取规则的 check 子树：IR 对象与 release payload 的 dict 两种形态都支持。"""
    if isinstance(rule, dict):
        return rule.get("check") or {}
    return getattr(rule, "check", {})


def _parse_rules(payload: dict) -> dict[str, Any]:
    """把 ruleset payload 解析成 rule_id → Rule 对象；解析失败时退回原始 dict。"""
    from .ruleset_ir import load_ruleset

    try:
        parsed = load_ruleset(payload or {})
    except Exception:  # 结构坏掉时仍要能对齐元数据，不要整段失败
        return {str(rule.get("id")): rule for rule in (payload or {}).get("rules") or []}
    return {rule.id: rule for rule in parsed.rules}


def reconcile_rule_metadata(
    old_ruleset_payload: dict,
    new_ruleset_payload: dict,
    metadata: Any,
    *,
    derive=None,
) -> tuple[dict, list[dict]]:
    """草稿规则集整体替换后同步元数据。

    规则：
    - 同 rule_id 且执行指纹不变 → 保留；
    - 同 rule_id 但指纹变了 → 保留人工备注，重置抽取质量与自动标签，打 `metadata_reconciliation_required`；
    - 旧 rule_id 消失 → 从草稿元数据删除（历史 release 里的元数据不受影响）；
    - 新 rule_id → 建空元数据 + 重新推导标签；
    - 禁止按标题/相似文本自动迁移（那会把旧规则的质量错误贴到新规则上）。
    """
    from .ruleset_resolution import execution_fingerprint

    # 指纹必须在**解析后的 IR 对象**上算：直接拿 payload dict 进去会抛 AttributeError，
    # 被 except 兜住之后就成了"永远判定为变了"，把元数据整片重置。
    old_rules = _parse_rules(old_ruleset_payload)
    new_rules = _parse_rules(new_ruleset_payload)
    derive = derive or (lambda rule: baseline_rule_kinds(_check_of(rule)))
    normalized = normalize_rule_metadata(metadata)

    reconciled: dict[str, dict] = {}
    changes: list[dict] = []

    for rule_id in sorted(new_rules):
        new_rule = new_rules[rule_id]
        entry = normalized.get(rule_id)
        if entry is None:
            reconciled[rule_id] = {"rule_kinds": derive(new_rule)}
            changes.append({"rule_id": rule_id, "change": "created"})
            continue
        old_rule = old_rules.get(rule_id)
        if old_rule is None:
            reconciled[rule_id] = {**entry, "rule_kinds": sorted(set(entry.get("rule_kinds") or []) | set(derive(new_rule)))}
            changes.append({"rule_id": rule_id, "change": "readded"})
            continue
        try:
            unchanged = execution_fingerprint_of(old_rule) == execution_fingerprint(new_rule)
        except Exception:  # 结构坏到算不出指纹：按"变了"处理，宁可多审一次
            unchanged = False
        if unchanged:
            reconciled[rule_id] = entry
            continue
        reconciled[rule_id] = {
            "rule_kinds": derive(new_rule),
            "rule_kind_overrides": [
                override for override in entry.get("rule_kind_overrides") or []
                if str(override.get("kind")) in set(derive(new_rule))
            ],
            "review_flags": sorted(set(entry.get("review_flags") or []) | {"metadata_reconciliation_required"}),
            **({"applicability": entry["applicability"]} if "applicability" in entry else {}),
        }
        changes.append({"rule_id": rule_id, "change": "reset_after_rule_change"})

    for rule_id in sorted(set(normalized) - set(new_rules)):
        changes.append({"rule_id": rule_id, "change": "dropped"})

    return reconciled, changes


__all__ = [
    "RULE_KINDS",
    "GATE_FLAGS",
    "gate_flags_from_issues",
    "apply_gate_flags",
    "reconciliation_record",
    "append_audit",
    "DEFAULT_APPLICABILITY",
    "baseline_rule_kinds",
    "normalize_rule_metadata",
    "validate_rule_metadata",
    "applicability_issues",
    "rule_metadata_hash",
    "applicability_hash",
    "reconcile_rule_metadata",
]

#: 门禁问题 → 规则审阅标记。门禁是"这条规则现在过不了发布"，与抽取自评是两回事，
#: 但都写进同一个 review_flags（界面只看一处），来源靠下面的集合区分。
GATE_FLAG_BY_CODE: dict[str, str] = {
    "rule_tautology": "tautology",
    "samples_incomplete": "samples_incomplete",
    "fact_unknown": "fact_unknown",
    "predicate_type_mismatch": "predicate_type_mismatch",
    "missing_policy_implicit": "missing_policy_implicit",
    "evidence_missing": "evidence_contract_incomplete",
    "evidence_unknown_fact": "evidence_contract_incomplete",
    "evidence_unreferenced": "evidence_contract_incomplete",
    "ref_unresolved": "ref_unresolved",
}

#: 由门禁计算出来的标记集合（每次重算时整片替换，避免旧问题一直挂着）
GATE_FLAGS: frozenset[str] = frozenset(GATE_FLAG_BY_CODE.values())


def gate_flags_from_issues(issues: Iterable[dict]) -> dict[str, list[str]]:
    """把门禁 issues 归并成 rule_id → 标记列表。"""
    flags: dict[str, set[str]] = {}
    for issue in issues or []:
        rule_id = str((issue or {}).get("rule_id") or "")
        if not rule_id:
            continue
        flag = GATE_FLAG_BY_CODE.get(str((issue or {}).get("code") or ""))
        if flag:
            flags.setdefault(rule_id, set()).add(flag)
    return {rule_id: sorted(values) for rule_id, values in flags.items()}


def apply_gate_flags(metadata: Any, issues: Iterable[dict]) -> dict[str, dict]:
    """用本次门禁结果刷新规则标记：门禁类标记整片替换，其余标记（抽取自评等）保留。"""
    normalized = normalize_rule_metadata(metadata)
    computed = gate_flags_from_issues(issues)
    for rule_id, entry in normalized.items():
        kept = [flag for flag in entry.get("review_flags") or [] if flag not in GATE_FLAGS]
        merged = sorted(set(kept) | set(computed.get(rule_id) or []))
        if merged:
            entry["review_flags"] = merged
        else:
            entry.pop("review_flags", None)
    return normalized


RECONCILIATION_ISSUE_CODE = "metadata_reconciliation"
RECONCILIATION_KEEP = 10


def reconciliation_record(changes: Iterable[dict], *, at: str) -> dict:
    """元数据重对齐的审计记录（写进 quality_issues，随草稿走）。"""
    return {
        "code": RECONCILIATION_ISSUE_CODE,
        "at": at,
        "changes": list(changes or []),
    }


def append_audit(issues: Any, record: dict, *, keep: int = RECONCILIATION_KEEP) -> list:
    """把审计记录追加进 issues 列表，同类只留最近 keep 条。"""
    existing = [item for item in (issues or []) if isinstance(item, dict)]
    others = [item for item in existing if item.get("code") != record.get("code")]
    same = [item for item in existing if item.get("code") == record.get("code")]
    same.append(record)
    return others + same[-keep:]
