"""本体语义的规范化与指纹：唯一实现点（执行计划 §4.4 / 统一方案 §2.4）。

两条链路都要算「同一份语义的指纹」：

- lightrag 推理链：`resolve_reasoning_context()`（schema + active axioms）
- jonex_logic 审查：`resolve_ontology_semantic_context()`（再加规则/同义词/工具绑定）

算法只要分叉成两份，同一 KB 就会算出两个指纹、历史快照再也解释不清。
所以投影与哈希都收在这里，两侧只调用、不复制。

投影只取会影响推理/抽取/校验行为的字段；schema_version、source_hash、
时间戳、公理描述等存储或展示元数据不进入指纹，避免无语义变化却漂移。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Optional

#: 规范化算法版本：投影字段或排序规则一改就必须升版本，否则旧快照无法复算。
CANONICALIZER_VERSION = "osc-v4"


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )


def sha256_of(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _sorted_strings(values: Any) -> list[str]:
    if not isinstance(values, (list, tuple, set)):
        return []
    return sorted(str(item) for item in values if str(item or "").strip())


def _project_attribute(attr: Any) -> dict:
    if not isinstance(attr, dict):
        return {}
    enum_values = attr.get("enum_values")
    if enum_values is None:
        enum_values = attr.get("values")
    return {
        "name": attr.get("name"),
        "display_name": attr.get("display_name"),
        "description": attr.get("description"),
        "type": attr.get("type"),
        "required": bool(attr.get("required")),
        "is_primary_key": bool(attr.get("is_primary_key")),
        "enum_values": _sorted_strings(enum_values),
        "parent_attributes": _sorted_strings(attr.get("parent_attributes")),
        "physical_name": attr.get("physical_name"),
        "role": attr.get("role"),
        "unit": attr.get("unit"),
        "grain": attr.get("grain"),
        "semantic_sources": attr.get("semantic_sources") or {},
        "semantic_conflicts": attr.get("semantic_conflicts") or {},
        "sources": attr.get("sources") or [],
    }


def schema_projection(schema: Optional[dict]) -> dict:
    """schema 的语义投影：只取会改变推理/抽取语义的字段。

    schema_version / source_hash / 顶层 sources 只代表存储版本或读取来源，
    重投影或换一份等价来源不应改变语义指纹；数据源落点由
    source_mapping_fingerprint 单独跟踪。
    """
    data = schema if isinstance(schema, dict) else {}
    disambiguation = data.get("disambiguation") if isinstance(data.get("disambiguation"), dict) else {}
    return {
        "disambiguation": {
            "case_insensitive": bool(disambiguation.get("case_insensitive", True)),
            "alias_merge": bool(disambiguation.get("alias_merge", True)),
        },
        "entities": [
            {
                "name": e.get("name"),
                "display_name": e.get("display_name"),
                "description": e.get("description"),
                "requirement": e.get("requirement"),
                "status": e.get("status"),
                "aliases": _sorted_strings(e.get("aliases")),
                "extraction_skills": e.get("extraction_skills"),
                "attributes": [
                    _project_attribute(attr)
                    for attr in (e.get("attributes") or [])
                    if isinstance(attr, dict)
                ],
            }
            for e in data.get("entity_types") or []
            if isinstance(e, dict)
        ],
        "relations": [
            {
                "name": r.get("name"),
                "display_name": r.get("display_name"),
                "description": r.get("description"),
                "status": r.get("status"),
                "aliases": _sorted_strings(r.get("aliases")),
                "source": r.get("source"),
                "target": r.get("target"),
                "source_types": _sorted_strings(r.get("source_types")),
                "target_types": _sorted_strings(r.get("target_types")),
                "cardinality": r.get("cardinality"),
                "inverse_of": r.get("inverse_of"),
                "source_column": r.get("source_column"),
                "target_column": r.get("target_column"),
                "origin": r.get("origin"),
            }
            for r in data.get("relation_types") or []
            if isinstance(r, dict)
        ],
        "constraints": [
            {
                "name": c.get("name"),
                "target_type": c.get("target_type"),
                "target_code": c.get("target_code"),
                "target_codes": _sorted_strings(c.get("target_codes")),
                "constraint_type": c.get("constraint_type"),
                "expression": c.get("expression"),
                "suggestion": c.get("suggestion"),
                "enabled": c.get("enabled"),
                "status": c.get("status"),
                "target_label": c.get("target_label"),
            }
            for c in data.get("constraints") or []
            if isinstance(c, dict)
        ],
    }


_AXIOM_SEMANTIC_KEYS = ("kind", "subject", "object", "chain", "facets")


def axiom_projection(axioms: Iterable[dict]) -> list:
    """公理投影：只取影响推理的语义字段。

    描述（description）/模块（module）属于展示与来源元数据，不进入语义指纹；
    仅当旧行尚未带语义字段时才回落到 content_hash，保证历史数据仍可比较。
    """
    items: list = []
    for axiom in axioms or []:
        if not isinstance(axiom, dict):
            continue
        if any(key in axiom for key in _AXIOM_SEMANTIC_KEYS):
            items.append([
                axiom.get("axiom_key"),
                axiom.get("status"),
                axiom.get("kind"),
                axiom.get("subject"),
                axiom.get("object"),
                axiom.get("chain") or [],
                axiom.get("facets") or [],
            ])
        else:
            items.append([
                axiom.get("axiom_key"),
                axiom.get("status"),
                axiom.get("content_revision"),
                axiom.get("content_hash"),
            ])
    return items


def _canonicalize_rule_ast_general(
    premises: list[dict], conclusion: dict, variables: list[str],
) -> list:
    """任意变量数的 alpha 规范形：分区细化 + 个体化回溯，避免阶乘枚举。"""
    records: list[tuple[str, dict]] = [("premise", atom) for atom in premises]
    if conclusion:
        records.append(("conclusion", conclusion))

    def constants(atom: dict) -> tuple[tuple[str, str], ...]:
        return tuple(sorted(
            (str(key), canonical_json(value))
            for key, value in atom.items()
            if key not in ("s", "o")
        ))

    def variable_signature(
        var: str, classes: Optional[dict[str, int]],
    ) -> tuple:
        parts = []
        for part, atom in records:
            atom_constants = constants(atom)
            if atom.get("s") == var:
                other = atom.get("o") if atom.get("kind") == "rel" else None
                parts.append((
                    part, "s", atom_constants,
                    classes.get(other) if classes is not None and other else None,
                ))
            if atom.get("kind") == "rel" and atom.get("o") == var:
                parts.append((
                    part, "o", atom_constants,
                    classes.get(atom.get("s")) if classes is not None else None,
                ))
        return tuple(sorted(parts, key=canonical_json))

    def refine(classes: dict[str, int]) -> dict[str, int]:
        while True:
            signatures = {
                var: (classes[var], variable_signature(var, classes))
                for var in classes
            }
            ordered = sorted(
                classes,
                key=lambda var: (classes[var], canonical_json(signatures[var][1])),
            )
            updated: dict[str, int] = {}
            previous: Optional[str] = None
            next_id = -1
            for var in ordered:
                signature = canonical_json(signatures[var])
                if signature != previous:
                    next_id += 1
                    previous = signature
                updated[var] = next_id
            if updated == classes:
                return classes
            classes = updated

    def rename_atom(atom: dict, mapping: dict[str, str]) -> dict:
        out = dict(atom)
        for field in ("s", "o"):
            value = out.get(field)
            if isinstance(value, str) and value in mapping:
                out[field] = mapping[value]
        return out

    def build(mapping: dict[str, str]) -> list:
        return [
            sorted(
                (rename_atom(atom, mapping) for atom in premises),
                key=canonical_json,
            ),
            rename_atom(conclusion, mapping) if conclusion else {},
        ]

    # 初始分区只依赖常量与角色，变量重命名不改变分区结果。
    initial_signatures = {
        var: variable_signature(var, None) for var in variables
    }
    ordered_variables = sorted(
        variables, key=lambda var: canonical_json(initial_signatures[var]),
    )
    initial_classes: dict[str, int] = {}
    previous: Optional[str] = None
    next_id = -1
    for var in ordered_variables:
        signature = canonical_json(initial_signatures[var])
        if signature != previous:
            next_id += 1
            previous = signature
        initial_classes[var] = next_id

    def search(classes: dict[str, int]) -> list:
        refined = refine(classes)
        blocks: dict[int, list[str]] = {}
        for var, class_id in refined.items():
            blocks.setdefault(class_id, []).append(var)
        non_singleton = [class_id for class_id in sorted(blocks) if len(blocks[class_id]) > 1]
        if not non_singleton:
            order = sorted(refined, key=lambda var: refined[var])
            mapping = {var: f"v{index + 1}" for index, var in enumerate(order)}
            return build(mapping)
        chosen_block = non_singleton[0]
        new_class_id = max(refined.values()) + 1
        best: Optional[list] = None
        best_serialized: Optional[str] = None
        for chosen in sorted(blocks[chosen_block]):
            next_classes = dict(refined)
            next_classes[chosen] = new_class_id
            candidate = search(next_classes)
            serialized = canonical_json(candidate)
            if best_serialized is None or serialized < best_serialized:
                best_serialized = serialized
                best = candidate
        return best if best is not None else build({
            var: f"v{index + 1}" for index, var in enumerate(variables)
        })

    return search(initial_classes)


def _canonical_rule_ast(rule: dict) -> list:
    """规则的 alpha + 前提顺序无关规范形。

    变量数 <=5 沿用全排列最小序列化，保持既有指纹稳定；更大规则改用
    分区细化 + 个体化回溯，避免阶乘枚举且不再依赖变量书写顺序。
    """
    from itertools import permutations

    premises = [p for p in (rule.get("premises") or []) if isinstance(p, dict)]
    conclusion = rule.get("conclusion") if isinstance(rule.get("conclusion"), dict) else {}
    variables: list[str] = []
    for atom in [*premises, conclusion]:
        for field in ("s", "o"):
            value = atom.get(field)
            if isinstance(value, str) and value and value not in variables:
                variables.append(value)
    if not variables:
        return [sorted(premises, key=canonical_json), conclusion]
    if len(variables) > 5:
        return _canonicalize_rule_ast_general(premises, conclusion, variables)

    def rename_atom(atom: dict, mapping: dict[str, str]) -> dict:
        out = dict(atom)
        for field in ("s", "o"):
            value = out.get(field)
            if isinstance(value, str) and value in mapping:
                out[field] = mapping[value]
        return out

    best_serialized: Optional[str] = None
    best_ast: list = [[], {}]
    for order in permutations(sorted(variables)):
        mapping = {name: f"v{index + 1}" for index, name in enumerate(order)}
        renamed_premises = sorted(
            (rename_atom(atom, mapping) for atom in premises),
            key=canonical_json,
        )
        renamed_conclusion = rename_atom(conclusion, mapping) if conclusion else {}
        candidate = [renamed_premises, renamed_conclusion]
        serialized = canonical_json(candidate)
        if best_serialized is None or serialized < best_serialized:
            best_serialized = serialized
            best_ast = candidate
    return best_ast


def rule_projection(rules: Iterable[dict]) -> list:
    """推理规则语义投影：只取规则键、状态与规范化 AST 主体。

    name / description / text / updated_at 等展示或审计字段不参与指纹；
    变量统一重命名（alpha 等价）且前提排序，避免同一语义因写法不同算出两个指纹。
    """
    items = []
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        try:
            ast_norm = _canonical_rule_ast(rule)
        except Exception:
            premises = [p for p in (rule.get("premises") or []) if isinstance(p, dict)]
            conclusion = rule.get("conclusion") if isinstance(rule.get("conclusion"), dict) else {}
            ast_norm = [sorted(premises, key=canonical_json), conclusion]
        items.append([
            rule.get("rule_key"),
            rule.get("status"),
            ast_norm,
        ])
    return sorted(items, key=lambda item: str(item[0] or ""))


def schema_fingerprint(schema: Optional[dict]) -> str:
    return sha256_of({"version": CANONICALIZER_VERSION, "schema": schema_projection(schema)})


def axiom_fingerprint(axioms: Iterable[dict]) -> str:
    return sha256_of({"version": CANONICALIZER_VERSION, "axioms": axiom_projection(axioms)})


def rule_fingerprint(rules: Iterable[dict]) -> str:
    return sha256_of({"version": CANONICALIZER_VERSION, "rules": rule_projection(rules)})
