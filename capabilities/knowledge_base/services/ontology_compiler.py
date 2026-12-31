"""
Ontology compiler and KB-side ontology editor service.
"""
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from jonex_core.common.cache import CacheUtil
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_abstract_schema_repository import (
    OntologyAbstractSchemaRepository,
)
from ..repository.ontology_data_alignment_repository import (
    OntologyDataAlignmentRepository,
)
from ..repository.ontology_schema_repository import OntologySchemaRepository
from .template_schema_provider import ObjectDef, ScenarioDef, TemplateSchemaProvider

logger = logging.getLogger(__name__)

ONTOLOGY_AUTO_COMPILE = os.getenv("ONTOLOGY_AUTO_COMPILE", "true").lower() == "true"
ONTOLOGY_COMPILED_SCHEMA_TTL = int(os.getenv("ONTOLOGY_COMPILED_SCHEMA_TTL", "3600"))
ONTOLOGY_SCHEMA_FALLBACK_PATH = os.getenv(
    "ONTOLOGY_SCHEMA_FALLBACK_PATH",
    "deploy/config/ontology/default.yaml",
)

VALID_ATTR_TYPES = {"string", "text", "number", "integer", "date", "datetime", "enum", "boolean"}
VALID_CARDINALITY = {"one_to_one", "one_to_many", "many_to_one", "many_to_many", "custom"}

CARDINALITY_MAP = {
    "一对多": "one_to_many",
    "多对一": "many_to_one",
    "多对多": "many_to_many",
    "一对一": "one_to_one",
    "自定义": "custom",
    "one_to_many": "one_to_many",
    "many_to_one": "many_to_one",
    "many_to_many": "many_to_many",
    "one_to_one": "one_to_one",
    "custom": "custom",
}

# 定义层约束类型 → legacy v1 YAML 约束类型（Ontology Builder v1 只认右侧词表；
# 不映射的话 required/unique/cardinality 会在同步时被 OB 静默丢弃）。
_LEGACY_YAML_CONSTRAINT_TYPE_MAP = {
    "required": "required_attribute",
    "unique": "unique_attribute",
    "cardinality": "relation_cardinality",
}


def _ds_slot(data_source_id: Optional[str]) -> str:
    """缓存键里的数据源槽位。

    知识库级（None）用固定占位符而不是省略——否则 `{tenant}:{kb}` 会和
    「某数据源」的键前缀撞上，两类 schema 互相覆盖。
    """
    return data_source_id or "-"


def _compiled_key(tenant_id: str, knowledge_base_id: str, data_source_id: Optional[str] = None) -> str:
    return f"ontology:compiled:{tenant_id}:{knowledge_base_id}:{_ds_slot(data_source_id)}"


def _hash_key(tenant_id: str, knowledge_base_id: str, data_source_id: Optional[str] = None) -> str:
    return f"ontology:compiled:hash:{tenant_id}:{knowledge_base_id}:{_ds_slot(data_source_id)}"


def _normalize_compare_schema(data: dict) -> dict:
    """比较显示/重投影差异前补齐定义投影会输出的默认字段，避免无意义重投影。"""
    if not isinstance(data, dict):
        return data
    normalized = dict(data)
    entities = []
    for item in data.get("entity_types") or []:
        if not isinstance(item, dict):
            entities.append(item)
            continue
        copy = dict(item)
        copy.setdefault("aliases", [])
        copy.setdefault("requirement", "")
        copy.setdefault("extraction_skills", None)
        attrs = []
        for attr in copy.get("attributes") or []:
            if not isinstance(attr, dict):
                attrs.append(attr)
                continue
            attr_copy = dict(attr)
            attr_copy.setdefault("parent_attributes", [])
            attrs.append(attr_copy)
        copy["attributes"] = attrs
        entities.append(copy)
    normalized["entity_types"] = entities
    relations = []
    for item in data.get("relation_types") or []:
        if not isinstance(item, dict):
            relations.append(item)
            continue
        copy = dict(item)
        copy.setdefault("aliases", [])
        copy.setdefault("inverse_of", None)
        relations.append(copy)
    normalized["relation_types"] = relations
    return normalized


def abstract_to_compiled_types(schema: dict) -> tuple[list[dict], list[dict]]:
    """v2 抽象 schema → compiled 形状的 (entity_types, relation_types)。

    - 实体带扩展字段 `sources`（**仅 included** 落点）与编译形状属性
      （`primary_key` → `is_primary_key`）；
    - 关系带扩展字段 `backings`（原样，含 join 键与 origin）；
    - 这里**不做**标脏、不读库：纯映射，供投影与测试共用。
    """
    entity_types: list[dict] = []
    for e in (schema or {}).get("entities") or []:
        if not isinstance(e, dict) or not e.get("name"):
            continue
        entity: dict = {
            "name": e["name"],
            "description": e.get("description") or "",
            "aliases": list(e.get("aliases") or []),
            "attributes": [
                _mark_manual_semantics({
                    "name": a.get("name"),
                    "type": a.get("type") or "string",
                    "required": bool(a.get("required")),
                    "is_primary_key": bool(a.get("primary_key")),
                    **({"display_name": a["display_name"]} if a.get("display_name") else {}),
                    **({"description": a["description"]} if a.get("description") else {}),
                    **({"enum_values": list(a["enum_values"])} if a.get("enum_values") else {}),
                    **({"role": str(a["role"]).strip()[:32]} if a.get("role") else {}),
                    **({"unit": str(a["unit"]).strip()[:64]} if a.get("unit") else {}),
                    **({"grain": str(a["grain"]).strip()[:64]} if a.get("grain") else {}),
                    **({"values": _dedupe_strings(a["values"])[:50]}
                       if a.get("values") else {}),
                })
                for a in e.get("attributes") or []
                if isinstance(a, dict) and a.get("name")
            ],
            "sources": [
                {"data_source_id": s.get("data_source_id"), "entity_name": s.get("entity_name")}
                for s in e.get("sources") or []
                if isinstance(s, dict) and s.get("included") is not False
            ],
        }
        if e.get("display_name"):
            entity["display_name"] = e["display_name"]
        # T3：状态词表透传（含 deprecated），供读时展开过滤/展示。
        if e.get("status"):
            entity["status"] = _normalize_editor_status(e.get("status"))
        entity_types.append(entity)

    relation_types: list[dict] = []
    for r in (schema or {}).get("relations") or []:
        if not isinstance(r, dict) or not r.get("name"):
            continue
        relation: dict = {
            "name": r["name"],
            "source": r.get("source"),
            "target": r.get("target"),
            "description": r.get("description") or "",
            "backings": [dict(b) for b in r.get("backings") or [] if isinstance(b, dict)],
        }
        if r.get("cardinality"):
            relation["cardinality"] = r["cardinality"]
        # T3：关系状态同样透传，避免 deprecated 关系继续参与抽取/检索。
        if r.get("status"):
            relation["status"] = _normalize_editor_status(r.get("status"))
        relation_types.append(relation)
    return entity_types, relation_types


def _type_compatible(left: str, right: str) -> bool:
    if left == right:
        return True
    return {left, right} <= {"string", "text"}


def _cycle_exists(edges: dict) -> bool:
    state: dict = {}

    def visit(node) -> bool:
        state[node] = 1
        for nxt in edges.get(node, set()):
            if state.get(nxt) == 1:
                return True
            if nxt not in state and nxt in edges and visit(nxt):
                return True
        state[node] = 2
        return False

    return any(node not in state and visit(node) for node in edges)


def _validate_compiled_hierarchy(
    entity_types: list[dict],
    external_entities: Optional[list[dict]] = None,
) -> list[str]:
    """校验父属性引用、类型兼容与环（与定义层写接口同口径）。

    `external_entities` 用于数据源级 compiled schema：允许父属性引用
    KB 级或其他数据源里已有的对象；外部引用按运行期 SchemaContext 口径支持
    别名/大小写不敏感/属性物理名。环检测只从本次提交的节点出发，避免与本次
    保存无关的历史外部环阻断保存。
    """
    errors: list[str] = []

    local_entities: dict[str, dict] = {}
    for item in entity_types or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            local_entities[name.lower()] = item

    entities: dict[str, dict] = {}
    for item in external_entities or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if name:
            entities[name.lower()] = item
    # 本份定义覆盖同名外部对象，校验里以本份为准。
    entities.update(local_entities)

    allow_alias = external_entities is not None
    alias_owners: dict[str, set[str]] = {}
    attr_lookup: dict[tuple[str, str], tuple[str, str, dict]] = {}
    attr_physical: dict[tuple[str, str], set[str]] = {}
    for lower, entity in entities.items():
        if allow_alias:
            for alias in entity.get("aliases") or []:
                alias_key = str(alias or "").strip().lower()
                if alias_key and alias_key != lower and alias_key not in entities:
                    alias_owners.setdefault(alias_key, set()).add(lower)
        for attr in entity.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            attr_name = str(attr.get("name") or "").strip()
            if not attr_name:
                continue
            attr_low = attr_name.lower()
            attr_lookup[(lower, attr_low)] = (
                str(entity.get("name") or ""), attr_name, attr,
            )
            if allow_alias:
                physical = str(attr.get("physical_name") or "").strip().lower()
                if physical and physical != attr_low:
                    attr_physical.setdefault((lower, physical), set()).add(attr_low)

    entity_alias = {
        alias: next(iter(owners))
        for alias, owners in alias_owners.items()
        if len(owners) == 1
    }

    def resolve_entity(ref) -> Optional[str]:
        raw = str(ref or "").strip()
        if not raw:
            return None
        key = raw.lower()
        if key in entities:
            return key
        return entity_alias.get(key) if allow_alias else None

    def resolve_attr(owner_key: str, attr_ref) -> Optional[tuple[str, tuple[str, str, dict]]]:
        key = str(attr_ref or "").strip().lower()
        if not key:
            return None
        found = attr_lookup.get((owner_key, key))
        if found is not None:
            return key, found
        candidates = attr_physical.get((owner_key, key)) if allow_alias else None
        if candidates and len(candidates) == 1:
            resolved_low = next(iter(candidates))
            return resolved_low, attr_lookup[(owner_key, resolved_low)]
        return None

    for lower, entity in local_entities.items():
        text = str(entity.get("name") or "")
        for attr in entity.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            attr_name = str(attr.get("name") or "").strip()
            if not attr_name:
                continue
            attr_low = attr_name.lower()
            self_ref = f"{lower}.{attr_low}"
            parent_refs = [
                str(r).strip() for r in (attr.get("parent_attributes") or [])
                if str(r or "").strip()
            ]
            for ref in parent_refs:
                if "." not in ref:
                    errors.append(f"父属性引用格式不合法: {ref}")
                    continue
                owner_part, attr_part = ref.split(".", 1)
                owner_key = resolve_entity(owner_part)
                if owner_key is None:
                    errors.append(f"父属性引用的对象不存在: {ref}")
                    continue
                resolved_attr = resolve_attr(owner_key, attr_part)
                if resolved_attr is None:
                    errors.append(f"父属性不存在: {ref}")
                    continue
                target_attr_low, (_, _, target_attr) = resolved_attr
                target_key = f"{owner_key}.{target_attr_low}"
                if target_key == self_ref:
                    errors.append(f"属性 {text}.{attr_name} 不能把自己设为父属性")
                    continue
                left_type = str(attr.get("type") or "string").strip().lower()
                right_type = str(target_attr.get("type") or "string").strip().lower()
                if not _type_compatible(left_type, right_type):
                    errors.append(f"父属性类型不兼容: {text}.{attr_name} -> {ref}")

    # 属性环检测：本份与外部父链一起建图，但从本份节点出发查环。
    attr_edges: dict[str, set[str]] = {}
    local_attr_nodes: set[str] = set()
    for entity_lower, entity in entities.items():
        for attr in entity.get("attributes") or []:
            if not isinstance(attr, dict):
                continue
            attr_name = str(attr.get("name") or "").strip()
            if not attr_name:
                continue
            attr_low = attr_name.lower()
            node = f"{entity_lower}.{attr_low}"
            if entity_lower in local_entities:
                local_attr_nodes.add(node)
            targets: set[str] = set()
            for ref in attr.get("parent_attributes") or []:
                if not isinstance(ref, str) or "." not in ref:
                    continue
                owner_part, attr_part = ref.split(".", 1)
                owner_key = resolve_entity(owner_part)
                if owner_key is None:
                    continue
                resolved_attr = resolve_attr(owner_key, attr_part)
                if resolved_attr is None:
                    continue
                targets.add(f"{owner_key}.{resolved_attr[0]}")
            attr_edges[node] = targets

    def has_cycle_from_roots(edges: dict[str, set[str]], roots: set[str]) -> bool:
        state: dict[str, int] = {}

        def visit(node: str) -> bool:
            state[node] = 1
            for nxt in edges.get(node, ()):
                status = state.get(nxt, 0)
                if status == 1:
                    return True
                if status == 0 and nxt in edges and visit(nxt):
                    return True
            state[node] = 2
            return False

        return any(
            root in edges and state.get(root, 0) == 0 and visit(root)
            for root in roots
        )

    if has_cycle_from_roots(attr_edges, local_attr_nodes):
        errors.append("属性父属性设置形成环")
    return errors


def _validate_compiled_constraints(constraints: list[dict]) -> list[str]:
    """校验 compiled 约束的 constraint_type 与 target_type / 目标数量组合。

    与定义层 `_validate_constraint_combination` 共用同一规则，YAML 预览和正式导入
    都提前拦截，避免落库后在定义页无法编辑。
    """
    if not constraints:
        return []
    from .ontology_definition_compiler import (
        normalize_constraint_target_type,
        normalize_constraint_type,
    )
    from .ontology_definition_service import _validate_constraint_combination

    errors: list[str] = []
    for idx, item in enumerate(constraints, start=1):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or f"constraints[{idx}]")
        raw_type = item.get("constraint_type") or item.get("type") or ""
        constraint_type = (
            normalize_constraint_type(raw_type) or str(raw_type).strip()
        )
        raw_target_type = item.get("target_type") or ""
        target_type = (
            normalize_constraint_target_type(raw_target_type)
            or str(raw_target_type).strip().lower()
        )
        targets: list[str] = []
        for raw in [item.get("target_code"), *(item.get("target_codes") or [])]:
            value = str(raw or "").strip()
            if value and value not in targets:
                targets.append(value)
        expression = str(item.get("expression") or "").strip()
        try:
            _validate_constraint_combination(
                name, target_type, targets, constraint_type, expression,
            )
        except InvalidParameterError as exc:
            errors.append(exc.message)
    return errors


def merge_schema_parts(parts: list[dict], tenant_id: str, knowledge_base_id: str) -> dict:
    """把若干「schema 形状 dict」（抽象投影在前 + 各 ds 行）合并成一份视图。

    合并规则与 `get_merged_schema` 原实现一致（按 name 去重、先到先得、
    disambiguation 取第一份非空），本条只是把「行列表」换成「dict 列表」以便
    投影与 ds 行同路装配、纯函数可测。
    """
    merged: dict = {
        "tenant_id": tenant_id,
        "knowledge_base_id": knowledge_base_id,
        "data_source_id": None,
        "schema_version": max((int(p.get("schema_version") or 1) for p in parts), default=1),
        "source_type": "merged",
        "entity_types": [],
        "relation_types": [],
        "constraints": [],
        "disambiguation": None,
        "sources": [
            {"data_source_id": p.get("data_source_id"), "schema_version": p.get("schema_version")}
            for p in parts
        ],
    }
    seen: dict[str, set] = {"entity_types": set(), "relation_types": set(), "constraints": set()}
    for part in parts:
        for key in ("entity_types", "relation_types", "constraints"):
            for item in part.get(key) or []:
                name = (item or {}).get("name")
                if name and name in seen[key]:
                    continue
                if name:
                    seen[key].add(name)
                merged[key].append(item)
        if merged["disambiguation"] is None and part.get("disambiguation"):
            merged["disambiguation"] = part["disambiguation"]
    if merged["disambiguation"] is None:
        merged["disambiguation"] = {"case_insensitive": True, "alias_merge": True}
    return merged


def _normalize_cardinality(raw: str) -> str:
    return CARDINALITY_MAP.get((raw or "").strip(), "custom")


def _normalize_editor_status(raw: Optional[str]) -> str:
    """条目状态词表：active / inactive / deprecated。

    - `deprecated` 是 P3-A 引入的新状态（T3），不能再被吞成 active；
    - `inactive/disabled/draft/off` 维持原有语义，归为 inactive；
    - 未知/空值仍回落 active（存量数据兼容）。
    """
    value = (raw or "").strip().lower()
    if value == "deprecated":
        return "deprecated"
    if value == "proposed":
        return "proposed"
    if value in {"inactive", "disabled", "draft", "off"}:
        return "inactive"
    return "active"


def _dedupe_strings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        value = (item or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result



def _strip_derived_entity_types(entity_types: list[dict]) -> list[dict]:
    """剥离读时展开的派生字段（T5）：super_types / inherited_from / super_attributes。"""
    out: list[dict] = []
    for item in entity_types or []:
        if not isinstance(item, dict):
            continue
        entity = {k: v for k, v in item.items() if k != "super_types"}
        entity["attributes"] = [
            {k: v for k, v in attr.items()
             if k not in {"inherited_from", "super_attributes"}}
            for attr in (item.get("attributes") or [])
            if isinstance(attr, dict) and not attr.get("inherited_from")
        ]
        out.append(entity)
    return out


def _strip_derived_relation_types(relation_types: list[dict]) -> list[dict]:
    return [
        {k: v for k, v in item.items()
         if k not in {"derived_source_types", "derived_target_types"}}
        for item in relation_types or []
        if isinstance(item, dict)
    ]


def _strip_derived_constraints(constraints: list[dict]) -> list[dict]:
    return [
        item for item in constraints or []
        if isinstance(item, dict) and not item.get("inherited_from")
    ]


def _mark_manual_semantics(attr: dict) -> dict:
    """把**没有来源**的语义字段标成 `manual`（人工编辑/抽象 schema 落点）。

    N1-5：来源决定冲突时谁赢；这里只补「确实是人给的」那部分，已有
    `semantic_sources` 的字段原样保留（不把 derived 升级成 manual）。
    """
    # 延迟导入：`nl2sql` 包会经 service → evolution.schema_io 反向 import 本模块。
    from .nl2sql import semantics

    out = dict(attr)
    sources = out.get("semantic_sources") or {}
    for field in semantics.FIELDS:
        if sources.get(field):
            continue
        if out.get(field) in (None, "", []):
            continue
        out = semantics.merge_contribution(out, field, out[field], "manual")
    return out

def resolve_freshness(
    stored,
    schema: Optional[dict],
    expected_hash: Optional[str] = None,
) -> str:
    """KB 级行新鲜度（纯函数，读时计算）。

    - 有存储行：manual_edited 优先，其次显式 outdated，再其次 **来源 hash 比对**
      （`expected_hash` 非空且与 `stored.source_hash` 不等 → outdated），
      否则 seeded；
    - 无存储行：抽象投影 → abstract_projection；否则有可用 schema → seeded；
      两者都没有 → missing。

    `expected_hash` 是当前模板场景的 `structure_hash`（YAML 兜底没有可比对象，
    调用方传 None ⇒ 保持 seeded）。比较口径只有这一处定义：状态页与跨模态对齐
    必须共用，否则同一个 KB 会按读取入口给出两种新鲜度。
    """
    if stored is not None:
        if (getattr(stored, "schema_mode", None) or "") == "manual_edited":
            return "manual_edited"
        if (getattr(stored, "sync_status", None) or "") == "outdated":
            return "outdated"
        if expected_hash and (getattr(stored, "source_hash", None) != expected_hash):
            return "outdated"
        return "seeded"
    if schema is None:
        return "missing"
    if (schema.get("source_type") or "") == "abstract":
        return "abstract_projection"
    return "seeded"


def stored_entity_type_names(stored) -> list[str]:
    """存储的 KB 级行上的实体名（统一口径，Task 3 复用）。

    **只认行对象自带的 `entity_types`**：抽象投影 / YAML 兜底 / 无行
    都没有「存储的 KB 级行实体名集合」，返回空列表。
    """
    names: list[str] = []
    for entity in getattr(stored, "entity_types", None) or []:
        if isinstance(entity, dict):
            name = str(entity.get("name") or "").strip()
            if name:
                names.append(name)
    return names


def diff_entity_types(current: list[dict], candidate: list[dict]) -> dict:
    """实体类型差异：优先按 `source_object_id` 识别 rename，其余按名字。"""
    cur = [e for e in current or [] if isinstance(e, dict)]
    cand = [e for e in candidate or [] if isinstance(e, dict)]
    cur_by_name = {str(e.get("name") or "").strip(): e for e in cur
                   if str(e.get("name") or "").strip()}
    cand_by_name = {str(e.get("name") or "").strip(): e for e in cand
                    if str(e.get("name") or "").strip()}
    cur_by_obj = {str(e.get("source_object_id") or "").strip(): e for e in cur
                  if str(e.get("source_object_id") or "").strip()}
    renamed: list[dict] = []
    consumed_cur: set[str] = set()
    consumed_cand: set[str] = set()
    for name, entity in cand_by_name.items():
        obj = str(entity.get("source_object_id") or "").strip()
        old = cur_by_obj.get(obj) if obj else None
        old_name = str(old.get("name") or "").strip() if old else ""
        # 同一旧实体（重复 source_object_id）只产出一次 rename：后出现的新名
        # 不能再认领它（否则 `from` 重复、新名还会误入 added）。
        if (
            old_name
            and old_name != name
            and old_name not in cand_by_name
            and old_name not in consumed_cur
        ):
            renamed.append({"from": old_name, "to": name})
            consumed_cur.add(old_name)
            consumed_cand.add(name)
    return {
        "added": sorted(n for n in cand_by_name
                        if n not in cur_by_name and n not in consumed_cand),
        "removed": sorted(n for n in cur_by_name
                          if n not in cand_by_name and n not in consumed_cur),
        "renamed": renamed,
    }


def _filter_mirror_constraints(
    constraints, entity_types: list[dict], relation_types: list[dict],
) -> list[dict]:
    """镜像回写时保留的约束：只留目标仍存在的。

    抽象 schema 不建模 constraints，镜像源的约束来自**原 KB 级行**。实体/关系
    被抽象层改名或删除后，原约束会指空；`save_compiled_schema` 的
    `_normalize_constraints` 会因此拒绝整次写入。这里先过滤，写回只丢失效约束。
    """
    attrs = {
        str(e.get("name")): {
            str(a.get("name")) for a in (e.get("attributes") or [])
            if isinstance(a, dict) and a.get("name")
        }
        for e in entity_types if isinstance(e, dict) and e.get("name")
    }
    relations = {str(r.get("name")) for r in relation_types if isinstance(r, dict) and r.get("name")}
    kept: list[dict] = []
    for constraint in constraints or []:
        if not isinstance(constraint, dict):
            continue
        kind = constraint.get("type")
        if kind == "relation_cardinality":
            if str(constraint.get("relation") or "") in relations:
                kept.append(constraint)
        elif kind in ("required_attribute", "unique_attribute", "value_range"):
            entity = str(constraint.get("entity") or "")
            if entity in attrs and str(constraint.get("attribute") or "") in attrs[entity]:
                kept.append(constraint)
        else:
            # 未知类型交给 save 的 _normalize_constraints 判（保持原口径）。
            kept.append(constraint)
    return kept


async def _freeze_extraction_targets(tenant_id: str, knowledge_base_id: str, entities: list[dict]) -> int:
    """保存 compiled schema 时固化抽取工具的不可变身份（统一工具注册表 §5.2）。

    没有 target 的 `catalog:<name>` 声明 → 经 Sidecar 按名字找目录工具 → 确保存在 kb_tool_ref（幂等）
    → 写入 {provider, tool_id, reference_id}。解析不到或 Sidecar 不可用时保持原样（兼容期），
    运行期仍可按名字解析（记 compat_read）。返回写入条数。
    """
    pending: list[tuple[dict, str]] = []
    for et in entities or []:
        if not isinstance(et, dict):
            continue
        skills = et.get("extraction_skills")
        if not isinstance(skills, dict):
            continue
        for group in ("refine", "constrain"):
            for item in skills.get(group) or []:
                if not isinstance(item, dict):
                    continue
                skill = str(item.get("skill") or "")
                if not skill.startswith("catalog:"):
                    continue
                if isinstance(item.get("target"), dict) and item["target"].get("tool_id"):
                    continue
                pending.append((item, skill[len("catalog:"):]))
    if not pending:
        return 0
    from . import bd_tool_client  # noqa: PLC0415
    from .kb_tool_ref_service import KbToolRefService  # noqa: PLC0415

    refs = KbToolRefService()
    written = 0
    for item, tool_name in pending:
        try:
            found = await bd_tool_client.find_catalog_tool_by_name(tenant_id, tool_name)
            if not found:
                continue
            existing = (await refs.list(tenant_id, knowledge_base_id)).get("items") or []
            ref = next((r for r in existing if r.get("tool_id") == found["tool_id"]), None)
            if ref is None:
                ref = await refs.create(tenant_id, {
                    "knowledge_base_id": knowledge_base_id, "tool_id": found["tool_id"],
                }, user_id="compiled-schema")
            item["target"] = {
                "provider": "business_domain",
                "tool_id": found["tool_id"],
                "reference_id": ref["id"],
            }
            written += 1
        except Exception:  # noqa: BLE001 — 解析不到按兼容期处理，不阻断保存
            continue
    return written

class OntologyCompiler:
    """Compile template schema to KB snapshots and manage KB-side edits."""

    async def bind_template(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        template_domain_id: Optional[str] = None,
        template_scenario_id: Optional[str] = None,
        source_type: str = "business_template",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            binding = await repo.upsert_binding(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                template_domain_id=template_domain_id,
                template_scenario_id=template_scenario_id,
                source_type=source_type,
            )
            await session.commit()

        if ONTOLOGY_AUTO_COMPILE:
            try:
                await self.compile_for_knowledge_base(tenant_id, knowledge_base_id, force=True)
            except Exception as e:
                logger.warning("Auto-compile failed after binding: %s", e)

        return binding.to_dict()

    async def compile_for_knowledge_base(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        force: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            binding = await repo.get_binding(tenant_id, knowledge_base_id)

            if binding and binding.template_scenario_id:
                provider = TemplateSchemaProvider(session)
                scenario = await provider.load_scenario(tenant_id, binding.template_scenario_id)
                if scenario is None:
                    raise ResourceNotFoundError(
                        message=translate("err.template.scenario_not_available", params={"scenario_id": binding.template_scenario_id}, fallback=f"模板场景不存在或不可用: {binding.template_scenario_id}")  ,  # 原消息
                    )
                compiled = self._compile_from_scenario(scenario, source_type=binding.source_type or "business_template")
            else:
                compiled = await self._compile_from_yaml_fallback()
                compiled["template_domain_id"] = None
                compiled["template_scenario_id"] = None
                compiled["source_type"] = "yaml_default"

            compiled["tenant_id"] = tenant_id
            compiled["knowledge_base_id"] = knowledge_base_id

            # [jonex] P2-H：force=False 且来源 hash 未变（且非人工编辑）→ 短路复用，
            # 不 bump schema_version、不覆盖快照，返回 unchanged=True。
            if not force:
                existing = await repo.get_compiled_schema(tenant_id, knowledge_base_id)
                if (
                    existing is not None
                    and existing.schema_mode != "manual_edited"
                    and existing.source_hash
                    and existing.source_hash == compiled.get("source_hash")
                ):
                    result = existing.to_dict()
                    result["unchanged"] = True
                    await self._set_cache(tenant_id, knowledge_base_id, existing.to_dict())
                    return result

            hierarchy_errors = _validate_compiled_hierarchy(
                list(compiled.get("entity_types") or []),
            )
            if hierarchy_errors:
                raise InvalidParameterError(
                    message=f"本体层级定义不合法: {hierarchy_errors[0]}",
                    details={"errors": hierarchy_errors},
                )
            cs = await repo.upsert_compiled_schema(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                template_domain_id=compiled.get("template_domain_id"),
                template_scenario_id=compiled.get("template_scenario_id"),
                source_type=compiled["source_type"],
                source_version=compiled.get("source_version", 1),
                source_hash=compiled.get("source_hash"),
                entity_types=compiled["entity_types"],
                relation_types=compiled["relation_types"],
                constraints=compiled.get("constraints", []),
                disambiguation=compiled.get("disambiguation", {}),
                prompt_schema=compiled["prompt_schema"],
                schema_mode="template_seeded",
                sync_status="synced",
            )
            await session.commit()

        await self._set_cache(tenant_id, knowledge_base_id, cs.to_dict())
        await self._invalidate_extraction_cache(tenant_id, knowledge_base_id)
        # 模板 / YAML 路径写入后同步定义表（内部调用，不反向触发投影）。
        synced_compiled = await self._sync_definitions_best_effort(
            tenant_id, knowledge_base_id, cs.to_dict(), edited_by=None,
        )
        return synced_compiled or cs.to_dict()

    async def _sync_definitions_best_effort(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        compiled: dict,
        *,
        edited_by: Optional[str] = None,
    ) -> Optional[dict]:
        """把 compiled 写入结果同步到定义表；若定义层合并保留了内置对象 / extras
        而 compiled 行缺失（如模板不含 Skill/Action），重新投影一次保证运行态一致。

        - 抽象 schema 接管时同步会返回 skipped：此时必须跳过重投影，不能拿旧定义表
          覆盖刚落库的 compiled 行；
        - 定义层校验/逆关系冲突属于需暴露的数据错误，向上抛出而不是吞掉；
        - 其它同步失败只告警，不回滚已提交 schema；返回更新后的 compiled（未更新返回 None）。
        """
        try:
            from .ontology_definition_seed import sync_from_compiled_schema

            sync_result = await sync_from_compiled_schema(
                tenant_id, knowledge_base_id, compiled,
                user_id=edited_by, delete_missing=True,
            )
        except (InvalidParameterError, ResourceConflictError):
            logger.error(
                "compiled schema 同步定义表校验失败 kb=%s", knowledge_base_id,
                exc_info=True,
            )
            raise
        except Exception as exc:  # noqa: BLE001 — 定义同步失败不阻断既有编译链路
            logger.warning(
                "compiled schema 同步定义表失败 kb=%s: %s",
                knowledge_base_id, exc,
            )
            return None

        if isinstance(sync_result, dict) and sync_result.get("skipped"):
            logger.info(
                "compiled schema 同步定义表已跳过 kb=%s reason=%s",
                knowledge_base_id, sync_result.get("skipped"),
            )
            return None

        try:
            return await self._reproject_if_definitions_diverged(
                tenant_id, knowledge_base_id, compiled, edited_by=edited_by,
            )
        except (InvalidParameterError, ResourceConflictError):
            logger.error(
                "定义同步后重投影存在冲突 kb=%s", knowledge_base_id,
                exc_info=True,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "定义同步后重投影失败 kb=%s: %s",
                knowledge_base_id, exc,
            )
            return None

    async def _reproject_if_definitions_diverged(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        compiled: dict,
        *,
        edited_by: Optional[str] = None,
    ) -> Optional[dict]:
        """定义表（同步合并后）与 compiled 内容不一致时重投影回 compiled 行。"""
        import json as _json

        from ..repository.ontology_definition_repository import (
            OntologyAttributeDefRepository,
            OntologyConstraintDefRepository,
            OntologyObjectDefRepository,
            OntologyRelationDefRepository,
        )
        from .ontology_definition_compiler import (
            OntologyDefinitionCompiler, build_projection,
        )

        async with get_db_session() as session:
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
            objects, attributes, relations, constraints, compiler=self,
        )

        def _sig(data: dict) -> str:
            normalized = _normalize_compare_schema(data)
            return _json.dumps({
                "entity_types": normalized.get("entity_types") or [],
                "relation_types": normalized.get("relation_types") or [],
                "constraints": normalized.get("constraints") or [],
            }, ensure_ascii=False, sort_keys=True, default=str)

        if _sig(projected) == _sig(compiled):
            return None
        async with get_db_session() as session:
            result = await OntologyDefinitionCompiler(self).project(
                session, tenant_id, knowledge_base_id,
                edited_by=edited_by, lock=True,
                schema_mode=str(compiled.get("schema_mode") or "manual_edited"),
            )
            await session.commit()
        await self.invalidate_cache(tenant_id, knowledge_base_id)
        logger.info(
            "定义同步后 compiled 不一致，已按定义表重投影 kb=%s v=%s",
            knowledge_base_id, (result or {}).get("schema_version"),
        )
        return result

    async def recompile_for_knowledge_base(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        force: bool = False,
        apply_to_documents: bool = False,
    ) -> dict:
        """[jonex] P2-H：从模板/yaml 重新编译 compiled schema（生产链路入口）。

        - 遇 `schema_mode == manual_edited` → 409（ResourceConflictError），提示改用 reseed；
          即 recompile 永不覆盖人工编辑，丢弃人工编辑的唯一入口是 reseed。
        - `force=True` 仅对非人工编辑跳过 source_hash 短路、无条件重生成并覆盖快照。
        - `apply_to_documents=True` 时，编译成功后顺带把该 KB 文档置 PENDING（对账被动重抽）。

        返回分步契约：{schema_saved, schema_version, unchanged, documents_matched,
        documents_queued, apply_error?}。编译与批量重置任一失败独立报告。
        """
        tenant_id = require_tenant(tenant_id)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            current = await repo.get_compiled_schema(tenant_id, knowledge_base_id)

        if current is not None and current.schema_mode == "manual_edited":
            raise ResourceConflictError(
                message=translate("err.ontology.manual_schema_no_recompile", fallback="该知识库 schema 为人工编辑，recompile 不会覆盖；如需从模板重置请使用 reseed")  ,  # 原消息
                details={"knowledge_base_id": knowledge_base_id, "schema_mode": "manual_edited"},
            )

        compiled = await self.compile_for_knowledge_base(tenant_id, knowledge_base_id, force=force)
        schema_version = compiled.get("schema_version")

        result = {
            "schema_saved": True,
            "schema_version": schema_version,
            "unchanged": bool(compiled.get("unchanged", False)),
            "documents_matched": 0,
            "documents_queued": 0,
        }

        if apply_to_documents:
            try:
                from ..repository import KnowledgeDocumentRepository

                async with get_db_session() as session:
                    doc_repo = KnowledgeDocumentRepository(session)
                    stats = await doc_repo.reset_ontology_for_kb(
                        tenant_id, knowledge_base_id,
                        target_schema_version=schema_version,
                    )
                    await session.commit()
                result["documents_matched"] = stats.get("matched", 0)
                result["documents_queued"] = stats.get("reset", 0)
            except Exception as e:
                logger.warning(
                    "recompile apply_to_documents failed kb=%s: %s", knowledge_base_id, e,
                )
                result["apply_error"] = str(e)[:500]

        return result

    async def get_compiled_schema(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: Optional[str] = None,
        auto_compile: bool = True,
    ) -> Optional[dict]:
        """取一份编译 schema（KB 级读取在返回前做读时展开，T5）。"""
        schema = await self._get_compiled_schema_raw(
            tenant_id, knowledge_base_id, data_source_id, auto_compile,
        )
        if not schema or data_source_id is not None:
            # 数据源级那份是源映射，不是 KB 本体，不做层级展开。
            return schema
        return await self._expand_schema(
            tenant_id, knowledge_base_id, schema, auto_compile=auto_compile,
        )

    async def _get_compiled_schema_raw(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: Optional[str] = None,
        auto_compile: bool = True,
    ) -> Optional[dict]:
        """取一份编译 schema（未展开的声明视图）。

        `data_source_id=None` → **知识库级**（与改造前完全一致，既有调用方零改动）；
        给了 id → 该数据源自己的那份。
        """
        tenant_id = require_tenant(tenant_id)

        # active 抽象 schema 存在 → 知识库级就是它的投影。放在缓存之前是有意的：
        # 遗留行写进缓存的旧值不该盖过已生效的抽象内容（投影本身不缓存）。
        if data_source_id is None:
            projected = await self._abstract_projection(tenant_id, knowledge_base_id)
            if projected is not None:
                return projected

        cached = await self._get_cache(tenant_id, knowledge_base_id, data_source_id)
        if cached is not None:
            return cached

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            schema = await repo.get_compiled_schema(tenant_id, knowledge_base_id, data_source_id)
            if schema is not None:
                result = schema.to_dict()
                await self._set_cache(tenant_id, knowledge_base_id, result, data_source_id)
                return result

        # 兜底路径（自动编译 / YAML 默认）产出的是知识库级语义，
        # 只对「要知识库级」的调用返回；否则会把 KB 级那份错当成数据源的
        if data_source_id is not None:
            return None

        if auto_compile and ONTOLOGY_AUTO_COMPILE:
            try:
                return await self.compile_for_knowledge_base(tenant_id, knowledge_base_id)
            except Exception as e:
                logger.warning("Auto-compile failed for %s/%s: %s", tenant_id, knowledge_base_id, e)

        try:
            return await self._compile_from_yaml_fallback()
        except Exception as e:
            logger.error(
                "Compiled schema unavailable for %s/%s: %s",
                tenant_id,
                knowledge_base_id,
                e,
            )
            return None

    async def _expand_schema(
        self, tenant_id: str, knowledge_base_id: str, schema: dict,
        *, auto_compile: bool = True,
    ) -> dict:
        """T5：读时展开（属性/约束继承、端点扩展、过滤 deprecated）。"""
        from .ontology_reasoning.context import resolve_reasoning_context
        from .ontology_reasoning.expand_schema import expand_compiled_schema
        from .ontology_reasoning.view import build_reasoning_view

        ctx = await resolve_reasoning_context(
            tenant_id, knowledge_base_id, auto_compile=auto_compile,
        )
        expanded = expand_compiled_schema(schema, build_reasoning_view(ctx))
        if isinstance(expanded, dict):
            # 落库的 prompt_schema 是保存时预计算的旧值；读时用展开结果重算，
            # 抽取链路（document_service 直接传 schema）才能看到继承属性和子类端点。
            expanded["prompt_schema"] = self.build_extraction_prompt_schema(expanded)
        return expanded

    def build_extraction_prompt_schema(self, schema: dict) -> dict:
        """抽取入口专用：用展开后的实体/关系重新生成 prompt_schema。

        关系端点在 prompt_schema 里直接写 `derived_source_types / derived_target_types`，
        让 `_post_validate` 接受子类端点；存储里的声明字段不变。
        """
        relations: list[dict] = []
        for relation in schema.get("relation_types") or []:
            item = dict(relation)
            if item.get("derived_source_types"):
                item["source_types"] = list(item["derived_source_types"])
            if item.get("derived_target_types"):
                item["target_types"] = list(item["derived_target_types"])
            relations.append(item)
        return self._build_prompt_schema(
            schema.get("entity_types") or [], relations,
            schema.get("constraints") or [],
        )

    async def _expected_source_hash(
        self, session, tenant_id: str, binding,
    ) -> Optional[str]:
        """当前绑定的模板场景 structure_hash（只读，不编译、不落库）。

        只取**模板来源**的期望 hash：无绑定 / 无 `template_scenario_id` /
        场景不可用 → None（YAML 兜底没有可比的期望 hash）。
        场景不可用时留 warning，便于定位「绑定还在、模板没了」。
        """
        if binding is None or not binding.template_scenario_id:
            return None
        scenario = await TemplateSchemaProvider(session).load_scenario(
            tenant_id, binding.template_scenario_id)
        if scenario is None:
            logger.warning(
                "KB schema status: template scenario unavailable tenant=%s scenario=%s",
                tenant_id, binding.template_scenario_id,
            )
            return None
        return getattr(scenario, "structure_hash", None)

    async def _fallback_schema_for_status(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Optional[dict]:
        projected = await self._abstract_projection(tenant_id, knowledge_base_id)
        if projected is not None:
            return projected
        try:
            return await self._compile_from_yaml_fallback()
        except Exception as exc:  # YAML 不可用 = 没有可用 TBox
            logger.warning(
                "KB schema status: yaml fallback unavailable kb=%s: %s",
                knowledge_base_id, exc,
            )
            return None

    async def get_kb_schema_status(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict:
        """KB 级 compiled schema 的读取契约（只读，不触发自动编译）。"""
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id)
            repo = OntologySchemaRepository(session)
            binding = await repo.get_binding(tenant_id, knowledge_base_id)
            stored = await repo.get_compiled_schema(tenant_id, knowledge_base_id)
            expected_hash = await self._expected_source_hash(
                session, tenant_id, binding)
            alignments = await OntologyDataAlignmentRepository(session).list_by_kb(
                tenant_id, knowledge_base_id)

            # 基于 ORM 行的读取全部落在 session 块内：退出后实例可能已过期，
            # 不依赖懒加载 / expire_on_commit 行为。
            has_stored = stored is not None
            stored_values = {
                "source_type": getattr(stored, "source_type", None),
                "source_version": getattr(stored, "source_version", None),
                "source_hash": getattr(stored, "source_hash", None),
                "schema_version": getattr(stored, "schema_version", None),
                "compiled_at": getattr(stored, "compiled_at", None),
                "edited_at": getattr(stored, "edited_at", None),
                "edited_by": getattr(stored, "edited_by", None),
            } if has_stored else {}
            template_domain_id = getattr(binding, "template_domain_id", None)
            template_scenario_id = getattr(binding, "template_scenario_id", None)
            active_rows = [
                row for row in alignments
                if (getattr(row, "status", None) or "") == "active"
            ]

            if has_stored:
                schema = stored.to_dict()
                # doc_types 只认**存储的 KB 级行**（不是抽象投影、不是 YAML 兜底）。
                doc_types = set(stored_entity_type_names(stored))
                # M-2：只对 active/proposed 行判陈旧。rejected 是人已否决的
                # 候选，既不代表当前文档侧事实，也不应计入影响面；行本身保留
                # （不删除、不翻状态）。
                stale = sorted({
                    str(row.doc_type).strip() for row in alignments
                    if (getattr(row, "status", None) or "") in ("active", "proposed")
                    and str(getattr(row, "doc_type", "") or "").strip()
                    and str(row.doc_type).strip() not in doc_types
                })
                # 来源 hash 与当前模板不一致 ⇒ seeded 之上再判 outdated（I-3）。
                freshness = resolve_freshness(
                    stored, schema, expected_hash=expected_hash)
            else:
                # 无存储行时没有可比对的实体名集合：抽象投影 / YAML 兜底 /
                # missing 一律不判 stale（不删除对齐行，也不虚构过期）。
                schema = None
                doc_types = set()
                stale = []
                freshness = "missing"

            # `projected_maps_to` 是**估算值**（下界）：只统计 doc_type 能落到
            # 当前存储行实体名集合里的 active 行，并按 (doc_type, data_source_id)
            # 去重。精确值需复用对齐投影器（实例级 MAPS_TO 边数），这里不复算投影。
            projected_maps_to = len({
                (str(getattr(row, "doc_type", "") or "").strip(),
                 getattr(row, "data_source_id", None))
                for row in active_rows
                if str(getattr(row, "doc_type", "") or "").strip() in doc_types
            })

        if not has_stored:
            schema = await self._fallback_schema_for_status(tenant_id, knowledge_base_id)
            freshness = resolve_freshness(None, schema)

        # M-1：状态读取留一行可观测日志（只记计数，不落完整 schema）。
        logger.info(
            "KB schema status: kb=%s freshness=%s stored=%s stale_doc_types=%d "
            "active_alignments=%d projected_maps_to=%d",
            knowledge_base_id, freshness, has_stored, len(stale),
            len(active_rows), projected_maps_to,
        )

        return {
            "schema": schema,
            "freshness": freshness,
            "source_type": stored_values.get("source_type") or (schema or {}).get("source_type"),
            "source_version": stored_values.get("source_version") or (schema or {}).get("source_version"),
            "source_hash": stored_values.get("source_hash") or (schema or {}).get("source_hash"),
            "schema_version": stored_values.get("schema_version") or (schema or {}).get("schema_version"),
            "compiled_at": stored_values.get("compiled_at"),
            "edited_at": stored_values.get("edited_at"),
            "edited_by": stored_values.get("edited_by"),
            "expected_source_hash": expected_hash,
            "template_domain_id": template_domain_id,
            "template_scenario_id": template_scenario_id,
            "stale_doc_types": stale,
            "alignment_impact": {
                "active_alignments": len(active_rows),
                "stale_doc_types": len(stale),
                "projected_maps_to": projected_maps_to,
            },
        }

    async def preview_recompile(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict:
        """预览一次 recompile 的差异与影响面（只读：不 upsert、不重置文档）。"""
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id)
            repo = OntologySchemaRepository(session)
            binding = await repo.get_binding(tenant_id, knowledge_base_id)
            current = await repo.get_compiled_schema(tenant_id, knowledge_base_id)
            if binding and binding.template_scenario_id:
                scenario = await TemplateSchemaProvider(session).load_scenario(
                    tenant_id, binding.template_scenario_id)
                if scenario is None:
                    raise ResourceNotFoundError(
                        message=translate(
                            "err.template.scenario_not_available",
                            params={"scenario_id": binding.template_scenario_id},
                            fallback=f"模板场景不存在或不可用: {binding.template_scenario_id}"),
                    )
                candidate = self._compile_from_scenario(
                    scenario, source_type=binding.source_type or "business_template")
            else:
                candidate = await self._compile_from_yaml_fallback()
            alignments = await OntologyDataAlignmentRepository(session).list_by_kb(
                tenant_id, knowledge_base_id)

            # 基于 ORM 行的读取全部落在 session 块内（与状态页同口径）：
            # 退出后实例可能已过期，不依赖懒加载 / expire_on_commit 行为。
            current_entity_types = (
                [dict(e) for e in (getattr(current, "entity_types", None) or [])
                 if isinstance(e, dict)]
                if current is not None else []
            )
            current_hash = (
                getattr(current, "source_hash", None) if current is not None else None)
            current_mode = (
                (getattr(current, "schema_mode", None) or "")
                if current is not None else "")
            candidate_entity_types = [
                dict(e) for e in (candidate.get("entity_types") or [])
                if isinstance(e, dict)]
            candidate_hash = candidate.get("source_hash")
            alignment_pairs = [
                (
                    str(getattr(row, "doc_type", "") or "").strip(),
                    (getattr(row, "status", None) or ""),
                    getattr(row, "data_source_id", None),
                )
                for row in alignments
            ]

        diff = diff_entity_types(current_entity_types, candidate_entity_types)
        # 与 `compile_for_knowledge_base(force=False)` 的短路条件同口径：只有
        # 「有行 + 来源 hash 非空 + hash 未变 + 非人工编辑」才复用既有快照。
        # YAML 兜底来源的 source_hash 恒为 None ⇒ 必然 upsert，预览不能显示无变化。
        would_short_circuit = bool(
            current is not None
            and current_hash
            and current_hash == candidate_hash
            and current_mode != "manual_edited"
        )
        # `stale_after` 语义 = 本次重编译后**新**失效的 doc_type
        # （removed ∪ renamed.from），不是「当前已 stale 的集合」。
        stale_after = sorted(
            set(diff["removed"]) | {r["from"] for r in diff["renamed"]})
        stale_set = set(stale_after)
        # 影响面与 M-2 同口径：rejected 行是人已否决的候选，不计入
        # `affected_alignments` / `affected_maps_to`（行本身保留）。
        affected = [
            pair for pair in alignment_pairs
            if pair[0] in stale_set and pair[1] in ("active", "proposed")
        ]
        # `affected_maps_to` 是估算值（下界），与状态页 `alignment_impact`
        # 同口径：只统计 active 行，并按 (doc_type, data_source_id) 去重。
        # 精确值需复用对齐投影器（实例级 MAPS_TO 边数）。
        affected_maps_to = len({
            (doc_type, data_source_id)
            for doc_type, status, data_source_id in affected
            if status == "active"
        })
        # M-1：预览只读，留一行影响面摘要（计数即可，不落完整 diff/schema）。
        logger.info(
            "KB schema recompile preview: kb=%s changed=%s source_changed=%s "
            "manual_edited=%s added=%d removed=%d renamed=%d affected_alignments=%d",
            knowledge_base_id,
            (not would_short_circuit) or bool(
                diff["added"] or diff["removed"] or diff["renamed"]),
            current is None or current_hash != candidate_hash,
            current_mode == "manual_edited",
            len(diff["added"]), len(diff["removed"]), len(diff["renamed"]),
            len(affected),
        )
        return {
            "changed": (not would_short_circuit) or bool(
                diff["added"] or diff["removed"] or diff["renamed"]),
            "source_changed": current is None or current_hash != candidate_hash,
            "manual_edited": current_mode == "manual_edited",
            "added_entity_types": diff["added"],
            "removed_entity_types": diff["removed"],
            "renamed_entity_types": diff["renamed"],
            "affected_alignments": len(affected),
            "stale_after": stale_after,
            "affected_maps_to": affected_maps_to,
        }

    async def inject_synonyms(
        self, tenant_id: str, knowledge_base_id: str, schema: dict
    ) -> dict:
        """[jonex] 运行时把 KB 级同义词组注入 compiled schema（不落库）。

        写入顶层 ``synonyms`` 与 ``prompt_schema.synonyms``（[{canonical, terms}]），
        供 atomic-rag 抽取 prompt 提示 LLM 统一使用 canonical 表述（效果 Y 的软提示层）。
        受开关 ONTOLOGY_SYNONYM_PROMPT_ENABLED（默认 true）控制；异常降级返回原 schema。
        """
        if not schema:
            return schema
        if os.getenv("ONTOLOGY_SYNONYM_PROMPT_ENABLED", "true").lower() not in ("1", "true", "yes", "on"):
            return schema
        try:
            from ..repository.ontology_synonym_repository import OntologySynonymRepository

            async with get_db_session() as session:
                groups = await OntologySynonymRepository(session).list_all_by_kb(
                    tenant_id, knowledge_base_id
                )
            syn = [
                {"canonical": (g.canonical or (g.terms or [""])[0]), "terms": g.terms or []}
                for g in groups
                if g.terms
            ]
            if not syn:
                return schema
            result = dict(schema)
            result["synonyms"] = syn
            prompt_schema = dict(result.get("prompt_schema") or {})
            prompt_schema["synonyms"] = syn
            result["prompt_schema"] = prompt_schema
            return result
        except Exception as e:
            logger.warning(
                "Synonym inject skipped (degraded): kb=%s err=%s", knowledge_base_id, e
            )
            return schema

    async def get_editor_state(
        self,
        tenant_id: str,
        knowledge_base_id: str,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            binding = await repo.get_binding(tenant_id, knowledge_base_id)
            schema = await repo.get_compiled_schema(tenant_id, knowledge_base_id)

            current_template = None
            if binding and binding.template_scenario_id:
                provider = TemplateSchemaProvider(session)
                scenario = await provider.load_scenario(tenant_id, binding.template_scenario_id)
                if scenario is not None:
                    current_template = {
                        "domain_id": scenario.domain_id,
                        "domain_name": scenario.domain_name,
                        "scenario_id": scenario.scenario_id,
                        "scenario_name": scenario.scenario_name,
                        "source_version": scenario.version,
                        "source_hash": scenario.structure_hash,
                    }

        return {
            "knowledge_base_id": knowledge_base_id,
            "binding": binding.to_dict() if binding else None,
            "compiled_schema": schema.to_dict() if schema else None,
            "current_template": current_template,
        }

    async def get_merged_schema(self, tenant_id: str, knowledge_base_id: str) -> Optional[dict]:
        """合并视图（返回前做读时展开，T5）。"""
        schema = await self._get_merged_schema_raw(tenant_id, knowledge_base_id)
        if not schema:
            return schema
        return await self._expand_schema(tenant_id, knowledge_base_id, schema)

    async def _get_merged_schema_raw(self, tenant_id: str, knowledge_base_id: str) -> Optional[dict]:
        """把该知识库下的**全部** schema 合成一份视图（未展开）。

        检索侧（`_build_inverse_map`）要用这个。schema 粒度改成「按数据源」之后，
        仍按知识库级取一份会漏掉各数据源里声明的关系——inverse 映射会静默变小，
        而且是那种「不报错、只是答得差一点」的漏。

        合并规则：
          - entity_types / relation_types / constraints 按 `name` 去重求并集
            （先出现的胜出：知识库级在前，其后按数据源 id 排序，保证结果稳定）
          - disambiguation 取第一份非空的
        合并视图**不缓存**：它随任一数据源变化而失效，缓存收益不抵失效逻辑的复杂度。

        改造（抽象 schema v2）：KB 出现 active 抽象时，**抽象投影取代知识库级那份、
        且遗留的知识库级行不再并入**——否则它的同名实体会在「先到先得」里去压
        已生效的抽象内容；各数据源级行照旧并入。
        """
        tenant_id = require_tenant(tenant_id)
        projected = await self._abstract_projection(tenant_id, knowledge_base_id)
        async with get_db_session() as session:
            rows = await OntologySchemaRepository(session).list_compiled_schemas(tenant_id, knowledge_base_id)

        # 知识库级放最前，其余按数据源 id 排——顺序稳定，合并结果才可复现。
        # 排序必须落在分支**之前**（两个分支共用）：`list_compiled_schemas` 没有
        # ORDER BY，投影分支若不排，「先到先得」的胜者就取决于数据库的返回顺序。
        rows.sort(key=lambda r: (r.data_source_id is not None, r.data_source_id or ""))

        parts: list[dict] = []
        if projected is not None:
            # active 抽象存在：投影取代 KB 级行，且**遗留行不再并入**——
            # 否则它的同名实体会在「先到先得」里去压已生效的抽象内容。
            parts.append(projected)
            parts.extend(r.to_dict() for r in rows if r.data_source_id is not None)
        else:
            parts.extend(r.to_dict() for r in rows)

        if not parts:
            return None
        return merge_schema_parts(parts, tenant_id, knowledge_base_id)

    async def _abstract_projection(self, tenant_id: str, knowledge_base_id: str) -> Optional[dict]:
        """active 抽象 schema → compiled 形状投影；没有/未确认/空 → None。

        **不缓存**：抽象行一变（保存/确认）投影就变，而 KB 级缓存键没有跟着它
        失效的接线——现算省掉这条失效链（先例：合并视图也不缓存）。调用点有三处：
        `get_compiled_schema(ds=None)`、`get_merged_schema`，以及
        `save_compiled_schema` 的防洗行护栏（KB 级写入前先问一句「这个 KB 还有
        没有可写的知识库级 schema」）——都不在热路径。
        """
        async with get_db_session() as session:
            try:
                info = await KnowledgeInfoRepository(session).get_required(
                    knowledge_base_id, tenant_id,
                )
                if not bool(getattr(info, "structured_enabled", True)):
                    return None
            except Exception:  # noqa: BLE001 — 查询失败按原行为继续判断
                pass
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(tenant_id, knowledge_base_id)
        if row is None or row.status != "active":
            return None
        schema = row.schema if isinstance(row.schema, dict) else None
        if not schema or not (schema.get("entities") or []):
            return None
        entity_types, relation_types = abstract_to_compiled_types(schema)
        # 运行态投影过滤 deprecated（展示/编辑路径仍由抽象 schema 原样保留）
        deprecated_names = {
            str(e.get("name")) for e in entity_types
            if _normalize_editor_status(e.get("status")) == "deprecated"
        }
        entity_types = [
            e for e in entity_types
            if _normalize_editor_status(e.get("status")) != "deprecated"
        ]
        relation_types = [
            r for r in relation_types
            if _normalize_editor_status(r.get("status")) != "deprecated"
            and r.get("source") not in deprecated_names
            and r.get("target") not in deprecated_names
        ]
        return {
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "data_source_id": None,
            "schema_version": row.schema_version,
            "source_type": "abstract",
            "entity_types": entity_types,
            "relation_types": relation_types,
            "constraints": [],
            "disambiguation": {"case_insensitive": True, "alias_merge": True},
            "prompt_schema": self._build_prompt_schema(entity_types, relation_types),
        }

    async def _abstract_active_best_effort(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Optional[bool]:
        """dry-run 预判抽象 schema 是否激活；读库失败时返回 None，由保存阶段兜底。"""
        try:
            return await self._abstract_projection(tenant_id, knowledge_base_id) is not None
        except Exception as exc:  # noqa: BLE001 — 预判失败不阻断纯解析型 dry-run
            logger.debug(
                "YAML dry-run abstract precheck skipped kb=%s: %s",
                knowledge_base_id, exc,
            )
            return None

    def prepare_generated_schema(
        self, entity_types: list[dict], relation_types: list[dict],
    ) -> tuple[list[dict], list[dict], dict]:
        """把生成器产出的 entity/relation 归一化并生成 prompt_schema。

        发布事务里需要把 staged 编译 Schema 直接落成 active；复用
        `save_compiled_schema` 会另开会话，故把其中纯计算的这段提出来。
        """
        normalized_entities = self._normalize_entity_types(entity_types)
        normalized_relations = self._normalize_relation_types(
            relation_types, normalized_entities,
        )
        prompt_schema = self._build_prompt_schema(
            normalized_entities, normalized_relations,
        )
        return normalized_entities, normalized_relations, prompt_schema

    async def _hierarchy_external_entities(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> list[dict]:
        """数据源级编译 schema 校验时可见的外部实体集合（KB 级 + 其他数据源）。"""
        projected = await self._abstract_projection(tenant_id, knowledge_base_id)
        async with get_db_session() as session:
            rows = await OntologySchemaRepository(session).list_compiled_schemas(
                tenant_id, knowledge_base_id,
            )
        # 与运行期 _get_merged_schema_raw 同口径排序：知识库级在前，数据源按 id 升序；
        # 否则「先到先得」的合并结果会依赖数据库返回顺序。
        rows.sort(key=lambda r: (r.data_source_id is not None, r.data_source_id or ""))
        parts: list[dict] = []
        if projected is not None:
            parts.append(projected)
            parts.extend(
                row.to_dict() for row in rows
                if row.data_source_id is not None
                and str(row.data_source_id) != str(data_source_id)
            )
        else:
            parts.extend(
                row.to_dict() for row in rows
                if str(row.data_source_id or "") != str(data_source_id)
            )
        if not parts:
            return []
        merged = merge_schema_parts(parts, tenant_id, knowledge_base_id)
        return [item for item in (merged.get("entity_types") or []) if isinstance(item, dict)]

    async def _merge_kb_schema_with_data_sources(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        entity_types: list[dict],
        relation_types: list[dict],
        disambiguation: Optional[dict] = None,
    ) -> dict:
        """把一份 KB 级替换视图与既有数据源行按运行期规则合并成临时 schema。"""
        async with get_db_session() as session:
            rows = await OntologySchemaRepository(session).list_compiled_schemas(
                tenant_id, knowledge_base_id,
            )
        ds_parts = sorted(
            (
                row.to_dict() for row in rows
                if row.data_source_id is not None
            ),
            key=lambda part: str(part.get("data_source_id") or ""),
        )
        kb_part = {
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "data_source_id": None,
            "schema_version": 1,
            "entity_types": entity_types,
            "relation_types": relation_types,
            "constraints": [],
            "disambiguation": disambiguation or {
                "case_insensitive": True, "alias_merge": True,
            },
        }
        return merge_schema_parts(
            [kb_part, *ds_parts], tenant_id, knowledge_base_id,
        )

    async def _yaml_axiom_schema_override(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        entity_types: list[dict],
        relation_types: list[dict],
        disambiguation: Optional[dict] = None,
    ) -> dict:
        """模拟 YAML 落库后的合并视图，供公理/规则预演与运行期判定保持同源。

        保存 KB 级 schema 后会立即同步定义表并重投影：YAML 未声明的别名/逆关系/
        物理名按定义层保留，内置 Skill/Action 始终补种，随后再并入既有数据源行。
        """
        del disambiguation  # 保存沿用当前 KB 行既有 disambiguation，不使用 YAML 顶层字段
        async with get_db_session() as session:
            rows = await OntologySchemaRepository(session).list_compiled_schemas(
                tenant_id, knowledge_base_id,
            )
        row_dicts = [row.to_dict() for row in rows]
        kb_row = next(
            (item for item in row_dicts if item.get("data_source_id") is None),
            None,
        )
        old_entities = {
            str(ent.get("name") or "").strip().lower(): ent
            for ent in (kb_row or {}).get("entity_types") or []
            if isinstance(ent, dict) and str(ent.get("name") or "").strip()
        }
        old_relations = {
            str(rel.get("name") or "").strip().lower(): rel
            for rel in (kb_row or {}).get("relation_types") or []
            if isinstance(rel, dict) and str(rel.get("name") or "").strip()
        }

        merged_entities: list[dict] = []
        entity_positions: dict[str, int] = {}
        for raw_entity in entity_types:
            if not isinstance(raw_entity, dict):
                continue
            item = dict(raw_entity)
            name = str(item.get("name") or "").strip()
            old = old_entities.get(name.lower()) if name else None
            if old:
                for key in ("aliases", "extraction_skills", "coverage",
                            "requirement"):
                    if key in old and (
                        key not in item
                        or (key == "extraction_skills" and item.get(key) is None)
                    ):
                        item[key] = old[key]
                old_attrs = {
                    str(attr.get("name") or "").strip().lower(): attr
                    for attr in old.get("attributes") or []
                    if isinstance(attr, dict)
                }
                attrs = []
                for raw_attr in item.get("attributes") or []:
                    if not isinstance(raw_attr, dict):
                        continue
                    attr_item = dict(raw_attr)
                    old_attr = old_attrs.get(str(attr_item.get("name") or "").strip().lower())
                    if old_attr:
                        for key in ("physical_name", "role", "unit", "grain",
                                    "semantic_sources", "semantic_conflicts"):
                            if key not in attr_item and key in old_attr:
                                attr_item[key] = old_attr[key]
                    attrs.append(attr_item)
                item["attributes"] = attrs
            if name:
                entity_positions[name.lower()] = len(merged_entities)
            merged_entities.append(item)

        # 内置 Skill / Action 在定义同步后始终存在；补默认属性，并保留内置对象上
        # 未被 YAML 声明的存量自定义属性与扩展字段。
        try:
            from .ontology_definition_seed import BUILTIN_SPECS
        except Exception:  # pragma: no cover — 防御性回退
            BUILTIN_SPECS = []
        for spec in BUILTIN_SPECS:
            code = str(spec.get("code") or "").strip()
            if not code:
                continue
            old = old_entities.get(code.lower())
            default_attrs = [
                {
                    "name": attr["code"],
                    "display_name": attr.get("name") or attr["code"],
                    "description": attr.get("description") or "",
                    "type": attr.get("data_type") or "string",
                    "required": bool(attr.get("required", False)),
                    "is_primary_key": False,
                }
                for attr in (spec.get("attributes") or [])
                if isinstance(attr, dict) and attr.get("code")
            ]
            position = entity_positions.get(code.lower())
            if position is None:
                if old:
                    item = dict(old)
                else:
                    item = {
                        "name": code,
                        "display_name": spec.get("name") or code,
                        "description": "",
                        "status": "active",
                        "aliases": list(spec.get("aliases") or []),
                        "extraction_skills": spec.get("extraction_skills"),
                        "attributes": [],
                    }
            else:
                item = dict(merged_entities[position])
            if not item.get("aliases"):
                item["aliases"] = list(spec.get("aliases") or [])
            if not item.get("extraction_skills"):
                item["extraction_skills"] = spec.get("extraction_skills")
            attrs = [dict(attr) for attr in (item.get("attributes") or [])
                     if isinstance(attr, dict)]
            seen_attr_names = {
                str(attr.get("name") or "").strip().lower() for attr in attrs
            }
            if old:
                for old_attr in old.get("attributes") or []:
                    if not isinstance(old_attr, dict):
                        continue
                    key = str(old_attr.get("name") or "").strip().lower()
                    if key and key not in seen_attr_names:
                        attrs.append(dict(old_attr))
                        seen_attr_names.add(key)
            for attr in default_attrs:
                key = str(attr["name"]).strip().lower()
                if key not in seen_attr_names:
                    attrs.append(attr)
                    seen_attr_names.add(key)
            item["attributes"] = attrs
            if position is None:
                entity_positions[code.lower()] = len(merged_entities)
                merged_entities.append(item)
            else:
                merged_entities[position] = item

        merged_relations: list[dict] = []
        for raw_relation in relation_types:
            if not isinstance(raw_relation, dict):
                continue
            item = dict(raw_relation)
            name = str(item.get("name") or "").strip()
            old = old_relations.get(name.lower()) if name else None
            if old:
                for key in ("aliases", "inverse_of", "source_column",
                            "target_column", "origin"):
                    if key not in item and key in old:
                        item[key] = old[key]
            merged_relations.append(item)

        effective_disambiguation = (
            (kb_row or {}).get("disambiguation")
            or {"case_insensitive": True, "alias_merge": True}
        )
        return await self._merge_kb_schema_with_data_sources(
            tenant_id, knowledge_base_id,
            merged_entities, merged_relations, effective_disambiguation,
        )

    async def save_compiled_schema(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        entity_types: list[dict],
        relation_types: list[dict],
        edited_by: Optional[str] = None,
        constraints: Optional[list[dict]] = None,
        expected_schema_version: Optional[int] = None,
        data_source_id: Optional[str] = None,
        _mirror_from_abstract: bool = False,
        _carry_enabled: bool = True,
        snapshot_source: str = "manual",
    ) -> dict:
        """保存某一份编译 schema。

        `data_source_id=None` → 存知识库级那份；但该 KB 有 active 抽象 schema
        时直接 1003 拒绝（防洗行护栏，见下方注释）；
        给了 id → 存该数据源自己的那份。乐观锁是**按份**的
        （每份 schema 各有自己的 schema_version）。
        """
        tenant_id = require_tenant(tenant_id)

        # 编辑器保存必须携带版本，做乐观锁；缺失直接 400（避免无版本请求绕过并发保护）
        if expected_schema_version is None:
            raise InvalidParameterError(message=translate("err.ontology.missing_schema_version", fallback="缺少 expected_schema_version")  )  # 原消息)

        # ── 防洗行护栏（p12 §三.1 收口；决策 = 防洗护栏 + 15 条维持）──
        # KB 有 active 抽象 schema 时，`data_source_id IS NULL` 的读取已被投影
        # 接管（`get_compiled_schema(ds=None)` 返回 `source_type="abstract"` 的
        # 投影、`get_merged_schema` 也不再并入遗留行）——此时**没有任何可编辑的
        # 「知识库级 schema」**。但画布回落路径恰好会这么写：读到的正是投影、
        # 保存时不带 `data_source_id`。现状仅靠乐观锁「版本不等」碰巧挡下
        # （投影版本 = 抽象行版本，通常 ≠ 遗留行版本）；一旦两者巧合相等，
        # CAS 放行、投影内容就**整行覆写遗留行**（assets_r2 id=7，v15，含
        # 15 条 unique_attribute —— 对 ② 零价值但属人工数据，洗掉不可逆）。
        # 这里把「碰巧」变成「必然」：先于乐观锁与一切写入，语义拒绝。
        if data_source_id is None and not _mirror_from_abstract:
            projected = await self._abstract_projection(tenant_id, knowledge_base_id)
            if projected is not None:
                raise ResourceConflictError(
                    message=translate(
                        "err.ontology.kb_level_managed_by_abstract",
                        fallback="该知识库已启用抽象 schema，知识库级 schema 不可再直接保存；请到抽象 schema 编辑器中修改",
                    ),
                    details={
                        "knowledge_base_id": knowledge_base_id,
                        "reason": "abstract_schema_active",
                    },
                )

        # T5：先把读时展开的派生字段剥掉，再走白名单归一化。
        entity_types = _strip_derived_entity_types(entity_types)
        relation_types = _strip_derived_relation_types(relation_types)
        if constraints is not None:
            constraints = _strip_derived_constraints(constraints)
        normalized_entities = self._normalize_entity_types(entity_types)
        normalized_relations = self._normalize_relation_types(relation_types, normalized_entities)
        has_parent_refs = any(
            any(bool(attr.get("parent_attributes"))
                for attr in entity.get("attributes") or []
                if isinstance(attr, dict))
            for entity in normalized_entities
        )
        external_entities = (
            await self._hierarchy_external_entities(
                tenant_id, knowledge_base_id, str(data_source_id),
            )
            if data_source_id is not None and has_parent_refs else None
        )
        hierarchy_errors = _validate_compiled_hierarchy(
            normalized_entities, external_entities=external_entities,
        )
        if hierarchy_errors:
            raise InvalidParameterError(
                message=f"本体层级定义不合法: {hierarchy_errors[0]}",
                details={"errors": hierarchy_errors},
            )
        # 固化抽取工具的不可变身份（解析不到保持原样，兼容期）；放在结构校验之后，
        # 避免无效 schema 失败前仍写入 kb_tool_ref 等副作用。
        try:
            await _freeze_extraction_targets(tenant_id, knowledge_base_id, normalized_entities)
        except Exception:  # noqa: BLE001
            pass
        edited_at = datetime.now(timezone.utc)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            binding = await repo.get_binding(tenant_id, knowledge_base_id)
            # 乐观锁与继承字段都按**份**取——数据源级那份不该继承知识库级的模板来源
            current = await repo.get_compiled_schema(tenant_id, knowledge_base_id, data_source_id)

            source_type = current.source_type if current else "manual"
            template_domain_id = current.template_domain_id if current else None
            template_scenario_id = current.template_scenario_id if current else None
            source_version = current.source_version if current else 1
            source_hash = current.source_hash if current else None
            disambiguation = current.disambiguation if current else {"case_insensitive": True, "alias_merge": True}

            # 约束三态：None=保留现有（顺带清理历史 stub）；[]=清空；非空=替换（校验目标存在性）
            if constraints is None:
                final_constraints = self._filter_constraints_for_schema(
                    self._strip_legacy_stub(current.constraints if current else []),
                    normalized_entities, normalized_relations,
                )
            else:
                # 跨层防护（P1-4）：旧客户端（如画布）会把约束重建成不含
                # `enabled` 的固定 7 键对象；归一化的 fail-open 会把它当启用，
                # 一次与约束无关的保存就静默撤销人工 disable。先按 name 从
                # **本份**已存行补回（current 已为本函数读出，无额外读/写，
                # 乐观锁口径不变）；显式给了 enabled 的条目永远以入参为准。
                # `_carry_enabled=False`（内部写路径：版本恢复）关闭继承 ——
                # 恢复载荷是**权威内容**，不得被当前行「补」出新键，否则
                # 恢复后内容指纹与版本 snapshot_hash 对不上（SnapshotRestoreError）。
                incoming = constraints
                if _carry_enabled:
                    incoming = self._carry_over_constraint_enabled(
                        constraints, current.constraints if current else None)
                final_constraints = self._normalize_constraints(
                    incoming, normalized_entities, normalized_relations
                )

            prompt_schema = self._build_prompt_schema(
                normalized_entities, normalized_relations, final_constraints,
            )
            if binding and binding.template_scenario_id:
                source_type = binding.source_type or source_type
                if not current or not source_hash:
                    provider = TemplateSchemaProvider(session)
                    scenario = await provider.load_scenario(tenant_id, binding.template_scenario_id)
                    if scenario is not None:
                        template_domain_id = scenario.domain_id
                        template_scenario_id = scenario.scenario_id
                        source_version = scenario.version
                        source_hash = scenario.structure_hash

            # 抽象镜像不是模板派生，也不该被当成人工编辑：
            # - source_type 让状态页/后续维护能认出这份行的来源；
            # - schema_mode 不能是 manual_edited（否则 freshness 会报 manual_edited，
            #   而这份内容其实是抽象层确认后的派生结果）。
            if _mirror_from_abstract:
                source_type = "abstract_mirror"
            elif source_type == "abstract_mirror":
                # 上一版是镜像时，人工编辑/导入必须把标签洗掉：否则
                # `source_type` 永远停在 abstract_mirror，读取侧无法区分
                # 「真文档本体」和「抽象派生」（实测踩到）。
                source_type = "manual"

            compiled = await repo.upsert_compiled_schema(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                data_source_id=data_source_id,
                template_domain_id=template_domain_id,
                template_scenario_id=template_scenario_id,
                source_type=source_type,
                source_version=source_version,
                source_hash=source_hash,
                entity_types=normalized_entities,
                relation_types=normalized_relations,
                constraints=final_constraints,
                disambiguation=disambiguation or {"case_insensitive": True, "alias_merge": True},
                prompt_schema=prompt_schema,
                schema_mode=("abstract_mirror" if _mirror_from_abstract else "manual_edited"),
                sync_status="synced",
                edited_at=edited_at,
                edited_by=edited_by,
                expected_version=expected_schema_version,
            )
            await self._record_compiled_schema_history(
                session, tenant_id, knowledge_base_id, data_source_id,
                compiled, saved_by=edited_by, source=snapshot_source,
            )
            await session.commit()

        await self._set_cache(tenant_id, knowledge_base_id, compiled.to_dict(), data_source_id)
        if data_source_id is None:
            await self._invalidate_extraction_cache(tenant_id, knowledge_base_id)
        # KB 级保存（YAML 导入等）同步定义表；抽象镜像受抽象层接管，不同步。
        synced_compiled = None
        if data_source_id is None and not _mirror_from_abstract:
            synced_compiled = await self._sync_definitions_best_effort(
                tenant_id, knowledge_base_id, compiled.to_dict(),
                edited_by=edited_by,
            )
        # 数据源级 schema 被人工编辑后，图里的 `DataSourceEntity` 子图（表/列）
        # 还是旧形状 —— 投影只在编译/导入等流程触发，直连本方法的编辑入口会漏。
        # best-effort：投影失败不回滚已提交的 schema（权威是 PG）。
        if data_source_id:
            from .ontology_data_projection import project_source_best_effort
            await project_source_best_effort(
                tenant_id, knowledge_base_id, str(data_source_id))
        return synced_compiled or compiled.to_dict()

    async def _record_compiled_schema_history(
        self,
        session,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: Optional[str],
        compiled,
        *,
        saved_by: Optional[str] = None,
        source: str = "manual",
    ) -> None:
        """记录编译 schema 保存快照（同事务 SAVEPOINT，失败不影响主保存）。"""
        from sqlalchemy import delete, select

        from ..models.ontology_schema import CompiledSchemaSaveHistory

        snapshot = {
            "entity_types": getattr(compiled, "entity_types", None) or [],
            "relation_types": getattr(compiled, "relation_types", None) or [],
            "constraints": getattr(compiled, "constraints", None) or [],
            "disambiguation": getattr(compiled, "disambiguation", None) or {},
            "prompt_schema": getattr(compiled, "prompt_schema", None) or {},
            "source_type": getattr(compiled, "source_type", None),
            "schema_version": getattr(compiled, "schema_version", None),
            "data_source_id": data_source_id,
        }
        try:
            async def _write():
                session.add(CompiledSchemaSaveHistory(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    data_source_id=data_source_id,
                    schema_version=int(compiled.schema_version or 0),
                    snapshot=snapshot,
                    saved_by=saved_by or None,
                    source=source,
                ))
                await session.flush()
                stmt = select(CompiledSchemaSaveHistory.id).where(
                    CompiledSchemaSaveHistory.tenant_id == tenant_id,
                    CompiledSchemaSaveHistory.knowledge_base_id == knowledge_base_id,
                )
                if data_source_id is None:
                    stmt = stmt.where(CompiledSchemaSaveHistory.data_source_id.is_(None))
                else:
                    stmt = stmt.where(CompiledSchemaSaveHistory.data_source_id == data_source_id)
                rows = (await session.execute(
                    stmt.order_by(
                        CompiledSchemaSaveHistory.created_at.desc(),
                        CompiledSchemaSaveHistory.id.desc(),
                    )
                )).scalars().all()
                stale = list(rows[20:])
                if stale:
                    await session.execute(
                        delete(CompiledSchemaSaveHistory).where(
                            CompiledSchemaSaveHistory.id.in_(stale)
                        )
                    )
            if hasattr(session, "begin_nested"):
                async with session.begin_nested():
                    await _write()
            else:
                await _write()
        except Exception as exc:  # noqa: BLE001 — 历史记录失败不阻断保存
            logger.warning(
                "编译 schema 历史记录失败 kb=%s v=%s err=%s",
                knowledge_base_id, getattr(compiled, "schema_version", None), exc,
            )

    @staticmethod
    def _compiled_snapshot_meta(row) -> dict:
        snapshot = row.snapshot if isinstance(row.snapshot, dict) else {}
        return {
            "id": row.id,
            "knowledge_base_id": row.knowledge_base_id,
            "data_source_id": row.data_source_id,
            "schema_version": row.schema_version,
            "saved_by": row.saved_by,
            "source": row.source,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "entity_count": len(snapshot.get("entity_types") or []),
            "relation_count": len(snapshot.get("relation_types") or []),
            "constraint_count": len(snapshot.get("constraints") or []),
        }

    async def list_compiled_schema_snapshots(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: Optional[str] = None,
        limit: int = 20,
    ) -> dict:
        from sqlalchemy import func, select

        from ..models.ontology_schema import CompiledSchemaSaveHistory

        tenant_id = require_tenant(tenant_id)
        limit_value = max(1, min(int(limit or 20), 50))
        async with get_db_session() as session:
            base = select(CompiledSchemaSaveHistory).where(
                CompiledSchemaSaveHistory.tenant_id == tenant_id,
                CompiledSchemaSaveHistory.knowledge_base_id == knowledge_base_id,
            )
            count_stmt = select(func.count()).select_from(CompiledSchemaSaveHistory).where(
                CompiledSchemaSaveHistory.tenant_id == tenant_id,
                CompiledSchemaSaveHistory.knowledge_base_id == knowledge_base_id,
            )
            if data_source_id is None:
                base = base.where(CompiledSchemaSaveHistory.data_source_id.is_(None))
                count_stmt = count_stmt.where(CompiledSchemaSaveHistory.data_source_id.is_(None))
            else:
                base = base.where(CompiledSchemaSaveHistory.data_source_id == data_source_id)
                count_stmt = count_stmt.where(CompiledSchemaSaveHistory.data_source_id == data_source_id)
            total = await session.scalar(count_stmt)
            rows = (await session.execute(
                base.order_by(
                    CompiledSchemaSaveHistory.created_at.desc(),
                    CompiledSchemaSaveHistory.id.desc(),
                ).limit(limit_value)
            )).scalars().all()
        return {
            "items": [self._compiled_snapshot_meta(row) for row in rows],
            "total": int(total or 0),
        }

    async def get_compiled_schema_snapshot(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        snapshot_id: str,
    ) -> dict:
        from sqlalchemy import select

        from ..models.ontology_schema import CompiledSchemaSaveHistory

        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            row = (await session.execute(
                select(CompiledSchemaSaveHistory).where(
                    CompiledSchemaSaveHistory.id == snapshot_id,
                    CompiledSchemaSaveHistory.tenant_id == tenant_id,
                    CompiledSchemaSaveHistory.knowledge_base_id == knowledge_base_id,
                )
            )).scalar_one_or_none()
        if row is None:
            raise ResourceNotFoundError(message="编译 schema 历史快照不存在")
        return {**self._compiled_snapshot_meta(row), "snapshot": row.snapshot or {}}

    async def restore_compiled_schema_snapshot(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        snapshot_id: str,
        expected_schema_version: int,
        *,
        edited_by: Optional[str] = None,
    ) -> dict:
        detail = await self.get_compiled_schema_snapshot(
            tenant_id, knowledge_base_id, snapshot_id,
        )
        snapshot = detail.get("snapshot") or {}
        result = await self.save_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            entity_types=snapshot.get("entity_types") or [],
            relation_types=snapshot.get("relation_types") or [],
            edited_by=edited_by,
            constraints=snapshot.get("constraints") if "constraints" in snapshot else None,
            expected_schema_version=expected_schema_version,
            data_source_id=detail.get("data_source_id"),
            _carry_enabled=False,
            snapshot_source="restore",
        )
        return {**result, "restored_from_snapshot_id": snapshot_id}

    async def mirror_from_abstract(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        abstract_schema: dict,
        *,
        edited_by: Optional[str] = None,
    ) -> dict:
        """把 active 抽象 schema 镜像写回 KB 级 compiled schema（P2）。

        唯一合法的「抽象 → KB 级」写入方向：防洗行护栏在
        `_mirror_from_abstract=True` 下放行；其它 KB 级写入仍被拒绝。
        约束沿用原 KB 级行，但只保留目标仍存在的（见 `_filter_mirror_constraints`）。
        指标（metrics）不在 compiled schema 形状里，天然不写。
        """
        tenant_id = require_tenant(tenant_id)
        entity_types, relation_types = abstract_to_compiled_types(abstract_schema or {})
        async with get_db_session() as session:
            current = await OntologySchemaRepository(session).get_compiled_schema(
                tenant_id, knowledge_base_id,
            )
            constraints = _filter_mirror_constraints(
                getattr(current, "constraints", None), entity_types, relation_types,
            )
            expected_version = int(getattr(current, "schema_version", 0) or 0)

        result = await self.save_compiled_schema(
            tenant_id,
            knowledge_base_id,
            entity_types,
            relation_types,
            edited_by=edited_by,
            constraints=constraints,
            expected_schema_version=expected_version,
            data_source_id=None,
            _mirror_from_abstract=True,
        )
        logger.info(
            "抽象 schema 已镜像回 KB 级 compiled schema: kb=%s entities=%d rels=%d v=%s",
            knowledge_base_id, len(entity_types), len(relation_types),
            result.get("schema_version"),
        )
        return result

    async def set_evidence(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: Optional[str], evidence: dict,
    ) -> bool:
        """写「生成期探测」的证据。**转发给仓储**。

        ⚠️ 这层转发不是装饰：`generate_schema` 手里的 `compiler` 是**能力层传进来的 `OntologyCompiler`**
        （`capability.py` 里 `compiler = self.service.compiler`），而 `set_evidence` 只定义在
        `OntologySchemaRepository` 上 —— 不转发的话生产链路上会 `AttributeError`，
        再被 `generate_schema` 那段宽 `except` 吞成一行 warning：
        **付了探测的全部成本（真连库、逐表采样、最长 300s），一条证据都没落库**（评审查出的 Critical）。
        （`get_db_session()` 退出时自动 commit，这里不需要显式提交。）
        """
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            return await OntologySchemaRepository(session).set_evidence(
                tenant_id, knowledge_base_id, data_source_id, evidence,
            )

    async def _load_export_axioms(
        self, tenant_id: str, knowledge_base_id: str, warnings: list[str],
    ) -> list[dict]:
        """读取导出的公理条目；公理表不可用时不阻断 schema 导出。"""
        from ..repository.ontology_axiom_repository import OntologyAxiomRepository
        from .ontology_reasoning.axiom_yaml import axiom_to_export_dict

        try:
            async with get_db_session() as session:
                axiom_rows = await OntologyAxiomRepository(session).list_by_kb(
                    tenant_id, knowledge_base_id, limit=10_000,
                )
            return [axiom_to_export_dict(row.to_dict()) for row in axiom_rows]
        except Exception as exc:  # noqa: BLE001 — 公理表读取失败不阻断 schema 导出
            logger.warning(
                "Compiled YAML export: axiom table unavailable kb=%s err=%s",
                knowledge_base_id, exc,
            )
            warnings.append("公理表读取失败，导出文件不含 axioms 段")
            return []

    async def _export_compiled_schema_v3(
        self, knowledge_base_id: str, tenant_id: str, profile: str,
    ) -> dict:
        from jonex_core.common.ontology_exchange_v3 import (
            dump_exchange_v3, exchange_fingerprint,
        )
        from .ontology_exchange_adapter import build_exchange_v3_package

        if profile != "release":
            raise InvalidParameterError(
                message=translate(
                    "err.ontology.exchange_profile_unsupported",
                    params={"profile": profile},
                    fallback="当前阶段仅支持 release 交换包，archive 容器尚未实现",
                )
            )

        schema = await self.get_compiled_schema(
            tenant_id, knowledge_base_id, auto_compile=False,
        )
        if not schema:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology.compiled_schema_not_found",
                    fallback=f"知识库 {knowledge_base_id} 的编译 schema 不存在，请先绑定模板或初始化 schema",
                ),
            )
        warnings: list[str] = []
        schema = dict(schema)
        schema["entity_types"] = _strip_derived_entity_types(
            schema.get("entity_types") or [],
        )
        schema["relation_types"] = _strip_derived_relation_types(
            schema.get("relation_types") or [],
        )
        schema["constraints"] = _strip_derived_constraints(
            schema.get("constraints") or [],
        )
        axioms = await self._load_export_axioms(
            tenant_id, knowledge_base_id, warnings,
        )
        built = build_exchange_v3_package(
            knowledge_base_id, tenant_id, schema, axioms, warnings,
        )
        filename = f"{knowledge_base_id}_ontology_schema.yaml"
        base = {
            "filename": filename,
            "warnings": built["warnings"],
            "lossless": False,
            "excluded_items": list(built["excluded_items"]),
            "preserved_extensions": list(built["preserved_extensions"]),
            "blocking_unsupported_sections": [],
            "identity_mappings": [],
            "profile": "release",
            "format_version": 3,
        }
        if built["identity_migration_required"]:
            base.update({
                "yaml_text": None,
                "identity_migration_required": True,
                "missing_identity": list(built["missing_identity"]),
            })
            base["warnings"].append(
                "存在缺少稳定身份的条目，请先执行 migrate_compiled_schema_identity"
            )
            return base
        pkg = built["pkg"]
        base.update({
            "yaml_text": dump_exchange_v3(pkg),
            "identity_migration_required": False,
            "schema_fingerprint": exchange_fingerprint(pkg),
        })
        return base

    async def export_compiled_schema_yaml(
        self,
        knowledge_base_id: str,
        tenant_id: str,
        *,
        profile: Optional[str] = None,
        format_version: int = 3,
    ) -> dict:
        """[jonex] Export compiled schema as YAML text.

        ``profile`` 为 None 时保持 legacy v1 导出行为；传入 ``profile="release"``
        走 v3 交换包（阶段一仅支持 release，archive 显式拒绝）。
        """
        tenant_id = require_tenant(tenant_id)
        if profile is not None:
            if format_version != 3:
                raise InvalidParameterError(
                    message="v3 交换包仅支持 format_version=3",
                )
            return await self._export_compiled_schema_v3(
                knowledge_base_id, tenant_id, profile,
            )

        from jonex_core.common.ontology_yaml import (
            dump_yaml, OntologyYamlDocument, YamlAttribute,
            YamlConstraint, YamlEntity, YamlRelation, to_yaml_attr_type,
            ONTOLOGY_YAML_FORMAT_VERSION,
        )

        # 读展开视图后立即剥离派生字段：导出只导出声明，同时保留
        # `get_compiled_schema` 的可替换点（测试/适配层会 monkeypatch 它）。
        schema = await self.get_compiled_schema(
            tenant_id, knowledge_base_id, auto_compile=False,
        )
        if not schema:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology.compiled_schema_not_found",
                    fallback=f"知识库 {knowledge_base_id} 的编译 schema 不存在，请先绑定模板或初始化 schema",
                ),
            )

        warnings: list[str] = []

        # 导出只导出声明；即使存量行里混入了派生字段也在这里剥掉。
        schema = dict(schema)
        schema["entity_types"] = _strip_derived_entity_types(
            schema.get("entity_types") or [],
        )
        schema["relation_types"] = _strip_derived_relation_types(
            schema.get("relation_types") or [],
        )
        schema["constraints"] = _strip_derived_constraints(
            schema.get("constraints") or [],
        )

        # [jonex] Map entity_types → YamlEntity, strip source_object_id and source_attribute_id
        entities: list[YamlEntity] = []
        for et in schema.get("entity_types", []):
            attrs = []
            for attr in et.get("attributes", []):
                db_type = (attr.get("type") or "string").strip()
                yaml_type = to_yaml_attr_type(db_type)
                if yaml_type != db_type:
                    warnings.append(
                        f"entity {et['name']}.{attr['name']}: "
                        f"attr_type={db_type} → YAML type={yaml_type}"
                    )
                attrs.append(YamlAttribute(
                    name=attr["name"],
                    display_name=attr.get("display_name"),
                    description=attr.get("description"),
                    type=yaml_type,
                    required=bool(attr.get("required", False)),
                    is_primary_key=bool(attr.get("is_primary_key", False)),
                    parent_attributes=(
                        list(attr.get("parent_attributes") or []) or None
                    ),
                    enum_values=(
                        list(attr.get("enum_values") or attr.get("values") or []) or None
                    ),
                    physical_name=attr.get("physical_name"),
                    role=attr.get("role"),
                    unit=attr.get("unit"),
                    grain=attr.get("grain"),
                    semantic_sources=(
                        dict(attr["semantic_sources"])
                        if isinstance(attr.get("semantic_sources"), dict) else None
                    ),
                    semantic_conflicts=(
                        dict(attr["semantic_conflicts"])
                        if isinstance(attr.get("semantic_conflicts"), dict) else None
                    ),
                ))
            entities.append(YamlEntity(
                name=et["name"],
                display_name=et.get("display_name"),
                description=et.get("description"),
                aliases=et.get("aliases", []),
                aliases_declared=("aliases" in et),
                attributes=attrs,
                # TBox 构建技能声明：漏传会让「导出 → 导入」往返清空库里的技能链
                extraction_skills=et.get("extraction_skills") or None,
                # T3：deprecated/inactive 需要在导出里保留
                status=et.get("status") or None,
                requirement=(str(et.get("requirement") or "").strip() or None),
                coverage=(
                    dict(et["coverage"]) if isinstance(et.get("coverage"), dict) else None
                ),
            ))

        # [jonex] Map relation_types → YamlRelation, strip source_relation_id
        relations: list[YamlRelation] = []
        for rt in schema.get("relation_types", []):
            relations.append(YamlRelation(
                name=rt["name"],
                source=rt["source"],
                target=rt["target"],
                display_name=rt.get("display_name"),
                description=rt.get("description"),
                aliases=rt.get("aliases", []),
                aliases_declared=("aliases" in rt),
                cardinality=rt.get("cardinality", "custom"),
                inverse_of=rt.get("inverse_of") or None,
                source_types=list(rt.get("source_types") or []),
                target_types=list(rt.get("target_types") or []),
                # T3：关系状态同上
                status=rt.get("status") or None,
                source_column=rt.get("source_column") or None,
                target_column=rt.get("target_column") or None,
                origin=rt.get("origin") or None,
            ))

        # [jonex] Map constraints → YamlConstraint, decompose target_code.
        # 跳过无法分解出 entity/attribute/relation 的约束（纯元数据，无 YAML 语义）。
        constraints: list[YamlConstraint] = []
        for ct in schema.get("constraints", []):
            target_type = ct.get("target_type", "")
            target_code = ct.get("target_code", "")
            if not target_type or not target_code:
                continue
            entity = None
            attribute = None
            relation = None
            if target_type == "entity":
                entity = target_code
            elif target_type == "attribute":
                parts = target_code.split(".", 1)
                entity = parts[0] if parts else None
                attribute = parts[1] if len(parts) > 1 else None
            elif target_type == "relation":
                relation = target_code
            else:
                continue  # unknown target_type, skip

            all_targets: list[str] = []
            for raw_target in [target_code, *(ct.get("target_codes") or [])]:
                value = str(raw_target or "").strip()
                if value and value not in all_targets:
                    all_targets.append(value)
            raw_type = str(ct.get("constraint_type") or "custom").strip()
            yaml_type = _LEGACY_YAML_CONSTRAINT_TYPE_MAP.get(raw_type.lower(), raw_type)
            constraints.append(YamlConstraint(
                type=yaml_type,
                name=ct.get("name") or None,
                entity=entity,
                attribute=attribute,
                relation=relation,
                expression=ct.get("expression"),
                suggestion=ct.get("suggestion"),
                # T3/D12：把编译 schema 的约束启停带进 YAML。
                enabled=ct.get("enabled") if "enabled" in ct else None,
                targets=all_targets if len(all_targets) > 1 else None,
            ))

        disambiguation = schema.get("disambiguation") or {"case_insensitive": True, "alias_merge": True}
        domain = schema.get("template_domain_id") or schema.get("source_type") or "default"

        # T4：编译 YAML 带上公理表（只导出声明；派生字段不落 YAML）。
        axioms = await self._load_export_axioms(
            tenant_id, knowledge_base_id, warnings,
        )

        doc = OntologyYamlDocument(
            # YAML 格式版本固定为 1；schema["schema_version"] 是乐观锁版本（每次编辑自增），
            # 写进 version 会让 ontology builder 等消费方按 "Schema version 1" 校验时整份拒绝。
            version=ONTOLOGY_YAML_FORMAT_VERSION,
            domain=domain,
            entity_types=entities,
            relation_types=relations,
            constraints=constraints,
            disambiguation=disambiguation,
            axioms=axioms,
        )

        yaml_text = dump_yaml(doc)
        filename = f"{knowledge_base_id}_ontology_schema.yaml"

        return {
            "filename": filename,
            "yaml_text": yaml_text,
            "warnings": warnings,
        }

    async def import_compiled_schema_yaml(
        self,
        knowledge_base_id: str,
        tenant_id: str,
        yaml_text: str,
        expected_schema_version: int,
        dry_run: bool = True,
        *,
        snapshot_source: str = "yaml_import",
    ) -> dict:
        """[jonex] Import compiled schema from YAML text.

        Parses YAML, converts to compiled schema DTOs, and either returns a summary
        (dry_run=True) or persists via save_compiled_schema (dry_run=False).

        Returns:
            dict with keys: dry_run, summary, warnings, errors
        """
        from jonex_core.common.ontology_yaml import parse_yaml

        tenant_id = require_tenant(tenant_id)

        import yaml as _yaml_parser
        raw_yaml = _yaml_parser.safe_load(yaml_text)
        if isinstance(raw_yaml, dict) and (
            raw_yaml.get("format") == "jonex-ontology-exchange"
            or raw_yaml.get("version") == 3
        ):
            return await self._import_compiled_schema_v3(
                knowledge_base_id, tenant_id, raw_yaml,
                expected_schema_version, dry_run,
                snapshot_source=snapshot_source,
            )

        # 1. Parse YAML
        doc, validation = parse_yaml(yaml_text)
        if doc is None:
            return {
                "dry_run": dry_run,
                "summary": None,
                "warnings": validation.warnings,
                "errors": validation.errors,
                "lossless": False,
                "excluded_items": [],
                "preserved_extensions": [],
                "blocking_unsupported_sections": [],
                "identity_mappings": [],
            }

        warnings = list(validation.warnings)
        errors = list(validation.errors)

        # [jonex] Check raw YAML for constraints key presence (distinguishes
        # "no constraints section" → keep existing vs "empty constraints" → clear)
        has_constraints_key = isinstance(raw_yaml, dict) and "constraints" in raw_yaml

        # [jonex] Build entity index for constraint target_label resolution
        entity_index: dict[str, dict] = {}
        for ye in doc.entity_types:
            entity_index[ye.name] = {
                "display_name": ye.display_name,
                "attributes": {a.name: a.display_name for a in ye.attributes},
            }

        # 2. Convert entities
        entity_types: list[dict] = []
        for ye in doc.entity_types:
            attrs = []
            for ya in ye.attributes:
                attr_item = {
                    "name": ya.name,
                    "display_name": ya.display_name or ya.name,
                    "description": ya.description or "",
                    "type": ya.type,
                    "required": ya.required,
                    "is_primary_key": ya.is_primary_key,
                    "source_attribute_id": None,  # [jonex] strip tracking field
                }
                # 只在 YAML 显式声明时下传：旧文件缺键时由定义同步保留库内既有配置。
                if ya.parent_attributes is not None:
                    attr_item["parent_attributes"] = list(ya.parent_attributes)
                if ya.enum_values is not None:
                    attr_item["enum_values"] = list(ya.enum_values)
                raw_attr = ya.raw if isinstance(ya.raw, dict) else {}
                for key in ("physical_name", "role", "unit", "grain"):
                    if key in raw_attr:
                        attr_item[key] = getattr(ya, key, None) or ""
                for key in ("semantic_sources", "semantic_conflicts"):
                    value = getattr(ya, key, None)
                    if key in raw_attr and isinstance(value, dict):
                        attr_item[key] = dict(value)
                attrs.append(attr_item)
            entity_item = {
                "name": ye.name,
                "display_name": ye.display_name or ye.name,
                "description": ye.description or "",
                **({"requirement": ye.requirement or ""}
                   if ye.requirement is not None else {}),
                "status": ye.status or "active",  # T3：保留 YAML 显式状态
                **({"aliases": list(ye.aliases)} if ye.aliases_declared else {}),
                "source_object_id": None,  # [jonex] strip tracking field
                "attributes": attrs,
                # 整份交给 save_compiled_schema 落库：不带就会把库里已有的技能链清空
                "extraction_skills": ye.extraction_skills,
            }
            if isinstance(ye.coverage, dict) and ye.coverage:
                entity_item["coverage"] = dict(ye.coverage)
            entity_types.append(entity_item)

        # 3. Convert relations
        relation_types: list[dict] = []
        for yr in doc.relation_types:
            relation_item = {
                "name": yr.name,
                "display_name": yr.display_name or yr.name,
                "description": yr.description or "",
                "status": yr.status or "active",  # T3：保留 YAML 显式状态
                **({"aliases": list(yr.aliases)} if yr.aliases_declared else {}),
                "source": yr.source,
                "target": yr.target,
                "source_relation_id": None,  # [jonex] strip tracking field
                "cardinality": yr.cardinality,
                "source_types": list(yr.source_types or []),
                "target_types": list(yr.target_types or []),
            }
            # 只有 YAML 显式声明 inverse_of（含显式 null/空串）才传键，未声明时
            # 下游同步会保留定义表已有逆关系配置。
            if yr.inverse_of_declared:
                relation_item["inverse_of"] = yr.inverse_of
            for key in ("source_column", "target_column", "origin"):
                value = getattr(yr, key, None)
                if value:
                    relation_item[key] = value
            relation_types.append(relation_item)

        # 4. Convert constraints
        constraints: list[dict] = []
        entity_codes_for_constraint = {ye.name for ye in doc.entity_types}
        relation_codes_for_constraint = {yr.name for yr in doc.relation_types}
        for yc in doc.constraints:
            target_type, target_code = _yaml_constraint_target(
                yc,
                entity_codes=entity_codes_for_constraint,
                relation_codes=relation_codes_for_constraint,
            )
            if not target_type or not target_code:
                warnings.append(f"跳过无法解析 target 的约束: type={yc.type}")
                continue
            target_label = _resolve_constraint_label(yc, entity_index, target_type, target_code)
            constraint_name = (yc.name or "").strip() or _derive_constraint_name(yc, target_code)
            all_targets = [target_code]
            for raw_target in (yc.targets or []):
                value = str(raw_target or "").strip()
                if value and value not in all_targets:
                    all_targets.append(value)
            constraint_item = {
                "name": constraint_name,
                "target_type": target_type,
                "target_code": target_code,
                "target_label": target_label,
                "constraint_type": yc.type,
                "expression": yc.expression or "",
                "suggestion": yc.suggestion or "",
                # T3/D12：YAML 缺键 = 启用。显式写 true，避免 save 的
                # `_carry_over_constraint_enabled` 把同名的历史停用状态带回来。
                "enabled": yc.enabled is not False,
            }
            if len(all_targets) > 1:
                constraint_item["target_codes"] = all_targets
            constraints.append(constraint_item)

        # [jonex] Constraint handling: no section → keep existing; section present → replace
        final_constraints: Optional[list[dict]] = constraints if has_constraints_key else None

        # 解析错误/层级不变量/约束组合在 dry-run 也暴露，正式导入前统一阻断。
        preview_entities: list[dict] = []
        preview_relations: list[dict] = []
        preview_constraints: list[dict] = []
        if not errors:
            try:
                preview_entities = self._normalize_entity_types(entity_types)
                preview_relations = self._normalize_relation_types(
                    relation_types, preview_entities,
                )
                if final_constraints is not None:
                    preview_constraints = self._normalize_constraints(
                        final_constraints, preview_entities, preview_relations,
                    )
                errors.extend(_validate_compiled_hierarchy(preview_entities))
                errors.extend(_validate_compiled_constraints(preview_constraints))
            except InvalidParameterError as exc:
                errors.append(exc.message)
        if errors and not dry_run:
            raise InvalidParameterError(
                message="YAML 校验失败，未导入",
                details={"errors": errors},
            )

        # Build summary
        if final_constraints is None:
            constraint_mode = "keep_existing"
        elif not constraints:
            constraint_mode = "clear"
        else:
            constraint_mode = "replace"

        summary = {
            "entity_types_count": len(entity_types),
            "attributes_count": sum(
                len(e.get("attributes") or []) for e in entity_types
            ),
            "relation_types_count": len(relation_types),
            "constraints_count": len(constraints),
            "constraints_mode": constraint_mode,
            "axioms_count": len(doc.axioms or []),
            "schema_version": doc.version,
            "domain": doc.domain,
        }

        # T4：编译 YAML 顶层 axioms 段 → 公理表（复用同一套校验/合并语义）。
        # 预演必须基于与运行期一致的合并视图（新 YAML KB 行 + 既有数据源行），
        # 不能只看 YAML 自身，否则多数据源 KB 上的引用会被误判/漏判。
        axiom_override: Optional[dict] = None
        abstract_active = False
        if dry_run and not errors:
            state = await self._abstract_active_best_effort(tenant_id, knowledge_base_id)
            if state is True:
                abstract_active = True
                errors.append(
                    "该知识库已启用抽象 schema（概念对齐层），知识库级 schema 不可直接写入；"
                    "请先在抽象 schema 编辑器中修改或停用后再导入",
                )
        if doc.axioms and not errors:
            # active 抽象 schema 时交给 save_compiled_schema 返回统一 1003，
            # 不在预演阶段用另一种错误抢先拦截。
            if not dry_run:
                abstract_active = (
                    await self._abstract_projection(tenant_id, knowledge_base_id) is not None
                )
            if not abstract_active:
                axiom_override = await self._yaml_axiom_schema_override(
                    tenant_id, knowledge_base_id,
                    preview_entities, preview_relations,
                    doc.disambiguation,
                )

        def _axiom_service():
            from .ontology_reasoning.axiom_service import AxiomService
            return AxiomService()

        if dry_run:
            axiom_result = None
            if doc.axioms and not errors and axiom_override is not None:
                axiom_result = await _axiom_service().import_axiom_list(
                    tenant_id, knowledge_base_id, doc.axioms,
                    dry_run=True, mode="merge", schema_override=axiom_override,
                )
            return {
                "dry_run": True,
                "summary": summary,
                "warnings": warnings,
                "errors": errors,
                "lossless": False,
                "excluded_items": [],
                "preserved_extensions": [],
                "blocking_unsupported_sections": [],
                "identity_mappings": [],
                **({"axioms": axiom_result} if axiom_result else {}),
            }

        # 正式导入前先按 schema_override 预演公理/规则校验，避免 schema 落库后
        # 公理校验失败留下半成品（后续重试还会撞乐观锁 409）。
        if doc.axioms and axiom_override is not None:
            axiom_preview = await _axiom_service().import_axiom_list(
                tenant_id, knowledge_base_id, doc.axioms,
                dry_run=True, mode="merge", schema_override=axiom_override,
            )
            preview_violations = [
                issue for issue in (axiom_preview.get("issues") or [])
                if str(issue.get("severity") or "") == "Violation"
            ]
            if preview_violations:
                raise InvalidParameterError(
                    message="公理或受影响的推理规则校验失败，未导入",
                    details={
                        "issues": preview_violations[:50],
                        "affected_rules": axiom_preview.get("affected_rules") or [],
                    },
                )

        # 5. Persist via existing save_compiled_schema
        result = await self.save_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            entity_types=entity_types,
            relation_types=relation_types,
            constraints=final_constraints,
            expected_schema_version=expected_schema_version,
            edited_by=None,
            snapshot_source=snapshot_source,
        )

        axiom_result = None
        if doc.axioms:
            # 与预演使用同一份合成 override，避免定义同步失败/差异导致正式写入
            # 换成另一套解析视图而在 schema 提交后才失败。
            axiom_result = await _axiom_service().import_axiom_list(
                tenant_id, knowledge_base_id, doc.axioms,
                dry_run=False, mode="merge",
                schema_override=axiom_override,
            )

        return {
            "dry_run": False,
            "summary": summary,
            "warnings": warnings,
            "errors": errors,
            "schema_version": result.get("schema_version"),
            "lossless": False,
            "excluded_items": [],
            "preserved_extensions": [],
            "blocking_unsupported_sections": [],
            "identity_mappings": [],
            **({"axioms": axiom_result} if axiom_result else {}),
        }

    async def _import_compiled_schema_v3(
        self,
        knowledge_base_id: str,
        tenant_id: str,
        raw_yaml: dict,
        expected_schema_version: int,
        dry_run: bool,
        *,
        snapshot_source: str = "yaml_import",
    ) -> dict:
        from jonex_core.common.ontology_exchange_v3 import parse_exchange_v3
        from .ontology_exchange_adapter import apply_exchange_v3_package

        pkg, report = parse_exchange_v3(raw_yaml)
        report_warnings = list(report.warnings)
        report_fields = {
            "lossless": False,
            "excluded_items": list(report.excluded_items),
            "preserved_extensions": list(report.preserved_extensions),
            "blocking_unsupported_sections": list(report.blocking_unsupported_sections),
            "identity_mappings": list(report.identity_mappings),
        }
        if pkg is None:
            errors = list(report_warnings) or ["v3 交换包校验失败"]
            return {
                "dry_run": dry_run,
                "summary": None,
                "warnings": report_warnings,
                "errors": errors,
                **report_fields,
            }
        mapped = apply_exchange_v3_package(pkg)
        if mapped["errors"]:
            return {
                "dry_run": dry_run,
                "summary": None,
                "warnings": report_warnings,
                "errors": list(mapped["errors"]),
                **report_fields,
            }
        summary = {
            "entity_types_count": len(mapped["entity_types"]),
            "relation_types_count": len(mapped["relation_types"]),
            "constraints_count": len(mapped["constraints"]),
            "constraints_mode": "replace" if mapped["constraints"] else "clear",
            "axioms_count": len(mapped["axioms"]),
            "schema_version": pkg.version,
            "domain": pkg.domain.id,
            "profile": pkg.profile,
        }
        axiom_override = {
            "entity_types": mapped["entity_types"],
            "relation_types": mapped["relation_types"],
            "disambiguation": mapped["disambiguation"],
        }

        def _axiom_service():
            from .ontology_reasoning.axiom_service import AxiomService
            return AxiomService()

        if dry_run:
            axiom_result = None
            if mapped["axioms"]:
                axiom_result = await _axiom_service().import_axiom_list(
                    tenant_id, knowledge_base_id, mapped["axioms"],
                    dry_run=True, mode="merge", schema_override=axiom_override,
                )
            return {
                "dry_run": True,
                "summary": summary,
                "warnings": report_warnings,
                "errors": [],
                **report_fields,
                **({"axioms": axiom_result} if axiom_result else {}),
            }

        result = await self.save_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            entity_types=mapped["entity_types"],
            relation_types=mapped["relation_types"],
            constraints=mapped["constraints"],
            expected_schema_version=expected_schema_version,
            edited_by=None,
            snapshot_source=snapshot_source,
        )
        axiom_result = None
        if mapped["axioms"]:
            axiom_result = await _axiom_service().import_axiom_list(
                tenant_id, knowledge_base_id, mapped["axioms"],
                dry_run=False, mode="merge",
            )
        return {
            "dry_run": False,
            "summary": summary,
            "warnings": report_warnings,
            "errors": [],
            "schema_version": result.get("schema_version"),
            **report_fields,
            **({"axioms": axiom_result} if axiom_result else {}),
        }

    async def migrate_compiled_schema_identity(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        expected_schema_version: Optional[int],
        dry_run: bool = True,
    ) -> dict:
        """为存量 compiled schema 条目生成并持久化稳定 id（显式身份迁移）。"""
        tenant_id = require_tenant(tenant_id)
        schema = await self.get_compiled_schema(
            tenant_id, knowledge_base_id, auto_compile=False,
        )
        if not schema:
            raise ResourceNotFoundError(
                message=f"知识库 {knowledge_base_id} 的编译 schema 不存在",
            )
        current_version = int(schema.get("schema_version") or 1)
        if expected_schema_version is not None and int(expected_schema_version) != current_version:
            raise ResourceConflictError(
                message=f"schema_version 冲突: expected={expected_schema_version} current={current_version}",
            )
        entity_types = json.loads(json.dumps(schema.get("entity_types") or []))
        relation_types = json.loads(json.dumps(schema.get("relation_types") or []))
        constraints = json.loads(json.dumps(schema.get("constraints") or []))
        mappings: list[dict] = []

        def new_id(prefix: str) -> str:
            return f"{prefix}_{uuid.uuid4().hex[:16]}"

        for entity in entity_types:
            if isinstance(entity, dict) and not entity.get("id"):
                entity["id"] = new_id("ent")
                mappings.append({
                    "kind": "entity", "name": entity.get("name"),
                    "old_id": None, "new_id": entity["id"],
                })
            for attr in (entity.get("attributes") or []) if isinstance(entity, dict) else []:
                if isinstance(attr, dict) and not attr.get("id"):
                    attr["id"] = new_id("attr")
                    mappings.append({
                        "kind": "attribute",
                        "name": f"{entity.get('name')}.{attr.get('name')}",
                        "old_id": None, "new_id": attr["id"],
                    })
        for relation in relation_types:
            if isinstance(relation, dict) and not relation.get("id"):
                relation["id"] = new_id("rel")
                mappings.append({
                    "kind": "relation", "name": relation.get("name"),
                    "old_id": None, "new_id": relation["id"],
                })
        for constraint in constraints:
            if isinstance(constraint, dict) and not constraint.get("id"):
                constraint["id"] = new_id("cst")
                mappings.append({
                    "kind": "constraint", "name": constraint.get("name"),
                    "old_id": None, "new_id": constraint["id"],
                })

        if dry_run or not mappings:
            return {
                "dry_run": dry_run,
                "schema_version": current_version,
                "identity_mappings": mappings,
                "requires_migration": bool(mappings),
            }
        result = await self.save_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            entity_types=entity_types,
            relation_types=relation_types,
            constraints=constraints,
            expected_schema_version=current_version,
            edited_by=None,
            snapshot_source="identity_migration",
        )
        return {
            "dry_run": False,
            "schema_version": result.get("schema_version"),
            "identity_mappings": mappings,
            "requires_migration": True,
        }

    async def reseed_from_template(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        template_scenario_id: str,
        template_domain_id: Optional[str] = None,
        source_type: str = "business_template",
        apply_to_documents: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)

        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            await repo.upsert_binding(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                template_domain_id=template_domain_id,
                template_scenario_id=template_scenario_id,
                source_type=source_type,
            )
            await session.commit()

        # reseed 是丢弃人工编辑的唯一入口：强制重编译（force=True）
        compiled = await self.compile_for_knowledge_base(tenant_id, knowledge_base_id, force=True)

        # [jonex] 阶段2：可选顺带把该 KB 文档置 PENDING（对账被动按新 schema 重抽）
        if apply_to_documents:
            try:
                from ..repository import KnowledgeDocumentRepository

                async with get_db_session() as session:
                    doc_repo = KnowledgeDocumentRepository(session)
                    stats = await doc_repo.reset_ontology_for_kb(
                        tenant_id, knowledge_base_id,
                        target_schema_version=compiled.get("schema_version"),
                    )
                    await session.commit()
                compiled = {
                    **compiled,
                    "documents_matched": stats.get("matched", 0),
                    "documents_queued": stats.get("reset", 0),
                }
            except Exception as e:
                logger.warning("reseed apply_to_documents failed kb=%s: %s", knowledge_base_id, e)
                compiled = {**compiled, "apply_error": str(e)[:500]}

        return compiled

    async def list_impacted_knowledge_bases(
        self,
        tenant_id: str,
        template_scenario_id: str,
    ) -> list[dict]:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            bindings = await repo.list_by_template_scenario(tenant_id, template_scenario_id)
            items = []
            for binding in bindings:
                schema = await repo.get_compiled_schema(tenant_id, binding.knowledge_base_id)
                items.append({
                    "tenant_id": binding.tenant_id,
                    "knowledge_base_id": binding.knowledge_base_id,
                    "schema_outdated": schema is None or schema.sync_status == "outdated",
                })
            return items

    async def react_to_publish(self, tenant_id: str, template_scenario_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = OntologySchemaRepository(session)
            bindings = await repo.list_by_template_scenario(tenant_id, template_scenario_id)
            outdated = []
            for binding in bindings:
                changed = await repo.mark_schema_outdated(tenant_id, binding.knowledge_base_id)
                if changed:
                    outdated.append(binding.knowledge_base_id)
            await session.commit()

        for knowledge_base_id in outdated:
            await self.invalidate_cache(tenant_id, knowledge_base_id)

        logger.info(
            "react_to_publish scenario=%s marked %d KB schemas outdated",
            template_scenario_id,
            len(outdated),
        )
        return {"outdated_kbs": outdated, "recompiled_kbs": [], "reset_documents": 0}

    def _compile_from_scenario(
        self,
        scenario: ScenarioDef,
        source_type: str = "business_template",
    ) -> dict:
        entity_types: list[dict] = []
        for obj in scenario.objects:
            code = obj.ontology_code or self._slugify(obj.name)
            entity_types.append({
                "name": code,
                "display_name": obj.name,
                "description": obj.description or "",
                "status": _normalize_editor_status(obj.status),
                **({"aliases": list(obj.aliases)} if obj.aliases else {}),
                "source_object_id": obj.id,
                "attributes": [
                    {
                        "name": attr.ontology_code or self._slugify(attr.attr_name),
                        "display_name": attr.attr_name,
                        "description": attr.description or "",
                        "type": attr.attr_type,
                        "required": attr.is_required,
                        "is_primary_key": bool(attr.is_primary_key),
                        "source_attribute_id": attr.id,
                    }
                    for attr in obj.attributes
                ],
            })

        relation_types: list[dict] = []
        for rel in scenario.relations:
            source_name = self._resolve_entity_code(rel.source_object_id, scenario.objects)
            target_name = self._resolve_entity_code(rel.target_object_id, scenario.objects)
            if not source_name or not target_name:
                logger.warning("Skip relation %s due to unresolved endpoints", rel.id)
                continue
            relation_types.append({
                "name": rel.ontology_code or self._slugify(rel.name),
                "display_name": rel.name,
                "description": rel.description or "",
                "status": _normalize_editor_status(rel.status),
                **({"aliases": list(rel.aliases)} if rel.aliases else {}),
                "source": source_name,
                "target": target_name,
                "source_relation_id": rel.id,
                "cardinality": _normalize_cardinality(rel.relation_type),
                # [jonex] P1：模板场景侧无 inverse_of/多态端点概念，缺键表示
                # 未声明（同步保留定义表已有逆关系配置）。
                "source_types": [],
                "target_types": [],
            })

        return {
            "template_domain_id": scenario.domain_id,
            "template_scenario_id": scenario.scenario_id,
            "source_type": source_type,
            "source_version": scenario.version,
            "source_hash": scenario.structure_hash,
            "entity_types": entity_types,
            "relation_types": relation_types,
            "constraints": [],
            "disambiguation": {"case_insensitive": True, "alias_merge": True},
            "prompt_schema": self._build_prompt_schema(entity_types, relation_types),
            "compiled_at": datetime.now(timezone.utc).isoformat(),
        }

    async def _compile_from_yaml_fallback(self) -> dict:
        try:
            from jonex_core.capability.atomic.ontology.registry import OntologyRegistry

            registry = OntologyRegistry()
            schema = registry.load(ONTOLOGY_SCHEMA_FALLBACK_PATH)

            entity_types = [
                {
                    "name": entity_type.name,
                    "display_name": entity_type.name,
                    "description": "",
                    "status": "active",
                    "aliases": entity_type.aliases,
                    "source_object_id": None,
                    "extraction_skills": entity_type.extraction_skills,
                    "attributes": [
                        {
                            "name": attr.name,
                            "display_name": attr.name,
                            # [jonex] P0-fix：透传 YAML 语义说明（此前硬编码 ""，
                            # Redis 编译档属性说明全空 → 抽取 prompt 属性表
                            # 只剩属性名，LLM 不填 attributes）。
                            "description": attr.description or "",
                            "type": attr.type,
                            "required": attr.required,
                            "is_primary_key": False,
                            "source_attribute_id": None,
                        }
                        for attr in entity_type.attributes
                    ],
                }
                for entity_type in schema.entity_types
            ]
            relation_types = [
                {
                    "name": relation_type.name,
                    "display_name": relation_type.display_name or relation_type.name,
                    # [jonex] P0-fix：透传 YAML 语义说明（此前硬编码 ""，
                    # _writeback_custom_kg 的 rel_desc 读完整 compiled 档 →
                    # LightRAG 图里 TBox 内关系描述恒空）
                    "description": relation_type.description or "",
                    "status": "active",
                    "aliases": [],
                    "source": relation_type.source,
                    "target": relation_type.target,
                    "source_relation_id": None,
                    "cardinality": relation_type.cardinality or "custom",
                    "inverse_of": relation_type.inverse_of,
                    "source_types": list(relation_type.source_types or []),
                    "target_types": list(relation_type.target_types or []),
                }
                for relation_type in schema.relation_types
            ]

            return {
                "template_domain_id": None,
                "template_scenario_id": None,
                "source_type": "yaml_default",
                "source_version": 1,
                "source_hash": None,
                "entity_types": entity_types,
                "relation_types": relation_types,
                "constraints": [],
                "disambiguation": {"case_insensitive": True, "alias_merge": True},
                # [jonex] P10 批 2.9：无条件走 _build_prompt_schema——旧实现
                # `prompt or ...` 被 to_prompt_json 非空输出短路，而
                # to_prompt_json 不含 extraction_skills（P9 遗留 bug），
                # yaml_default KB 的 compiled 档 prompt_schema 恒缺技能声明
                # → NativeOntologyExtractor 的技能链 decl_map 恒空、静默跳过
                # （Redis 实测确认）。_build_prompt_schema 字段集是
                # to_prompt_json 的超集（+extraction_skills），prompt 渲染
                # 只取 name 列表，行为零变化。
                "prompt_schema": self._build_prompt_schema(entity_types, relation_types),
                "compiled_at": datetime.now(timezone.utc).isoformat(),
            }
        except Exception as e:
            logger.error("YAML fallback compile failed: %s", e)
            raise

    def _normalize_entity_types(self, entity_types: list[dict]) -> list[dict]:
        normalized: list[dict] = []
        names_seen: set[str] = set()
        display_names_seen: set[str] = set()

        for index, item in enumerate(entity_types, start=1):
            name = self._require_name(item.get("name"), f"entity_types[{index}].name")
            if name.lower() in names_seen:
                raise InvalidParameterError(message=translate("err.ontology.entity_code_duplicate", params={"name": name}, fallback=f"实体编码重复: {name}")  )  # 原消息)
            names_seen.add(name.lower())

            # 显示名（对象名称）在同 KB 内唯一，与 name 编码唯一性分开校验
            display_name = (item.get("display_name") or name).strip()
            if display_name in display_names_seen:
                raise InvalidParameterError(message=translate("err.ontology.entity_name_duplicate", params={"name": display_name}, fallback=f"对象名称重复: {display_name}"))
            display_names_seen.add(display_name)

            attr_names_seen: set[str] = set()
            attributes = []
            for attr_index, attr in enumerate(item.get("attributes") or [], start=1):
                attr_name = self._require_name(attr.get("name"), f"entity_types[{index}].attributes[{attr_index}].name")
                if attr_name.lower() in attr_names_seen:
                    raise InvalidParameterError(message=translate("err.ontology.attr_code_duplicate", params={"name": name, "attr_name": attr_name}, fallback=f"实体 {name} 下属性编码重复: {attr_name}")  )  # 原消息)
                attr_names_seen.add(attr_name.lower())
                attr_type = (attr.get("type") or "string").strip().lower()
                if attr_type not in VALID_ATTR_TYPES:
                    raise InvalidParameterError(message=translate("err.ontology.invalid_attr_type", params={"name": name, "attr_name": attr_name, "attr_type": attr_type}, fallback=f"属性类型不合法: {name}.{attr_name}={attr_type}")  )  # 原消息)
                attr_item = {
                    "name": attr_name,
                    "display_name": (attr.get("display_name") or attr_name).strip(),
                    "description": (attr.get("description") or "").strip(),
                    "type": attr_type,
                    "required": bool(attr.get("required")),
                    "is_primary_key": bool(attr.get("is_primary_key")),
                    "source_attribute_id": attr.get("source_attribute_id"),
                    # 父属性（属性自身列）：缺省时不补键，保留「未提供」语义供同步判断。
                    **({"parent_attributes": _dedupe_strings(attr.get("parent_attributes") or [])}
                       if "parent_attributes" in attr else {}),
                    # 枚举值兼容：新字段 enum_values 与旧字段 values 任一存在即保留。
                    **({"enum_values": _dedupe_strings(
                        attr.get("enum_values") or attr.get("values") or []
                    )} if ("enum_values" in attr or "values" in attr) else {}),
                    # 物理列名（catalog 原名，可能带空格/大写）。属性名是归一后的 slug，
                    # ② NL→SQL 生成 SQL 时必须用物理名 —— 白名单丢了就会拿 slug 去查
                    # 一张没有该列的表（2026-10-23 BIRD 实测）。
                    **({"physical_name": str(attr.get("physical_name") or "")}
                       if "physical_name" in attr else {}),
                    **({"role": str(attr.get("role") or "").strip()[:32]}
                       if "role" in attr else {}),
                    **({"unit": str(attr.get("unit") or "").strip()[:64]}
                       if "unit" in attr else {}),
                    **({"grain": str(attr.get("grain") or "").strip()[:64]}
                       if "grain" in attr else {}),
                    **({"values": _dedupe_strings(attr["values"])[:50]}
                       if attr.get("values") else {}),
                    **({"id": str(attr["id"])} if attr.get("id") else {}),
                    **({"iri": str(attr["iri"])} if attr.get("iri") else {}),
                    **({"enum_values": _dedupe_strings(attr["enum_values"])}
                       if isinstance(attr.get("enum_values"), list) else {}),
                    **({"extensions": dict(attr["extensions"])}
                       if isinstance(attr.get("extensions"), dict) else {}),
                }
                # N1-5：编辑器保存视为人工确认；显式来源原样保留（不把 derived 升级）。
                if isinstance(attr.get("semantic_sources"), dict):
                    attr_item["semantic_sources"] = dict(attr["semantic_sources"])
                if isinstance(attr.get("semantic_conflicts"), dict):
                    attr_item["semantic_conflicts"] = dict(attr["semantic_conflicts"])
                attributes.append(_mark_manual_semantics(attr_item))

            normalized.append({
                "name": name,
                "display_name": display_name,
                "description": (item.get("description") or "").strip(),
                # 缺键表示未声明（同步保留定义表现值），显式空串表示清空。
                **({"requirement": (item.get("requirement") or "").strip()}
                   if "requirement" in item else {}),
                "status": _normalize_editor_status(item.get("status")),
                # 缺键保留“未声明”语义（YAML/模板未写 aliases 不清空定义层已有别名）。
                **({"aliases": _dedupe_strings(item.get("aliases") or [])}
                   if "aliases" in item else {}),
                "source_object_id": item.get("source_object_id"),
                "attributes": attributes,
                # [jonex] P1：TBox 构建技能声明透传（否则保存路径静默丢弃）
                "extraction_skills": item.get("extraction_skills"),
                # 日期覆盖（{from, to}）：发布时由 spec 注入；编辑器/回滚保存重归一化
                # 时不能丢 —— 丢了运行时就无法做「问题期间 vs 数据覆盖」校验。
                **({"coverage": dict(item["coverage"])}
                   if isinstance(item.get("coverage"), dict) else {}),
                **({"id": str(item["id"])} if item.get("id") else {}),
                **({"iri": str(item["iri"])} if item.get("iri") else {}),
                **({"module_id": str(item["module_id"])} if item.get("module_id") else {}),
                **({"extensions": dict(item["extensions"])}
                   if isinstance(item.get("extensions"), dict) else {}),
            })

        return normalized

    def _normalize_relation_types(self, relation_types: list[dict], entity_types: list[dict]) -> list[dict]:
        normalized: list[dict] = []
        names_seen: set[str] = set()
        entity_lookup = {item["name"].lower(): item["name"] for item in entity_types}

        # [jonex] P1（M1）：预处理收集全部 relation name，供 inverse_of 冲突/互指校验
        all_names: dict[str, str] = {}
        for index, item in enumerate(relation_types, start=1):
            raw_name = self._require_name(item.get("name"), f"relation_types[{index}].name")
            all_names[raw_name.lower()] = raw_name

        # name → inverse_of 映射（互指检测用，大小写不敏感）
        inverse_by_name: dict[str, str] = {}
        inverse_sources: dict[str, str] = {}
        for item in relation_types:
            raw_inverse = (item.get("inverse_of") or "").strip()
            item_name = (item.get("name") or "").strip()
            if item_name and raw_inverse:
                inverse_by_name[item_name.lower()] = raw_inverse
                canonical_target = all_names.get(raw_inverse.lower())
                if canonical_target:
                    target_key = canonical_target.lower()
                    existing_source = inverse_sources.get(target_key)
                    if existing_source and existing_source.lower() != item_name.lower():
                        raise InvalidParameterError(
                            message=translate(
                                "err.ontology.inverse_of_conflict",
                                params={"name": item_name, "inverse_of": canonical_target},
                                fallback=f"关系 {canonical_target} 的逆关系已被 {existing_source} 占用，关系 {item_name} 不能同时指向它",
                            ),
                            details={
                                "field": "inverse_of",
                                "relation_code": item_name,
                                "target": canonical_target,
                                "conflict_with": existing_source,
                            },
                        )
                    inverse_sources[target_key] = item_name

        for index, item in enumerate(relation_types, start=1):
            name = self._require_name(item.get("name"), f"relation_types[{index}].name")
            if name.lower() in names_seen:
                raise InvalidParameterError(message=translate("err.ontology.relation_code_duplicate", params={"name": name}, fallback=f"关系编码重复: {name}")  )  # 原消息)
            names_seen.add(name.lower())

            raw_source = self._require_name(item.get("source"), f"relation_types[{index}].source")
            raw_target = self._require_name(item.get("target"), f"relation_types[{index}].target")
            source = entity_lookup.get(raw_source.lower())
            target = entity_lookup.get(raw_target.lower())
            if source is None:
                raise InvalidParameterError(message=translate("err.ontology.relation_source_missing", params={"name": name, "source": raw_source}, fallback=f"关系 {name} 的 source 不存在: {raw_source}")  )  # 原消息)
            if target is None:
                raise InvalidParameterError(message=translate("err.ontology.relation_target_missing", params={"name": name, "target": raw_target}, fallback=f"关系 {name} 的 target 不存在: {raw_target}")  )  # 原消息)

            cardinality = _normalize_cardinality(item.get("cardinality") or "custom")
            if cardinality not in VALID_CARDINALITY:
                raise InvalidParameterError(message=translate("err.ontology.invalid_cardinality", params={"name": name, "cardinality": cardinality}, fallback=f"关系基数不合法: {name}={cardinality}")  )  # 原消息)

            # inverse_of 校验：新口径允许填真实关系编码（双方互指也允许），
            # 同时兼容存量 Studio / YAML 的虚拟逆名（不在现有关系编码集合内）。
            inverse_of = (item.get("inverse_of") or "").strip() or None
            if inverse_of:
                if inverse_of.lower() == name.lower():
                    raise InvalidParameterError(message=translate("err.ontology.inverse_of_self", params={"name": name}, fallback=f"关系 {name} 的 inverse_of 不能指向自身")  )  # 原消息)
                canonical_inverse = all_names.get(inverse_of.lower())
                if canonical_inverse:
                    target_inverse = inverse_by_name.get(canonical_inverse.lower())
                    # 目标关系若指向第三方（既非空、也非当前关系）→ 冲突。
                    if target_inverse and target_inverse.lower() != name.lower():
                        raise InvalidParameterError(
                            message=translate(
                                "err.ontology.inverse_of_conflict",
                                params={"name": name, "inverse_of": canonical_inverse},
                                fallback=f"关系 {name} 的逆关系 {canonical_inverse} 已指向 {target_inverse}",
                            ),
                            details={
                                "field": "inverse_of",
                                "relation_code": canonical_inverse,
                                "conflict_with": target_inverse,
                            },
                        )
                    inverse_of = canonical_inverse
                    # 单侧声明 / 双向互指均合法。
                # 不在 all_names 中 → 存量虚拟逆名，保持兼容不报冲突。

            source_types = _dedupe_strings(item.get("source_types") or [])
            target_types = _dedupe_strings(item.get("target_types") or [])
            canonical_source_types: list[str] = []
            for type_name in source_types:
                canonical = entity_lookup.get(type_name.lower())
                if canonical is None:
                    raise InvalidParameterError(message=translate("err.ontology.source_type_missing", params={"name": name, "type": type_name}, fallback=f"关系 {name} 的 source_types 越界: {type_name}")  )  # 原消息)
                canonical_source_types.append(canonical)
            canonical_target_types: list[str] = []
            for type_name in target_types:
                canonical = entity_lookup.get(type_name.lower())
                if canonical is None:
                    raise InvalidParameterError(message=translate("err.ontology.target_type_missing", params={"name": name, "type": type_name}, fallback=f"关系 {name} 的 target_types 越界: {type_name}")  )  # 原消息)
                canonical_target_types.append(canonical)
            source_types = _dedupe_strings(canonical_source_types)
            target_types = _dedupe_strings(canonical_target_types)
            # 数组是单值超集，须包含 source/target 单值
            if source_types and source not in source_types:
                raise InvalidParameterError(message=translate("err.ontology.source_types_missing_single", params={"name": name, "source": source}, fallback=f"关系 {name} 的 source_types 必须包含 source 单值: {source}")  )  # 原消息)
            if target_types and target not in target_types:
                raise InvalidParameterError(message=translate("err.ontology.target_types_missing_single", params={"name": name, "target": target}, fallback=f"关系 {name} 的 target_types 必须包含 target 单值: {target}")  )  # 原消息)

            relation_item = {
                "name": name,
                "display_name": (item.get("display_name") or name).strip(),
                "description": (item.get("description") or "").strip(),
                "status": _normalize_editor_status(item.get("status")),
                **({"aliases": _dedupe_strings(item.get("aliases") or [])}
                   if "aliases" in item else {}),
                "source": source,
                "target": target,
                "source_relation_id": item.get("source_relation_id"),
                "cardinality": cardinality,
                "source_types": source_types,
                "target_types": target_types,
                # join 键（P0-2）：生成器算出来的两个端点列 + 来源档。
                # **缺省是 None** —— 存量行、YAML 导入、旧版前端保存都走这条，
                # 不能因为它们没带就让整个保存失败。
                "source_column": (item.get("source_column") or None),
                "target_column": (item.get("target_column") or None),
                "origin": (item.get("origin") or None),
                **({"id": str(item["id"])} if item.get("id") else {}),
                **({"iri": str(item["iri"])} if item.get("iri") else {}),
                **({"module_id": str(item["module_id"])} if item.get("module_id") else {}),
                **({"extensions": dict(item["extensions"])}
                   if isinstance(item.get("extensions"), dict) else {}),
            }
            # 只在入参显式携带 inverse_of 键时写回：模板/YAML 未声明该键表示
            # 「保留定义表已有配置」，显式 null/空串才表示清空。
            if "inverse_of" in item:
                relation_item["inverse_of"] = inverse_of
            normalized.append(relation_item)

        return normalized

    @staticmethod
    def _strip_legacy_stub(constraints: Optional[list[dict]]) -> list[dict]:
        """过滤掉无 target_code 的历史 stub 约束（如 {"type":"entity","severity":"warning"}）。

        用于 constraints=None（保留）路径，避免旧 stub 永久驻留。
        """
        result: list[dict] = []
        for item in constraints or []:
            if isinstance(item, dict) and (item.get("target_code") or "").strip():
                result.append(item)
        return result

    @staticmethod
    def _carry_over_constraint_enabled(
        constraints: list[dict],
        stored: list[dict] | None,
    ) -> list[dict]:
        """入参缺 `enabled` 时，按 name 继承**已存行**的启用状态。

        P1-4 的跨层防护：画布等旧客户端把约束重建成固定 7 键对象（没有
        `enabled`），`_normalize_constraints` 的 fail-open（缺字段 = 启用）
        会让一次与约束无关的保存把人工 `disable` 静默翻回启用。这里在
        归一化前按约束 `name` 从同 (kb, ds) 的已存行补回：

        - 入参显式带 `enabled` → 原样保留（入参永远赢）；
        - 存储行有该 name 且带 `enabled` → 复制其布尔语义（只有显式 False
          是停用，与读取侧同口径）；
        - 新 name / 存储行本身缺键 / 没有存储行 → 不带键，交由归一化默认
          True（与今天逐字节相同的行为）。

        纯函数：不读库、不改入参。
        """
        if not constraints:
            return constraints
        by_name = {
            str(item.get("name")): item
            for item in stored or []
            if isinstance(item, dict) and item.get("name")
        }
        out: list[dict] = []
        for item in constraints:
            if not isinstance(item, dict) or "enabled" in item:
                out.append(item)
                continue
            old = by_name.get(str(item.get("name")))
            if isinstance(old, dict) and "enabled" in old:
                out.append({**item, "enabled": old.get("enabled") is not False})
            else:
                out.append(item)
        return out

    @staticmethod
    def _filter_constraints_for_schema(
        constraints: list[dict], entity_types: list[dict], relation_types: list[dict],
    ) -> list[dict]:
        """保留目标仍存在的约束（导入省略 constraints 段时不留下悬空 active 约束）。"""
        entity_codes = {str(e.get("name") or "").lower() for e in entity_types or []}
        relation_codes = {str(r.get("name") or "").lower() for r in relation_types or []}
        attribute_codes = {
            f"{str(e.get('name') or '').lower()}.{str(a.get('name') or '').lower()}"
            for e in entity_types or []
            for a in (e.get("attributes") or [])
            if isinstance(a, dict) and a.get("name")
        }

        def valid_targets(target_type: str, raw_targets: list[str]) -> list[str]:
            kind = "entity" if target_type in ("entity", "object") else target_type
            allowed = {
                "entity": entity_codes,
                "attribute": attribute_codes,
                "relation": relation_codes,
            }.get(kind)
            if allowed is None:
                return []
            result: list[str] = []
            for raw in raw_targets:
                value = str(raw or "").strip()
                if value and value.lower() in allowed and value not in result:
                    result.append(value)
            return result

        result: list[dict] = []
        for item in constraints or []:
            if not isinstance(item, dict):
                continue
            target_type = str(item.get("target_type") or "").strip().lower()
            raw_targets = [
                str(item.get("target_code") or "").strip(),
                *[str(t or "").strip() for t in (item.get("target_codes") or [])],
            ]
            kept = valid_targets(target_type, [t for t in raw_targets if t])
            if not kept:
                logger.warning(
                    "丢弃目标已不存在的保留约束 name=%s target_type=%s targets=%s",
                    item.get("name"), target_type, raw_targets,
                )
                continue
            copied = dict(item)
            copied["target_code"] = kept[0]
            if len(kept) > 1:
                copied["target_codes"] = kept
            else:
                copied.pop("target_codes", None)
            result.append(copied)
        return result

    def _normalize_constraints(
        self,
        constraints: list[dict],
        entity_types: list[dict],
        relation_types: list[dict],
    ) -> list[dict]:
        """规整并校验约束：name 唯一、target_type 合法、target_code 必须存在于本次提交集合。"""
        entity_codes = {item["name"] for item in entity_types}
        attribute_codes = {
            f'{item["name"]}.{attr["name"]}'
            for item in entity_types
            for attr in item.get("attributes", [])
        }
        relation_codes = {item["name"] for item in relation_types}

        normalized: list[dict] = []
        names_seen: set[str] = set()

        for index, item in enumerate(constraints, start=1):
            name = self._require_name(item.get("name"), f"constraints[{index}].name")
            if name in names_seen:
                raise InvalidParameterError(message=translate("err.ontology.constraint_name_duplicate", params={"name": name}, fallback=f"约束名称重复: {name}")  )  # 原消息)
            names_seen.add(name)

            raw_target_type = (item.get("target_type") or "").strip().lower()
            # 定义层入参用 object，compiled 内部统一用 entity；两边都接受。
            target_type = (
                "entity" if raw_target_type in {"entity", "object"} else raw_target_type
            )
            if target_type not in {"entity", "attribute", "relation"}:
                raise InvalidParameterError(message=translate("err.ontology.invalid_constraint_target", params={"name": name, "target_type": raw_target_type}, fallback=f"约束目标类型不合法: {name}={raw_target_type}")  )  # 原消息)

            valid_targets = {
                "entity": entity_codes,
                "attribute": attribute_codes,
                "relation": relation_codes,
            }[target_type]
            target_code = (item.get("target_code") or "").strip()
            raw_target_codes = _dedupe_strings(item.get("target_codes") or [])
            if not target_code and raw_target_codes:
                target_code = raw_target_codes[0]
            target_code = self._require_name(target_code, f"constraints[{index}].target_code")
            if target_code not in valid_targets:
                raise InvalidParameterError(
                    message=translate("err.ontology.constraint_target_missing", params={"target_code": target_code}, fallback=f"约束目标不存在: {target_code}")  ,  # 原消息
                    details={"name": name, "target_type": target_type},
                )
            for extra_code in raw_target_codes:
                if extra_code not in valid_targets:
                    raise InvalidParameterError(
                        message=translate("err.ontology.constraint_target_missing", params={"target_code": extra_code}, fallback=f"约束目标不存在: {extra_code}"),
                        details={"name": name, "target_type": target_type},
                    )

            row = {
                "name": name,
                "target_type": target_type,
                "target_code": target_code,
                "target_label": (item.get("target_label") or "").strip() or None,
                "constraint_type": (item.get("constraint_type") or "custom").strip(),
                "expression": (item.get("expression") or "").strip(),
                "suggestion": (item.get("suggestion") or "").strip(),
            }
            # 多目标扩展字段（互斥 / custom / relation_validity）：显式给出才保留。
            if raw_target_codes:
                codes = list(raw_target_codes)
                if target_code not in codes:
                    codes.insert(0, target_code)
                if len(codes) > 1:
                    row["target_codes"] = codes
            # 停用开关（R1）：**只有显式 False 是停用**——缺字段 / "false" / 其它
            # 一律启用（fail-open）。这里只在入参**本来带键**时才写回：存量约束
            # 是 7 键（没有 enabled），若无条件补键，任何一次保存都会改变内容
            # 指纹 —— 老版本快照的 hash 对不上（restore_snapshot 拒绝回滚）、
            # P1-1 编译漂移首次保存误报。缺键的语义继续由读取侧 fail-open 承担。
            # v3 结构化约束字段：稳定 id / severity / min / max / 说明 / 口径注解 / 扩展
            if item.get("id"):
                row["id"] = str(item["id"]).strip()
            if item.get("severity") is not None:
                severity = str(item.get("severity")).strip().lower()
                if severity not in {"error", "warning"}:
                    raise InvalidParameterError(
                        message=translate(
                            "err.ontology.invalid_constraint_severity",
                            params={"name": name, "severity": severity},
                            fallback=f"约束 severity 不合法: {name}={severity}",
                        )
                    )
                row["severity"] = severity
            if item.get("min") is not None:
                value = item.get("min")
                if row["constraint_type"] == "relation_cardinality":
                    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                        raise InvalidParameterError(
                            message=translate(
                                "err.ontology.invalid_constraint_min",
                                params={"name": name},
                                fallback=f"关系基数约束 {name} 的 min 必须是非负整数",
                            )
                        )
                elif isinstance(value, bool) or not isinstance(value, (int, float, str)):
                    raise InvalidParameterError(
                        message=translate(
                            "err.ontology.invalid_constraint_min",
                            params={"name": name},
                            fallback=f"约束 {name} 的 min 必须是数字或字符串",
                        )
                    )
                row["min"] = value
            if item.get("max") is not None:
                value = item.get("max")
                if row["constraint_type"] == "relation_cardinality":
                    valid_max = value == "unbounded" or (
                        isinstance(value, int) and not isinstance(value, bool) and value >= 0
                    )
                    if not valid_max:
                        raise InvalidParameterError(
                            message=translate(
                                "err.ontology.invalid_constraint_max",
                                params={"name": name},
                                fallback=f"关系基数约束 {name} 的 max 必须是非负整数或 unbounded",
                            )
                        )
                elif isinstance(value, bool) or not isinstance(value, (int, float, str)):
                    raise InvalidParameterError(
                        message=translate(
                            "err.ontology.invalid_constraint_max",
                            params={"name": name},
                            fallback=f"约束 {name} 的 max 必须是数字或字符串",
                        )
                    )
                row["max"] = value
            if item.get("description") is not None:
                row["description"] = str(item.get("description") or "").strip()
            if item.get("prompt_hint") is not None:
                row["prompt_hint"] = str(item.get("prompt_hint") or "").strip()
            if isinstance(item.get("extensions"), dict):
                row["extensions"] = dict(item["extensions"])
            if "enabled" in item:
                row["enabled"] = item.get("enabled") is not False
            # 新定义层写入若携带 status（active/inactive），透传不丢。
            if "status" in item:
                row["status"] = str(item.get("status") or "").strip().lower()
            normalized.append(row)

        return normalized

    def _build_prompt_schema(
        self,
        entity_types: list[dict],
        relation_types: list[dict],
        constraints: Optional[list[dict]] = None,
    ) -> dict:
        # [jonex] P1（批 1 第一项）：attribute description 与 relation description/cardinality
        # 进 prompt——此前 LLM 看不到任何属性语义与基数约束（skill-action §2 前置说明）
        # [jonex] P9（修复 P7 遗留）：extraction_skills 必须透传进 prompt_schema——
        # task_manager 把 prompt_schema 作为 tbox 传给 NativeOntologyExtractor.extract()，
        # 技能链执行器按 schema.entity_types[].extraction_skills 构建声明链，
        # 不透传则 decl_map 恒空、技能链静默跳过（e2e 观测 P9 技能链日志缺失时发现）。
        # 定义层新增的描述 / 更多要求 / 枚举值 / 约束也透传，供抽取 prompt 实际读取。
        schema: dict = {
            "entity_types": [
                {
                    "name": entity_type["name"],
                    "display_name": entity_type.get("display_name") or entity_type["name"],
                    "description": entity_type.get("description") or "",
                    "aliases": entity_type.get("aliases", []),
                    "requirement": entity_type.get("requirement") or "",
                    "extraction_skills": entity_type.get("extraction_skills"),
                    **({"super_types": list(entity_type.get("super_types") or [])}
                       if entity_type.get("super_types") else {}),
                    "attributes": [
                        {
                            "name": attr["name"],
                            "display_name": attr.get("display_name") or attr["name"],
                            "type": attr["type"],
                            "required": bool(attr.get("required", False)),
                            "description": attr.get("description") or "",
                            **({
                                "enum_values": list(attr.get("enum_values") or attr.get("values") or []),
                            } if (attr.get("enum_values") or attr.get("values")) else {}),
                            **({
                                "parent_attributes": list(attr.get("parent_attributes") or []),
                            } if attr.get("parent_attributes") else {}),
                            **({
                                "super_attributes": list(attr.get("super_attributes") or []),
                            } if attr.get("super_attributes") else {}),
                        }
                        for attr in entity_type.get("attributes", [])
                    ],
                }
                for entity_type in entity_types
            ],
            "relation_types": [
                {
                    "name": relation_type["name"],
                    "display_name": relation_type.get("display_name") or relation_type["name"],
                    "aliases": list(relation_type.get("aliases") or []),
                    "source": relation_type["source"],
                    "target": relation_type["target"],
                    "description": relation_type.get("description") or "",
                    "cardinality": relation_type.get("cardinality") or "custom",
                    # [jonex] P0-fix：补齐 _post_validate 依赖的三个约束字段
                    # （此前 prompt_schema 不含，多态扩展失效、逆名关系全丢）
                    "inverse_of": relation_type.get("inverse_of"),
                    "source_types": relation_type.get("source_types") or [],
                    "target_types": relation_type.get("target_types") or [],
                }
                for relation_type in relation_types
            ],
        }
        prompt_constraints = self._prompt_constraints(constraints)
        if prompt_constraints:
            schema["constraints"] = prompt_constraints
        return schema

    @staticmethod
    def _prompt_constraints(constraints: Optional[list[dict]]) -> list[dict]:
        """筛出进入抽取 prompt 的生效约束（停用 / 无内容约束跳过）。"""
        result: list[dict] = []
        for item in constraints or []:
            if not isinstance(item, dict):
                continue
            if item.get("enabled") is False:
                continue
            if str(item.get("status") or "").strip().lower() == "inactive":
                continue
            expression = str(item.get("expression") or "").strip()
            suggestion = str(item.get("suggestion") or "").strip()
            name = str(item.get("name") or "").strip()
            if not (expression or suggestion or name):
                continue
            targets = item.get("target_codes") or (
                [item.get("target_code")] if item.get("target_code") else []
            )
            result.append({
                "name": name,
                "target_type": item.get("target_type") or "",
                "targets": [str(t) for t in targets if str(t).strip()],
                "constraint_type": item.get("constraint_type") or item.get("type") or "",
                "expression": expression,
                "suggestion": suggestion,
            })
        return result

    async def _set_cache(
        self, tenant_id: str, knowledge_base_id: str, data: dict, data_source_id: Optional[str] = None
    ) -> None:
        try:
            key = _compiled_key(tenant_id, knowledge_base_id, data_source_id)
            raw = json.dumps(data, ensure_ascii=False, default=str)
            await CacheUtil.set(key, raw, expire=ONTOLOGY_COMPILED_SCHEMA_TTL)
        except Exception as e:
            logger.warning("Redis cache write failed: %s", e)

    async def _get_cache(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: Optional[str] = None
    ) -> Optional[dict]:
        try:
            raw = await CacheUtil.get(_compiled_key(tenant_id, knowledge_base_id, data_source_id))
            if raw:
                return json.loads(raw)
        except Exception as e:
            logger.warning("Redis cache read failed: %s", e)
        return None

    async def invalidate_cache(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: Optional[str] = None
    ) -> None:
        """失效某一份 schema 的缓存。

        **同时清掉合并视图**——合并结果是把 KB 级与各数据源级叠起来，
        任何一份变了，合并视图都不再成立。只清单份会让检索侧一直读到旧合并结果。
        """
        try:
            await CacheUtil.delete(_compiled_key(tenant_id, knowledge_base_id, data_source_id))
            await CacheUtil.delete(_hash_key(tenant_id, knowledge_base_id, data_source_id))
            if data_source_id is not None:
                # 单份变更 → 合并视图必须一并失效
                await CacheUtil.delete(_compiled_key(tenant_id, knowledge_base_id, None))
            else:
                # 抽取侧 CompiledSchemaClient 使用无后缀历史键缓存含 prompt_schema 的
                # 展开结果；只清 `:-` 会让定义修改后的抽取继续读旧 schema 到 TTL 结束。
                await self._invalidate_extraction_cache(tenant_id, knowledge_base_id)
        except Exception as e:
            logger.warning("Redis cache invalidation failed: %s", e)

    @staticmethod
    async def _invalidate_extraction_cache(
        tenant_id: str, knowledge_base_id: str,
    ) -> None:
        """清掉抽取侧 CompiledSchemaClient 的无后缀缓存键（失败仅告警）。"""
        try:
            await CacheUtil.delete(f"ontology:compiled:{tenant_id}:{knowledge_base_id}")
        except Exception as e:
            logger.warning("Extraction cache invalidation failed: %s", e)

    @staticmethod
    def _slugify(name: str) -> str:
        import re

        value = (name or "").strip()
        value = re.sub(r"[\s/\\]+", "_", value)
        value = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff]", "", value)
        return value or "unknown"

    @staticmethod
    def _resolve_entity_code(object_id: str, objects: list[ObjectDef]) -> Optional[str]:
        for obj in objects:
            if obj.id == object_id:
                return obj.ontology_code or OntologyCompiler._slugify(obj.name)
        return None

    @staticmethod
    def _require_name(value: Optional[str], field_name: str) -> str:
        name = (value or "").strip()
        if not name:
            raise InvalidParameterError(message=translate("err.ontology.field_required", params={"field_name": field_name}, fallback=f"{field_name} 不能为空")  )  # 原消息)
        return name


# ── YAML import helpers ──────────────────────────────────────────────────
# [jonex] Convert YamlConstraint → (target_type, target_code) for DB storage


def _yaml_constraint_target(
    yc, *, entity_codes: Optional[set[str]] = None,
    relation_codes: Optional[set[str]] = None,
) -> tuple[str, str]:
    """[jonex] Derive DB constraint (target_type, target_code) from YamlConstraint."""
    from jonex_core.common.ontology_yaml import YamlConstraint as _YamlConstraint

    if yc.relation:
        return ("relation", yc.relation)
    if yc.entity and yc.attribute:
        return ("attribute", f"{yc.entity}.{yc.attribute}")
    if yc.entity:
        return ("entity", yc.entity)
    # 只声明多目标 targets 时按首个目标推断目标类型
    raw_targets = [str(t).strip() for t in (yc.targets or []) if str(t or "").strip()]
    if raw_targets:
        first = raw_targets[0]
        if "." in first:
            return ("attribute", first)
        if entity_codes is not None and first in entity_codes:
            return ("entity", first)
        if relation_codes is not None and first in relation_codes:
            return ("relation", first)
        ctype = str(yc.type or "").strip().lower()
        if ctype in {"cardinality", "relation_validity"}:
            return ("relation", first)
        if ctype == "mutually_exclusive":
            return ("entity", first)
        if ctype in {"required", "value_range", "enum"}:
            return ("attribute", first)
        return ("entity", first)
    # 无 entity/attribute/relation → 约束缺少 target，不能映射
    return ("", "")


def _resolve_constraint_label(
    yc, entity_index: dict[str, dict], target_type: str, target_code: str,
) -> Optional[str]:
    """[jonex] Resolve a human-readable label for a constraint target."""
    if target_type == "entity":
        info = entity_index.get(target_code)
        return info["display_name"] if info else None
    if target_type == "attribute":
        parts = target_code.split(".", 1)
        if len(parts) == 2:
            entity_info = entity_index.get(parts[0])
            if entity_info:
                return entity_info.get("attributes", {}).get(parts[1]) or parts[1]
        return None
    if target_type == "relation":
        return target_code
    return None


def _derive_constraint_name(yc, target_code: str) -> str:
    """[jonex] Derive a unique DB constraint name from type and target."""
    safe_code = target_code.replace(".", "_")
    return f"{yc.type}_{safe_code}"


__all__ = [
    "OntologyCompiler",
    "diff_entity_types",
    "resolve_freshness",
    "stored_entity_type_names",
    "_yaml_constraint_target",
    "_resolve_constraint_label",
    "_derive_constraint_name",
]
