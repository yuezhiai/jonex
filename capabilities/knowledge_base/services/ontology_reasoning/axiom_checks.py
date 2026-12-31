"""公理规范化与校验（纯函数，不读库）。

规则 id 与 `contracts/reasoning_rules/rule-ids.md` 对齐；引用解析用
`SchemaContext`，层级闭包由当前 active 公理 + 本批 active 公理共同构成。
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .contract import (
    AXIOM_KINDS,
    AXIOM_ORIGINS,
    AXIOM_SOURCES,
    AXIOM_STATUSES,
    AXIOM_STATUS_ACTIVE,
    normalize_axiom_status,
)
from .schema_context import SchemaContext

ENTITY_AXIOM_KINDS = frozenset({"subClassOf", "disjointWith", "equivalentClass"})
RELATION_CHARACTERISTICS = frozenset({
    "transitive", "symmetric", "functional", "inverseFunctional",
    "reflexive", "irreflexive", "asymmetric",
})
ATTRIBUTE_AXIOM_KINDS = frozenset({"datatypeFacet"})
FACET_KINDS = frozenset({
    "pattern", "minLength", "maxLength", "totalDigits",
    "fractionDigits", "minInclusive", "maxInclusive",
})
INTEGER_FACET_KINDS = frozenset({
    "minLength", "maxLength", "totalDigits", "fractionDigits",
})
_OVERLAP_RELATIONS = frozenset({"part_of", "belongs_to"})


def _issue(
    code: str,
    severity: str,
    axiom_key: str = "",
    *,
    field_name: str = "",
    params: Optional[dict] = None,
) -> dict:
    target: dict = {"kind": "axiom", "id": axiom_key or ""}
    if field_name:
        target["field"] = field_name
    out = {"code": code, "severity": severity, "target": target}
    if params:
        out["params"] = params
    return out


def _norm(value) -> str:
    return str(value or "").strip()


def _resolve_relation_with_inverse(
    context: SchemaContext, name,
) -> tuple[Optional[str], bool]:
    """解析关系名，返回 (canonical 关系 key, 是否虚拟逆关系)。

    `inverse_names` 收录的不在真实关系表里的 `inverse_of` 名是虚拟逆名：
    它表示真实关系的反向，解析成 owner 关系时带上方向标记，调用方据此
    交换端点或转换 functional / inverseFunctional。
    """
    resolved = context.resolve_relation(name)
    if resolved:
        return resolved, False
    owner = context.inverse_names.get(context._key(name))
    if owner:
        return owner, True
    return None, False


def _logical_relation_key(context: SchemaContext, name) -> Optional[str]:
    """带方向的关系标识：真实关系用 canonical key，虚拟逆名加 `~` 前缀。"""
    resolved, inverse = _resolve_relation_with_inverse(context, name)
    if not resolved:
        return None
    return f"~{resolved}" if inverse else resolved


def _logical_characteristic(kind: str, inverse: bool) -> str:
    """虚拟逆关系上的特征：functional 与 inverseFunctional 互为逆命题。"""
    if not inverse:
        return kind
    return {
        "functional": "inverseFunctional",
        "inverseFunctional": "functional",
    }.get(kind, kind)


def _relation_endpoints_with_inverse(
    context: SchemaContext, key: str, inverse: bool, side: str,
) -> set[str]:
    actual_side = side
    if inverse:
        actual_side = "target" if side == "source" else "source"
    return context.relation_endpoints(key, actual_side)


def _check_facet_list(axiom: dict) -> list[dict]:
    """校验 datatypeFacet 的 facets 结构与取值，避免非法约束被静默忽略。"""
    issues: list[dict] = []
    key = axiom.get("axiom_key") or ""
    facets = axiom.get("facets") or []
    if not facets:
        issues.append(_issue(
            "checks.axiom.facetInvalid", "Violation", key,
            field_name="facets", params={"reason": "empty"},
        ))
        return issues
    for index, facet in enumerate(facets):
        field_name = f"facets[{index}]"
        if not isinstance(facet, dict):
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={"reason": "not_an_object", "index": index},
            ))
            continue
        facet_kind = _norm(facet.get("kind"))
        if not facet_kind:
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={"reason": "missing_kind", "index": index},
            ))
            continue
        if facet_kind not in FACET_KINDS:
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={"reason": "unknown_kind", "kind": facet_kind, "index": index},
            ))
            continue
        value = facet.get("value")
        if value is None or (isinstance(value, str) and not value.strip()):
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={"reason": "missing_value", "kind": facet_kind, "index": index},
            ))
            continue
        if facet_kind == "pattern":
            if not isinstance(value, str):
                issues.append(_issue(
                    "checks.axiom.facetInvalid", "Violation", key,
                    field_name=field_name,
                    params={
                        "reason": "invalid_value", "kind": facet_kind,
                        "expected": "string", "index": index,
                    },
                ))
            continue
        if facet_kind in INTEGER_FACET_KINDS:
            # bool 是 int 的子类，必须先排除，避免 true/false 混进数值 facet。
            if isinstance(value, bool) or not isinstance(value, int):
                issues.append(_issue(
                    "checks.axiom.facetInvalid", "Violation", key,
                    field_name=field_name,
                    params={
                        "reason": "invalid_value", "kind": facet_kind,
                        "expected": "integer", "index": index,
                    },
                ))
            elif value < 0:
                issues.append(_issue(
                    "checks.axiom.facetInvalid", "Violation", key,
                    field_name=field_name,
                    params={
                        "reason": "out_of_range", "kind": facet_kind, "index": index,
                    },
                ))
            continue
        # minInclusive / maxInclusive：有限数值，不接受字符串或布尔值。
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={
                    "reason": "invalid_value", "kind": facet_kind,
                    "expected": "number", "index": index,
                },
            ))
        elif not math.isfinite(float(value)):
            issues.append(_issue(
                "checks.axiom.facetInvalid", "Violation", key,
                field_name=field_name,
                params={
                    "reason": "invalid_value", "kind": facet_kind,
                    "expected": "finite_number", "index": index,
                },
            ))
    return issues


def _norm_ref(raw, axiom_key: str, field_name: str, issues: list[dict]) -> Optional[dict]:
    if not isinstance(raw, dict):
        issues.append(_issue(
            "checks.axiom.missingRef", "Violation", axiom_key,
            field_name=field_name, params={"reason": "missing"},
        ))
        return None
    kind = _norm(raw.get("kind")).lower()
    ref = _norm(raw.get("ref") or raw.get("id") or raw.get("name"))
    if kind not in {"entity", "relation", "attribute"} or not ref:
        issues.append(_issue(
            "checks.axiom.missingRef", "Violation", axiom_key,
            field_name=field_name,
            params={"kind": kind, "ref": ref},
        ))
        return None
    out = {"kind": kind, "ref": ref}
    owner = _norm(raw.get("owner"))
    if kind == "attribute":
        if not owner:
            issues.append(_issue(
                "checks.axiom.missingRef", "Violation", axiom_key,
                field_name=field_name, params={"reason": "attribute_owner_missing"},
            ))
            return out
        out["owner"] = owner
    return out


def normalize_axiom(raw) -> tuple[dict, list[dict]]:
    """把 YAML/DB 形状归一为契约形状；返回 (axiom, issues)。"""
    issues: list[dict] = []
    if not isinstance(raw, dict):
        key = f"ax_{uuid.uuid4().hex}"
        issues.append(_issue(
            "checks.axiom.kind_whitelist", "Violation", key,
            params={"reason": "not_an_object"},
        ))
        return {"axiom_key": key, "kind": "", "status": "active"}, issues

    axiom_key = _norm(raw.get("axiom_key") or raw.get("id")) or f"ax_{uuid.uuid4().hex}"
    kind = _norm(raw.get("kind"))
    if kind not in AXIOM_KINDS:
        issues.append(_issue(
            "checks.axiom.kind_whitelist", "Violation", axiom_key,
            params={"kind": kind},
        ))

    raw_status = _norm(raw.get("status")).lower()
    # 两态收敛：旧 proposed / rejected 兼容映射为 inactive；未知值仍报 issue。
    status = normalize_axiom_status(raw_status, default=AXIOM_STATUS_ACTIVE)
    if status not in AXIOM_STATUSES:
        issues.append(_issue(
            "checks.axiom.status_invalid", "Violation", axiom_key,
            params={"status": raw_status or status},
        ))
    source = _norm(raw.get("source")).lower() or "imported"
    if source not in AXIOM_SOURCES:
        issues.append(_issue(
            "checks.axiom.source_invalid", "Violation", axiom_key,
            params={"source": source},
        ))
    origin = _norm(raw.get("origin")).lower() or "imported"
    if origin not in AXIOM_ORIGINS:
        issues.append(_issue(
            "checks.axiom.origin_invalid", "Violation", axiom_key,
            params={"origin": origin},
        ))

    subject = _norm_ref(raw.get("subject"), axiom_key, "subject", issues)
    object_ref = _norm_ref(raw.get("object"), axiom_key, "object", issues) \
        if raw.get("object") is not None else None
    chain: list[dict] = []
    raw_chain = raw.get("chain")
    if isinstance(raw_chain, list):
        for index, item in enumerate(raw_chain):
            ref = _norm_ref(item, axiom_key, f"chain[{index}]", issues)
            if ref:
                chain.append(ref)
    facets = raw.get("facets") if isinstance(raw.get("facets"), list) else []

    axiom = {
        "axiom_key": axiom_key,
        "kind": kind,
        "subject": subject,
        "object": object_ref,
        "chain": chain,
        "facets": facets,
        "status": status,
        "source": source,
        "origin": origin,
        "module": _norm(raw.get("module")) or None,
        "description": _norm(raw.get("description")) or None,
    }
    base_revision = raw.get("base_revision")
    if isinstance(base_revision, int) and base_revision >= 0:
        axiom["base_revision"] = base_revision
    axiom["content_hash"] = axiom_content_hash(axiom)
    return axiom, issues


def axiom_content_hash(axiom: dict) -> str:
    """内容指纹：只覆盖语义字段，不含 status/source/origin/revision 等元数据。"""
    payload = {
        "kind": axiom.get("kind"),
        "subject": axiom.get("subject"),
        "object": axiom.get("object"),
        "chain": axiom.get("chain") or [],
        "facets": axiom.get("facets") or [],
        "module": axiom.get("module"),
        "description": axiom.get("description"),
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def axiom_identity(axiom: dict) -> str:
    payload = {
        "kind": axiom.get("kind"),
        "subject": axiom.get("subject"),
        "object": axiom.get("object"),
        "chain": axiom.get("chain") or [],
        "facets": axiom.get("facets") or [],
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass
class AxiomIndex:
    context: SchemaContext
    sub_class_parents: dict[str, set[str]] = field(default_factory=dict)
    equivalent_parents: dict[str, set[str]] = field(default_factory=dict)
    sub_prop_parents: dict[tuple, set[tuple]] = field(default_factory=dict)
    disjoint_pairs: set[frozenset] = field(default_factory=set)
    characteristics: dict[str, set[str]] = field(default_factory=dict)
    relation_axiom: dict[str, str] = field(default_factory=dict)
    sub_prop_axiom: dict[tuple, str] = field(default_factory=dict)
    _ancestors: dict[str, set[str]] = field(default_factory=dict)

    def _class_key(self, name: str) -> str:
        return self.context.resolve_entity(name) or self.context._key(name)

    def ancestors(self, name: str) -> set[str]:
        """subClassOf + equivalentClass 的祖先闭包（含自身）。"""
        key = self._class_key(name)
        if key in self._ancestors:
            return self._ancestors[key]
        result: set[str] = {key}
        stack = [key]
        while stack:
            current = stack.pop()
            for parent in self.sub_class_parents.get(current, set()):
                if parent not in result:
                    result.add(parent)
                    stack.append(parent)
            for parent in self.equivalent_parents.get(current, set()):
                if parent not in result:
                    result.add(parent)
                    stack.append(parent)
        self._ancestors[key] = result
        return result

    def is_subclass_or_equal(self, child: str, parent: str) -> bool:
        return self._class_key(parent) in self.ancestors(child)

    def classes_disjoint(self, a: str, b: str) -> bool:
        if not a or not b:
            return False
        for left in self.ancestors(a):
            for right in self.ancestors(b):
                if frozenset((left, right)) in self.disjoint_pairs:
                    return True
        return False

    def relation_endpoints(self, relation: str, side: str) -> set[str]:
        return self.context.relation_endpoints(relation, side)


def _relation_key(ref: Optional[dict]) -> Optional[str]:
    if not ref or ref.get("kind") != "relation":
        return None
    return ref.get("ref") or ""


def _attribute_key(ref: Optional[dict]) -> Optional[tuple]:
    if not ref or ref.get("kind") != "attribute":
        return None
    return (ref.get("owner") or "", ref.get("ref") or "")


def build_index(context: SchemaContext, axioms: Iterable[dict]) -> AxiomIndex:
    index = AxiomIndex(context=context)
    for axiom in axioms:
        if _norm(axiom.get("status")) != "active":
            continue
        kind = _norm(axiom.get("kind"))
        subject = axiom.get("subject") or {}
        object_ref = axiom.get("object") or {}
        key = _norm(axiom.get("axiom_key"))

        if kind in ENTITY_AXIOM_KINDS:
            child = context.resolve_entity(subject.get("ref"))
            parent = context.resolve_entity(object_ref.get("ref"))
            if not child or not parent:
                continue
            if kind == "subClassOf":
                index.sub_class_parents.setdefault(child, set()).add(parent)
            elif kind == "equivalentClass":
                index.equivalent_parents.setdefault(child, set()).add(parent)
                index.equivalent_parents.setdefault(parent, set()).add(child)
            elif kind == "disjointWith":
                index.disjoint_pairs.add(frozenset((child, parent)))

        elif kind == "subPropertyOf":
            child_r = _relation_key(subject)
            parent_r = _relation_key(object_ref)
            if child_r and parent_r:
                child, child_inv = _resolve_relation_with_inverse(context, child_r)
                parent, parent_inv = _resolve_relation_with_inverse(context, parent_r)
                if child and parent:
                    child_key = ("relation", child, child_inv)
                    parent_key = ("relation", parent, parent_inv)
                    index.sub_prop_parents.setdefault(
                        child_key, set(),
                    ).add(parent_key)
                    index.sub_prop_axiom[(child_key, parent_key)] = key
            child_a = _attribute_key(subject)
            parent_a = _attribute_key(object_ref)
            if child_a and parent_a:
                owner = context.resolve_entity(child_a[0])
                attr = context.resolve_attribute(child_a[0], child_a[1])
                parent_owner = context.resolve_entity(parent_a[0])
                parent_attr = context.resolve_attribute(parent_a[0], parent_a[1])
                if owner and attr and parent_owner and parent_attr:
                    child = ("attribute", owner, attr[1])
                    parent = ("attribute", parent_owner, parent_attr[1])
                    index.sub_prop_parents.setdefault(child, set()).add(parent)
                    index.sub_prop_axiom[(child, parent)] = key

        elif kind in RELATION_CHARACTERISTICS:
            relation, inverse = _resolve_relation_with_inverse(
                context, subject.get("ref"),
            )
            if relation:
                logical_kind = _logical_characteristic(kind, inverse)
                index.characteristics.setdefault(relation, set()).add(logical_kind)
                index.relation_axiom[f"{relation}:{logical_kind}"] = key
    return index


def _check_refs(axiom: dict, context: SchemaContext) -> list[dict]:
    issues: list[dict] = []
    kind = axiom.get("kind")
    key = axiom.get("axiom_key") or ""
    subject = axiom.get("subject")
    object_ref = axiom.get("object")

    if kind in ENTITY_AXIOM_KINDS:
        expected_subject, expected_object = "entity", "entity"
    elif kind == "subPropertyOf":
        raw_subject_kind = subject.get("kind") if isinstance(subject, dict) else None
        if raw_subject_kind not in {"relation", "attribute"}:
            issues.append(_issue(
                "checks.axiom.missingRef", "Violation", key,
                field_name="subject",
                params={
                    "expectedKind": "relation|attribute",
                    "actualKind": raw_subject_kind or "",
                },
            ))
            expected_subject = expected_object = None
        else:
            expected_subject = expected_object = raw_subject_kind
    elif kind in RELATION_CHARACTERISTICS or kind == "propertyChain":
        expected_subject, expected_object = "relation", None
    elif kind == "datatypeFacet":
        expected_subject, expected_object = "attribute", None
    else:
        return issues

    def check_ref(ref, expected_kind, field_name, required=True):
        if not isinstance(ref, dict):
            return
        actual = ref.get("kind") or ""
        if expected_kind and actual != expected_kind:
            issues.append(_issue(
                "checks.axiom.missingRef", "Violation", key,
                field_name=field_name,
                params={"expectedKind": expected_kind, "actualKind": actual},
            ))
            return
        if actual == "entity":
            resolved = context.resolve_entity(ref.get("ref"))
            if not resolved:
                issues.append(_issue(
                    "checks.axiom.missingRef", "Violation", key,
                    field_name=field_name, params={"ref": ref.get("ref") or ""},
                ))
            elif resolved in context.deprecated_entities:
                issues.append(_issue(
                    "checks.ref.entity_exists", "Violation", key,
                    field_name=field_name,
                    params={"ref": ref.get("ref") or "", "deprecated": True},
                ))
        elif actual == "relation":
            # inverse_of 是虚拟逆名：引用存在，但解析为 owner 关系时带反向标记。
            resolved, _inverse = _resolve_relation_with_inverse(
                context, ref.get("ref"),
            )
            if not resolved:
                issues.append(_issue(
                    "checks.axiom.missingRef", "Violation", key,
                    field_name=field_name, params={"ref": ref.get("ref") or ""},
                ))
            elif resolved in context.deprecated_relations:
                issues.append(_issue(
                    "checks.ref.relation_exists", "Violation", key,
                    field_name=field_name,
                    params={"ref": ref.get("ref") or "", "deprecated": True},
                ))
        elif actual == "attribute":
            resolved = context.resolve_attribute(ref.get("owner"), ref.get("ref"))
            if not resolved:
                issues.append(_issue(
                    "checks.axiom.missingRef", "Violation", key,
                    field_name=field_name,
                    params={"ref": ref.get("ref") or "", "owner": ref.get("owner") or ""},
                ))

    check_ref(subject, expected_subject, "subject")
    if object_ref is not None:
        check_ref(object_ref, expected_object, "object")
    elif kind in ENTITY_AXIOM_KINDS or kind == "subPropertyOf":
        issues.append(_issue(
            "checks.axiom.missingRef", "Violation", key,
            field_name="object", params={"reason": "missing"},
        ))

    if kind == "propertyChain":
        chain = axiom.get("chain") or []
        if not chain:
            issues.append(_issue("checks.axiom.chainInvalid", "Violation", key,
                                 field_name="chain", params={"reason": "empty"}))
        elif len(chain) < 2:
            issues.append(_issue("checks.axiom.chainInvalid", "Violation", key,
                                 field_name="chain", params={"reason": "too_short"}))
        for position, ref in enumerate(chain):
            if (ref or {}).get("kind") != "relation":
                issues.append(_issue(
                    "checks.axiom.chainInvalid", "Violation", key,
                    field_name=f"chain[{position}]",
                    params={"actualKind": (ref or {}).get("kind") or ""},
                ))
            else:
                check_ref(ref, "relation", f"chain[{position}]")
    if kind == "datatypeFacet":
        issues.extend(_check_facet_list(axiom))
    return issues


def _check_semantics(axiom: dict, index: AxiomIndex) -> list[dict]:
    issues: list[dict] = []
    key = axiom.get("axiom_key") or ""
    kind = axiom.get("kind")
    subject = axiom.get("subject") or {}
    object_ref = axiom.get("object") or {}
    context = index.context

    if kind in {"subClassOf", "subPropertyOf"}:
        if kind == "subPropertyOf" \
                and subject.get("kind") == "relation" \
                and object_ref.get("kind") == "relation":
            child_logical = _logical_relation_key(context, subject.get("ref"))
            parent_logical = _logical_relation_key(context, object_ref.get("ref"))
            if child_logical and parent_logical:
                same = child_logical == parent_logical
            else:
                same = subject.get("ref") == object_ref.get("ref")
        else:
            same = (
                subject.get("kind") == object_ref.get("kind")
                and subject.get("ref") == object_ref.get("ref")
                and subject.get("owner") == object_ref.get("owner")
            )
        if same:
            issues.append(_issue("checks.axiom.selfReference", "Violation", key))

    if kind == "equivalentClass":
        child = context.resolve_entity(subject.get("ref"))
        parent = context.resolve_entity(object_ref.get("ref"))
        if child and parent and frozenset((child, parent)) in index.disjoint_pairs:
            issues.append(_issue("checks.axiom.conflict", "Violation", key,
                                 params={"reason": "disjoint_vs_equivalent"}))

    if kind == "subPropertyOf":
        child_name, child_inv = _resolve_relation_with_inverse(
            context, subject.get("ref"),
        )
        parent_name, parent_inv = _resolve_relation_with_inverse(
            context, object_ref.get("ref"),
        )
        if child_name:
            sub_of_inverse = False
            if parent_name:
                child_chars = set(index.characteristics.get(child_name, set()))
                parent_chars = set(index.characteristics.get(parent_name, set()))
                if child_inv:
                    child_chars = {
                        _logical_characteristic(item, True) for item in child_chars
                    }
                if parent_inv:
                    parent_chars = {
                        _logical_characteristic(item, True) for item in parent_chars
                    }
                if "irreflexive" in parent_chars and "reflexive" in child_chars:
                    issues.append(_issue("checks.axiom.conflict", "Violation", key,
                                         params={"reason": "sub_reflexive_parent_irreflexive"}))
                if "asymmetric" in parent_chars and "symmetric" in child_chars:
                    issues.append(_issue("checks.axiom.conflict", "Violation", key,
                                         params={"reason": "sub_symmetric_parent_asymmetric"}))
                if child_name == parent_name and child_inv != parent_inv:
                    sub_of_inverse = True
            # 方向相反被当成包含：R subPropertyOf S，且 S 是 R 的 inverse_of。
            child_rel = context.relations.get(
                context.resolve_relation(subject.get("ref")) or "",
            ) or {}
            parent_rel = context.relations.get(
                context.resolve_relation(object_ref.get("ref")) or "",
            ) or {}
            inverse_child = context._key(child_rel.get("inverse_of"))
            inverse_parent = context._key(parent_rel.get("inverse_of"))
            child_targets = {
                context._key(subject.get("ref")), child_name or "",
            }
            parent_targets = {
                context._key(object_ref.get("ref")), parent_name or "",
            }
            if (inverse_child and inverse_child in parent_targets) \
                    or (inverse_parent and inverse_parent in child_targets):
                sub_of_inverse = True
            if sub_of_inverse:
                issues.append(_issue(
                    "checks.hierarchy.sub_of_inverse", "Warning", key,
                ))

    if kind == "subClassOf":
        child = context.resolve_entity(subject.get("ref"))
        parent = context.resolve_entity(object_ref.get("ref"))
        if child and parent:
            # 关系重叠提示：类层次被误写成实例关系。
            for rel_name, rel in context.relations.items():
                if _norm(rel.get("name")).lower() not in _OVERLAP_RELATIONS:
                    continue
                src = context.resolve_entity(rel.get("source"))
                tgt = context.resolve_entity(rel.get("target"))
                if {src, tgt} == {child, parent}:
                    issues.append(_issue(
                        "checks.hierarchy.overlaps_relation", "Warning", key,
                        params={"relation": rel.get("name") or rel_name},
                    ))
                    break
    return issues


def _check_property_axioms(axiom: dict, index: AxiomIndex) -> list[dict]:
    if _norm(axiom.get("kind")) != "subPropertyOf":
        return []
    issues: list[dict] = []
    key = axiom.get("axiom_key") or ""
    context = index.context
    subject = axiom.get("subject") or {}
    object_ref = axiom.get("object") or {}

    if subject.get("kind") == "relation" and object_ref.get("kind") == "relation":
        child, child_inv = _resolve_relation_with_inverse(
            context, subject.get("ref"),
        )
        parent, parent_inv = _resolve_relation_with_inverse(
            context, object_ref.get("ref"),
        )
        if not child or not parent:
            return issues
        for side in ("source", "target"):
            child_types = _relation_endpoints_with_inverse(
                context, child, child_inv, side,
            )
            parent_types = _relation_endpoints_with_inverse(
                context, parent, parent_inv, side,
            )
            if not child_types or not parent_types:
                continue
            compatible = any(
                index.is_subclass_or_equal(c, p)
                for c in child_types for p in parent_types
            )
            if not compatible:
                issues.append(_issue(
                    "checks.hierarchy.property_domain_range", "Violation", key,
                    field_name=side,
                    params={"child": sorted(child_types), "parent": sorted(parent_types)},
                ))
            elif not all(
                any(index.is_subclass_or_equal(c, p) for p in parent_types)
                for c in child_types
            ):
                issues.append(_issue(
                    "checks.hierarchy.property_domain_range", "Warning", key,
                    field_name=side,
                    params={"child": sorted(child_types), "parent": sorted(parent_types)},
                ))
        return issues

    if subject.get("kind") == "attribute" and object_ref.get("kind") == "attribute":
        child_owner = subject.get("owner") or ""
        parent_owner = object_ref.get("owner") or ""
        child_entity = context.resolve_entity(child_owner)
        parent_entity = context.resolve_entity(parent_owner)
        if not child_entity or not parent_entity:
            return issues
        if not index.is_subclass_or_equal(child_entity, parent_entity):
            if index.classes_disjoint(child_entity, parent_entity):
                issues.append(_issue(
                    "checks.hierarchy.property_domain_range", "Violation", key,
                    field_name="owner",
                    params={"child": child_owner, "parent": parent_owner},
                ))
            else:
                issues.append(_issue(
                    "checks.hierarchy.property_domain_range", "Warning", key,
                    field_name="owner",
                    params={"child": child_owner, "parent": parent_owner},
                ))
        child_type = context.attribute_type(child_owner, subject.get("ref") or "")
        parent_type = context.attribute_type(parent_owner, object_ref.get("ref") or "")
        if child_type and parent_type and not _datatype_compatible(child_type, parent_type):
            issues.append(_issue(
                "checks.hierarchy.property_datatype", "Violation", key,
                params={"child": child_type, "parent": parent_type},
            ))
    return issues


def _datatype_compatible(child: str, parent: str) -> bool:
    if child == parent:
        return True
    # 文本类内部互通；其余按精确匹配，避免把 number→string 当成可解释。
    return {child, parent} <= {"string", "text"}


def _check_cycles(axioms: Iterable[dict], context: SchemaContext) -> list[dict]:
    issues: list[dict] = []
    for kind in ("subClassOf", "subPropertyOf"):
        edges: dict[str, set[str]] = {}
        edge_axiom: dict[tuple[str, str], str] = {}
        for axiom in axioms:
            if _norm(axiom.get("status")) != "active" or _norm(axiom.get("kind")) != kind:
                continue
            subject = axiom.get("subject") or {}
            object_ref = axiom.get("object") or {}
            if kind == "subClassOf":
                child = context.resolve_entity(subject.get("ref"))
                parent = context.resolve_entity(object_ref.get("ref"))
            elif subject.get("kind") == "relation" and object_ref.get("kind") == "relation":
                child = _logical_relation_key(context, subject.get("ref"))
                parent = _logical_relation_key(context, object_ref.get("ref"))
            elif subject.get("kind") == "attribute" and object_ref.get("kind") == "attribute":
                child = context.resolve_attribute(subject.get("owner"), subject.get("ref"))
                parent = context.resolve_attribute(object_ref.get("owner"), object_ref.get("ref"))
                if child:
                    child = f"attr:{child[0]}:{child[1]}"
                if parent:
                    parent = f"attr:{parent[0]}:{parent[1]}"
            else:
                child = parent = None
            if not child or not parent or child == parent:
                # 自反由 checks.axiom.selfReference 负责，不当成环。
                continue
            edges.setdefault(child, set()).add(parent)
            edge_axiom[(child, parent)] = axiom.get("axiom_key") or ""

        state: dict[str, int] = {}
        reported: set[tuple[str, str]] = set()

        def visit(node: str) -> None:
            state[node] = 1
            for nxt in edges.get(node, set()):
                if state.get(nxt) == 1:
                    edge = (node, nxt)
                    if edge not in reported:
                        reported.add(edge)
                        issues.append(_issue(
                            "checks.hierarchy.cycle", "Violation",
                            edge_axiom.get(edge, ""),
                            params={"subject": node, "object": nxt, "kind": kind},
                        ))
                elif nxt not in state:
                    visit(nxt)
            state[node] = 2

        for node in sorted(edges):
            if node not in state:
                visit(node)
    return issues


def _check_characteristic_conflicts(
    axioms: Iterable[dict], context: SchemaContext,
) -> list[dict]:
    issues: list[dict] = []
    by_relation: dict[str, dict[str, str]] = {}
    for axiom in axioms:
        if _norm(axiom.get("status")) != "active":
            continue
        kind = _norm(axiom.get("kind"))
        if kind not in RELATION_CHARACTERISTICS:
            continue
        ref = (axiom.get("subject") or {}).get("ref") or ""
        resolved, inverse = _resolve_relation_with_inverse(context, ref)
        if not resolved:
            continue
        # 虚拟逆关系解析到 owner 关系，特征按逆命题换算后再按关系归组。
        logical_kind = _logical_characteristic(kind, inverse)
        by_relation.setdefault(resolved, {})[logical_kind] = (
            axiom.get("axiom_key") or ""
        )
    for ref, chars in by_relation.items():
        if "symmetric" in chars and "asymmetric" in chars:
            issues.append(_issue("checks.axiom.conflict", "Violation",
                                 chars["asymmetric"],
                                 params={"ref": ref, "reason": "symmetric_asymmetric"}))
        if "reflexive" in chars and "irreflexive" in chars:
            issues.append(_issue("checks.axiom.conflict", "Violation",
                                 chars["irreflexive"],
                                 params={"ref": ref, "reason": "reflexive_irreflexive"}))
        if "transitive" in chars and ({"functional", "inverseFunctional"} & set(chars)):
            issues.append(_issue("checks.axiom.characteristic_risk", "Warning",
                                 chars["transitive"],
                                 params={"ref": ref, "characteristics": sorted(chars)}))
    return issues


def _check_duplicates(axioms: list[dict]) -> list[dict]:
    issues: list[dict] = []
    seen: dict[str, str] = {}
    for axiom in axioms:
        identity = axiom_identity(axiom)
        key = axiom.get("axiom_key") or ""
        if identity in seen and seen[identity] != key:
            issues.append(_issue(
                "checks.axiom.duplicate", "Violation", key,
                params={"other": seen[identity]},
            ))
        else:
            seen.setdefault(identity, key)
    return issues


def _canonical_ref(ref, context: SchemaContext):
    """把可解析的别名引用归一到 schema 中的 canonical 名称；解析失败保持原值。"""
    if not isinstance(ref, dict):
        return ref
    kind = _norm(ref.get("kind")).lower()
    out = dict(ref)
    try:
        if kind == "entity":
            resolved = context.resolve_entity(ref.get("ref"))
            if resolved:
                entity = (getattr(context, "entities", None) or {}).get(resolved) or {}
                out["ref"] = _norm(entity.get("name")) or _norm(ref.get("ref"))
        elif kind == "relation":
            resolved = context.resolve_relation(ref.get("ref"))
            if resolved:
                relation = (getattr(context, "relations", None) or {}).get(resolved) or {}
                out["ref"] = _norm(relation.get("name")) or _norm(ref.get("ref"))
        elif kind == "attribute":
            resolved_attr = context.resolve_attribute(ref.get("owner"), ref.get("ref"))
            if resolved_attr:
                owner_key, attr_key = resolved_attr
                entities = getattr(context, "entities", None) or {}
                attributes = getattr(context, "attributes", None) or {}
                owner = entities.get(owner_key) or {}
                attr = attributes.get(resolved_attr) or {}
                out["owner"] = _norm(owner.get("name")) or _norm(ref.get("owner"))
                out["ref"] = _norm(attr.get("name")) or _norm(ref.get("ref"))
    except Exception:  # noqa: BLE001 — 兼容精简 schema context 桩实现
        return ref
    return out


def canonicalize_axiom_refs(axiom: dict, context: SchemaContext) -> dict:
    """归一公理中的 subject / object / chain 引用为 canonical 编码。"""
    if not isinstance(axiom, dict):
        return axiom
    out = dict(axiom)
    if out.get("subject") is not None:
        out["subject"] = _canonical_ref(out.get("subject"), context)
    if out.get("object") is not None:
        out["object"] = _canonical_ref(out.get("object"), context)
    if isinstance(out.get("chain"), list):
        out["chain"] = [_canonical_ref(item, context) for item in out["chain"]]
    # 关系特征公理上的虚拟逆名不能原样落库：解析为 owner 关系，并把
    # functional / inverseFunctional 按逆关系成对换算，否则特征会被静默忽略。
    kind = _norm(out.get("kind"))
    subject = out.get("subject")
    if kind in RELATION_CHARACTERISTICS and isinstance(subject, dict) \
            and _norm(subject.get("kind")).lower() == "relation":
        resolved, inverse = _resolve_relation_with_inverse(
            context, subject.get("ref"),
        )
        if resolved:
            relation = (getattr(context, "relations", None) or {}).get(resolved) or {}
            out["subject"] = {
                **subject,
                "ref": _norm(relation.get("name")) or _norm(subject.get("ref")),
            }
            out["kind"] = _logical_characteristic(kind, inverse)
    return out


def _unsatisfiable_classes(index: AxiomIndex) -> set[str]:
    """返回闭包上同时落在互斥类之下的类 key 集合。"""
    candidates: set[str] = set(index.sub_class_parents) | set(index.equivalent_parents)
    for left, right in index.disjoint_pairs:
        candidates.add(left)
        candidates.add(right)
    return {cls for cls in candidates if index.classes_disjoint(cls, cls)}


def check_axioms(
    raw_axioms: Iterable[dict],
    context: SchemaContext,
    existing_active: Optional[Iterable[dict]] = None,
    rejected_axioms: Optional[Iterable[dict]] = None,
) -> tuple[list[dict], list[dict]]:
    """规范化并校验一批公理；返回 (normalized, issues)。

    `existing_active` 是库里已有的 active 公理，用来检测跨批冲突/环；
    issues 只针对本批公理给出（read-time 列表会单独跑单条校验）。
    `rejected_axioms` 仅为旧调用方保留兼容参数：两态后不再有 rejected 概念，内部忽略。
    """
    normalized: list[dict] = []
    issues: list[dict] = []
    for raw in raw_axioms:
        axiom, axiom_issues = normalize_axiom(raw)
        # 别名归一为 canonical 编码后再做引用/冲突判断与去重指纹。
        axiom = canonicalize_axiom_refs(axiom, context)
        axiom["content_hash"] = axiom_content_hash(axiom)
        normalized.append(axiom)
        issues.extend(axiom_issues)

    existing: list[dict] = []
    # 同 key 的本批公理会替换旧版本，旧版本不参与环/冲突/重复校验。
    incoming_keys = {
        str(item.get("axiom_key") or "") for item in normalized
    } - {""}
    for item in existing_active or []:
        if not isinstance(item, dict):
            continue
        status = normalize_axiom_status(item.get("status"), default=AXIOM_STATUS_ACTIVE)
        if status == AXIOM_STATUS_ACTIVE:
            key = str(item.get("axiom_key") or "")
            if key and key in incoming_keys:
                continue
            canonical = canonicalize_axiom_refs(item, context)
            existing.append({**canonical, "status": AXIOM_STATUS_ACTIVE})
    incoming_active = [
        a for a in normalized
        if normalize_axiom_status(a.get("status"), default=AXIOM_STATUS_ACTIVE)
        == AXIOM_STATUS_ACTIVE
    ]

    for axiom in normalized:
        issues.extend(_check_refs(axiom, context))

    index = build_index(context, [*existing, *incoming_active])
    for axiom in incoming_active:
        issues.extend(_check_semantics(axiom, index))
        issues.extend(_check_property_axioms(axiom, index))
    # 不可满足类需覆盖所有可能引入矛盾的候选（subClassOf / disjointWith /
    # equivalentClass 等）：按批内顺序逐条并入，只报告相对上一状态新增的类。
    prior_axioms = list(existing)
    prior_unsat = _unsatisfiable_classes(build_index(context, prior_axioms))
    for axiom in incoming_active:
        prior_axioms.append(axiom)
        next_unsat = _unsatisfiable_classes(build_index(context, prior_axioms))
        for cls in sorted(next_unsat - prior_unsat):
            entity = (getattr(context, "entities", None) or {}).get(cls) or {}
            issues.append(_issue(
                "checks.hierarchy.unsatisfiable", "Violation",
                axiom.get("axiom_key") or "",
                params={"class": _norm(entity.get("name")) or cls},
            ))
        prior_unsat = next_unsat
    # 仅报告本批相对既有 active 状态新引入的问题；既有公理之间的历史冲突
    # 不应阻断一次无关的新增/修改/导入。
    baseline_global_issues: list[dict] = []
    if existing:
        baseline_global_issues = [
            *_check_characteristic_conflicts(existing, context),
            *_check_cycles(existing, context),
            *_check_duplicates(existing),
        ]
    baseline_sigs = {
        json.dumps(item, ensure_ascii=False, sort_keys=True)
        for item in baseline_global_issues
    }
    global_issues = [
        *_check_characteristic_conflicts([*existing, *incoming_active], context),
        *_check_cycles([*existing, *incoming_active], context),
        *_check_duplicates([*existing, *incoming_active]),
    ]
    issues.extend(
        item for item in global_issues
        if json.dumps(item, ensure_ascii=False, sort_keys=True) not in baseline_sigs
    )

    # 去重（同一 code/severity/target/field/params），避免同一问题重复刷屏。
    unique: list[dict] = []
    seen: set[str] = set()
    for item in issues:
        signature = json.dumps(item, ensure_ascii=False, sort_keys=True)
        if signature in seen:
            continue
        seen.add(signature)
        unique.append(item)
    return normalized, unique


def has_violation(issues: Iterable[dict]) -> bool:
    return any(item.get("severity") == "Violation" for item in issues)


__all__ = [
    "AxiomIndex",
    "ENTITY_AXIOM_KINDS",
    "RELATION_CHARACTERISTICS",
    "axiom_content_hash",
    "axiom_identity",
    "build_index",
    "canonicalize_axiom_refs",
    "check_axioms",
    "has_violation",
    "normalize_axiom",
]
