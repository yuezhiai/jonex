#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""定义表 → KB 级 compiled schema 的投影编译。

入口：
- `build_projection(entity_defs, attribute_defs, relation_defs, constraint_defs)`
  纯函数，产出归一化后的 entity_types / relation_types / constraints / prompt_schema。
- `OntologyDefinitionCompiler().project(session, tenant_id, knowledge_base_id, ...)`
  在调用方事务内读取定义表、投影并 upsert KB 级 compiled 行。

投影只写 KB 级行，保留既有模板元数据 / disambiguation；停用关系不进 relation_types，
其关联约束跳过；停用约束不投影；内置对象始终包含。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Iterable, Optional

from jonex_core.common.tenant import require_tenant

from ..models.ontology_definition import (
    CONSTRAINT_TARGET_ATTRIBUTE,
    CONSTRAINT_TARGET_OBJECT,
    CONSTRAINT_TARGET_RELATION,
    CONSTRAINT_TYPE_CARDINALITY,
    CONSTRAINT_TYPE_CUSTOM,
    CONSTRAINT_TYPE_ENUM,
    CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE,
    CONSTRAINT_TYPE_RELATION_VALIDITY,
    CONSTRAINT_TYPE_REQUIRED,
    CONSTRAINT_TYPE_UNIQUE,
    CONSTRAINT_TYPE_VALUE_RANGE,
    DEFINITION_STATUS_ACTIVE,
)
from ..repository.ontology_definition_repository import (
    OntologyAttributeDefRepository,
    OntologyConstraintDefRepository,
    OntologyObjectDefRepository,
    OntologyRelationDefRepository,
    acquire_definition_lock,
)
from ..repository.ontology_schema_repository import OntologySchemaRepository

logger = logging.getLogger(__name__)

DEFAULT_DISAMBIGUATION = {"case_insensitive": True, "alias_merge": True}

#: 约束类型兼容别名归一表；。旧生成器专用值不在表内（如 query_rule），
#: 同步时存为 custom + extras.legacy_constraint_type，投影时原样输出。
CONSTRAINT_TYPE_ALIASES = {
    "必填": CONSTRAINT_TYPE_REQUIRED,
    "required": CONSTRAINT_TYPE_REQUIRED,
    "required_attribute": CONSTRAINT_TYPE_REQUIRED,
    "唯一": CONSTRAINT_TYPE_UNIQUE,
    "唯一性": CONSTRAINT_TYPE_UNIQUE,
    "unique": CONSTRAINT_TYPE_UNIQUE,
    "unique_attribute": CONSTRAINT_TYPE_UNIQUE,
    "值域要求": CONSTRAINT_TYPE_VALUE_RANGE,
    "取值范围": CONSTRAINT_TYPE_VALUE_RANGE,
    "value_range": CONSTRAINT_TYPE_VALUE_RANGE,
    "互斥": CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE,
    "mutually_exclusive": CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE,
    "mutex": CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE,
    "自定义": CONSTRAINT_TYPE_CUSTOM,
    "基础业务约束": CONSTRAINT_TYPE_CUSTOM,
    "业务口径": CONSTRAINT_TYPE_CUSTOM,
    "custom": CONSTRAINT_TYPE_CUSTOM,
    "business_rule": CONSTRAINT_TYPE_CUSTOM,
    "基数限制": CONSTRAINT_TYPE_CARDINALITY,
    "关系基数": CONSTRAINT_TYPE_CARDINALITY,
    "cardinality": CONSTRAINT_TYPE_CARDINALITY,
    "relation_cardinality": CONSTRAINT_TYPE_CARDINALITY,
    "对象关系合法性": CONSTRAINT_TYPE_RELATION_VALIDITY,
    "relation_validity": CONSTRAINT_TYPE_RELATION_VALIDITY,
    "枚举": CONSTRAINT_TYPE_ENUM,
    "enum": CONSTRAINT_TYPE_ENUM,
}

#: 可继承到后代的约束类型；；unique / mutually_exclusive / cardinality /
#: 多目标约束不复制。
COPYABLE_CONSTRAINT_TYPES = frozenset({
    CONSTRAINT_TYPE_REQUIRED,
    CONSTRAINT_TYPE_VALUE_RANGE,
    CONSTRAINT_TYPE_ENUM,
    CONSTRAINT_TYPE_CUSTOM,
    CONSTRAINT_TYPE_RELATION_VALIDITY,
})

#: 兼容旧值归一：无法识别的生成器专用值（如 query_rule）走 legacy 保留。
def normalize_constraint_type(raw: Optional[str]) -> Optional[str]:
    """把约束类型（中文 / 旧英文名 / business_rule）归一为标准枚举。

    无法识别时返回 None，由调用方决定是拒绝（新接口）还是存 legacy（迁移同步）。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    return CONSTRAINT_TYPE_ALIASES.get(text) or CONSTRAINT_TYPE_ALIASES.get(text.lower())


def normalize_constraint_target_type(raw: Optional[str]) -> Optional[str]:
    """约束目标类型归一：兼容入参 `entity` → `object`。"""
    text = str(raw or "").strip().lower()
    if text in ("object", "entity"):
        return CONSTRAINT_TARGET_OBJECT
    if text in (CONSTRAINT_TARGET_ATTRIBUTE, CONSTRAINT_TARGET_RELATION):
        return text
    return None


def constraint_projection_type(constraint_type: str, extras: Optional[dict]) -> str:
    """约束投影到 compiled 的 constraint_type：旧生成器专用值（未编辑前）原样输出。"""
    extras = extras if isinstance(extras, dict) else {}
    legacy = str(extras.get("legacy_constraint_type") or "").strip()
    if legacy and (constraint_type or "") == CONSTRAINT_TYPE_CUSTOM:
        return legacy
    return constraint_type or CONSTRAINT_TYPE_CUSTOM


def _dedupe_strings(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items or []:
        value = str(item or "").strip()
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _extras_of(entity) -> dict:
    value = getattr(entity, "extras", None)
    return value if isinstance(value, dict) else {}


def _project_attribute(attr, extras: dict) -> dict:
    enum_values = list(getattr(attr, "enum_values", None) or [])
    if not enum_values and isinstance(extras.get("values"), list):
        enum_values = [str(v) for v in extras["values"] if str(v).strip()]
    item = {
        "name": attr.code,
        "display_name": attr.name or attr.code,
        "description": attr.description or "",
        "type": attr.data_type or "string",
        "required": bool(attr.required),
        "is_primary_key": bool(extras.get("is_primary_key", False)),
        "source_attribute_id": extras.get("source_attribute_id"),
        "parent_attributes": _dedupe_strings(attr.parent_attributes or []),
    }
    if enum_values:
        item["enum_values"] = _dedupe_strings(enum_values)
        item["values"] = _dedupe_strings(enum_values)
    if extras.get("physical_name"):
        item["physical_name"] = str(extras["physical_name"])
    if extras.get("role"):
        item["role"] = str(extras["role"]).strip()[:32]
    if extras.get("unit"):
        item["unit"] = str(extras["unit"]).strip()[:64]
    if extras.get("grain"):
        item["grain"] = str(extras["grain"]).strip()[:64]
    if isinstance(extras.get("semantic_sources"), dict):
        item["semantic_sources"] = dict(extras["semantic_sources"])
    if isinstance(extras.get("semantic_conflicts"), dict):
        item["semantic_conflicts"] = dict(extras["semantic_conflicts"])
    return item


def _project_entity(obj, attrs: list) -> dict:
    extras = _extras_of(obj)
    attrs_sorted = sorted(
        attrs or [],
        key=lambda a: (int(getattr(a, "sort_order", 0) or 0), str(a.code or "").lower()),
    )
    entity = {
        "name": obj.code,
        "display_name": obj.name or obj.code,
        "description": obj.description or "",
        "requirement": obj.requirement or "",
        "status": extras.get("status") or "active",
        "aliases": _dedupe_strings(extras.get("aliases") or []),
        "source_object_id": extras.get("source_object_id"),
        "extraction_skills": extras.get("extraction_skills"),
        "parent_codes": _dedupe_strings(obj.parent_codes or []),
        "attributes": [
            _project_attribute(attr, _extras_of(attr)) for attr in attrs_sorted
        ],
    }
    if isinstance(extras.get("coverage"), dict):
        entity["coverage"] = dict(extras["coverage"])
    return entity


def _project_relation(rel) -> dict:
    extras = _extras_of(rel)
    source_codes = _dedupe_strings(rel.source_codes or [])
    target_codes = _dedupe_strings(rel.target_codes or [])
    inverse_of = (rel.inverse_code or extras.get("legacy_inverse_of") or "").strip() or None
    item = {
        "name": rel.code,
        "display_name": rel.name or rel.code,
        "description": rel.description or "",
        "status": extras.get("status") or "active",
        "aliases": _dedupe_strings(extras.get("aliases") or []),
        "source": source_codes[0] if source_codes else "",
        "target": target_codes[0] if target_codes else "",
        "source_relation_id": extras.get("source_relation_id"),
        "cardinality": rel.cardinality or "custom",
        "inverse_of": inverse_of,
        "source_types": source_codes,
        "target_types": target_codes,
        "source_column": extras.get("source_column") or None,
        "target_column": extras.get("target_column") or None,
        "origin": extras.get("origin") or None,
    }
    return item


def _project_constraint(constraint) -> Optional[dict]:
    extras = _extras_of(constraint)
    targets = _dedupe_strings(constraint.targets or [])
    if not targets:
        return None
    target_type = (
        "entity" if constraint.target_type == CONSTRAINT_TARGET_OBJECT
        else constraint.target_type
    )
    item = {
        "name": constraint.name,
        "target_type": target_type,
        "target_code": targets[0],
        "target_label": extras.get("target_label"),
        "constraint_type": constraint_projection_type(
            constraint.constraint_type, extras,
        ),
        "expression": constraint.expression or "",
        "suggestion": constraint.suggestion or "",
    }
    if len(targets) > 1:
        item["target_codes"] = targets
    # 旧数据带 enabled 键才透传（保持现有 fail-open 语义）。
    if "enabled" in extras:
        item["enabled"] = extras.get("enabled") is not False
    return item


def build_raw_projection(
    entity_defs: list,
    attribute_defs: list,
    relation_defs: list,
    constraint_defs: list,
) -> dict:
    """定义 ORM 行 → compiled 形状（未归一化，不含 prompt_schema）。"""
    attrs_by_obj: dict[str, list] = {}
    for attr in attribute_defs or []:
        attrs_by_obj.setdefault(attr.object_id, []).append(attr)

    objects_sorted = sorted(
        entity_defs or [],
        key=lambda o: (int(getattr(o, "sort_order", 0) or 0), str(o.code or "").lower()),
    )
    entity_types = [
        _project_entity(obj, attrs_by_obj.get(obj.id, []))
        for obj in objects_sorted
    ]

    relations_sorted = sorted(
        relation_defs or [],
        key=lambda r: (int(getattr(r, "sort_order", 0) or 0), str(r.code or "").lower()),
    )
    active_relations = [r for r in relations_sorted if bool(r.enabled)]
    relation_types = [_project_relation(rel) for rel in active_relations]

    disabled_relation_codes = {
        str(r.code or "").strip().lower()
        for r in relations_sorted if not bool(r.enabled)
    }
    active_relation_codes = {
        str(r.code or "").strip().lower() for r in active_relations
    }
    constraints_sorted = sorted(
        constraint_defs or [], key=lambda c: str(c.name or "").lower(),
    )
    constraints: list[dict] = []
    for constraint in constraints_sorted:
        if (constraint.status or DEFINITION_STATUS_ACTIVE) != DEFINITION_STATUS_ACTIVE:
            continue
        targets = _dedupe_strings(constraint.targets or [])
        if constraint.target_type == CONSTRAINT_TARGET_RELATION:
            lowered = {str(t).strip().lower() for t in targets}
            # 目标关系被停用 / 已删除时跳过投影；重新启用后自动恢复。
            if lowered & disabled_relation_codes or not lowered <= active_relation_codes:
                continue
        item = _project_constraint(constraint)
        if item is not None:
            constraints.append(item)

    return {
        "entity_types": entity_types,
        "relation_types": relation_types,
        "constraints": constraints,
    }


def build_projection(
    entity_defs: list,
    attribute_defs: list,
    relation_defs: list,
    constraint_defs: list,
    compiler=None,
):
    """纯函数入口：定义行 → 归一化 compiled 字段（含 prompt_schema）。"""
    from .ontology_compiler import OntologyCompiler

    compiler = compiler or OntologyCompiler()
    raw = build_raw_projection(
        entity_defs, attribute_defs, relation_defs, constraint_defs,
    )
    normalized_entities = compiler._normalize_entity_types(raw["entity_types"])
    normalized_relations = compiler._normalize_relation_types(
        raw["relation_types"], normalized_entities,
    )
    normalized_constraints = compiler._normalize_constraints(
        raw["constraints"], normalized_entities, normalized_relations,
    )
    prompt_schema = compiler._build_prompt_schema(
        normalized_entities, normalized_relations, normalized_constraints,
    )
    return {
        "entity_types": normalized_entities,
        "relation_types": normalized_relations,
        "constraints": normalized_constraints,
        "prompt_schema": prompt_schema,
    }


class OntologyDefinitionCompiler:
    """定义投影编译器：在现有事务中把定义表投影到 KB 级 compiled 行。"""

    def __init__(self, compiler=None):
        self._compiler = compiler

    def _get_compiler(self):
        if self._compiler is None:
            from .ontology_compiler import OntologyCompiler

            self._compiler = OntologyCompiler()
        return self._compiler

    async def project(
        self,
        session,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        edited_by: Optional[str] = None,
        lock: bool = True,
        schema_mode: str = "manual_edited",
    ) -> dict:
        """在同一事务内完成：加锁 → 归一化投影 → upsert KB 级 compiled 行。

        不 commit、不刷缓存；缓存失效由调用方在提交后执行 `invalidate_cache`。
        """
        tenant_id = require_tenant(tenant_id)
        if lock:
            await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")

        # 内置 Skill / Action 始终包含（若定义缺失则兜底补种）。
        from .ontology_definition_seed import ensure_builtin_objects

        await ensure_builtin_objects(
            tenant_id, knowledge_base_id,
            session=session, user_id=edited_by, acquire_lock=False,
        )
        # session 关闭了 autoflush，显式 flush 让补种 / 前面的改动对查询可见。
        await session.flush()

        objects = await OntologyObjectDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        attributes = await OntologyAttributeDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        relations = await OntologyRelationDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        constraints = await OntologyConstraintDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )

        compiler = self._get_compiler()
        projected = build_projection(
            objects, attributes, relations, constraints, compiler=compiler,
        )

        schema_repo = OntologySchemaRepository(session)
        current = await schema_repo.get_compiled_schema(tenant_id, knowledge_base_id)
        source_type = current.source_type if current else "manual"
        template_domain_id = current.template_domain_id if current else None
        template_scenario_id = current.template_scenario_id if current else None
        source_version = current.source_version if current else 1
        source_hash = current.source_hash if current else None
        disambiguation = (
            current.disambiguation if current and current.disambiguation
            else dict(DEFAULT_DISAMBIGUATION)
        )
        now = datetime.now(timezone.utc)
        compiled = await schema_repo.upsert_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            template_domain_id=template_domain_id,
            template_scenario_id=template_scenario_id,
            source_type=source_type or "manual",
            source_version=source_version or 1,
            source_hash=source_hash,
            entity_types=projected["entity_types"],
            relation_types=projected["relation_types"],
            constraints=projected["constraints"],
            disambiguation=disambiguation,
            prompt_schema=projected["prompt_schema"],
            schema_mode=schema_mode,
            sync_status="synced",
            edited_at=now,
            edited_by=edited_by,
            data_source_id=None,
        )
        logger.info(
            "本体定义投影完成 tenant=%s kb=%s entities=%d relations=%d constraints=%d v=%s",
            tenant_id, knowledge_base_id,
            len(projected["entity_types"]),
            len(projected["relation_types"]),
            len(projected["constraints"]),
            getattr(compiled, "schema_version", None),
        )
        return compiled.to_dict()


__all__ = [
    "CONSTRAINT_TYPE_ALIASES",
    "COPYABLE_CONSTRAINT_TYPES",
    "DEFAULT_DISAMBIGUATION",
    "OntologyDefinitionCompiler",
    "build_projection",
    "build_raw_projection",
    "constraint_projection_type",
    "normalize_constraint_target_type",
    "normalize_constraint_type",
]
