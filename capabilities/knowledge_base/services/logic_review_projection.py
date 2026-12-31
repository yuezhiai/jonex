"""规则审查合格事实 → 本体实例（ABox）投影。

logic_engine 在审查完成（run 落账）后调用：把该文档「合格」的观测事实
（fact catalog 的 entity.<Entity>.<attribute>）写成 KB 本体图里的实体实例，
「编译资产」tab（get_ontology_statistics / list_ontology_instances）即可看到。

- 幂等：每次投影先 delete_by_document（只摘这份文档的贡献）再写；
- 只写实体实例（不造关系）：关系实例仍由 KB 本体抽取/手工维护；
- 与 KB 文档抽取的实体共用同一 MERGE 键 (tenant, kb, entity_type, canonical_name)，
  同名实体合并；extraction_method 标记 logic_review 以便区分来源。
"""
from __future__ import annotations

from typing import Any

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.neo4j_client import get_neo4j_driver
from jonex_core.common.tenant import require_tenant

from ..repository.ontology_graph_repository import OntologyGraphRepository

EXTRACTION_METHOD = "logic_review"


async def project_logic_review_instances(tenant_id: str, data: dict) -> dict:
    tenant_id = require_tenant(tenant_id)
    kb_id = str(data.get("knowledge_base_id") or "").strip()
    document_id = str(data.get("document_id") or "").strip()
    if not kb_id or not document_id:
        raise InvalidParameterError(
            message="project_logic_review_instances 需要 knowledge_base_id 与 document_id",
        )
    instances = data.get("instances")
    if not isinstance(instances, list):
        instances = []

    gdao = OntologyGraphRepository(get_neo4j_driver())
    # 幂等重投影：先摘掉这份文档上一轮投影的贡献（实体去 doc_ids / 清孤儿），再写本轮
    await gdao.delete_by_document(tenant_id, kb_id, document_id)

    written: list[str] = []
    for item in instances:
        if not isinstance(item, dict):
            continue
        entity_type = str(item.get("entity_type") or "").strip()
        name = str(item.get("name") or "").strip()
        if not entity_type or not name:
            continue
        attributes: dict[str, Any] = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        aliases = [str(alias) for alias in (item.get("aliases") or []) if str(alias).strip()]
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            confidence = 0.0
        await gdao.merge_entity(tenant_id, kb_id, document_id, {
            "entity_type": entity_type,
            "canonical_name": name,
            "aliases": aliases,
            "description": str(item.get("description") or ""),
            "attributes": attributes,
            "confidence": confidence,
            "extraction_method": EXTRACTION_METHOD,
        })
        written.append(f"{entity_type}:{name}")

    return {
        "knowledge_base_id": kb_id,
        "document_id": document_id,
        "instances": len(written),
        "written": written[:20],
    }
