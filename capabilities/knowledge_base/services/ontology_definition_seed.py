#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体定义层初始化 / 补种 / compiled → 定义表同步。

- `ensure_builtin_objects`：无条件补种内置 Skill / Action 及其契约属性（幂等）。
- `ensure_definitions_seeded`：定义表缺失时按「compiled 行 → 模板自动编译 →
  default.yaml」同源初始化；内置对象独立无条件补种。
- `sync_from_compiled_schema`：模板 / YAML / 旧写入口写入后把 compiled 结果同步
  到定义表，按 extras 合并矩阵处理，不反向触发投影。
- `seed_all_definitions`：上线后批量补齐存量 KB。
"""
from __future__ import annotations

import logging
import uuid
from typing import Iterable, Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ..models.knowledge_info import KnowledgeInfo
from ..models.ontology_definition import (
    DEFINITION_STATUS_ACTIVE,
    DEFINITION_STATUS_INACTIVE,
    OBJECT_CATEGORY_ACTION,
    OBJECT_CATEGORY_ENTITY,
    OBJECT_CATEGORY_SKILL,
    OntologyAttributeDef,
    OntologyConstraintDef,
    OntologyObjectDef,
    OntologyRelationDef,
)
from ..repository.ontology_abstract_schema_repository import (
    OntologyAbstractSchemaRepository,
)
from ..repository.ontology_definition_repository import (
    OntologyAttributeDefRepository,
    OntologyConstraintDefRepository,
    OntologyObjectDefRepository,
    OntologyRelationDefRepository,
    acquire_definition_lock,
)
from ..repository.ontology_schema_repository import OntologySchemaRepository
from .ontology_definition_compiler import (
    normalize_constraint_target_type,
    normalize_constraint_type,
)

logger = logging.getLogger(__name__)

VALID_ATTR_TYPES = {"string", "text", "number", "date", "enum", "boolean"}

# ── 内置 Skill / Action 种子（字段与 default.yaml 对齐） ─────────────

_NO_FABRICATION = {
    "constrain": [
        {
            "skill": "builtin:no_fabrication",
            "description": "属性值必须可在 chunk 原文摘句，不在原文置空（宁缺毋假）",
        },
    ],
}

BUILTIN_OBJECT_SPECS: list[dict] = [
    {
        "code": "Skill",
        "name": "技能",
        "category": OBJECT_CATEGORY_SKILL,
        "aliases": ["技能", "能力项", "操作能力", "作业项", "任务", "业务办理", "规程"],
        "extraction_skills": _NO_FABRICATION,
        "attributes": [
            {
                "code": "definition",
                "name": "定义",
                "data_type": "text",
                "description": "语义定义：本技能的业务含义及与相近技能的区分",
            },
            {
                "code": "skill_domain",
                "name": "技能领域",
                "data_type": "string",
                "description": "所属领域/模块",
            },
            {
                "code": "goal",
                "name": "目标",
                "data_type": "text",
                "description": "技能达成的目标（业务办理的终点）",
            },
            {
                "code": "prerequisites",
                "name": "前置条件",
                "data_type": "text",
                "description": "技能级前置条件（换行分隔）",
            },
        ],
    },
    {
        "code": "Action",
        "name": "动作",
        "category": OBJECT_CATEGORY_ACTION,
        "aliases": ["动作", "操作", "步骤", "作业", "指令", "处置"],
        "extraction_skills": {
            "refine": [
                {
                    "skill": "builtin:step_serializer",
                    "description": "无序清单编 step_no、补 NEXT_STEP",
                },
                {
                    "skill": "builtin:contract_filler",
                    "description": "从当前 chunk 上下文补契约字段（authorization/failure_policy 等，禁编造由约束技能保证）",
                },
                {
                    "skill": "builtin:semantic_definition",
                    "description": "生成 definition，与相近动作区分",
                },
            ],
            "constrain": [
                {
                    "skill": "builtin:name_normalizer",
                    "description": "动作名「动词+宾语」归一、去敬语、截断",
                },
                {
                    "skill": "builtin:endpoint_verifier",
                    "description": "挂接端点必须存在于 chunk 正文，否则丢弃该挂接",
                },
                {
                    "skill": "builtin:no_fabrication",
                    "description": "契约字段禁编造：文档未写 authorization/failure_policy 必须置空",
                },
                {
                    "skill": "builtin:synonym_merger",
                    "description": "KB 级同义词归一（声明技能：执行在 kb-service 写图前 reconcile 的 _apply_synonyms，抽取期 no-op）",
                },
                {
                    "skill": "builtin:dedup_merger",
                    "description": "同名合并（大小写不敏感）",
                },
                {
                    "skill": "builtin:schema_validator",
                    "description": "_post_validate：端点集合校验 + inverse 归一翻转",
                },
            ],
        },
        "attributes": [
            {
                "code": "definition",
                "name": "定义",
                "data_type": "text",
                "description": "语义定义：本动作的精确业务含义及与相近动作的区分（如冻结 vs 止付）",
            },
            {
                "code": "action_type",
                "name": "动作类型",
                "data_type": "enum",
                "description": "operation|decision|interaction|validation",
                "enum_values": ["operation", "decision", "interaction", "validation"],
            },
            {
                "code": "step_no",
                "name": "步骤序号",
                "data_type": "number",
                "description": "在所属技能中的步骤序号（冗余，便于列表展示）",
            },
            {
                "code": "parameters",
                "name": "参数",
                "data_type": "text",
                "description": "参数列表（换行分隔 k=v）",
            },
            {
                "code": "preconditions",
                "name": "前置条件",
                "data_type": "text",
                "description": "前置条件：执行前必须满足/核验什么（换行分隔）",
            },
            {
                "code": "authorization",
                "name": "权限约束",
                "data_type": "text",
                "description": "权限约束：谁能执行（角色/职级/审批），换行分隔",
            },
            {
                "code": "atomic_effects",
                "name": "事务内后果",
                "data_type": "text",
                "description": "事务内后果：主状态变更，失败整体回滚（换行分隔）",
            },
            {
                "code": "follow_ups",
                "name": "提交后联动",
                "data_type": "text",
                "description": "提交后联动：通知/审计/其他系统，失败不撤销主操作（换行分隔）",
            },
            {
                "code": "failure_policy",
                "name": "失败处理边界",
                "data_type": "text",
                "description": "失败处理边界：什么失败回滚、什么失败不回滚及优先级原则",
            },
            {
                "code": "audit_required",
                "name": "是否需要审计",
                "data_type": "boolean",
                "description": "是否需要审计留痕",
            },
            {
                "code": "duration",
                "name": "耗时 / 时限",
                "data_type": "string",
                "description": "耗时/时限",
            },
            {
                "code": "frequency",
                "name": "执行频率",
                "data_type": "string",
                "description": "执行频率",
            },
        ],
    },
]


def _builtin_specs() -> list[dict]:
    """返回内置种子；若 default.yaml 可读则用其属性说明 / 别名 / 技能声明覆盖。

    文件缺失或解析失败时直接使用上面的内置常量（与当前 default.yaml 一致），
    避免初始化链路因部署路径差异而失败。
    """
    import copy

    specs = copy.deepcopy(BUILTIN_OBJECT_SPECS)
    try:
        from jonex_core.capability.atomic.ontology.registry import OntologyRegistry
        from .ontology_compiler import ONTOLOGY_SCHEMA_FALLBACK_PATH

        schema = OntologyRegistry().load(ONTOLOGY_SCHEMA_FALLBACK_PATH)
        by_name = {et.name: et for et in schema.entity_types}
        for spec in specs:
            et = by_name.get(spec["code"])
            if et is None:
                continue
            if et.aliases:
                spec["aliases"] = list(et.aliases)
            if et.extraction_skills:
                spec["extraction_skills"] = et.extraction_skills
            yaml_attrs = {a.name: a for a in et.attributes}
            for attr in spec["attributes"]:
                ya = yaml_attrs.get(attr["code"])
                if ya is None:
                    continue
                if ya.description:
                    attr["description"] = ya.description
                if ya.type:
                    attr["data_type"] = ya.type
    except Exception as exc:  # noqa: BLE001 — 文件不可读时使用内置常量兜底
        logger.debug("读取 default.yaml 内置种子失败，使用内置常量: %s", exc)
    return specs


BUILTIN_SPECS = _builtin_specs()
BUILTIN_ATTRIBUTE_CODES = {
    spec["code"].lower(): {a["code"].lower() for a in spec["attributes"]}
    for spec in BUILTIN_SPECS
}
BUILTIN_OBJECT_CODES = {spec["code"].lower(): spec["category"] for spec in BUILTIN_SPECS}


def builtin_category(code: str) -> Optional[str]:
    return BUILTIN_OBJECT_CODES.get(str(code or "").strip().lower())


# ── 通用小工具 ──────────────────────────────────────────────────────────────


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


def _is_blank(value) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _merge_extras_preserve(existing: Optional[dict], incoming: Optional[dict]) -> dict:
    """extras 合并：入参缺省 / 空时保留现有非空值（保留现有非空值）。"""
    merged = dict(existing or {})
    for key, value in (incoming or {}).items():
        if _is_blank(value):
            continue
        merged[key] = value
    return merged


def _merge_attr_extras(
    existing: Optional[dict], item: dict, data_type: str,
) -> dict:
    extras = dict(existing or {})
    if "is_primary_key" in item:
        extras["is_primary_key"] = bool(item.get("is_primary_key"))
    if item.get("source_attribute_id") not in (None, ""):
        extras["source_attribute_id"] = item.get("source_attribute_id")
    for key in ("physical_name", "role", "unit", "grain"):
        value = item.get(key)
        if not _is_blank(value):
            extras[key] = value
    for key in ("semantic_sources", "semantic_conflicts"):
        value = item.get(key)
        if isinstance(value, dict) and value:
            extras[key] = dict(value)
    raw_values = item.get("values")
    if data_type != "enum" and isinstance(raw_values, list) and raw_values:
        extras["values"] = _dedupe_strings(raw_values)
    return extras


async def abstract_schema_managed(session, tenant_id: str, knowledge_base_id: str) -> bool:
    """KB 是否存在生效中的抽象 schema（与 compiler._abstract_projection 同口径）。"""
    row = await OntologyAbstractSchemaRepository(session).get_by_kb(
        tenant_id, knowledge_base_id,
    )
    if row is None or row.status != "active":
        return False
    schema = row.schema if isinstance(row.schema, dict) else {}
    return bool(schema.get("entities"))


def _abstract_conflict_error(knowledge_base_id: str) -> ResourceConflictError:
    return ResourceConflictError(
        message=translate(
            "err.ontology.kb_level_managed_by_abstract",
            fallback="该知识库已启用抽象 schema，知识库级 schema 不可再直接保存；请到抽象 schema 编辑器中修改",
        ),
        details={
            "knowledge_base_id": knowledge_base_id,
            "reason": "abstract_schema_active",
        },
    )


# ── 内置 Skill / Action 补种 ────────────────────────────────────────────────


async def ensure_builtin_objects(
    tenant_id: str,
    knowledge_base_id: str,
    *,
    session=None,
    user_id: Optional[str] = None,
    acquire_lock: bool = True,
) -> dict:
    """无条件补种内置 Skill / Action 与内置属性（幂等）。

    - 对象缺失 → 新建并标 `is_builtin=true` / 固定 category；
    - 对象已存在但不合规范 → 修复 category / is_builtin / parent_codes / 种子元数据；
    - 内置属性缺失 → 新建；已存在同编码 → 以默认种子元数据为准；用户自定义属性保留。
    """
    tenant_id = require_tenant(tenant_id)
    if session is None:
        async with get_db_session() as own_session:
            result = await ensure_builtin_objects(
                tenant_id, knowledge_base_id,
                session=own_session, user_id=user_id, acquire_lock=acquire_lock,
            )
            await own_session.commit()
            return result

    session = session
    if acquire_lock:
        await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")

    obj_repo = OntologyObjectDefRepository(session)
    attr_repo = OntologyAttributeDefRepository(session)
    objects = await obj_repo.list_by_kb(tenant_id, knowledge_base_id)
    obj_by_code = {o.code.lower(): o for o in objects}
    stats = {"objects_created": 0, "objects_updated": 0,
             "attributes_created": 0, "attributes_updated": 0}

    for index, spec in enumerate(BUILTIN_SPECS):
        code = spec["code"]
        category = spec["category"]
        obj = obj_by_code.get(code.lower())
        if obj is None:
            obj = OntologyObjectDef(
                id=f"o_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                code=code,
                name=spec["name"],
                description="",
                category=category,
                requirement="",
                parent_codes=[],
                is_builtin=True,
                sort_order=index,
                extras={
                    "aliases": list(spec.get("aliases") or []),
                    "extraction_skills": spec.get("extraction_skills"),
                    "status": "active",
                },
                created_by=user_id,
                updated_by=user_id,
            )
            await obj_repo.create(obj)
            obj_by_code[code.lower()] = obj
            stats["objects_created"] += 1

            # 新建对象尚未在本地 map 里带入已有属性，按空集合走属性补种。
            existing_attrs: dict[str, OntologyAttributeDef] = {}
        else:
            changed = False
            if not obj.is_builtin:
                obj.is_builtin = True
                changed = True
            if obj.category != category:
                obj.category = category
                changed = True
            if not obj.requirement:
                obj.requirement = ""
            if not obj.name:
                obj.name = spec["name"]
                changed = True
            if obj.parent_codes:
                obj.parent_codes = []
                changed = True
            extras = dict(obj.extras or {})
            if not extras.get("aliases"):
                extras["aliases"] = list(spec.get("aliases") or [])
                changed = True
            if not extras.get("extraction_skills"):
                extras["extraction_skills"] = spec.get("extraction_skills")
                changed = True
            if not extras.get("status"):
                extras["status"] = "active"
                changed = True
            if obj.extras != extras:
                obj.extras = extras
            if changed:
                obj.updated_by = user_id
                stats["objects_updated"] += 1
            attrs = await attr_repo.list_by_object(
                tenant_id, knowledge_base_id, obj.id,
            )
            existing_attrs = {a.code.lower(): a for a in attrs}

        for attr_index, attr_spec in enumerate(spec["attributes"]):
            attr_code = attr_spec["code"]
            existing = existing_attrs.get(attr_code.lower())
            enum_values = list(attr_spec.get("enum_values") or [])
            if existing is None:
                await attr_repo.create(OntologyAttributeDef(
                    id=f"a_{uuid.uuid4().hex}",
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    object_id=obj.id,
                    code=attr_code,
                    name=attr_spec["name"],
                    description=attr_spec.get("description") or "",
                    data_type=attr_spec["data_type"],
                    required=False,
                    is_builtin=True,
                    parent_attributes=[],
                    enum_values=enum_values,
                    sort_order=attr_index,
                    extras={},
                    created_by=user_id,
                    updated_by=user_id,
                ))
                stats["attributes_created"] += 1
            else:
                changed = False
                target = {
                    "code": attr_code,
                    "name": attr_spec["name"],
                    "description": attr_spec.get("description") or "",
                    "data_type": attr_spec["data_type"],
                    "required": False,
                    "is_builtin": True,
                    "parent_attributes": [],
                    "enum_values": enum_values,
                    "sort_order": attr_index,
                }
                for field, value in target.items():
                    if getattr(existing, field) != value:
                        setattr(existing, field, value)
                        changed = True
                if changed:
                    existing.updated_by = user_id
                    stats["attributes_updated"] += 1

    await session.flush()
    return stats


# ── compiled → 定义表同步 ───────────────────────────────────────────────────


def _valid_attr_type(raw) -> str:
    value = str(raw or "").strip().lower()
    return value if value in VALID_ATTR_TYPES else "string"


def _builtin_attr_codes_for(code: str) -> set[str]:
    return BUILTIN_ATTRIBUTE_CODES.get(str(code or "").strip().lower(), set())


async def _sync_objects(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    entities: list[dict],
    *,
    delete_missing: bool,
    user_id: Optional[str] = None,
) -> None:
    obj_repo = OntologyObjectDefRepository(session)
    attr_repo = OntologyAttributeDefRepository(session)
    existing_objects = await obj_repo.list_by_kb(tenant_id, knowledge_base_id)
    by_code = {o.code.lower(): o for o in existing_objects}
    matched_ids: set[str] = set()

    for index, item in enumerate(entities or []):
        if not isinstance(item, dict):
            continue
        code = str(item.get("name") or "").strip()
        if not code:
            continue
        category = builtin_category(code) or OBJECT_CATEGORY_ENTITY
        is_builtin = category in (OBJECT_CATEGORY_SKILL, OBJECT_CATEGORY_ACTION)
        obj = by_code.get(code.lower())
        incoming_extras = {
            "aliases": _dedupe_strings(item.get("aliases") or []),
            "extraction_skills": item.get("extraction_skills"),
            "coverage": item.get("coverage") if isinstance(item.get("coverage"), dict) else None,
            "status": item.get("status"),
            "source_object_id": item.get("source_object_id"),
        }
        parent_codes = (
            _dedupe_strings(item.get("parent_codes") or [])
            if "parent_codes" in item else None
        )
        requirement = str(item.get("requirement") or "").strip()
        description = str(item.get("description") or "")
        display_name = str(item.get("display_name") or code).strip() or code

        if obj is None:
            extras = _merge_extras_preserve({}, incoming_extras)
            extras.setdefault("status", "active")
            if is_builtin:
                spec = next(
                    (s for s in BUILTIN_SPECS if s["code"].lower() == code.lower()), None,
                )
                if spec:
                    extras["aliases"] = list(spec.get("aliases") or extras.get("aliases") or [])
                    if not extras.get("extraction_skills"):
                        extras["extraction_skills"] = spec.get("extraction_skills")
            obj = OntologyObjectDef(
                id=f"o_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                code=code,
                name=(
                    next((s["name"] for s in BUILTIN_SPECS
                          if s["code"].lower() == code.lower()), display_name)
                    if is_builtin else display_name
                ),
                description=description,
                category=category,
                requirement=requirement,
                parent_codes=parent_codes or [],
                is_builtin=is_builtin,
                sort_order=index,
                extras=extras,
                created_by=user_id,
                updated_by=user_id,
            )
            await obj_repo.create(obj)
            by_code[code.lower()] = obj
            matched_ids.add(obj.id)
        else:
            matched_ids.add(obj.id)
            if is_builtin:
                obj.category = category
                obj.is_builtin = True
                # 内置对象字段固定：名称 / 描述 / 更多要求 / 父类保持现值或种子值。
                spec = next(
                    (s for s in BUILTIN_SPECS if s["code"].lower() == code.lower()), None,
                )
                if not obj.name and spec:
                    obj.name = spec["name"]
            else:
                obj.name = display_name or obj.name
                obj.description = description if "description" in item else obj.description
                if requirement:
                    obj.requirement = requirement
                if parent_codes is not None:
                    obj.parent_codes = parent_codes
            merged_extras = _merge_extras_preserve(obj.extras, incoming_extras)
            if is_builtin:
                spec = next(
                    (s for s in BUILTIN_SPECS if s["code"].lower() == code.lower()), None,
                )
                if spec:
                    if not merged_extras.get("aliases"):
                        merged_extras["aliases"] = list(spec.get("aliases") or [])
                    if not merged_extras.get("extraction_skills"):
                        merged_extras["extraction_skills"] = spec.get("extraction_skills")
            merged_extras.setdefault("status", "active")
            obj.extras = merged_extras
            obj.updated_by = user_id

        # ── 属性同步 ──
        incoming_attrs = [
            a for a in (item.get("attributes") or [])
            if isinstance(a, dict) and str(a.get("name") or "").strip()
        ]
        existing_attrs = await attr_repo.list_by_object(
            tenant_id, knowledge_base_id, obj.id,
        )
        attr_by_code = {a.code.lower(): a for a in existing_attrs}
        matched_attr_ids: set[str] = set()
        builtin_codes = _builtin_attr_codes_for(code) if is_builtin else set()

        for attr_index, attr_item in enumerate(incoming_attrs):
            attr_code = str(attr_item.get("name") or "").strip()
            if not attr_code:
                continue
            if is_builtin and attr_code.lower() in builtin_codes:
                # 内置属性由 ensure_builtin_objects 统一按规范种子落值。
                continue
            existing_attr = attr_by_code.get(attr_code.lower())
            display = str(attr_item.get("display_name") or attr_code).strip() or attr_code
            attr_type = _valid_attr_type(attr_item.get("type") or attr_item.get("data_type"))
            attr_description = str(attr_item.get("description") or "")
            has_enum_key = "enum_values" in attr_item or "values" in attr_item
            raw_enum = attr_item.get("enum_values")
            if raw_enum is None:
                raw_enum = attr_item.get("values")
            if attr_type == "enum":
                if has_enum_key:
                    enum_values = _dedupe_strings(raw_enum or [])
                elif existing_attr is not None:
                    enum_values = list(existing_attr.enum_values or [])
                else:
                    enum_values = []
            else:
                enum_values = []
            incoming_parents = (
                _dedupe_strings(attr_item.get("parent_attributes") or [])
                if "parent_attributes" in attr_item else None
            )

            if existing_attr is None:
                extras = _merge_attr_extras({}, attr_item, attr_type)
                existing_attr = OntologyAttributeDef(
                    id=f"a_{uuid.uuid4().hex}",
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    object_id=obj.id,
                    code=attr_code,
                    name=display,
                    description=attr_description,
                    data_type=attr_type,
                    required=bool(attr_item.get("required")),
                    is_builtin=False,
                    parent_attributes=incoming_parents or [],
                    enum_values=enum_values,
                    sort_order=attr_index,
                    extras=extras,
                    created_by=user_id,
                    updated_by=user_id,
                )
                await attr_repo.create(existing_attr)
                attr_by_code[attr_code.lower()] = existing_attr
            else:
                if existing_attr.is_builtin:
                    matched_attr_ids.add(existing_attr.id)
                    continue
                existing_attr.name = display
                existing_attr.description = attr_description
                existing_attr.data_type = attr_type
                existing_attr.required = bool(attr_item.get("required"))
                if incoming_parents is not None:
                    existing_attr.parent_attributes = incoming_parents
                existing_attr.enum_values = enum_values
                if "sort_order" not in attr_item:
                    existing_attr.sort_order = attr_index
                existing_attr.extras = _merge_attr_extras(
                    existing_attr.extras, attr_item, attr_type,
                )
                existing_attr.updated_by = user_id
            matched_attr_ids.add(existing_attr.id)

        if delete_missing and not is_builtin:
            for old_attr in existing_attrs:
                if old_attr.is_builtin or old_attr.id in matched_attr_ids:
                    continue
                old_attr.is_deleted = 1
                old_attr.updated_by = user_id

    # 未出现在 compiled 中的对象：内置保留；普通对象按全量语义软删（连同属性）。
    if delete_missing:
        for old_obj in existing_objects:
            if old_obj.id in matched_ids or old_obj.is_builtin:
                continue
            old_obj.is_deleted = 1
            old_obj.updated_by = user_id
            old_attrs = await attr_repo.list_by_object(
                tenant_id, knowledge_base_id, old_obj.id,
            )
            for old_attr in old_attrs:
                old_attr.is_deleted = 1
                old_attr.updated_by = user_id

    # 清理指向已删除对象的父类 / 父属性悬空引用。
    await session.flush()
    active_objects = await obj_repo.list_by_kb(tenant_id, knowledge_base_id)
    active_codes = {o.code.lower(): o.code for o in active_objects}
    for obj in active_objects:
        parents = _dedupe_strings(obj.parent_codes or [])
        filtered = [p for p in parents if p.lower() in active_codes]
        if filtered != parents:
            obj.parent_codes = filtered
            obj.updated_by = user_id
    active_attrs = await attr_repo.list_by_kb(tenant_id, knowledge_base_id)
    attr_owner = {o.id: o.code for o in active_objects}
    active_attr_refs = {
        f"{attr_owner.get(a.object_id, '').lower()}.{a.code.lower()}"
        for a in active_attrs if attr_owner.get(a.object_id)
    }
    for attr in active_attrs:
        parents = _dedupe_strings(attr.parent_attributes or [])
        filtered = [p for p in parents if p.lower() in active_attr_refs]
        if filtered != parents:
            attr.parent_attributes = filtered
            attr.updated_by = user_id
    await session.flush()


async def _sync_relations(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    relations: list[dict],
    *,
    delete_missing: bool,
    user_id: Optional[str] = None,
) -> None:
    rel_repo = OntologyRelationDefRepository(session)
    existing = await rel_repo.list_by_kb(tenant_id, knowledge_base_id)
    by_code = {r.code.lower(): r for r in existing}

    incoming_codes: dict[str, str] = {}
    for item in relations or []:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            code = str(item.get("name")).strip()
            incoming_codes[code.lower()] = code

    matched_ids: set[str] = set()
    for index, item in enumerate(relations or []):
        if not isinstance(item, dict):
            continue
        code = str(item.get("name") or "").strip()
        if not code:
            continue
        display = str(item.get("display_name") or code).strip() or code
        source = str(item.get("source") or "").strip()
        target = str(item.get("target") or "").strip()
        source_types = _dedupe_strings(item.get("source_types") or [])
        target_types = _dedupe_strings(item.get("target_types") or [])
        if source and source.lower() not in {s.lower() for s in source_types}:
            source_types.insert(0, source)
        if target and target.lower() not in {t.lower() for t in target_types}:
            target_types.insert(0, target)
        if not source_types and source:
            source_types = [source]
        if not target_types and target:
            target_types = [target]
        if not source_types or not target_types:
            logger.warning(
                "跳过缺少端点的关系同步 kb=%s code=%s", knowledge_base_id, code,
            )
            continue

        raw_inverse = str(item.get("inverse_of") or "").strip()
        has_inverse_key = "inverse_of" in item
        legacy_inverse: Optional[str] = None
        existing_rel_for_inverse = by_code.get(code.lower())
        if raw_inverse:
            if (
                raw_inverse.lower() in incoming_codes
                and raw_inverse.lower() != code.lower()
            ):
                inverse_code = incoming_codes[raw_inverse.lower()]
            else:
                inverse_code = None
                legacy_inverse = raw_inverse
        elif existing_rel_for_inverse is not None:
            # 模板 / YAML 默认写 inverse_of=None 时保留定义表已有的逆关系配置
            inverse_code = existing_rel_for_inverse.inverse_code
        else:
            inverse_code = None
        cardinality = str(item.get("cardinality") or "custom").strip() or "custom"
        incoming_extras = {
            "aliases": _dedupe_strings(item.get("aliases") or []),
            "source_column": item.get("source_column"),
            "target_column": item.get("target_column"),
            "origin": item.get("origin"),
            "status": item.get("status"),
        }

        rel = by_code.get(code.lower())
        if rel is None:
            extras = _merge_extras_preserve({}, incoming_extras)
            if legacy_inverse:
                extras["legacy_inverse_of"] = legacy_inverse
            rel = OntologyRelationDef(
                id=f"r_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                code=code,
                name=display,
                description=str(item.get("description") or ""),
                source_codes=source_types,
                target_codes=target_types,
                cardinality=cardinality,
                inverse_code=inverse_code,
                enabled=True,
                sort_order=index,
                extras=extras,
                created_by=user_id,
                updated_by=user_id,
            )
            await rel_repo.create(rel)
            by_code[code.lower()] = rel
        else:
            rel.name = display
            rel.description = str(item.get("description") or "")
            rel.source_codes = source_types
            rel.target_codes = target_types
            rel.cardinality = cardinality
            if has_inverse_key or inverse_code is not None:
                rel.inverse_code = inverse_code
            if "sort_order" not in item:
                rel.sort_order = index
            rel.enabled = True
            merged = _merge_extras_preserve(rel.extras, incoming_extras)
            if legacy_inverse:
                merged["legacy_inverse_of"] = legacy_inverse
            elif raw_inverse:
                merged.pop("legacy_inverse_of", None)
            rel.extras = merged
            rel.updated_by = user_id
        matched_ids.add(rel.id)

    if delete_missing:
        for old_rel in existing:
            if old_rel.id in matched_ids:
                continue
            # 停用关系不在 compiled 中，定义表保留（降级保留）。
            if not old_rel.enabled:
                continue
            old_rel.is_deleted = 1
            old_rel.updated_by = user_id

    await session.flush()
    # 清理指向已删除 / 不存在关系的 inverse_code（保留停用目标的引用）。
    active_relations = await rel_repo.list_by_kb(tenant_id, knowledge_base_id)
    existing_codes = {r.code.lower() for r in active_relations}
    for rel in active_relations:
        if rel.inverse_code and rel.inverse_code.lower() not in existing_codes:
            rel.inverse_code = None
            rel.updated_by = user_id
    await session.flush()


async def _canonicalize_compiled_target(
    target_type: str,
    targets: list[str],
    object_codes: dict[str, str],
    attribute_codes: dict[str, str],
    relation_codes: dict[str, str],
) -> list[str]:
    result: list[str] = []
    for raw in targets:
        value = str(raw or "").strip()
        if not value:
            continue
        if target_type == "object":
            result.append(object_codes.get(value.lower(), value))
        elif target_type == "relation":
            result.append(relation_codes.get(value.lower(), value))
        else:
            owner, sep, attr = value.partition(".")
            if sep and owner and attr:
                owner_code = object_codes.get(owner.strip().lower(), owner.strip())
                attr_ref = f"{owner_code}.{attr.strip()}"
                result.append(attribute_codes.get(attr_ref.lower(), attr_ref))
            else:
                result.append(value)
    return _dedupe_strings(result)


async def _sync_constraints(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    constraints: list[dict],
    *,
    delete_missing: bool,
    user_id: Optional[str] = None,
) -> None:
    c_repo = OntologyConstraintDefRepository(session)
    existing = await c_repo.list_by_kb(tenant_id, knowledge_base_id)
    by_name = {c.name: c for c in existing}

    objects = await OntologyObjectDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    attributes = await OntologyAttributeDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    relations = await OntologyRelationDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    object_codes = {o.code.lower(): o.code for o in objects}
    obj_by_id = {o.id: o for o in objects}
    attribute_codes = {
        f"{obj_by_id[a.object_id].code}.{a.code}".lower(): f"{obj_by_id[a.object_id].code}.{a.code}"
        for a in attributes if a.object_id in obj_by_id
    }
    relation_codes = {r.code.lower(): r.code for r in relations}
    disabled_relation_codes = {
        r.code.lower() for r in relations if not r.enabled
    }

    matched_names: set[str] = set()
    for item in constraints or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        target_type = normalize_constraint_target_type(item.get("target_type"))
        if target_type is None:
            logger.warning(
                "跳过目标类型非法的约束同步 kb=%s name=%s type=%s",
                knowledge_base_id, name, item.get("target_type"),
            )
            continue
        target_code = str(item.get("target_code") or "").strip()
        raw_targets = list(item.get("target_codes") or [])
        if target_code:
            raw_targets = [target_code, *raw_targets]
        targets = await _canonicalize_compiled_target(
            target_type, raw_targets, object_codes, attribute_codes, relation_codes,
        )
        if not targets:
            logger.warning(
                "跳过缺少目标的约束同步 kb=%s name=%s", knowledge_base_id, name,
            )
            continue

        raw_type = str(
            item.get("constraint_type") or item.get("type") or "",
        ).strip()
        canonical_type = normalize_constraint_type(raw_type)
        legacy_type: Optional[str] = None
        if canonical_type is None:
            canonical_type = "custom"
            legacy_type = raw_type or None

        expression = str(item.get("expression") or "").strip()
        suggestion = str(item.get("suggestion") or "").strip()
        has_enabled_key = "enabled" in item
        inherited_enabled = item.get("enabled") is not False

        current = by_name.get(name)
        extras = dict(current.extras or {}) if current else {}
        if legacy_type:
            extras["legacy_constraint_type"] = legacy_type
        else:
            extras.pop("legacy_constraint_type", None)
        target_label = str(item.get("target_label") or "").strip()
        if target_label:
            extras["target_label"] = target_label
        if has_enabled_key:
            extras["enabled"] = inherited_enabled
        status = (
            DEFINITION_STATUS_INACTIVE if has_enabled_key and not inherited_enabled
            else DEFINITION_STATUS_ACTIVE
        )

        if current is None:
            current = OntologyConstraintDef(
                id=f"c_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                name=name,
                target_type=target_type,
                targets=targets,
                constraint_type=canonical_type,
                status=status,
                expression=expression,
                suggestion=suggestion,
                extras=extras,
                created_by=user_id,
                updated_by=user_id,
            )
            await c_repo.create(current)
            by_name[name] = current
        else:
            current.target_type = target_type
            current.targets = targets
            current.constraint_type = canonical_type
            current.status = status
            current.expression = expression
            current.suggestion = suggestion
            current.extras = extras
            current.updated_by = user_id
        matched_names.add(name)

    if delete_missing:
        for old in existing:
            if old.name in matched_names:
                continue
            # 停用约束 / 指向停用关系的约束本就不在 compiled 中，保留定义。
            if old.status == DEFINITION_STATUS_INACTIVE:
                continue
            if old.target_type == "relation" and {
                str(t).strip().lower() for t in (old.targets or [])
            } & disabled_relation_codes:
                continue
            old.is_deleted = 1
            old.updated_by = user_id
    await session.flush()


async def _sync_impl(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    compiled: dict,
    *,
    tables: set[str],
    delete_missing: bool,
    ensure_builtins: bool,
    acquire_lock: bool,
    user_id: Optional[str],
    skip_abstract_check: bool = False,
) -> dict:
    if acquire_lock:
        await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")
    if not skip_abstract_check and await abstract_schema_managed(
        session, tenant_id, knowledge_base_id,
    ):
        return {"skipped": "abstract_schema_active"}
    if "objects" in tables:
        await _sync_objects(
            session, tenant_id, knowledge_base_id,
            list(compiled.get("entity_types") or []),
            delete_missing=delete_missing, user_id=user_id,
        )
    if "relations" in tables:
        await _sync_relations(
            session, tenant_id, knowledge_base_id,
            list(compiled.get("relation_types") or []),
            delete_missing=delete_missing, user_id=user_id,
        )
    if "constraints" in tables:
        await _sync_constraints(
            session, tenant_id, knowledge_base_id,
            list(compiled.get("constraints") or []),
            delete_missing=delete_missing, user_id=user_id,
        )
    if ensure_builtins:
        await ensure_builtin_objects(
            tenant_id, knowledge_base_id,
            session=session, user_id=user_id, acquire_lock=False,
        )
    await session.flush()
    return {"synced": sorted(tables)}


async def sync_from_compiled_schema(
    tenant_id: str,
    knowledge_base_id: str,
    compiled: dict,
    *,
    session=None,
    user_id: Optional[str] = None,
    tables: Optional[Iterable[str]] = None,
    delete_missing: bool = True,
    ensure_builtins: bool = True,
    acquire_lock: bool = True,
    skip_abstract_check: bool = False,
) -> dict:
    """把 compiled schema 的结果同步到定义表（不反向触发投影）。

    供 `compile_for_knowledge_base` / `save_compiled_schema` / YAML 导入路径调用。
    传入 `session` 时复用该事务且不 commit；否则自行开关会话并提交。
    """
    tenant_id = require_tenant(tenant_id)
    selected = set(tables or ("objects", "relations", "constraints"))
    compiled = compiled if isinstance(compiled, dict) else {}

    if session is None:
        async with get_db_session() as own_session:
            result = await _sync_impl(
                own_session, tenant_id, knowledge_base_id, compiled,
                tables=selected, delete_missing=delete_missing,
                ensure_builtins=ensure_builtins, acquire_lock=acquire_lock,
                user_id=user_id, skip_abstract_check=skip_abstract_check,
            )
            await own_session.commit()
            return result
    return await _sync_impl(
        session, tenant_id, knowledge_base_id, compiled,
        tables=selected, delete_missing=delete_missing,
        ensure_builtins=ensure_builtins, acquire_lock=acquire_lock,
        user_id=user_id, skip_abstract_check=skip_abstract_check,
    )


# ── 同源初始化 / 批量补种 ──────────────────────────────────────────────────


def _missing_tables(objects, relations, constraints) -> set[str]:
    missing: set[str] = set()
    # 内置对象会让对象表非空，不能据此判断「已种过」；以是否存在业务对象为准。
    if not any(not bool(o.is_builtin) for o in objects):
        missing.add("objects")
    if not relations:
        missing.add("relations")
    if not constraints:
        missing.add("constraints")
    return missing


async def _seed_from_yaml(
    tenant_id: str,
    knowledge_base_id: str,
    *,
    user_id: Optional[str] = None,
    raise_on_abstract: bool = False,
) -> dict:
    from .ontology_compiler import OntologyCompiler

    try:
        compiled = await OntologyCompiler()._compile_from_yaml_fallback()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "本体定义初始化读取 default.yaml 失败 kb=%s: %s",
            knowledge_base_id, exc,
        )
        compiled = {"entity_types": [], "relation_types": [], "constraints": []}
    async with get_db_session() as session:
        await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")
        if await abstract_schema_managed(session, tenant_id, knowledge_base_id):
            if raise_on_abstract:
                raise _abstract_conflict_error(knowledge_base_id)
            return {"skipped": "abstract_schema_active"}
        objects = await OntologyObjectDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        relations = await OntologyRelationDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        constraints = await OntologyConstraintDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        missing = _missing_tables(objects, relations, constraints)
        stats = None
        if missing:
            stats = await _sync_impl(
                session, tenant_id, knowledge_base_id, compiled,
                tables=missing, delete_missing=False, ensure_builtins=False,
                acquire_lock=False, user_id=user_id, skip_abstract_check=True,
            )
        await ensure_builtin_objects(
            tenant_id, knowledge_base_id,
            session=session, user_id=user_id, acquire_lock=False,
        )
        await session.commit()
        return stats or {"synced": []}


async def ensure_definitions_seeded(
    tenant_id: str,
    knowledge_base_id: str,
    *,
    user_id: Optional[str] = None,
    raise_on_abstract: bool = False,
) -> dict:
    """按同源来源初始化定义表；缺失种子时按需 seed，可重复调用（幂等）。

    来源优先级：① 已有 KB 级 compiled 行 → 同步定义；② 无行但有模板绑定 →
    现有 compile_for_knowledge_base 自动编译；③ 无行无绑定 → default.yaml 兜底。
    """
    tenant_id = require_tenant(tenant_id)
    need_template_compile = False

    async with get_db_session() as session:
        await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")
        if await abstract_schema_managed(session, tenant_id, knowledge_base_id):
            if raise_on_abstract:
                raise _abstract_conflict_error(knowledge_base_id)
            return {"skipped": "abstract_schema_active"}

        schema_repo = OntologySchemaRepository(session)
        compiled_row = await schema_repo.get_compiled_schema(
            tenant_id, knowledge_base_id,
        )
        objects = await OntologyObjectDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        relations = await OntologyRelationDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        constraints = await OntologyConstraintDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        missing = _missing_tables(objects, relations, constraints)

        if compiled_row is not None:
            if missing:
                await _sync_impl(
                    session, tenant_id, knowledge_base_id, compiled_row.to_dict(),
                    tables=missing, delete_missing=False, ensure_builtins=False,
                    acquire_lock=False, user_id=user_id, skip_abstract_check=True,
                )
            await ensure_builtin_objects(
                tenant_id, knowledge_base_id,
                session=session, user_id=user_id, acquire_lock=False,
            )
            await session.commit()
            return {"source": "compiled", "synced": sorted(missing)}

        binding = await schema_repo.get_binding(tenant_id, knowledge_base_id)
        if binding is not None and binding.template_scenario_id:
            need_template_compile = True
        else:
            # 无行无模板绑定：default.yaml 兜底（在独立会话中完成，先释放当前锁）。
            pass

    if need_template_compile:
        from .ontology_compiler import OntologyCompiler

        try:
            await OntologyCompiler().compile_for_knowledge_base(
                tenant_id, knowledge_base_id, force=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "模板自动编译失败，回退 default.yaml 初始化定义 kb=%s: %s",
                knowledge_base_id, exc,
            )
            return await _seed_from_yaml(
                tenant_id, knowledge_base_id,
                user_id=user_id, raise_on_abstract=raise_on_abstract,
            )
        # 编译写入后的定义同步已由 compiler 钩子执行；这里再兜底补齐内置对象。
        async with get_db_session() as session:
            await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")
            if await abstract_schema_managed(session, tenant_id, knowledge_base_id):
                return {"skipped": "abstract_schema_active"}
            await ensure_builtin_objects(
                tenant_id, knowledge_base_id,
                session=session, user_id=user_id, acquire_lock=False,
            )
            await session.commit()
        return {"source": "template_compile", "synced": []}

    return await _seed_from_yaml(
        tenant_id, knowledge_base_id,
        user_id=user_id, raise_on_abstract=raise_on_abstract,
    )


async def seed_all_definitions(
    tenant_id: Optional[str] = None, *, user_id: Optional[str] = None,
) -> dict:
    """批量补齐存量本体类 KB 的定义表（上线后预跑）。"""
    from .kb_type_service import LLM_WIKI_TYPES

    results = {"total": 0, "seeded": [], "skipped": [], "errors": []}
    async with get_db_session() as session:
        conditions = [KnowledgeInfo.is_deleted == 0]
        if tenant_id:
            conditions.append(KnowledgeInfo.tenant_id == require_tenant(tenant_id))
        rows = list((await session.execute(
            select(KnowledgeInfo).where(*conditions)
        )).scalars().all())
        candidates = [
            (row.tenant_id, row.id) for row in rows
            if str(row.kb_type or "lightrag").strip().lower() not in LLM_WIKI_TYPES
        ]

    results["total"] = len(candidates)
    for t_id, kb_id in candidates:
        try:
            outcome = await ensure_definitions_seeded(
                t_id, kb_id, user_id=user_id, raise_on_abstract=False,
            )
            if isinstance(outcome, dict) and outcome.get("skipped"):
                results["skipped"].append(kb_id)
            else:
                results["seeded"].append(kb_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("批量补齐本体定义失败 kb=%s: %s", kb_id, exc)
            results["errors"].append({"knowledge_base_id": kb_id, "error": str(exc)[:300]})
    return results


__all__ = [
    "BUILTIN_SPECS",
    "abstract_schema_managed",
    "builtin_category",
    "ensure_builtin_objects",
    "ensure_definitions_seeded",
    "seed_all_definitions",
    "sync_from_compiled_schema",
]
