"""有效规则集：平台基线规制 ⊕ KB 覆盖（执行计划 §3.8）。

覆盖只允许三种动作：

- `disable` 摘掉规则
- `patch` 改单条规则（只允许收紧，见 `WIDENING_KEYS`）
- `append` 新增规则

合并结果是**数据**：算出 `hash` 后随 snapshot 冻结，历史 run 因此能解释「用了哪一版有效规则」。
放宽阈值必须走人工审批，本模块只负责把它标成 issue，不静默放行。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from jonex_core.common.exceptions import InvalidParameterError

from .ruleset_ir import RuleSet, load_ruleset, rule_payload, validate_ruleset

OVERRIDE_ACTIONS = ("disable", "patch", "append")

#: patch 允许改的键（其余键一律拒绝：防止用覆盖悄悄替换执行逻辑）
PATCH_KEYS = ("title", "action", "enabled", "missing_fact", "minimum_confidence", "evidence", "check", "when", "samples")

#: 这些改动属于「放宽」，必须人工审批后才可生效
WIDENING_KEYS = ("action", "minimum_confidence", "missing_fact")

_ACTION_SEVERITY = {"pass": 0, "manual_review": 1, "reject": 2}
_MISSING_SEVERITY = {"pass": 0, "manual_review": 1, "fail": 2}


class OverrideError(InvalidParameterError):
    """覆盖记录结构错误。"""


@dataclass(frozen=True)
class EffectiveRuleSet:
    ruleset: RuleSet
    hash: str
    applied: tuple[dict, ...]
    issues: tuple[dict, ...]

    def to_dict(self) -> dict:
        return {
            "ruleset_id": self.ruleset.id,
            "hash": self.hash,
            "rule_count": len(self.ruleset.rules),
            "applied": list(self.applied),
            "issues": list(self.issues),
        }


def _check_widening(before: dict, after: dict, rule_id: str) -> list[dict]:
    issues: list[dict] = []

    old_action = before.get("action")
    new_action = after.get("action")
    if old_action != new_action and _ACTION_SEVERITY.get(new_action, 2) < _ACTION_SEVERITY.get(old_action, 2):
        issues.append({
            "code": "widening_requires_approval",
            "rule_id": rule_id,
            "field": "action",
            "message": f"action 由 {old_action} 放宽到 {new_action}",
        })

    old_missing = before.get("missing_fact")
    new_missing = after.get("missing_fact")
    if old_missing != new_missing and _MISSING_SEVERITY.get(new_missing, 1) < _MISSING_SEVERITY.get(old_missing, 1):
        issues.append({
            "code": "widening_requires_approval",
            "rule_id": rule_id,
            "field": "missing_fact",
            "message": f"missing_fact 由 {old_missing} 放宽到 {new_missing}",
        })

    old_conf = float(before.get("minimum_confidence") or 0.0)
    new_conf = float(after.get("minimum_confidence") or 0.0)
    if new_conf < old_conf:
        issues.append({
            "code": "widening_requires_approval",
            "rule_id": rule_id,
            "field": "minimum_confidence",
            "message": f"minimum_confidence 由 {old_conf} 降到 {new_conf}",
        })

    return issues


def apply_overrides(
    base: RuleSet,
    overrides: Sequence[dict],
    *,
    catalog: Any = None,
    constants: Optional[dict] = None,
) -> EffectiveRuleSet:
    """把覆盖合进基线，返回有效规则集与问题清单。

    结构错误（未知动作 / 未知键 / 重复 id）抛 `OverrideError`；
    需要审批的放宽、指向不存在规则的覆盖，记入 `issues` 并照样生效（由上层决定是否阻断）。
    """
    payloads = {rule.id: copy.deepcopy(rule_payload(rule)) for rule in base.rules}
    order = [rule.id for rule in base.rules]
    applied: list[dict] = []
    issues: list[dict] = []

    for override in overrides:
        if not isinstance(override, dict):
            raise OverrideError(message="覆盖记录必须是对象")
        action = str(override.get("action") or "").strip()
        if action not in OVERRIDE_ACTIONS:
            raise OverrideError(message=f"覆盖动作必须是 {OVERRIDE_ACTIONS}")
        rule_id = str(override.get("rule_id") or "").strip()
        if not rule_id:
            raise OverrideError(message="覆盖记录缺少 rule_id")
        patch = override.get("patch_json") or override.get("patch") or {}
        if not isinstance(patch, dict):
            raise OverrideError(message="patch 必须是对象")

        if action == "disable":
            if rule_id not in payloads:
                issues.append({"code": "override_unknown_rule", "rule_id": rule_id,
                               "message": "覆盖指向不存在的规则"})
                continue
            payloads.pop(rule_id)
            order = [item for item in order if item != rule_id]
            applied.append({"rule_id": rule_id, "action": action})
            continue

        unexpected = [key for key in patch if key not in PATCH_KEYS and key not in ("rule_id", "id")]
        if unexpected:
            raise OverrideError(message=f"覆盖不允许修改这些键: {sorted(unexpected)}")

        if action == "append":
            if rule_id in payloads:
                raise OverrideError(message=f"append 的规则 id 已存在: {rule_id}")
            payload = {**patch, "id": rule_id}
            payloads[rule_id] = payload
            order.append(rule_id)
            applied.append({"rule_id": rule_id, "action": action})
            continue

        if rule_id not in payloads:
            issues.append({"code": "override_unknown_rule", "rule_id": rule_id,
                           "message": "覆盖指向不存在的规则"})
            continue
        before = payloads[rule_id]
        after = copy.deepcopy(before)
        after.update(copy.deepcopy(patch))
        issues.extend(_check_widening(before, after, rule_id))
        payloads[rule_id] = after
        applied.append({"rule_id": rule_id, "action": action, "keys": sorted(patch)})

    merged = load_ruleset({
        "id": base.id,
        "version": base.version,
        "status": "published",
        "rules": [payloads[rule_id] for rule_id in order if rule_id in payloads],
    })

    if catalog is not None:
        issues.extend(validate_ruleset(merged, catalog, constants=constants))

    return EffectiveRuleSet(ruleset=merged, hash=merged.hash(), applied=tuple(applied), issues=tuple(issues))
