"""Resolve the review fact catalog from the KB ontology boundary."""
from __future__ import annotations

from typing import Any

from jonex_core.common.exceptions import ResourceConflictError

from ..fact_catalog import FactCatalog, build_fact_catalog
from ..clients.knowledge_base_client import KnowledgeBaseClient


async def resolve_ontology_fact_catalog(
    kb_client: KnowledgeBaseClient,
    *,
    tenant_id: str,
    knowledge_base_id: str,
) -> tuple[FactCatalog, dict[str, Any]]:
    """Read the KB's frozen semantic context and project its declared ontology.

    The effective compiled schema is the canonical object definition. Do not use the
    expanded schema here: inherited fields are a reader concern only after their
    declaration has been frozen, and including them can duplicate a fact path.
    """
    semantic = await kb_client.semantic_context(
        knowledge_base_id,
        tenant_id=tenant_id,
    )
    schema = semantic.get("effective_compiled_schema") if isinstance(semantic, dict) else None
    if not isinstance(schema, dict) or not (schema.get("entity_types") or schema.get("relation_types")):
        raise ResourceConflictError(
            message="知识库未定义可供审核的 ontology object schema",
            details={"knowledge_base_id": knowledge_base_id},
        )
    return build_fact_catalog(schema), semantic


__all__ = ["resolve_ontology_fact_catalog"]
