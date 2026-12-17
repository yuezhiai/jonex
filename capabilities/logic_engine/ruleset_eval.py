"""RuleSet 求值器：确定性三态执行（执行计划 §5.2 / §2.3）。

三态：`true` / `false` / `unknown`。只有全部参与判断的事实都合格（有 qualified 观测、
置信度达标、不冲突）时，才允许把 `true`/`false` 变成自动结论；`unknown` 一律转人工。

**IR 语义**：`rule.action` 是「检查不通过时的处置」（旧 `rules.yaml` 的 `severity`）。
检查通过 → `pass`；检查不通过 → `rule.action`；检查不确定 → `manual_review`。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Optional

PASS = "pass"
REJECT = "reject"
MANUAL_REVIEW = "manual_review"
NOT_APPLICABLE = "not_applicable"

_TRUE, _FALSE, _UNKNOWN = "true", "false", "unknown"


@dataclass(frozen=True)
class FactObservation:
    """一条 reader 观测。`qualified=False` 表示证据不合格（推断页码、合成引用等）。"""

    path: str
    value: Any
    confidence: float = 1.0
    qualified: bool = True
    source: str = "reader"


@dataclass(frozen=True)
class RuleDecision:
    rule_id: str
    decision: str
    reason: str
    used_facts: tuple[str, ...] = ()


@dataclass(frozen=True)
class RuleSetResult:
    decisions: tuple[RuleDecision, ...]
    overall: str

    def to_dict(self) -> dict:
        return {
            "overall": self.overall,
            "decisions": [
                {
                    "rule_id": item.rule_id,
                    "decision": item.decision,
                    "reason": item.reason,
                    "used_facts": list(item.used_facts),
                }
                for item in self.decisions
            ],
        }


def _normalize(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        return value.strip()
    return value


def _lookup_ref(constants: Mapping[str, Any], ref: str) -> tuple[bool, Any]:
    node: Any = {"constants": constants or {}}
    for part in ref.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _resolve_arg(arg, observations, constants, used: list[str]):
    if arg.kind == "literal":
        return True, arg.literal
    if arg.kind == "ref":
        return _lookup_ref(constants, arg.ref)
    path = arg.fact or ""
    used.append(path)
    observation = observations.get(path)
    if observation is None:
        return False, None
    return True, observation.value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _eval_check(check, observations, constants, used: list[str]) -> tuple[str, str]:
    predicate = check.predicate

    if predicate in ("all", "any", "not"):
        states = [_eval_check(item, observations, constants, used)[0] for item in check.checks]
        if predicate == "not":
            state = states[0]
            return (_FALSE if state == _TRUE else _TRUE if state == _FALSE else _UNKNOWN), "not"
        if predicate == "all":
            if all(state == _TRUE for state in states):
                return _TRUE, "all=true"
            if any(state == _FALSE for state in states):
                return _FALSE, "all=false"
            return _UNKNOWN, "all=unknown"
        if any(state == _TRUE for state in states):
            return _TRUE, "any=true"
        if all(state == _FALSE for state in states):
            return _FALSE, "any=false"
        return _UNKNOWN, "any=unknown"

    if predicate == "manual_review":
        return _UNKNOWN, "manual_review"

    resolved = [_resolve_arg(arg, observations, constants, used) for arg in check.args]
    if predicate == "exists":
        ok, value = resolved[0]
        if not ok or value is None:
            return _FALSE, "exists=false"
        return _TRUE, "exists=true"
    if predicate == "missing":
        ok, _value = resolved[0]
        return (_FALSE if ok else _TRUE), ("missing=false" if ok else "missing=true")

    if any(not ok for ok, _value in resolved):
        return _UNKNOWN, f"{predicate}: 实参不可得"

    values = [_normalize(value) for _ok, value in resolved]
    left = values[0]

    if predicate == "equals":
        return (_TRUE if left == values[1] else _FALSE), f"equals={left == values[1]}"
    if predicate == "not_equals":
        return (_TRUE if left != values[1] else _FALSE), f"not_equals={left != values[1]}"
    if predicate == "contains":
        return (_TRUE if str(values[1]) in str(left) else _FALSE), "contains"
    if predicate in ("gt", "gte", "lt", "lte"):
        if not (_is_number(left) and _is_number(values[1])):
            return _UNKNOWN, f"{predicate}: 非数值"
        right = values[1]
        result = {
            "gt": left > right,
            "gte": left >= right,
            "lt": left < right,
            "lte": left <= right,
        }[predicate]
        return (_TRUE if result else _FALSE), predicate
    if predicate == "range":
        if not _is_number(left) or len(values) < 3:
            return _UNKNOWN, "range: 非数值"
        return (_TRUE if values[1] <= left <= values[2] else _FALSE), "range"
    if predicate == "boolean":
        if not isinstance(left, bool):
            return _UNKNOWN, "boolean: 非布尔"
        expect = check.params.get("expect", values[1] if len(values) > 1 else True)
        return (_TRUE if left is bool(expect) else _FALSE), "boolean"
    if predicate in ("date_before", "date_after"):
        try:
            first = datetime.fromisoformat(str(left))
            second = datetime.fromisoformat(str(values[1]))
        except ValueError:
            return _UNKNOWN, f"{predicate}: 日期不可解析"
        result = first < second if predicate == "date_before" else first > second
        return (_TRUE if result else _FALSE), predicate

    return _UNKNOWN, f"未实现谓词 {predicate}"


def evaluate_rule(rule, observations, constants) -> RuleDecision:
    used: list[str] = []

    for condition in rule.when:
        state, reason = _eval_check(condition, observations, constants, used)
        if state == _FALSE:
            return RuleDecision(rule.id, NOT_APPLICABLE, f"when 不满足: {reason}", tuple(sorted(set(used))))
        if state == _UNKNOWN:
            return RuleDecision(rule.id, MANUAL_REVIEW, f"when 不确定: {reason}", tuple(sorted(set(used))))

    state, reason = _eval_check(rule.check, observations, constants, used)
    used_unique = tuple(sorted(set(used)))

    missing = [path for path in used if path not in observations]
    if missing:
        mapped = {
            "manual_review": MANUAL_REVIEW,
            "pass": PASS,
            "fail": REJECT,
        }[rule.missing_fact]
        return RuleDecision(rule.id, mapped, "缺失事实: " + ", ".join(missing), used_unique)

    for path in used:
        observation = observations.get(path)
        if observation is None:
            continue
        if not observation.qualified:
            return RuleDecision(rule.id, MANUAL_REVIEW, f"证据不合格: {path}", used_unique)
        if observation.confidence < rule.minimum_confidence:
            return RuleDecision(
                rule.id,
                MANUAL_REVIEW,
                f"置信度不足: {path}={observation.confidence:.2f} < {rule.minimum_confidence:.2f}",
                used_unique,
            )

    if state == _UNKNOWN:
        return RuleDecision(rule.id, MANUAL_REVIEW, reason, used_unique)
    if state == _TRUE:
        return RuleDecision(rule.id, PASS, f"检查通过: {reason}", used_unique)
    return RuleDecision(rule.id, rule.action, f"检查未通过: {reason}", used_unique)


def evaluate_ruleset(ruleset, observations: Mapping[str, FactObservation], constants=None) -> RuleSetResult:
    decisions = [
        evaluate_rule(rule, observations, constants or {})
        for rule in ruleset.rules
        if rule.enabled
    ]
    if any(item.decision == REJECT for item in decisions):
        overall = REJECT
    elif any(item.decision == MANUAL_REVIEW for item in decisions):
        overall = MANUAL_REVIEW
    elif all(item.decision == NOT_APPLICABLE for item in decisions) and decisions:
        overall = NOT_APPLICABLE
    else:
        overall = PASS
    return RuleSetResult(decisions=tuple(decisions), overall=overall)
