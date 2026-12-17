"""RuleSet IR：受限纯数据规则集（执行计划 §5.1 / §5.3）。

规则是**数据**，不是代码：禁止用户提交 Python / SQL / Cypher / shell / prompt 作为执行逻辑。
本模块只做结构解析、校验与哈希，不执行规则（执行见 `ruleset_eval.py`）。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Optional

from jonex_core.common.exceptions import InvalidParameterError

from .fact_catalog import FactCatalog

RULESET_VERSION = "ruleset-ir-v1"

#: 首版允许的谓词。新增谓词必须同时补确定性求值、三态测试、证据契约与 DSL 校验（§5.2）。
PREDICATES = (
    "exists",
    "missing",
    "equals",
    "not_equals",
    "contains",
    "gt",
    "gte",
    "lt",
    "lte",
    "range",
    "boolean",
    "date_before",
    "date_after",
    "all",
    "any",
    "not",
    "manual_review",
)

#: 需要数值实参的谓词
_NUMERIC = {"gt", "gte", "lt", "lte", "range"}
#: 需要布尔实参的谓词
_BOOLEAN = {"boolean"}
#: 需要日期实参的谓词
_DATE = {"date_before", "date_after"}
#: 逻辑组合谓词（子检查放在 `checks`）
_LOGICAL = {"all", "any", "not"}

ACTIONS = ("pass", "reject", "manual_review")
MISSING_POLICIES = ("manual_review", "pass", "fail")


class RuleSetError(InvalidParameterError):
    """规则集结构错误（不是业务校验问题）。"""


@dataclass(frozen=True)
class Arg:
    kind: str  # fact | literal | ref
    fact: Optional[str] = None
    literal: Any = None
    ref: Optional[str] = None
    times: float = 1.0


@dataclass(frozen=True)
class Check:
    predicate: str
    args: tuple[Arg, ...] = ()
    params: dict = field(default_factory=dict)
    checks: tuple["Check", ...] = ()


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    action: str
    check: Check
    when: tuple[Check, ...] = ()
    evidence: tuple[str, ...] = ()
    missing_fact: str = "manual_review"
    missing_fact_explicit: bool = False
    minimum_confidence: float = 0.0
    enabled: bool = True
    rule_source: Optional[dict] = None
    samples: tuple[dict, ...] = ()


@dataclass(frozen=True)
class RuleSet:
    id: str
    rules: tuple[Rule, ...]
    version: int = 1
    status: str = "draft"

    def hash(self) -> str:
        payload = json.dumps(_ruleset_payload(self), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def rule_payload(rule: Rule) -> dict:
    """把一条规则还原成可再解析的 payload（覆盖合并用）。"""
    return {
        "id": rule.id,
        "title": rule.title,
        "action": rule.action,
        "enabled": rule.enabled,
        "missing_fact": rule.missing_fact,
        "minimum_confidence": rule.minimum_confidence,
        "evidence": list(rule.evidence),
        "check": _check_payload(rule.check),
        "when": [_check_payload(item) for item in rule.when],
        "samples": list(rule.samples),
        "rule_source": rule.rule_source,
    }


def ruleset_to_dict(ruleset: RuleSet) -> dict:
    """序列化成可入库 / 可再解析的 payload。"""
    return _ruleset_payload(ruleset)


def _ruleset_payload(ruleset: RuleSet) -> dict:
    return {
        "ir_version": RULESET_VERSION,
        "id": ruleset.id,
        "version": ruleset.version,
        "rules": [
            {
                "id": rule.id,
                "title": rule.title,
                "action": rule.action,
                "enabled": rule.enabled,
                "missing_fact": rule.missing_fact,
                "minimum_confidence": rule.minimum_confidence,
                "evidence": list(rule.evidence),
                "check": _check_payload(rule.check),
                "when": [_check_payload(item) for item in rule.when],
                # samples / rule_source 必须随规则一起入库：否则 round-trip 后
                # 发布门禁会把「样例缺失」误判成规则缺陷（实测 16 条 reject 全中）。
                "samples": list(rule.samples),
                "rule_source": rule.rule_source,
            }
            for rule in ruleset.rules
        ],
    }


def _check_payload(check: Check) -> dict:
    return {
        "predicate": check.predicate,
        "args": [_arg_payload(arg) for arg in check.args],
        "params": check.params,
        "checks": [_check_payload(item) for item in check.checks],
    }


def _arg_payload(arg: Arg) -> dict:
    if arg.kind == "fact":
        return {"fact": arg.fact}
    if arg.kind == "ref":
        payload = {"ref": arg.ref}
        if arg.times != 1.0:
            payload["times"] = arg.times
        return payload
    return {"literal": arg.literal}


def _parse_arg(raw: Any, where: str) -> Arg:
    if not isinstance(raw, dict):
        raise RuleSetError(message=f"{where}: 实参必须是对象")
    if "fact" in raw:
        path = str(raw.get("fact") or "").strip()
        if not path:
            raise RuleSetError(message=f"{where}: fact 实参缺少路径")
        return Arg(kind="fact", fact=path)
    if "ref" in raw:
        ref = str(raw.get("ref") or "").strip()
        if not ref:
            raise RuleSetError(message=f"{where}: ref 实参缺少引用名")
        try:
            times = float(raw.get("times", 1.0))
        except (TypeError, ValueError):
            raise RuleSetError(message=f"{where}: times 必须是数字")
        return Arg(kind="ref", ref=ref, times=times)
    if "literal" not in raw:
        raise RuleSetError(message=f"{where}: 实参必须是 fact / literal / ref 之一")
    return Arg(kind="literal", literal=raw.get("literal"))


def parse_check(raw: Any, where: str) -> Check:
    if not isinstance(raw, dict):
        raise RuleSetError(message=f"{where}: 检查项必须是对象")
    predicate = str(raw.get("predicate") or "").strip()
    if predicate not in PREDICATES:
        raise RuleSetError(message=f"{where}: 不支持的谓词 {predicate!r}")
    args = tuple(_parse_arg(item, f"{where}.args[{i}]") for i, item in enumerate(raw.get("args") or []))
    checks = tuple(
        parse_check(item, f"{where}.checks[{i}]") for i, item in enumerate(raw.get("checks") or [])
    )
    if predicate in _LOGICAL and not checks:
        raise RuleSetError(message=f"{where}: 逻辑谓词 {predicate} 需要 checks")
    if predicate not in _LOGICAL and not args:
        raise RuleSetError(message=f"{where}: 谓词 {predicate} 需要至少一个实参")
    return Check(predicate=predicate, args=args, params=dict(raw.get("params") or {}), checks=checks)


def parse_rule(raw: Any, where: str) -> Rule:
    if not isinstance(raw, dict):
        raise RuleSetError(message=f"{where}: 规则必须是对象")
    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        raise RuleSetError(message=f"{where}: 规则缺少 id")
    action = str(raw.get("action") or "").strip()
    if action not in ACTIONS:
        raise RuleSetError(message=f"{where}: action 必须是 {ACTIONS}")
    missing_fact = str(raw.get("missing_fact") or "manual_review").strip()
    if missing_fact not in MISSING_POLICIES:
        raise RuleSetError(message=f"{where}: missing_fact 必须是 {MISSING_POLICIES}")
    return Rule(
        id=rule_id,
        title=str(raw.get("title") or rule_id),
        action=action,
        check=parse_check(raw.get("check"), f"{where}.check"),
        when=tuple(parse_check(item, f"{where}.when[{i}]") for i, item in enumerate(raw.get("when") or [])),
        evidence=tuple(str(item) for item in (raw.get("evidence") or [])),
        missing_fact=missing_fact,
        missing_fact_explicit="missing_fact" in raw,
        minimum_confidence=float(raw.get("minimum_confidence") or 0.0),
        enabled=bool(raw.get("enabled", True)),
        rule_source=raw.get("rule_source") if isinstance(raw.get("rule_source"), dict) else None,
        samples=tuple(raw.get("samples") or []),
    )


def load_ruleset(raw: Any) -> RuleSet:
    """把 dict 解析成 RuleSet。结构问题直接抛 `RuleSetError`（业务校验见 `validate_ruleset`）。"""
    if not isinstance(raw, dict):
        raise RuleSetError(message="规则集必须是对象")
    ruleset_id = str(raw.get("id") or "").strip()
    if not ruleset_id:
        raise RuleSetError(message="规则集缺少 id")
    rules = tuple(parse_rule(item, f"rules[{i}]") for i, item in enumerate(raw.get("rules") or []))
    if not rules:
        raise RuleSetError(message="规则集至少需要一条规则")
    duplicate = {rule.id for rule in rules if [item.id for item in rules].count(rule.id) > 1}
    if duplicate:
        raise RuleSetError(message=f"规则 id 重复: {sorted(duplicate)}")
    return RuleSet(
        id=ruleset_id,
        rules=rules,
        version=int(raw.get("version") or 1),
        status=str(raw.get("status") or "draft"),
    )


def _iter_checks(check: Check):
    yield check
    for child in check.checks:
        yield from _iter_checks(child)


def _collect_facts(*checks: Check) -> set[str]:
    paths: set[str] = set()
    for root in checks:
        for check in _iter_checks(root):
            for arg in check.args:
                if arg.kind == "fact" and arg.fact:
                    paths.add(arg.fact)
    return paths


def _collect_refs(*checks: Check) -> set[str]:
    refs: set[str] = set()
    for root in checks:
        for check in _iter_checks(root):
            for arg in check.args:
                if arg.kind == "ref" and arg.ref:
                    refs.add(arg.ref)
    return refs


def _ref_resolves(ref: str, constants: dict) -> bool:
    node: Any = {"constants": constants}
    for part in ref.split("."):
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    return True


def replace_ruleset(rule: "Rule") -> Any:
    """构造只含单条规则的临时 RuleSet（恒真检测用，不参与持久化）。"""
    return RuleSet(
        id="__probe__",
        version=1,
        status="draft",
        rules=(rule,),
    )


def _can_fail(rule: "Rule", catalog: Any) -> bool:
    """这条规则能不能产出非 pass 结论？

    把「全给 / 全不给 / 逐个缺一」几组事实丢进求值器，只要出现一次非 pass 就算可判定。
    专门抓「action=pass + missing_fact=pass + 否定谓词」这类恒真规则 ——
    它们挂在规则集里却永远拦不住任何东西。
    """
    from .ruleset_eval import FactObservation, evaluate_ruleset
    from .sample_synthesis import _candidate_values, _collect_fact_paths

    paths: list[str] = []
    _collect_fact_paths(rule.check, paths)
    paths = [path for path in dict.fromkeys(paths) if catalog.get(path) is not None]
    if not paths:
        return False

    satisfied = [
        {"path": path, "value": _candidate_values(catalog.get(path).value_type)[0]}
        for path in paths
    ]
    attempts = [satisfied, []]
    for index in range(len(satisfied)):
        attempts.append([item for i, item in enumerate(satisfied) if i != index])

    single = replace_ruleset(rule)
    for attempt in attempts:
        observations = {
            item["path"]: FactObservation(
                path=item["path"], value=item["value"], confidence=1.0, qualified=True,
            )
            for item in attempt
        }
        try:
            evaluation = evaluate_ruleset(single, observations, {})
        except Exception:
            return True
        decision = next((d for d in evaluation.decisions if d.rule_id == rule.id), None)
        if decision is not None and decision.decision != "pass":
            return True
    return False


def validate_ruleset(
    ruleset: RuleSet,
    catalog: FactCatalog,
    *,
    constants: Optional[dict] = None,
) -> list[dict]:
    """发布门禁（执行计划 §5.3）：返回问题列表，空列表才允许发布。

    覆盖：fact 存在性、谓词与类型兼容、缺失语义是否显式、证据策略、样例覆盖、常量引用可解析。
    """
    issues: list[dict] = []
    allowed = set(catalog.allowed_paths())

    for rule in ruleset.rules:
        checks = (rule.check, *rule.when)
        facts = _collect_facts(*checks)

        for path in sorted(facts):
            if path not in allowed:
                issues.append({
                    "code": "fact_unknown",
                    "rule_id": rule.id,
                    "path": path,
                    "message": f"事实路径不在 fact catalog 中: {path}",
                })

        for check in (item for root in checks for item in _iter_checks(root)):
            wanted = (
                "number" if check.predicate in _NUMERIC
                else "boolean" if check.predicate in _BOOLEAN
                else "date" if check.predicate in _DATE
                else None
            )
            if wanted is None:
                continue
            for arg in check.args:
                if arg.kind != "fact" or not arg.fact:
                    continue
                entry = catalog.get(arg.fact)
                if entry is None:
                    continue  # 已作为 fact_unknown 报过
                if entry.value_type != wanted:
                    issues.append({
                        "code": "predicate_type_mismatch",
                        "rule_id": rule.id,
                        "path": arg.fact,
                        "message": f"{check.predicate} 需要 {wanted}，catalog 里是 {entry.value_type}",
                    })

        if facts and not rule.missing_fact_explicit:
            issues.append({
                "code": "missing_policy_implicit",
                "rule_id": rule.id,
                "message": "引用了事实却没显式声明 missing_fact",
            })

        if rule.action in ("pass", "reject"):
            if not rule.evidence:
                issues.append({
                    "code": "evidence_missing",
                    "rule_id": rule.id,
                    "message": "自动结论必须声明 evidence（事实路径）",
                })
            for path in rule.evidence:
                if path not in allowed:
                    issues.append({
                        "code": "evidence_unknown_fact",
                        "rule_id": rule.id,
                        "path": path,
                        "message": f"evidence 不在 fact catalog 中: {path}",
                    })
                elif path not in facts:
                    issues.append({
                        "code": "evidence_unreferenced",
                        "rule_id": rule.id,
                        "path": path,
                        "message": f"evidence 未被任何检查引用: {path}",
                    })

            expected = {
                str(item.get("expected"))
                for item in rule.samples
                if isinstance(item, dict) and item.get("expected") is not None
            }
            # manual_review 同样算"非通过"的验证结果：缺失策略是 manual_review 的规则
            # 靠"拿掉事实"只能得到 manual_review，构造不出 fail —— 这是策略决定的，不是缺样例。
            # 恒真检测：给了目录才有意义
            if catalog is not None and rule.action == "pass" and not _can_fail(rule, catalog):
                issues.append({
                    "code": "rule_tautology",
                    "rule_id": rule.id,
                    "message": "该规则在任何输入下都只会给出 pass（缺事实策略与谓词组合导致），等于不生效",
                })

            # 只要求「至少一条样例」：求值器的动作映射决定了 action=reject 的规则
            # 常常只能产出 reject / manual_review，强求 pass 会逼出伪造样例。
            # 样例的用途是「证明这条规则被真求值过」，不再规定两个方向都要有。
            if not expected:
                issues.append({
                    "code": "samples_incomplete",
                    "rule_id": rule.id,
                    "message": "自动规则至少需要一条样例",
                })

        if constants is not None:
            for ref in sorted(_collect_refs(*checks)):
                if not _ref_resolves(ref, constants):
                    issues.append({
                        "code": "ref_unresolved",
                        "rule_id": rule.id,
                        "ref": ref,
                        "message": f"常量引用解析不到: {ref}",
                    })

    return issues
