"""本体语义上下文（OntologySemanticContext）：一次读取、一份指纹。

jonex_logic 审查与 lightrag 抽取共用这一份语义视图：KB 级 effective schema、active 公理、
active 推理规则、同义词、Action/Skill 绑定，规范化后各自算指纹，再由它们合成
`semantic_fingerprint`。审查 run 冻结指纹，历史结论因此可解释「用的是哪一份语义」。

两条硬约束：

1. `auto_compile` 默认 False —— 审查读取语义不得触发写库编译；
2. 本模块只读。任何调用方都不得在这条路径上写 schema / axiom / rule / synonym / binding。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.tenant import require_tenant

from ..repository.ontology_axiom_repository import OntologyAxiomRepository
from ..repository.ontology_reasoning_rule_repository import (
    OntologyReasoningRuleRepository,
)
from ..repository.ontology_synonym_repository import OntologySynonymRepository
from ..repository.ontology_tool_binding_repository import OntologyToolBindingRepository
from .ontology_canonical import (
    CANONICALIZER_VERSION,
    axiom_fingerprint as _shared_axiom_fingerprint,
    rule_fingerprint as _shared_rule_fingerprint,
    schema_fingerprint as _shared_schema_fingerprint,
)
from .ontology_compiler import OntologyCompiler
from .ontology_reasoning.expand_schema import expand_compiled_schema
from .ontology_reasoning.schema_context import SchemaContext
from .ontology_reasoning.context import ReasoningContext
from .ontology_reasoning.view import build_reasoning_view

#: 规范化算法版本与投影统一收在 `ontology_canonical`（推理链与审查链共用一份实现），
#: 本模块通过 import 复用，不再自定义版本号。

_MB_LIMIT = 10_000


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def _fingerprint(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class OntologySemanticContext:
    """一次语义解析的不可变结果。"""

    tenant_id: str
    knowledge_base_id: str
    effective_compiled_schema: dict
    expanded_schema: dict
    active_axioms: tuple[dict, ...]
    active_reasoning_rules: tuple[dict, ...]
    synonyms: tuple[dict, ...]
    active_tool_bindings: tuple[dict, ...]
    schema_fingerprint: str
    axiom_fingerprint: str
    rule_fingerprint: str
    synonym_fingerprint: str
    tool_binding_fingerprint: str
    source_mapping_fingerprint: str
    semantic_fingerprint: str
    canonicalizer_version: str = CANONICALIZER_VERSION

    def fingerprints(self) -> dict:
        """进 snapshot 的六指纹摘要（不含内容本体）。"""
        return {
            "semantic_fingerprint": self.semantic_fingerprint,
            "schema_fingerprint": self.schema_fingerprint,
            "axiom_fingerprint": self.axiom_fingerprint,
            "rule_fingerprint": self.rule_fingerprint,
            "synonym_fingerprint": self.synonym_fingerprint,
            "tool_binding_fingerprint": self.tool_binding_fingerprint,
            "source_mapping_fingerprint": self.source_mapping_fingerprint,
            "canonicalizer_version": self.canonicalizer_version,
        }

    def to_dict(self) -> dict:
        return {
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "fingerprints": self.fingerprints(),
            "counts": {
                "axioms": len(self.active_axioms),
                "reasoning_rules": len(self.active_reasoning_rules),
                "synonyms": len(self.synonyms),
                "tool_bindings": len(self.active_tool_bindings),
            },
            "effective_compiled_schema": self.effective_compiled_schema,
            "expanded_schema": self.expanded_schema,
            "active_axioms": list(self.active_axioms),
            "active_reasoning_rules": list(self.active_reasoning_rules),
            "synonyms": list(self.synonyms),
            "active_tool_bindings": list(self.active_tool_bindings),
        }


def _sorted_sources(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    entries = [dict(item) for item in raw if isinstance(item, dict)]
    return sorted(entries, key=_canonical)


def _source_mapping(schema: dict) -> list[dict]:
    """从 schema 里抽 source mapping（数据源落点），只取与语义绑定相关的键。"""
    mapping: list[dict] = []
    for entity in schema.get("entity_types") or []:
        if not isinstance(entity, dict):
            continue
        sources = _sorted_sources(entity.get("sources"))
        entry = {
            "name": entity.get("name"),
            "source_object_id": entity.get("source_object_id"),
            "source_landing": entity.get("source_landing") or entity.get("landing"),
            "sources": sources,
        }
        attr_sources = {
            str(attr.get("name")): _sorted_sources(attr.get("sources"))
            for attr in (entity.get("attributes") or [])
            if isinstance(attr, dict) and attr.get("sources")
        }
        if attr_sources:
            entry["attributes"] = attr_sources
        if entry["source_object_id"] or entry["source_landing"] or sources or attr_sources:
            mapping.append(entry)
    return sorted(mapping, key=_canonical)


def _normalize_synonyms(items: Any) -> list[dict]:
    """只保留同义词的语义字段，避免 id/时间戳变化扰动指纹。"""
    result: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        entry = {
            "terms": sorted(str(t) for t in (item.get("terms") or []) if str(t or "").strip()),
            "canonical": item.get("canonical"),
        }
        if item.get("group_key") is not None:
            entry["group_key"] = item.get("group_key")
        result.append(entry)
    return sorted(result, key=_canonical)


def _normalize_bindings(items: Any) -> list[dict]:
    """只保留工具绑定的语义字段；停用绑定不参与语义指纹。"""
    result: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False:
            continue
        result.append({
            "entity_type": item.get("entity_type"),
            "canonical_name": item.get("canonical_name"),
            "tool_provider": item.get("tool_provider"),
            "tool_id": item.get("tool_id"),
            "reference_id": item.get("reference_id"),
            "param_mapping": item.get("param_mapping") or {},
            "enabled": item.get("enabled") is not False,
            "qa_callable": bool(item.get("qa_callable")),
        })
    return sorted(result, key=_canonical)


def build_semantic_context(
    *,
    tenant_id: str,
    knowledge_base_id: str,
    effective_compiled_schema: dict,
    active_axioms: list[dict],
    active_reasoning_rules: list[dict],
    synonyms: list[dict],
    active_tool_bindings: list[dict],
) -> OntologySemanticContext:
    """纯函数：把已读到的五类语义算成指纹并合成 `semantic_fingerprint`。

    不读库、不写库，便于单测与跨进程复算。
    """
    schema = effective_compiled_schema if isinstance(effective_compiled_schema, dict) else {}
    source_mapping = _source_mapping(schema)
    axioms = list(active_axioms or [])
    rules = list(active_reasoning_rules or [])
    normalized_synonyms = _normalize_synonyms(synonyms)
    # 输出保留原始绑定字典（供调用方/快照使用），仅停用绑定从 active 集合剔除；
    # 指纹计算使用剥离元数据后的 normalized_bindings。
    bindings = [
        dict(item) for item in (active_tool_bindings or [])
        if isinstance(item, dict) and item.get("enabled") is not False
    ]
    normalized_bindings = _normalize_bindings(bindings)

    schema_fp = _shared_schema_fingerprint(schema)
    axiom_fp = _shared_axiom_fingerprint(axioms)
    # 视图缓存按真实指纹隔离，不能用空指纹（否则多 KB 共用同一缓存项）。
    expanded = expand_compiled_schema(
        schema,
        build_reasoning_view(
            ReasoningContext(
                merged_schema=schema,
                axioms=axioms,
                schema_context=SchemaContext.from_schema(schema),
                fingerprint=f"{schema_fp}:{axiom_fp}",
            ),
        ),
    ) or {}

    fingerprints = {
        "schema_fingerprint": schema_fp,
        "axiom_fingerprint": axiom_fp,
        "rule_fingerprint": _shared_rule_fingerprint(rules),
        "synonym_fingerprint": _fingerprint({"synonyms": normalized_synonyms, "canonicalizer": CANONICALIZER_VERSION}),
        "tool_binding_fingerprint": _fingerprint({"bindings": normalized_bindings, "canonicalizer": CANONICALIZER_VERSION}),
        "source_mapping_fingerprint": _fingerprint({"mapping": source_mapping, "canonicalizer": CANONICALIZER_VERSION}),
    }
    semantic_fingerprint = _fingerprint({**fingerprints, "canonicalizer": CANONICALIZER_VERSION})

    return OntologySemanticContext(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        effective_compiled_schema=schema,
        expanded_schema=expanded,
        active_axioms=tuple(axioms),
        active_reasoning_rules=tuple(rules),
        synonyms=tuple(synonyms),
        active_tool_bindings=tuple(bindings),
        semantic_fingerprint=semantic_fingerprint,
        **fingerprints,
    )


async def _default_load_axioms(tenant_id: str, kb_id: str, session_cm) -> list[dict]:
    async with session_cm() as session:
        rows = await OntologyAxiomRepository(session).list_by_kb(
            tenant_id, kb_id, status="active", limit=_MB_LIMIT,
        )
    return [row.to_dict() for row in rows]


async def _default_load_rules(tenant_id: str, kb_id: str, session_cm) -> list[dict]:
    async with session_cm() as session:
        # 只算启用规则：停用规则不参与推理，内容改了也不应改变语义指纹。
        rows = await OntologyReasoningRuleRepository(session).list_active(
            tenant_id, kb_id,
        )
    return [row.to_dict() for row in rows]


async def _default_load_synonyms(tenant_id: str, kb_id: str, session_cm) -> list[dict]:
    async with session_cm() as session:
        items, _total = await OntologySynonymRepository(session).list_by_kb(
            tenant_id, kb_id, offset=0, limit=_MB_LIMIT,
        )
    return [item.to_dict() for item in items]


async def _default_load_bindings(tenant_id: str, kb_id: str, session_cm) -> list[dict]:
    async with session_cm() as session:
        items, _total = await OntologyToolBindingRepository(session).list_by_kb(
            tenant_id, kb_id, offset=0, limit=_MB_LIMIT,
        )
    return [item.to_dict() for item in items]


async def resolve_ontology_semantic_context(
    tenant_id: str,
    knowledge_base_id: str,
    *,
    data_source_id: Optional[str] = None,
    auto_compile: bool = False,
    compiler: Optional[OntologyCompiler] = None,
    load_axioms: Optional[Callable[..., Awaitable[list[dict]]]] = None,
    load_rules: Optional[Callable[..., Awaitable[list[dict]]]] = None,
    load_synonyms: Optional[Callable[..., Awaitable[list[dict]]]] = None,
    load_bindings: Optional[Callable[..., Awaitable[list[dict]]]] = None,
    session_cm=get_db_session,
) -> OntologySemanticContext:
    """读一次语义并算出指纹。默认 `auto_compile=False`：只读，不写编译结果。"""
    tenant_id = require_tenant(tenant_id)
    compiler = compiler or OntologyCompiler()

    schema = await compiler._get_merged_schema_raw(tenant_id, knowledge_base_id)
    if not schema:
        schema = await compiler._get_compiled_schema_raw(
            tenant_id,
            knowledge_base_id,
            data_source_id,
            auto_compile=auto_compile,
        )
    schema = schema if isinstance(schema, dict) else {}

    axioms = await (load_axioms or _default_load_axioms)(tenant_id, knowledge_base_id, session_cm)
    rules = await (load_rules or _default_load_rules)(tenant_id, knowledge_base_id, session_cm)
    if load_rules is None and rules:
        # 与规则列表/试跑/冲突检查保持同一套存量规则兼容口径（旧结构化变量补类型），
        # 避免语义指纹与规则执行/校验看到的 AST 不一致。
        from .ontology_reasoning.rule_checks import normalize_rule
        from .ontology_reasoning.schema_context import SchemaContext

        schema_ctx = SchemaContext.from_schema(schema)
        active_axioms = [
            item for item in axioms
            if str(item.get("status") or "active") == "active"
        ]
        compatible_rules = []
        for rule in rules:
            if str(rule.get("rule_mode") or "").lower() != "structured":
                compatible_rules.append(rule)
                continue
            normalized, _issues = normalize_rule(
                {**rule, "_infer_legacy_types": True},
                schema_ctx,
                existing_active=active_axioms,
            )
            if normalized.get("premises") and normalized.get("conclusion"):
                compatible_rules.append({
                    **rule,
                    "premises": normalized.get("premises") or [],
                    "conclusion": normalized.get("conclusion") or {},
                })
            else:
                compatible_rules.append(rule)
        rules = compatible_rules
    synonyms = await (load_synonyms or _default_load_synonyms)(tenant_id, knowledge_base_id, session_cm)
    bindings = await (load_bindings or _default_load_bindings)(tenant_id, knowledge_base_id, session_cm)

    return build_semantic_context(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        effective_compiled_schema=schema,
        active_axioms=axioms,
        active_reasoning_rules=rules,
        synonyms=synonyms,
        active_tool_bindings=bindings,
    )
