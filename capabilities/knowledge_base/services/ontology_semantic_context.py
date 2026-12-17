"""本体语义上下文（OntologySemanticContext）：一次读取、一份指纹。

jonex_logic 审查与 lightrag 抽取共用这一份语义视图：KB 级 effective schema、active 公理、
enabled 推理规则、同义词、Action/Skill 绑定，规范化后各自算指纹，再由它们合成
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


def _source_mapping(schema: dict) -> list[dict]:
    """从 schema 里抽 source mapping（数据源落点），只取与语义绑定相关的键。"""
    mapping: list[dict] = []
    for entity in schema.get("entity_types") or []:
        if not isinstance(entity, dict):
            continue
        entry = {
            "name": entity.get("name"),
            "source_object_id": entity.get("source_object_id"),
            "source_landing": entity.get("source_landing") or entity.get("landing"),
        }
        if entry["source_object_id"] or entry["source_landing"]:
            mapping.append(entry)
    return mapping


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

    expanded = expand_compiled_schema(
        schema,
        build_reasoning_view(
            ReasoningContext(
                merged_schema=schema,
                axioms=list(active_axioms),
                schema_context=SchemaContext.from_schema(schema),
                fingerprint="",
            ),
        ),
    ) or {}

    fingerprints = {
        "schema_fingerprint": _shared_schema_fingerprint(schema),
        "axiom_fingerprint": _shared_axiom_fingerprint(list(active_axioms)),
        "rule_fingerprint": _fingerprint({"rules": list(active_reasoning_rules), "canonicalizer": CANONICALIZER_VERSION}),
        "synonym_fingerprint": _fingerprint({"synonyms": list(synonyms), "canonicalizer": CANONICALIZER_VERSION}),
        "tool_binding_fingerprint": _fingerprint({"bindings": list(active_tool_bindings), "canonicalizer": CANONICALIZER_VERSION}),
        "source_mapping_fingerprint": _fingerprint({"mapping": source_mapping, "canonicalizer": CANONICALIZER_VERSION}),
    }
    semantic_fingerprint = _fingerprint({**fingerprints, "canonicalizer": CANONICALIZER_VERSION})

    return OntologySemanticContext(
        tenant_id=tenant_id,
        knowledge_base_id=knowledge_base_id,
        effective_compiled_schema=schema,
        expanded_schema=expanded,
        active_axioms=tuple(active_axioms),
        active_reasoning_rules=tuple(active_reasoning_rules),
        synonyms=tuple(synonyms),
        active_tool_bindings=tuple(active_tool_bindings),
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
        rows = await OntologyReasoningRuleRepository(session).list_by_kb(
            tenant_id, kb_id, limit=_MB_LIMIT,
        )
    items = [row.to_dict() for row in rows]
    # 只算启用的规则：停用规则不参与推理，改了也不应改变语义指纹。
    return [item for item in items if item.get("enabled", True)]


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
