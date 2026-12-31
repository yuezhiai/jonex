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

import json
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
        "name": "Skill",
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
        "name": "Action",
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

#: 旧版本内置对象落库的中文显示名，兼容迁移到 Skill / Action。
BUILTIN_LEGACY_NAMES = {"skill": "技能", "action": "动作"}


def _builtin_preferred_name(spec: dict, existing_obj=None) -> str:
    """内置对象期望显示名：旧中文名/空名迁移为 Skill/Action，其它既有名称保持。"""
    desired = str(spec.get("name") or spec.get("code") or "").strip()
    code_lower = str(spec.get("code") or "").strip().lower()
    legacy = BUILTIN_LEGACY_NAMES.get(code_lower)
    current = str(getattr(existing_obj, "name", "") or "").strip()
    if existing_obj is not None and current and current not in {legacy, desired}:
        return current
    return desired


def _builtin_display_name(
    spec: dict, existing_objects, *, existing_obj=None, preferred: Optional[str] = None,
) -> str:
    """为内置对象选一个不会与现有对象撞唯一名称的显示名。"""
    desired = preferred or _builtin_preferred_name(spec, existing_obj)
    code = str(spec.get("code") or "").strip()
    self_id = existing_obj.id if existing_obj is not None else None

    def taken(name: str) -> bool:
        return any(
            o is not existing_obj
            and getattr(o, "id", None) != self_id
            and str(getattr(o, "name", "") or "").strip() == name
            for o in existing_objects
        )

    if not taken(desired):
        return desired
    current = str(getattr(existing_obj, "name", "") or "").strip()
    if existing_obj is not None and current:
        return current
    base = f"{desired} ({code})"[:128]
    if not taken(base):
        return base
    suffix = 2
    while True:
        candidate = f"{desired} ({code} {suffix})"[:128]
        if not taken(candidate):
            return candidate
        suffix += 1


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
    """extras 合并：入参缺省 / 空时保留现有非空值；aliases 显式列表（含空列表）覆盖。"""
    merged = dict(existing or {})
    for key, value in (incoming or {}).items():
        if key == "aliases" and isinstance(value, list):
            merged[key] = _dedupe_strings(value)
            continue
        # 显式空对象表示清空可选扩展（如 extraction_skills / coverage）。
        if key in {"extraction_skills", "coverage"} and isinstance(value, dict) and not value:
            merged.pop(key, None)
            continue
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
        if key in item:
            value = item.get(key)
            if _is_blank(value):
                extras.pop(key, None)
            else:
                extras[key] = value
    for key in ("semantic_sources", "semantic_conflicts"):
        if key in item:
            value = item.get(key)
            if isinstance(value, dict):
                if value:
                    extras[key] = dict(value)
                else:
                    extras.pop(key, None)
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
    - 对象已存在但不合规范 → 修复 category / is_builtin / 种子元数据；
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
                name=_builtin_display_name(spec, objects),
                description="",
                category=category,
                requirement="",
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
            objects.append(obj)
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
            target_name = _builtin_display_name(spec, objects, existing_obj=obj)
            if obj.name != target_name:
                obj.name = target_name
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
) -> tuple[set[str], set[str]]:
    deleted_object_codes: set[str] = set()
    deleted_attribute_refs: set[str] = set()
    obj_repo = OntologyObjectDefRepository(session)
    attr_repo = OntologyAttributeDefRepository(session)
    existing_objects = await obj_repo.list_by_kb(tenant_id, knowledge_base_id)
    by_code = {o.code.lower(): o for o in existing_objects}
    matched_ids: set[str] = set()

    incoming_items = [
        item for item in (entities or [])
        if isinstance(item, dict) and str(item.get("name") or "").strip()
    ]
    incoming_codes = {str(item.get("name")).strip().lower() for item in incoming_items}

    # 先软删编译结果里已不存在的普通对象并 flush，让换码后保留同显示名的新对象
    # 不再撞 uq_ontology_object_defs_name；仍出现在编译结果里的对象绝不误删。
    pre_deleted_ids: set[str] = set()
    if delete_missing:
        for old_obj in existing_objects:
            if (
                old_obj.is_builtin
                or str(old_obj.code or "").strip().lower() in incoming_codes
            ):
                continue
            old_obj.is_deleted = 1
            old_obj.updated_by = user_id
            pre_deleted_ids.add(old_obj.id)
            deleted_object_codes.add(str(old_obj.code or "").lower())
            old_attrs = await attr_repo.list_by_object(
                tenant_id, knowledge_base_id, old_obj.id,
            )
            for old_attr in old_attrs:
                old_attr.is_deleted = 1
                old_attr.updated_by = user_id
                deleted_attribute_refs.add(
                    f"{old_obj.code}.{old_attr.code}".lower()
                )
        if pre_deleted_ids:
            await session.flush()

    active_existing = [
        o for o in existing_objects
        if o.id not in pre_deleted_ids and not getattr(o, "is_deleted", 0)
    ]

    # 改名 / 名称互换：先把仍被其它对象占用的旧名称临时让出并 flush，
    # 再把对象改成最终名称，避免同事务内逐条 UPDATE 撞唯一索引。
    desired_by_id: dict[str, str] = {}
    desired_names: set[str] = set()
    for item in incoming_items:
        code = str(item.get("name")).strip()
        obj = by_code.get(code.lower())
        category = builtin_category(code) or OBJECT_CATEGORY_ENTITY
        is_builtin = category in (OBJECT_CATEGORY_SKILL, OBJECT_CATEGORY_ACTION)
        if is_builtin:
            spec = next(
                (s for s in BUILTIN_SPECS if s["code"].lower() == code.lower()), None,
            )
            desired = (
                _builtin_preferred_name(spec, obj)
                if spec else (str(item.get("display_name") or code).strip() or code)
            )
        else:
            desired = str(item.get("display_name") or code).strip() or code
        desired_names.add(desired)
        if obj is not None and obj.id not in pre_deleted_ids:
            desired_by_id[obj.id] = desired

    used_names = {str(o.name or "").strip() for o in active_existing}
    temp_renamed = False
    for obj in active_existing:
        current = str(obj.name or "").strip()
        desired = desired_by_id.get(obj.id)
        if desired is not None and current != desired and current in desired_names:
            candidate = f"__sync_tmp__{obj.id}"[:128]
            suffix = 1
            while candidate in used_names or candidate in desired_names:
                suffix += 1
                candidate = f"__sync_tmp__{obj.id}_{suffix}"[:128]
            used_names.add(candidate)
            obj.name = candidate
            obj.updated_by = user_id
            temp_renamed = True
    if temp_renamed:
        await session.flush()
    name_objects = list(active_existing)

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
            **({"aliases": _dedupe_strings(item.get("aliases") or [])}
               if "aliases" in item else {}),
            "extraction_skills": item.get("extraction_skills"),
            "coverage": item.get("coverage") if isinstance(item.get("coverage"), dict) else None,
            "status": item.get("status"),
            "source_object_id": item.get("source_object_id"),
        }
        requirement = str(item.get("requirement") or "").strip()
        description = str(item.get("description") or "")
        display_name = str(item.get("display_name") or code).strip() or code

        if obj is None:
            extras = _merge_extras_preserve({}, incoming_extras)
            extras.setdefault("status", "active")
            spec = None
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
                    _builtin_display_name(spec, name_objects)
                    if is_builtin and spec else display_name
                ),
                description=description,
                category=category,
                requirement=requirement,
                is_builtin=is_builtin,
                sort_order=index,
                extras=extras,
                created_by=user_id,
                updated_by=user_id,
            )
            await obj_repo.create(obj)
            by_code[code.lower()] = obj
            name_objects.append(obj)
            matched_ids.add(obj.id)
        else:
            matched_ids.add(obj.id)
            if is_builtin:
                obj.category = category
                obj.is_builtin = True
                # 内置对象字段固定：名称 / 描述 / 更多要求保持现值或种子值。
                spec = next(
                    (s for s in BUILTIN_SPECS if s["code"].lower() == code.lower()), None,
                )
                if spec:
                    target_name = _builtin_display_name(
                        spec, name_objects, existing_obj=obj,
                        preferred=desired_by_id.get(obj.id),
                    )
                    if obj.name != target_name:
                        obj.name = target_name
            else:
                obj.name = display_name or obj.name
                obj.description = description if "description" in item else obj.description
                if "requirement" in item:
                    obj.requirement = requirement
                obj.sort_order = int(item.get("sort_order", index) or 0)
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
                deleted_attribute_refs.add(f"{obj.code}.{old_attr.code}".lower())

    # 未出现在 compiled 中的对象：内置保留；普通对象按全量语义软删（连同属性）。
    if delete_missing:
        for old_obj in existing_objects:
            if old_obj.id in matched_ids or old_obj.id in pre_deleted_ids or old_obj.is_builtin:
                continue
            old_obj.is_deleted = 1
            old_obj.updated_by = user_id
            deleted_object_codes.add(str(old_obj.code or "").lower())
            old_attrs = await attr_repo.list_by_object(
                tenant_id, knowledge_base_id, old_obj.id,
            )
            for old_attr in old_attrs:
                old_attr.is_deleted = 1
                old_attr.updated_by = user_id
                deleted_attribute_refs.add(
                    f"{old_obj.code}.{old_attr.code}".lower()
                )

    # 清理指向已删除对象的父属性悬空引用。
    await session.flush()
    active_objects = [
        o for o in (await obj_repo.list_by_kb(tenant_id, knowledge_base_id))
        if not getattr(o, "is_deleted", 0)
    ]
    active_attrs = [
        a for a in (await attr_repo.list_by_kb(tenant_id, knowledge_base_id))
        if not getattr(a, "is_deleted", 0)
    ]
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
    return deleted_object_codes, deleted_attribute_refs


async def _sync_relations(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    relations: list[dict],
    *,
    delete_missing: bool,
    user_id: Optional[str] = None,
) -> set[str]:
    deleted_relation_codes: set[str] = set()
    rel_repo = OntologyRelationDefRepository(session)
    existing = await rel_repo.list_by_kb(tenant_id, knowledge_base_id)
    by_code = {r.code.lower(): r for r in existing}

    def _effective_inverse(rel) -> str:
        return str(
            rel.inverse_code or (rel.extras or {}).get("legacy_inverse_of") or ""
        ).strip()

    def _clear_ref(rel, target_code: str) -> bool:
        target_lower = str(target_code or "").strip().lower()
        if not target_lower:
            return False
        changed = False
        if str(rel.inverse_code or "").strip().lower() == target_lower:
            rel.inverse_code = None
            changed = True
        extras = dict(rel.extras or {})
        if str(extras.get("legacy_inverse_of") or "").strip().lower() == target_lower:
            extras.pop("legacy_inverse_of", None)
            rel.extras = extras
            changed = True
        return changed

    previous_inverse = {r.id: _effective_inverse(r) for r in existing}
    declared_inverse: dict[str, str] = {}
    explicit_clear: set[str] = set()

    incoming_codes: dict[str, str] = {}
    for item in relations or []:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            code = str(item.get("name")).strip()
            incoming_codes[code.lower()] = code

    matched_ids: set[str] = set()
    matched_relations: list = []
    for index, item in enumerate(relations or []):
        if not isinstance(item, dict):
            continue
        code = str(item.get("name") or "").strip()
        if not code:
            continue
        display = str(item.get("display_name") or code).strip() or code
        if display.lower() == code.lower():
            # 存量默认本体关系的 display_name 曾被写成编码；展示层可读优先。
            try:
                from .ontology_definition_service import _builtin_relation_display_names
                display = _builtin_relation_display_names().get(code.lower(), display)
            except Exception:  # noqa: BLE001
                pass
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
        if raw_inverse:
            declared_inverse[code.lower()] = raw_inverse
        elif has_inverse_key:
            explicit_clear.add(code.lower())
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
        elif has_inverse_key:
            # 显式 inverse_of=null/"" 表示清空逆关系配置
            inverse_code = None
        elif existing_rel_for_inverse is not None:
            # 模板 / YAML 未声明 inverse_of 时保留定义表已有逆关系配置
            inverse_code = existing_rel_for_inverse.inverse_code
        else:
            inverse_code = None
        cardinality = str(item.get("cardinality") or "custom").strip() or "custom"
        incoming_extras = {
            **({"aliases": _dedupe_strings(item.get("aliases") or [])}
               if "aliases" in item else {}),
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
            if has_inverse_key:
                rel.inverse_code = inverse_code
            if "sort_order" not in item:
                rel.sort_order = index
            # 来自 compiled 的关系即当前声明的启用关系；同步必须恢复 enabled，
            # 否则定义层保持停用会在随后重投影中把该关系从 compiled 静默剔除。
            rel.enabled = True
            merged = _merge_extras_preserve(rel.extras, incoming_extras)
            if legacy_inverse:
                merged["legacy_inverse_of"] = legacy_inverse
            elif raw_inverse or has_inverse_key:
                merged.pop("legacy_inverse_of", None)
            rel.extras = merged
            rel.updated_by = user_id
        matched_ids.add(rel.id)
        matched_relations.append(rel)

    if delete_missing:
        for old_rel in existing:
            if old_rel.id in matched_ids:
                continue
            # 停用关系不在 compiled 中，定义表保留（降级保留）。
            if not old_rel.enabled:
                continue
            old_rel.is_deleted = 1
            old_rel.updated_by = user_id
            deleted_relation_codes.add(str(old_rel.code or "").lower())

    if deleted_relation_codes:
        for rel in existing:
            if rel.id in matched_ids or rel.is_deleted:
                continue
            changed = False
            if str(rel.inverse_code or "").strip().lower() in deleted_relation_codes:
                rel.inverse_code = None
                changed = True
            extras = dict(rel.extras or {})
            legacy = str(extras.get("legacy_inverse_of") or "").strip().lower()
            if legacy and legacy in deleted_relation_codes:
                extras.pop("legacy_inverse_of", None)
                rel.extras = extras
                changed = True
            if changed:
                rel.updated_by = user_id

    # 互逆关系改向 / 解除时清理旧对方残留，并补齐新逆关系的对向引用；
    # 对方若在本次入参显式声明了另一个逆关系，说明是需暴露的真实冲突。
    for rel in matched_relations:
        old_effective = previous_inverse.get(rel.id, "")
        new_effective = _effective_inverse(rel)
        if old_effective and old_effective.lower() != new_effective.lower():
            old_target = by_code.get(old_effective.lower())
            if old_target is not None and old_target.id != rel.id:
                declared_old = declared_inverse.get(old_target.code.lower())
                if (
                    declared_old
                    and declared_old.lower() == rel.code.lower()
                    and (
                        not new_effective
                        or new_effective.lower() != old_target.code.lower()
                    )
                ):
                    raise ResourceConflictError(
                        message=(
                            f"关系 {rel.code} 与 {old_target.code} 的逆关系配置冲突："
                            f"{old_target.code} 仍显式指向 {rel.code}"
                        ),
                        details={
                            "field": "inverse_of",
                            "relation_code": rel.code,
                            "target": old_target.code,
                            "conflict_with": declared_old,
                        },
                    )
                if _clear_ref(old_target, rel.code):
                    old_target.updated_by = user_id

    for rel in matched_relations:
        if not rel.inverse_code:
            continue
        target = by_code.get(rel.inverse_code.lower())
        if target is None or target.id == rel.id or getattr(target, "is_deleted", 0):
            continue
        target_effective = _effective_inverse(target)
        if target_effective and target_effective.lower() != rel.code.lower():
            declared = declared_inverse.get(target.code.lower())
            if declared and declared.lower() != rel.code.lower():
                raise ResourceConflictError(
                    message=(
                        f"关系 {rel.code} 与 {target.code} 的逆关系配置冲突："
                        f"{target.code} 已指向 {declared}"
                    ),
                    details={
                        "field": "inverse_of",
                        "relation_code": rel.code,
                        "target": target.code,
                        "conflict_with": declared,
                    },
                )
            old_ref = target_effective
            old_counterpart = by_code.get(old_ref.lower())
            if (
                old_counterpart is not None
                and old_counterpart.id != target.id
                and old_counterpart.id != rel.id
            ):
                old_declared = declared_inverse.get(old_counterpart.code.lower())
                if (
                    old_declared
                    and old_declared.lower() == target.code.lower()
                ):
                    raise ResourceConflictError(
                        message=(
                            f"关系 {rel.code} 与 {old_counterpart.code} 的逆关系配置冲突："
                            f"{old_counterpart.code} 仍显式指向 {target.code}"
                        ),
                        details={
                            "field": "inverse_of",
                            "relation_code": rel.code,
                            "target": target.code,
                            "conflict_with": old_counterpart.code,
                        },
                    )
            if _clear_ref(target, old_ref):
                if old_counterpart is not None and old_counterpart.id != target.id:
                    if _clear_ref(old_counterpart, target.code):
                        old_counterpart.updated_by = user_id
            target.inverse_code = rel.code
            target.updated_by = user_id
        elif not target_effective:
            if target.code.lower() not in explicit_clear:
                target.inverse_code = rel.code
                target.updated_by = user_id

    # 会话 autoflush=False：先 flush 让本轮软删对下面的查询可见。
    await session.flush()
    # 清理指向已删除 / 不存在关系的 inverse_code（保留停用目标的引用）。
    active_relations = await rel_repo.list_by_kb(tenant_id, knowledge_base_id)
    existing_codes = {r.code.lower() for r in active_relations}
    for rel in active_relations:
        if rel.inverse_code and rel.inverse_code.lower() not in existing_codes:
            rel.inverse_code = None
            rel.updated_by = user_id
    await session.flush()
    return deleted_relation_codes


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
        if target_type in ("object", "entity"):
            canonical = object_codes.get(value.lower())
            if canonical:
                result.append(canonical)
        elif target_type == "relation":
            canonical = relation_codes.get(value.lower())
            if canonical:
                result.append(canonical)
        else:
            owner, sep, attr = value.partition(".")
            if sep and owner and attr:
                owner_code = object_codes.get(owner.strip().lower())
                if not owner_code:
                    continue
                attr_ref = f"{owner_code}.{attr.strip()}"
                canonical = attribute_codes.get(attr_ref.lower())
                if canonical:
                    result.append(canonical)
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


def _type_compatible(left: str, right: str) -> bool:
    if left == right:
        return True
    return {left, right} <= {"string", "text"}


def _find_cycle_in_edges(edges: dict) -> Optional[list]:
    state: dict = {}
    stack: list = []

    def visit(node):
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, set()):
            if state.get(nxt) == 1:
                if nxt in stack:
                    return stack[stack.index(nxt):]
                return [nxt]
            if nxt not in state and nxt in edges:
                found = visit(nxt)
                if found:
                    return found
        stack.pop()
        state[node] = 2
        return None

    for node in edges:
        if node not in state:
            found = visit(node)
            if found:
                return found
    return None


async def _sanitize_definition_hierarchy(
    session, tenant_id: str, knowledge_base_id: str,
    *, user_id: Optional[str] = None,
) -> None:
    """同步后兜底：清理不合法的父属性引用（悬空、自引用、类型不兼容、环）。"""
    obj_repo = OntologyObjectDefRepository(session)
    attr_repo = OntologyAttributeDefRepository(session)
    objects = await obj_repo.list_by_kb(tenant_id, knowledge_base_id)
    attributes = await attr_repo.list_by_kb(tenant_id, knowledge_base_id)
    obj_by_code = {o.code.lower(): o for o in objects}
    obj_by_id = {o.id: o for o in objects}
    attr_by_ref = {
        f"{obj_by_id[a.object_id].code}.{a.code}".lower(): a
        for a in attributes if a.object_id in obj_by_id
    }

    def canonical_attr_ref(ref: str, fallback_owner: Optional[OntologyObjectDef] = None) -> Optional[str]:
        if not isinstance(ref, str) or "." not in ref:
            return None
        owner_part, attr_part = ref.split(".", 1)
        owner = obj_by_code.get(owner_part.strip().lower()) or fallback_owner
        if owner is None:
            return None
        return f"{owner.code}.{attr_part.strip()}".lower()

    attr_changed = False
    for attr in attributes:
        owner = obj_by_id.get(attr.object_id)
        if owner is None:
            continue
        self_ref = f"{owner.code}.{attr.code}".lower()
        filtered = []
        for raw in attr.parent_attributes or []:
            parent_ref = canonical_attr_ref(str(raw or ""), fallback_owner=None)
            if not parent_ref or parent_ref == self_ref:
                continue
            target_attr = attr_by_ref.get(parent_ref)
            if target_attr is None:
                continue
            if not _type_compatible(attr.data_type or "string", target_attr.data_type or "string"):
                continue
            target_owner = obj_by_id.get(target_attr.object_id)
            if target_owner is None:
                continue
            canonical = f"{target_owner.code}.{target_attr.code}"
            if canonical not in filtered:
                filtered.append(canonical)
        if filtered != list(attr.parent_attributes or []):
            attr.parent_attributes = filtered
            attr.updated_by = user_id
            attr_changed = True

    for _ in range(len(attributes) + 1):
        edges: dict[str, set[str]] = {}
        for attr in attributes:
            owner = obj_by_id.get(attr.object_id)
            if owner is None:
                continue
            node = f"{owner.code}.{attr.code}".lower()
            edges[node] = {
                ref for raw in (attr.parent_attributes or [])
                if (ref := canonical_attr_ref(str(raw or ""), fallback_owner=owner)) in attr_by_ref
            }
        cycle = _find_cycle_in_edges(edges)
        if not cycle:
            break
        victim_attr = attr_by_ref.get(str(cycle[0]))
        if victim_attr is None or not victim_attr.parent_attributes:
            break
        drop_target = str(cycle[1] if len(cycle) > 1 else cycle[0])
        owner = obj_by_id.get(victim_attr.object_id)
        victim_attr.parent_attributes = [
            raw for raw in victim_attr.parent_attributes
            if canonical_attr_ref(str(raw or ""), fallback_owner=owner) != drop_target
        ]
        victim_attr.updated_by = user_id
        attr_changed = True
        logger.warning(
            "定义同步检测到父属性环并移除边 kb=%s %s -> %s",
            knowledge_base_id, cycle[0], drop_target,
        )

    if attr_changed:
        await session.flush()


def _aux_refs(node) -> list[tuple[str, str, str]]:
    refs: list[tuple[str, str, str]] = []

    def walk(value) -> None:
        if isinstance(value, dict):
            kind = str(value.get("kind") or "").strip().lower()
            if kind in ("entity", "relation", "attribute"):
                ref = value.get("ref") or value.get("id") or value.get("name")
                if ref:
                    refs.append((
                        kind, str(ref).strip().lower(),
                        str(value.get("owner") or "").strip().lower(),
                    ))
            for child in value.values():
                if isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    if isinstance(node, dict):
        for key in ("subject", "object", "chain", "facets"):
            if key in node:
                walk(node.get(key))
    elif isinstance(node, (list, tuple)):
        walk(node)
    return refs


def _rule_refs_from_row(rule) -> tuple[set[str], set[str]]:
    type_codes: set[str] = set()
    relation_codes: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, dict):
            kind = str(value.get("kind") or "").strip().lower()
            if kind in ("type", "entity", "entity_type", "class", "is_a"):
                for key in ("cls", "type", "class", "entity_type", "class_code"):
                    raw = value.get(key)
                    if isinstance(raw, str) and raw.strip():
                        # 类型编码本身可能叫 Type/Class，不能与 AST kind 字符串比较。
                        type_codes.add(raw.strip().lower())
                        break
            elif kind in ("rel", "relation", "edge", "object_relation", "predicate"):
                for key in ("p", "relation", "predicate", "relation_code", "rel"):
                    raw = value.get(key)
                    if isinstance(raw, str) and raw.strip():
                        relation_codes.add(raw.strip().lower())
                        break
            for child in value.values():
                if isinstance(child, (dict, list)):
                    walk(child)
        elif isinstance(value, (list, tuple)):
            for child in value:
                walk(child)

    for field in ("premises", "conclusion", "structured_rule"):
        value = getattr(rule, field, None)
        if value:
            walk(value)
    return type_codes, relation_codes


async def _cascade_delete_aux_references(
    session, tenant_id: str, knowledge_base_id: str,
    *, deleted_objects: set[str], deleted_attributes: set[str],
    deleted_relations: set[str],
    user_id: Optional[str] = None,
) -> None:
    """compiled 同步软删对象/属性/关系时，同步清理引用它们的公理与推理规则。"""
    from ..repository.ontology_definition_repository import (
        OntologyDefinitionAuxRepository,
    )

    aux = OntologyDefinitionAuxRepository(session)
    axiom_keys: list[str] = []
    for row in await aux.list_axioms(tenant_id, knowledge_base_id):
        data = {
            "subject": row.subject or {},
            "object": getattr(row, "object_ref", None),
            "chain": row.chain or [],
            "facets": row.facets or [],
        }
        matched = False
        for kind, ref, owner in _aux_refs(data):
            if kind == "entity" and ref in deleted_objects:
                matched = True
            elif kind == "relation" and ref in deleted_relations:
                matched = True
            elif kind == "attribute":
                full = f"{owner}.{ref}" if owner else ref
                if full in deleted_attributes:
                    matched = True
                elif owner and owner in deleted_objects:
                    matched = True
                elif not owner and any(str(a).endswith("." + ref) for a in deleted_attributes):
                    matched = True
            if matched:
                break
        if matched:
            axiom_keys.append(str(row.axiom_key or ""))
    if axiom_keys:
        await aux.soft_delete_axioms(
            tenant_id, knowledge_base_id, axiom_keys, user_id=user_id,
        )

    rule_keys: list[str] = []
    for row in await aux.list_rules(tenant_id, knowledge_base_id):
        type_codes, relation_codes = _rule_refs_from_row(row)
        if (type_codes & deleted_objects) or (relation_codes & deleted_relations):
            rule_keys.append(str(row.rule_key or ""))
    if rule_keys:
        await aux.soft_delete_rules(
            tenant_id, knowledge_base_id, rule_keys, user_id=user_id,
        )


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
    deleted_objects: set[str] = set()
    deleted_attributes: set[str] = set()
    deleted_relations: set[str] = set()
    if "objects" in tables:
        deleted_objects, deleted_attributes = await _sync_objects(
            session, tenant_id, knowledge_base_id,
            list(compiled.get("entity_types") or []),
            delete_missing=delete_missing, user_id=user_id,
        )
    if "relations" in tables:
        deleted_relations = await _sync_relations(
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
    await _sanitize_definition_hierarchy(
        session, tenant_id, knowledge_base_id, user_id=user_id,
    )
    if delete_missing and (deleted_objects or deleted_attributes or deleted_relations):
        await _cascade_delete_aux_references(
            session, tenant_id, knowledge_base_id,
            deleted_objects=deleted_objects,
            deleted_attributes=deleted_attributes,
            deleted_relations=deleted_relations,
            user_id=user_id,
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


def _missing_tables(objects, relations, constraints, compiled=None) -> set[str]:
    missing: set[str] = set()
    if compiled is not None:
        entities = [
            e for e in (compiled.get("entity_types") or []) if isinstance(e, dict)
        ]
        compiled_business = {
            str(e.get("name") or "").strip().lower()
            for e in entities
            if str(e.get("name") or "").strip()
            and str(e.get("name") or "").strip().lower() not in BUILTIN_OBJECT_CODES
        }
        # 只有 compiled 真的带业务实体 / 关系 / 约束时，空表才代表「待同步」；
        # 否则空关系、空约束的 KB 每次读取都会触发无意义的同步与重投影。
        if compiled_business and not any(not bool(o.is_builtin) for o in objects):
            missing.add("objects")
        if compiled.get("relation_types") and not relations:
            missing.add("relations")
        if compiled.get("constraints") and not constraints:
            missing.add("constraints")
        return missing
    # 内置对象会让对象表非空，不能据此判断「已种过」；以是否存在业务对象为准。
    if not any(not bool(o.is_builtin) for o in objects):
        missing.add("objects")
    if not relations:
        missing.add("relations")
    if not constraints:
        missing.add("constraints")
    return missing


async def _definitions_match_compiled(
    session, tenant_id: str, knowledge_base_id: str, compiled_row,
) -> bool:
    """定义表当前投影是否与 compiled 行一致（避免无变化也递增 schema_version）。"""
    from .ontology_compiler import OntologyCompiler, _normalize_compare_schema
    from .ontology_definition_compiler import build_projection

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
    projected = build_projection(
        objects, attributes, relations, constraints, compiler=OntologyCompiler(),
    )
    data = _normalize_compare_schema(compiled_row.to_dict())
    projected = _normalize_compare_schema(projected)
    for key in ("entity_types", "relation_types", "constraints"):
        left = json.dumps(
            projected.get(key) or [], ensure_ascii=False, sort_keys=True, default=str,
        )
        right = json.dumps(
            data.get(key) or [], ensure_ascii=False, sort_keys=True, default=str,
        )
        if left != right:
            return False
    return True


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
        compiled_data = compiled_row.to_dict() if compiled_row is not None else None
        missing = _missing_tables(objects, relations, constraints, compiled_data)

        if compiled_row is not None:
            compiled_names = {
                str(e.get("name") or "").strip().lower()
                for e in (compiled_data.get("entity_types") or [])
                if isinstance(e, dict) and str(e.get("name") or "").strip()
            }
            if missing:
                await _sync_impl(
                    session, tenant_id, knowledge_base_id, compiled_data,
                    tables=missing, delete_missing=False, ensure_builtins=False,
                    acquire_lock=False, user_id=user_id, skip_abstract_check=True,
                )
            stats = await ensure_builtin_objects(
                tenant_id, knowledge_base_id,
                session=session, user_id=user_id, acquire_lock=False,
            )
            fresh_objects = await OntologyObjectDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            fresh_names = {str(o.code or "").strip().lower() for o in fresh_objects}
            needs_check = (
                bool(missing)
                or any(bool(v) for v in (stats or {}).values())
                or fresh_names != compiled_names
            )
            if needs_check and not await _definitions_match_compiled(
                session, tenant_id, knowledge_base_id, compiled_row,
            ):
                from .ontology_definition_compiler import OntologyDefinitionCompiler

                await OntologyDefinitionCompiler().project(
                    session, tenant_id, knowledge_base_id,
                    edited_by=user_id, lock=False,
                    schema_mode=str(getattr(compiled_row, "schema_mode", "") or "manual_edited"),
                )
                await session.commit()
                from .ontology_compiler import OntologyCompiler

                await OntologyCompiler().invalidate_cache(tenant_id, knowledge_base_id)
            else:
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
            stats = await ensure_builtin_objects(
                tenant_id, knowledge_base_id,
                session=session, user_id=user_id, acquire_lock=False,
            )
            if any(bool(v) for v in (stats or {}).values()):
                from .ontology_definition_compiler import OntologyDefinitionCompiler

                await OntologyDefinitionCompiler().project(
                    session, tenant_id, knowledge_base_id,
                    edited_by=user_id, lock=False, schema_mode="template_seeded",
                )
                await session.commit()
                from .ontology_compiler import OntologyCompiler

                await OntologyCompiler().invalidate_cache(tenant_id, knowledge_base_id)
            else:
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
