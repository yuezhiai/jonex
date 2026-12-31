"""规则冲突检测：规则与规则、规则与公理（T6）。"""
from __future__ import annotations

import json
from itertools import combinations, permutations
from typing import Iterable, Optional

from .axiom_checks import AxiomIndex, build_index
from .rule_checks import rule_issue
from .schema_context import SchemaContext


def _json(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _variables_in(premises: list[dict], conclusion: dict) -> list[str]:
    variables: list[str] = []
    for atom in [*premises, conclusion]:
        for field in ("s", "o"):
            value = atom.get(field)
            if value and value not in variables:
                variables.append(value)
    return variables


def _remap_atom(atom: dict, mapping: dict[str, str]) -> dict:
    out = dict(atom)
    for field in ("s", "o"):
        value = out.get(field)
        if value in mapping:
            out[field] = mapping[value]
    return out


def _canonical_clause_key(premises: list[dict], conclusion: dict) -> str:
    """与变量命名、前提顺序无关的子句表示。

    对变量排列取字典序最小表示，同时把前提按规范化后的形状排序；这样仅前提
    重排或变量改名的规则会得到同一 key，变量绑定不同则不会误判为相同。
    """
    variables = _variables_in(premises, conclusion)
    if not variables:
        return _json({
            "premises": sorted(_json(atom) for atom in premises),
            "conclusion": conclusion,
        })
    if len(variables) <= 6:
        orders = permutations(variables)
    else:
        # 合法规则变量上限为 4；异常数据退化为按变量名排序，避免阶乘爆炸。
        orders = [tuple(sorted(variables))]
    best: Optional[str] = None
    for order in orders:
        mapping = {var: f"v{index + 1}" for index, var in enumerate(order)}
        mapped_premises = sorted(
            _json(_remap_atom(atom, mapping)) for atom in premises
        )
        key = _json({
            "premises": mapped_premises,
            "conclusion": _remap_atom(conclusion, mapping),
        })
        if best is None or key < best:
            best = key
    return best or ""


def _distinct_premises(rule: dict) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for atom in rule.get("premises") or []:
        signature = _json(atom)
        if signature not in seen:
            seen.add(signature)
            out.append(atom)
    return out


def _premise_subset_matches(
    general: dict, specific: dict, general_key: Optional[str] = None,
) -> bool:
    """general 的前提集合是否为 specific 前提集合的真子集，且结论一致。"""
    general_premises = _distinct_premises(general)
    specific_premises = _distinct_premises(specific)
    if len(general_premises) >= len(specific_premises):
        return False
    if len(specific_premises) > 8:
        return False
    expected = general_key or _canonical_clause_key(
        general_premises, general.get("conclusion") or {},
    )
    conclusion = specific.get("conclusion") or {}
    for subset in combinations(specific_premises, len(general_premises)):
        if _canonical_clause_key(list(subset), conclusion) == expected:
            return True
    return False


def _relation_key(context: SchemaContext, relation: str) -> str:
    """统一用小写/canonical 键查 AxiomIndex（build_index 使用 resolve_relation）。"""
    return context.resolve_relation(relation) or context._key(relation)


def _predicate(atom: dict) -> str:
    if atom.get("kind") == "rel":
        return f"rel:{atom.get('p')}"
    return f"type:{atom.get('cls')}"


def _transitive_form(rule: dict) -> bool:
    premises = rule.get("premises") or []
    conclusion = rule.get("conclusion") or {}
    if len(premises) != 2 or conclusion.get("kind") != "rel":
        return False
    if any(atom.get("kind") != "rel" for atom in premises):
        return False
    p = conclusion.get("p")
    if not p or premises[0].get("p") != p or premises[1].get("p") != p:
        return False
    first, second = premises
    # 正向：?a P ?b AND ?b P ?c ⇒ ?a P ?c
    forward = (
        first.get("s") == conclusion.get("s")
        and second.get("o") == conclusion.get("o")
        and first.get("o") == second.get("s")
    )
    # 逆名归一后可能变成反序：?c P ?b AND ?b P ?a ⇒ ?c P ?a
    backward = (
        second.get("s") == conclusion.get("s")
        and first.get("o") == conclusion.get("o")
        and second.get("o") == first.get("s")
    )
    return forward or backward


def _rule_active(rule: dict) -> bool:
    # status 是唯一启停字段；旧 enabled 不再参与。
    return str(rule.get("status") or "") == "active"


def _disjoint_conflicts(rule: dict, context: SchemaContext, index: AxiomIndex) -> list[dict]:
    issues: list[dict] = []
    key = rule.get("rule_key") or ""
    conclusion = rule.get("conclusion") or {}
    if conclusion.get("kind") != "type":
        return issues
    cls = conclusion.get("cls")
    var = conclusion.get("s")
    if not cls or not var:
        return issues

    def check(candidate: str | None) -> None:
        if candidate and candidate != cls and index.classes_disjoint(candidate, cls):
            issues.append(rule_issue(
                "checks.rule.disjoint_conflict", "Violation", key,
                params={"variable": var, "class": cls, "conflicts_with": candidate},
            ))

    for atom in rule.get("premises") or []:
        if atom.get("kind") == "type" and atom.get("s") == var:
            check(atom.get("cls"))
        elif atom.get("kind") == "rel":
            side = "source" if atom.get("s") == var else "target" if atom.get("o") == var else None
            if not side:
                continue
            for endpoint in context.relation_endpoints(atom.get("p") or "", side):
                check(endpoint)
    return issues


def _characteristic_conflicts(
    rule: dict, context: SchemaContext, index: AxiomIndex,
) -> list[dict]:
    issues: list[dict] = []
    key = rule.get("rule_key") or ""
    conclusion = rule.get("conclusion") or {}
    if conclusion.get("kind") != "rel":
        return issues
    relation = conclusion.get("p") or ""
    relation_key = _relation_key(context, relation)
    characteristics = index.characteristics.get(relation_key, set())
    if conclusion.get("s") == conclusion.get("o") and "irreflexive" in characteristics:
        issues.append(rule_issue(
            "checks.rule.characteristic_conflict", "Violation", key,
            params={"relation": relation, "reason": "irreflexive_self_loop"},
        ))
    if "asymmetric" in characteristics:
        for atom in rule.get("premises") or []:
            if (
                atom.get("kind") == "rel"
                and _relation_key(context, atom.get("p") or "") == relation_key
                and atom.get("s") == conclusion.get("o")
                and atom.get("o") == conclusion.get("s")
            ):
                issues.append(rule_issue(
                    "checks.rule.characteristic_conflict", "Violation", key,
                    params={"relation": relation, "reason": "asymmetric_reverse"},
                ))
                break
    return issues


def _cardinality_risk(
    rule: dict, context: SchemaContext, index: AxiomIndex,
) -> list[dict]:
    conclusion = rule.get("conclusion") or {}
    if conclusion.get("kind") != "rel":
        return []
    relation = conclusion.get("p") or ""
    key_name = _relation_key(context, relation)
    rel_def = context.relations.get(key_name) or {}
    characteristics = index.characteristics.get(key_name, set())
    cardinality = str(rel_def.get("cardinality") or "").lower()
    if "functional" in characteristics or cardinality == "one_to_one":
        return [rule_issue(
            "checks.rule.cardinality_risk", "Warning", rule.get("rule_key") or "",
            params={"relation": relation},
        )]
    return []


def _recursion(rules: list[dict]) -> list[dict]:
    by_key = {rule.get("rule_key"): rule for rule in rules}
    conclusion_predicates: dict[str, set[str]] = {}
    for rule in rules:
        conclusion = rule.get("conclusion") or {}
        if conclusion:
            conclusion_predicates.setdefault(_predicate(conclusion), set()).add(
                rule.get("rule_key"),
            )

    edges: dict[str, set[str]] = {key: set() for key in by_key}
    for rule in rules:
        key = rule.get("rule_key")
        for premise in rule.get("premises") or []:
            for other in conclusion_predicates.get(_predicate(premise), set()):
                if other == key and _transitive_form(rule):
                    continue
                edges[key].add(other)

    state: dict[str, int] = {}
    stack: list[str] = []
    cycle_nodes: set[str] = set()

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, set()):
            if state.get(nxt) == 1:
                try:
                    index = stack.index(nxt)
                    cycle_nodes.update(stack[index:])
                except ValueError:
                    cycle_nodes.add(nxt)
            elif nxt not in state:
                visit(nxt)
        stack.pop()
        state[node] = 2

    for node in edges:
        if node not in state:
            visit(node)

    return [
        rule_issue("checks.rule.recursion", "Violation", key,
                   params={"rule": key})
        for key in sorted(cycle_nodes)
    ]


def _depends_on_inactive(
    rule: dict, context: SchemaContext,
) -> list[dict]:
    """规则引用了已废弃的关系时给出告警（公理引用只认 active）。"""
    issues: list[dict] = []
    key = rule.get("rule_key") or ""
    for atom in rule.get("premises") or []:
        if atom.get("kind") == "rel":
            relation = atom.get("p") or ""
            resolved = context.resolve_relation(relation)
            if resolved in context.deprecated_relations:
                issues.append(rule_issue(
                    "checks.rule.depends_on_inactive", "Warning", key,
                    params={"relation": relation},
                ))
    return issues


def check_rule_conflicts(
    rules: Iterable[dict],
    context: SchemaContext,
    *,
    active_axioms: Iterable[dict] = (),
    rejected_axioms: Iterable[dict] = (),
) -> list[dict]:
    """只对 active 的规则做冲突检测；rejected_axioms 仅为旧调用方兼容保留。"""
    del rejected_axioms
    active_rules = [rule for rule in rules if _rule_active(rule)]
    active_axioms = list(active_axioms)
    index = build_index(context, active_axioms)
    issues: list[dict] = []

    # duplicate / subsumed
    by_key = {rule.get("rule_key"): rule for rule in active_rules}
    keys = list(by_key)
    clause_keys = {
        key: _canonical_clause_key(
            list(by_key[key].get("premises") or []),
            by_key[key].get("conclusion") or {},
        )
        for key in keys
    }
    subset_keys = {
        key: _canonical_clause_key(
            _distinct_premises(by_key[key]),
            by_key[key].get("conclusion") or {},
        )
        for key in keys
    }
    for i, left_key in enumerate(keys):
        left = by_key[left_key]
        for right_key in keys[i + 1:]:
            right = by_key[right_key]
            if clause_keys[left_key] == clause_keys[right_key]:
                issues.append(rule_issue(
                    "checks.rule.duplicate", "Violation", right_key,
                    params={"other": left_key},
                ))
                continue
            if _premise_subset_matches(left, right, subset_keys[left_key]):
                issues.append(rule_issue(
                    "checks.rule.subsumed", "Warning", right_key,
                    params={"other": left_key},
                ))
            elif _premise_subset_matches(right, left, subset_keys[right_key]):
                issues.append(rule_issue(
                    "checks.rule.subsumed", "Warning", left_key,
                    params={"other": right_key},
                ))

    for rule in active_rules:
        key = rule.get("rule_key") or ""
        conclusion = rule.get("conclusion") or {}
        relation = conclusion.get("p") if conclusion.get("kind") == "rel" else None
        if relation and "transitive" in index.characteristics.get(
            _relation_key(context, relation), set(),
        ) and _transitive_form(rule):
            issues.append(rule_issue(
                "checks.rule.redundant_with_axiom", "Warning", key,
                params={"relation": relation},
            ))
        issues.extend(_disjoint_conflicts(rule, context, index))
        issues.extend(_characteristic_conflicts(rule, context, index))
        issues.extend(_cardinality_risk(rule, context, index))
        issues.extend(_depends_on_inactive(rule, context))

    issues.extend(_recursion(active_rules))
    unique: list[dict] = []
    seen: set[str] = set()
    for item in issues:
        signature = _json(item)
        if signature not in seen:
            seen.add(signature)
            unique.append(item)
    return unique


__all__ = ["check_rule_conflicts"]
