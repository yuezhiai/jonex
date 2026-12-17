"""把当前图谱投影成事实清单（只读，供 logic_engine 做对照）。

图谱是另一个事实来源：reader 从文档文本读到的标签 vs 图上已落库的实体，两者不一致时
要么是抽取漏了、要么是图没更新。投影只输出「图上有什么」，不做任何判断。
"""

from __future__ import annotations

import re
from typing import Optional

from jonex_core.common.tenant import require_tenant

PROJECTION_VERSION = "graph-facts-v1"

_NON_ALNUM = re.compile(r"[^0-9a-zA-Z\u4e00-\u9fff]+")


def _slug(text: str) -> str:
    return _NON_ALNUM.sub("_", (text or "").strip()).strip("_").lower() or "unknown"


def project_facts(tenant_id: str, kb_id: str, entities: list[dict]) -> dict:
    """纯函数：实体列表 → 事实清单（路径可比较、可排序）。"""
    facts: list[dict] = []
    for entity in entities or []:
        entity_type = str(entity.get("entity_type") or entity.get("type") or "unknown")
        name = str(
            entity.get("canonical_name") or entity.get("name") or entity.get("label") or "",
        ).strip()
        if not name:
            continue
        facts.append({
            "path": f"graph.{entity_type}.{_slug(name)}",
            "entity_type": entity_type,
            "canonical_name": name,
            "doc_ids": list(entity.get("doc_ids") or []),
            "confidence": entity.get("confidence"),
            "extraction_method": entity.get("extraction_method"),
        })
    facts.sort(key=lambda item: item["path"])
    return {"version": PROJECTION_VERSION, "facts": facts, "count": len(facts)}


async def resolve_ontology_fact_projection(
    tenant_id: str,
    kb_id: str,
    *,
    document_id: Optional[str] = None,
    limit: int = 500,
) -> dict:
    """读 Neo4j 实体并投影成事实清单。"""
    from jonex_core.common.neo4j_client import get_neo4j_driver

    from ..repository.ontology_graph_repository import OntologyGraphRepository

    tenant_id = require_tenant(tenant_id)
    repo = OntologyGraphRepository(get_neo4j_driver())
    entities, total = await repo.list_entities(
        tenant_id, kb_id, offset=0, limit=limit, document_id=document_id,
    )
    payload = project_facts(tenant_id, kb_id, entities)
    payload["total"] = int(total)
    payload["truncated"] = int(total) > len(payload["facts"])
    payload["document_id"] = document_id
    return payload
