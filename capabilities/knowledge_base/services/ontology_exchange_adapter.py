#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""Compiled schema ↔ 本体交换包 v3 的纯适配器（阶段一）。

v3 解析只经 ``jonex_core.common.ontology_exchange_v3.parse_exchange_v3``；
本模块只做已解析对象与Jonex compiled schema 存储形状之间的映射。
"""
from __future__ import annotations

from typing import Any, Optional

from jonex_core.common.ontology_exchange_v3 import (
    ATTR_TYPES,
    CONSTRAINT_TYPES,
    ENTRY_STATUSES,
    ExchangeAnnotations,
    ExchangeAttribute,
    ExchangeAxiom,
    ExchangeBinding,
    ExchangeConstraint,
    ExchangeDisambiguation,
    ExchangeDomain,
    ExchangeEntity,
    ExchangeOntology,
    ExchangePromptHint,
    ExchangeRef,
    ExchangeRelation,
    ExchangeTargetRef,
    ExchangeValidation,
    OntologyExchangeV3,
)

_STRUCTURED_CONSTRAINT_TYPES = set(CONSTRAINT_TYPES)


def _as_extensions(value: Any) -> dict:
    return dict(value) if isinstance(value, dict) else {}


def _normalize_status(value: Any) -> str:
    text = str(value or "").strip().lower()
    return text if text in ENTRY_STATUSES else "active"


def _normalize_cardinality(value: Any) -> str:
    allowed = {"one_to_one", "one_to_many", "many_to_one", "many_to_many", "custom"}
    text = str(value or "custom").strip()
    return text if text in allowed else "custom"


def _collect_extension_paths(obj: Any, path: str = "") -> list[str]:
    paths: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            cur = f"{path}.{key}" if path else str(key)
            if key == "extensions" and isinstance(value, dict):
                for ns in sorted(value):
                    paths.append(f"{cur}.{ns}")
            else:
                paths.extend(_collect_extension_paths(value, cur))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            paths.extend(_collect_extension_paths(item, f"{path}[{idx}]"))
    return paths


def build_exchange_v3_package(
    knowledge_base_id: str,
    tenant_id: str,
    schema: dict,
    axioms: Optional[list[dict]] = None,
    warnings: Optional[list[str]] = None,
) -> dict:
    """compiled schema → v3 release 交换包。

    缺少稳定身份时返回 ``identity_migration_required=True``，不生成临时 id，
    也不构造交换包。
    """
    warnings_out = list(warnings or [])
    excluded_items: list[str] = []
    entities_in = [e for e in (schema.get("entity_types") or []) if isinstance(e, dict)]
    relations_in = [r for r in (schema.get("relation_types") or []) if isinstance(r, dict)]
    constraints_in = [c for c in (schema.get("constraints") or []) if isinstance(c, dict)]

    missing_identity: list[str] = []
    for entity in entities_in:
        if not str(entity.get("id") or "").strip():
            missing_identity.append(f"entity:{entity.get('name')}")
        for attr in entity.get("attributes") or []:
            if isinstance(attr, dict) and not str(attr.get("id") or "").strip():
                missing_identity.append(f"attribute:{entity.get('name')}.{attr.get('name')}")
    for relation in relations_in:
        if not str(relation.get("id") or "").strip():
            missing_identity.append(f"relation:{relation.get('name')}")
    for constraint in constraints_in:
        if not str(constraint.get("id") or "").strip():
            missing_identity.append(f"constraint:{constraint.get('name')}")
    for axiom in axioms or []:
        if isinstance(axiom, dict) and not str(
            axiom.get("axiom_key") or axiom.get("id") or ""
        ).strip():
            missing_identity.append(f"axiom:{axiom.get('kind')}")

    if missing_identity:
        return {
            "identity_migration_required": True,
            "missing_identity": missing_identity,
            "pkg": None,
            "warnings": warnings_out,
            "excluded_items": [],
            "preserved_extensions": [],
        }

    entity_id_by_name = {
        str(e.get("name")): str(e["id"]) for e in entities_in if e.get("name")
    }
    entity_name_by_id = {
        str(e["id"]): str(e.get("name")) for e in entities_in if e.get("id")
    }
    attr_index: dict[str, tuple[dict, dict]] = {}
    for entity in entities_in:
        for attr in entity.get("attributes") or []:
            if isinstance(attr, dict) and attr.get("name"):
                attr_index[f"{entity.get('name')}.{attr.get('name')}"] = (entity, attr)
    relation_id_by_name = {
        str(r.get("name")): str(r["id"]) for r in relations_in if r.get("name")
    }
    relation_name_by_id = {
        str(r["id"]): str(r.get("name")) for r in relations_in if r.get("id")
    }

    def entity_ref(name: str) -> ExchangeRef:
        ref_id = entity_id_by_name.get(name, name)
        return ExchangeRef(id=ref_id, name=name)

    def relation_ref_by_id(ref_id: str) -> ExchangeRef:
        return ExchangeRef(id=ref_id, name=relation_name_by_id.get(ref_id, ref_id))

    def attribute_ref_by_id(entity_id: str, attr_id: str) -> ExchangeRef:
        for entity in entities_in:
            if str(entity.get("id")) != entity_id:
                continue
            for attr in entity.get("attributes") or []:
                if isinstance(attr, dict) and str(attr.get("id")) == attr_id:
                    return ExchangeRef(id=attr_id, name=attr.get("name"))
        return ExchangeRef(id=attr_id)

    def target_ref(target_type: str, target_code: str) -> Optional[ExchangeTargetRef]:
        target_type = str(target_type or "").strip().lower()
        target_code = str(target_code or "").strip()
        if target_type == "entity":
            ent = next((e for e in entities_in if str(e.get("name")) == target_code), None)
            if not ent:
                return None
            return ExchangeTargetRef(kind="entity", id=str(ent["id"]))
        if target_type == "attribute":
            item = attr_index.get(target_code)
            if not item:
                return None
            entity, attr = item
            return ExchangeTargetRef(
                kind="attribute", id=str(attr["id"]), owner_id=str(entity["id"]),
            )
        if target_type == "relation":
            rel_id = relation_id_by_name.get(target_code)
            if not rel_id:
                return None
            return ExchangeTargetRef(kind="relation", id=rel_id)
        return None

    # ── entities / attributes ──
    exchange_entities: list[ExchangeEntity] = []
    for entity in entities_in:
        status = _normalize_status(entity.get("status"))
        if status == "proposed":
            excluded_items.append(f"entity:{entity.get('name')}(status=proposed)")
            continue
        exchange_attrs: list[ExchangeAttribute] = []
        for attr in entity.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            raw_type = str(attr.get("type") or "string").strip().lower()
            attr_type = raw_type if raw_type in ATTR_TYPES else "string"
            if attr_type != raw_type:
                warnings_out.append(
                    f"entity {entity.get('name')}.{attr.get('name')}: "
                    f"attr_type={raw_type} → {attr_type}"
                )
            exchange_attrs.append(ExchangeAttribute(
                id=str(attr["id"]),
                iri=attr.get("iri"),
                name=str(attr.get("name")),
                display_name=attr.get("display_name"),
                description=attr.get("description"),
                type=attr_type,
                required=bool(attr.get("required")),
                is_primary_key=bool(attr.get("is_primary_key")),
                enum_values=list(attr.get("enum_values") or []),
                extensions=_as_extensions(attr.get("extensions")),
            ))
        exchange_entities.append(ExchangeEntity(
            id=str(entity["id"]),
            iri=entity.get("iri"),
            name=str(entity.get("name")),
            display_name=entity.get("display_name"),
            description=entity.get("description"),
            aliases=list(entity.get("aliases") or []),
            status=status,
            module_id=entity.get("module_id"),
            extraction_skills=entity.get("extraction_skills"),
            attributes=exchange_attrs,
            extensions=_as_extensions(entity.get("extensions")),
        ))

    # ── relations ──
    exchange_relations: list[ExchangeRelation] = []
    for relation in relations_in:
        status = _normalize_status(relation.get("status"))
        if status == "proposed":
            excluded_items.append(f"relation:{relation.get('name')}(status=proposed)")
            continue
        source = str(relation.get("source") or "")
        target = str(relation.get("target") or "")
        source_types = [
            entity_ref(name) for name in (relation.get("source_types") or []) if name
        ]
        target_types = [
            entity_ref(name) for name in (relation.get("target_types") or []) if name
        ]
        exchange_relations.append(ExchangeRelation(
            id=str(relation["id"]),
            iri=relation.get("iri"),
            name=str(relation.get("name")),
            display_name=relation.get("display_name"),
            description=relation.get("description"),
            aliases=list(relation.get("aliases") or []),
            source_ref=entity_ref(source),
            target_ref=entity_ref(target),
            source_type_refs=source_types,
            target_type_refs=target_types,
            inverse_of=relation.get("inverse_of") or None,
            cardinality=_normalize_cardinality(relation.get("cardinality")),
            status=status,
            module_id=relation.get("module_id"),
            extensions=_as_extensions(relation.get("extensions")),
        ))

    # ── structured constraints / prompt hints ──
    exchange_constraints: list[ExchangeConstraint] = []
    exchange_prompt_hints: list[ExchangePromptHint] = []
    for c in constraints_in:
        target = target_ref(c.get("target_type") or "", c.get("target_code") or "")
        if target is None:
            warnings_out.append(
                f"跳过无法解析 target 的约束: name={c.get('name')} "
                f"target={c.get('target_type')}:{c.get('target_code')}"
            )
            continue
        ctype = str(c.get("constraint_type") or "custom").strip()
        ext = _as_extensions(c.get("extensions"))
        enabled = c.get("enabled") is not False
        if ctype in _STRUCTURED_CONSTRAINT_TYPES:
            min_v = c.get("min")
            max_v = c.get("max")
            if ctype == "relation_cardinality":
                if min_v is None:
                    min_v = 0
                if max_v is None:
                    max_v = "unbounded"
            exchange_constraints.append(ExchangeConstraint(
                id=str(c["id"]),
                type=ctype,
                target=target,
                severity=(
                    c.get("severity")
                    if c.get("severity") in ("error", "warning") else "warning"
                ),
                enabled=enabled,
                description=c.get("description") or None,
                prompt_hint=(
                    c.get("prompt_hint") or (c.get("expression") or None)
                ),
                min=min_v,
                max=max_v,
                extensions=ext,
            ))
        else:
            expression = str(c.get("expression") or c.get("prompt_hint") or "")
            exchange_prompt_hints.append(ExchangePromptHint(
                id=str(c["id"]),
                target=target,
                type=ctype or "custom",
                expression=expression,
                suggestion=c.get("suggestion") or None,
                enabled=enabled,
                extensions=ext,
            ))

    # ── axioms ──
    def axiom_ref(raw: Optional[dict]) -> Optional[ExchangeTargetRef]:
        if not isinstance(raw, dict):
            return None
        kind = str(raw.get("kind") or "").strip()
        if raw.get("id"):
            return ExchangeTargetRef(
                kind=kind,
                id=str(raw["id"]),
                owner_id=raw.get("owner_id"),
            )
        ref_name = str(raw.get("ref") or "").strip()
        if kind == "entity":
            ent_id = entity_id_by_name.get(ref_name)
            if not ent_id:
                return None
            return ExchangeTargetRef(kind="entity", id=ent_id)
        if kind == "relation":
            rel_id = relation_id_by_name.get(ref_name)
            if not rel_id:
                return None
            return ExchangeTargetRef(kind="relation", id=rel_id)
        if kind == "attribute":
            owner_name = str(raw.get("owner") or "")
            item = attr_index.get(f"{owner_name}.{ref_name}")
            if not item:
                return None
            entity, attr = item
            return ExchangeTargetRef(
                kind="attribute", id=str(attr["id"]), owner_id=str(entity["id"]),
            )
        return None

    exchange_axioms: list[ExchangeAxiom] = []
    for axiom in axioms or []:
        if not isinstance(axiom, dict):
            continue
        axiom_id = str(axiom.get("axiom_key") or axiom.get("id"))
        status = str(axiom.get("status") or "active").strip().lower()
        if status not in ("proposed", "active", "rejected"):
            status = "active"
        if status != "active":
            excluded_items.append(f"axiom:{axiom_id}(status={status})")
            continue
        subject = axiom_ref(axiom.get("subject"))
        if subject is None:
            warnings_out.append(f"跳过无法解析 subject 的公理: {axiom_id}")
            continue
        obj = axiom_ref(axiom.get("object")) if axiom.get("object") else None
        chain_raw = axiom.get("chain") or []
        chain = [axiom_ref(item) for item in chain_raw]
        if any(item is None for item in chain):
            warnings_out.append(f"跳过无法解析 chain 的公理: {axiom_id}")
            continue
        exchange_axioms.append(ExchangeAxiom(
            id=axiom_id,
            kind=str(axiom.get("kind")),
            subject_ref=subject,
            object_ref=obj,
            chain_refs=chain or None,
            facets=axiom.get("facets") or None,
            status="active",
            source=(
                axiom.get("source")
                if axiom.get("source") in ("manual", "imported", "extracted")
                else "imported"
            ),
            description=axiom.get("description") or None,
            extensions=_as_extensions(axiom.get("extensions")),
        ))

    domain_id = str(
        schema.get("template_domain_id") or schema.get("source_type") or "default"
    )
    disambiguation = schema.get("disambiguation") or {}
    pkg = OntologyExchangeV3(
        format="jonex-ontology-exchange",
        version=3,
        profile="release",
        strict=True,
        binding=ExchangeBinding(
            binding_id=f"{tenant_id}:{knowledge_base_id}",
            domain_id=domain_id,
            module_id=domain_id,
            knowledge_base_id=knowledge_base_id,
            base_revision=(
                int(schema.get("schema_version"))
                if schema.get("schema_version") is not None else None
            ),
        ),
        domain=ExchangeDomain(
            id=domain_id,
            display_name=domain_id,
            disambiguation=ExchangeDisambiguation(
                case_insensitive=bool(disambiguation.get("case_insensitive", True)),
                alias_merge=bool(disambiguation.get("alias_merge", True)),
            ),
        ),
        ontology=ExchangeOntology(
            entity_types=exchange_entities,
            relation_types=exchange_relations,
            axioms=exchange_axioms,
        ),
        validation=ExchangeValidation(constraints=exchange_constraints),
        annotations=ExchangeAnnotations(prompt_hints=exchange_prompt_hints),
        extensions={},
    )
    return {
        "identity_migration_required": False,
        "missing_identity": [],
        "pkg": pkg,
        "warnings": warnings_out,
        "excluded_items": excluded_items,
        "preserved_extensions": _collect_extension_paths(pkg.dict(exclude_none=True)),
    }


def apply_exchange_v3_package(pkg: OntologyExchangeV3) -> dict:
    """v3 release 交换包 → compiled schema 存储形状（不写库）。"""
    errors: list[str] = []
    entity_name_by_id = {
        e.id: e.name for e in pkg.ontology.entity_types
    }
    attr_info_by_id: dict[str, tuple[str, str]] = {}
    for entity in pkg.ontology.entity_types:
        for attr in entity.attributes:
            attr_info_by_id[attr.id] = (entity.name, attr.name)
    relation_name_by_id = {
        r.id: r.name for r in pkg.ontology.relation_types
    }

    entity_types: list[dict] = []
    for e in pkg.ontology.entity_types:
        attrs: list[dict] = []
        for a in e.attributes:
            attrs.append({
                "id": a.id,
                **({"iri": a.iri} if a.iri else {}),
                "name": a.name,
                "display_name": a.display_name or a.name,
                "description": a.description or "",
                "type": a.type,
                "required": bool(a.required),
                "is_primary_key": bool(a.is_primary_key),
                "source_attribute_id": None,
                **({"enum_values": list(a.enum_values)} if a.enum_values else {}),
                "extensions": dict(a.extensions),
            })
        entity_types.append({
            "id": e.id,
            **({"iri": e.iri} if e.iri else {}),
            "name": e.name,
            "display_name": e.display_name or e.name,
            "description": e.description or "",
            "requirement": "",
            "status": e.status,
            "aliases": list(e.aliases),
            "source_object_id": None,
            "attributes": attrs,
            "extraction_skills": e.extraction_skills,
            **({"module_id": e.module_id} if e.module_id else {}),
            "extensions": dict(e.extensions),
        })

    relation_types: list[dict] = []
    for r in pkg.ontology.relation_types:
        source = entity_name_by_id.get(r.source_ref.id) or r.source_ref.name or r.source_ref.id
        target = entity_name_by_id.get(r.target_ref.id) or r.target_ref.name or r.target_ref.id
        source_types = [
            entity_name_by_id.get(ref.id) or ref.name or ref.id
            for ref in r.source_type_refs
        ]
        target_types = [
            entity_name_by_id.get(ref.id) or ref.name or ref.id
            for ref in r.target_type_refs
        ]
        relation_types.append({
            "id": r.id,
            **({"iri": r.iri} if r.iri else {}),
            "name": r.name,
            "display_name": r.display_name or r.name,
            "description": r.description or "",
            "status": r.status,
            "aliases": list(r.aliases),
            "source": source,
            "target": target,
            "source_relation_id": None,
            "cardinality": r.cardinality,
            "inverse_of": r.inverse_of,
            "source_types": source_types,
            "target_types": target_types,
            **({"module_id": r.module_id} if r.module_id else {}),
            "extensions": dict(r.extensions),
        })

    def resolve_target(target: ExchangeTargetRef) -> tuple[str, str, Optional[str]]:
        if target.kind == "entity":
            name = entity_name_by_id.get(target.id)
            if not name:
                errors.append(f"约束引用不存在的实体 id: {target.id}")
                return "entity", target.id, None
            return "entity", name, name
        if target.kind == "attribute":
            owner_id = target.owner_id
            if not owner_id:
                for e in pkg.ontology.entity_types:
                    if any(a.id == target.id for a in e.attributes):
                        owner_id = e.id
                        break
            info = attr_info_by_id.get(target.id)
            if not info:
                errors.append(f"约束引用不存在的属性 id: {target.id}")
                return "attribute", target.id, None
            return "attribute", f"{info[0]}.{info[1]}", f"{info[0]}.{info[1]}"
        name = relation_name_by_id.get(target.id)
        if not name:
            errors.append(f"约束引用不存在的关系 id: {target.id}")
            return "relation", target.id, name
        return "relation", name, name

    constraints: list[dict] = []
    used_names: set[str] = set()

    def unique_name(base: str) -> str:
        name = base
        idx = 2
        while name in used_names:
            name = f"{base}_{idx}"
            idx += 1
        used_names.add(name)
        return name

    for c in pkg.validation.constraints:
        target_type, target_code, target_label = resolve_target(c.target)
        row = {
            "id": c.id,
            "name": unique_name(c.id),
            "target_type": target_type,
            "target_code": target_code,
            "target_label": target_label,
            "constraint_type": c.type,
            "expression": c.prompt_hint or "",
            "suggestion": "",
            "severity": c.severity,
            "enabled": bool(c.enabled),
            **({"description": c.description} if c.description else {}),
            **({"prompt_hint": c.prompt_hint} if c.prompt_hint else {}),
            **({"min": c.min} if c.min is not None else {}),
            **({"max": c.max} if c.max is not None else {}),
            "extensions": dict(c.extensions),
        }
        constraints.append(row)

    for hint in pkg.annotations.prompt_hints:
        target_type, target_code, target_label = resolve_target(hint.target)
        constraints.append({
            "id": hint.id,
            "name": unique_name(hint.id),
            "target_type": target_type,
            "target_code": target_code,
            "target_label": target_label,
            "constraint_type": hint.type,
            "expression": hint.expression,
            "suggestion": hint.suggestion or "",
            "enabled": bool(hint.enabled),
            **({"prompt_hint": hint.expression} if hint.expression else {}),
            "extensions": dict(hint.extensions),
        })

    def legacy_ref(ref: Optional[ExchangeTargetRef]) -> Optional[dict]:
        if ref is None:
            return None
        if ref.kind == "entity":
            name = entity_name_by_id.get(ref.id)
            if not name:
                errors.append(f"公理引用不存在的实体 id: {ref.id}")
                return {"kind": "entity", "ref": ref.id}
            return {"kind": "entity", "ref": name}
        if ref.kind == "relation":
            name = relation_name_by_id.get(ref.id)
            if not name:
                errors.append(f"公理引用不存在的关系 id: {ref.id}")
                return {"kind": "relation", "ref": ref.id}
            return {"kind": "relation", "ref": name}
        info = attr_info_by_id.get(ref.id)
        if not info:
            errors.append(f"公理引用不存在的属性 id: {ref.id}")
            return {"kind": "attribute", "ref": ref.id}
        return {"kind": "attribute", "ref": info[1], "owner": info[0]}

    axioms: list[dict] = []
    for ax in pkg.ontology.axioms:
        row = {
            "axiom_key": ax.id,
            "kind": ax.kind,
            "subject": legacy_ref(ax.subject_ref),
            "status": ax.status,
            "source": ax.source or "imported",
        }
        if ax.object_ref is not None:
            row["object"] = legacy_ref(ax.object_ref)
        if ax.chain_refs:
            row["chain"] = [legacy_ref(item) for item in ax.chain_refs]
        if ax.facets:
            row["facets"] = list(ax.facets)
        if ax.description:
            row["description"] = ax.description
        axioms.append(row)

    return {
        "entity_types": entity_types,
        "relation_types": relation_types,
        "constraints": constraints,
        "axioms": axioms,
        "errors": errors,
        "disambiguation": (
            {
                "case_insensitive": pkg.domain.disambiguation.case_insensitive
                if pkg.domain.disambiguation and pkg.domain.disambiguation.case_insensitive is not None
                else True,
                "alias_merge": pkg.domain.disambiguation.alias_merge
                if pkg.domain.disambiguation and pkg.domain.disambiguation.alias_merge is not None
                else True,
            }
        ),
    }


__all__ = ["build_exchange_v3_package", "apply_exchange_v3_package"]
