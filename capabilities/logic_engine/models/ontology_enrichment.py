"""审核后的可选 OWL 语义增强配置与冻结结果（R11）。"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Float, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ASSIST = "assist"
ENRICHMENT_MODES = (MODE_OFF, MODE_SHADOW, MODE_ASSIST)

STATUS_SUCCEEDED = "succeeded"
STATUS_UNAVAILABLE = "unavailable"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
ENRICHMENT_STATUSES = (
    STATUS_SUCCEEDED,
    STATUS_UNAVAILABLE,
    STATUS_FAILED,
    STATUS_SKIPPED,
)


class LogicOntologyEnrichmentConfig(Base, TimestampMixin):
    __tablename__ = "logic_ontology_enrichment_configs"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False)
    mode = Column(String(16), nullable=False, default=MODE_OFF)
    min_confidence = Column(Float, nullable=False, default=0.8)
    enabled_conflict_codes = Column(JSONB, nullable=False, default=list)
    mappings_json = Column(JSONB, nullable=False, default=dict)
    updated_by = Column(String(128), nullable=False, default="")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "mode": self.mode,
            "min_confidence": float(self.min_confidence or 0.0),
            "enabled_conflict_codes": list(self.enabled_conflict_codes or []),
            "mappings": self.mappings_json or {},
            "updated_by": self.updated_by or "",
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class LogicOntologyEnrichment(Base, TimestampMixin):
    __tablename__ = "logic_ontology_enrichments"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    snapshot_id = Column(String(64), nullable=False, index=True)
    document_input_id = Column(String(64), nullable=False)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False)
    mode = Column(String(16), nullable=False)
    status = Column(String(32), nullable=False)
    ontology_context_hash = Column(String(128), nullable=False, default="")
    tbox_version = Column(String(128), nullable=False, default="")
    tbox_hash = Column(String(128), nullable=False, default="")
    tbox_manifest = Column(JSONB, nullable=False, default=dict)
    reasoner_engine = Column(String(128), nullable=False, default="")
    reasoner_version = Column(String(128), nullable=False, default="")
    abox_payload_json = Column(JSONB, nullable=False, default=dict)
    abox_hash = Column(String(64), nullable=False, default="")
    result_json = Column(JSONB, nullable=False, default=dict)
    result_hash = Column(String(64), nullable=False, default="")
    conflicts_json = Column(JSONB, nullable=False, default=list)
    enrichment_version = Column(String(64), nullable=False, default="logic-owl-enrichment-v1")
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    error_code = Column(String(128), nullable=False, default="")
    error_message = Column(String(1024), nullable=False, default="")

    def to_dict(self, *, with_payload: bool = False) -> dict:
        data = {
            "id": self.id,
            "snapshot_id": self.snapshot_id,
            "document_input_id": self.document_input_id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "mode": self.mode,
            "status": self.status,
            "ontology_context_hash": self.ontology_context_hash,
            "tbox_version": self.tbox_version,
            "tbox_hash": self.tbox_hash,
            "reasoner_engine": self.reasoner_engine,
            "reasoner_version": self.reasoner_version,
            "abox_hash": self.abox_hash,
            "result_hash": self.result_hash,
            "conflicts": list(self.conflicts_json or []),
            "enrichment_version": self.enrichment_version,
            "error_code": self.error_code or "",
            "error_message": self.error_message or "",
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }
        if with_payload:
            data.update({
                "tbox_manifest": self.tbox_manifest or {},
                "abox_payload": self.abox_payload_json or {},
                "result": self.result_json or {},
            })
        return data


__all__ = [
    "ENRICHMENT_MODES",
    "ENRICHMENT_STATUSES",
    "LogicOntologyEnrichment",
    "LogicOntologyEnrichmentConfig",
    "MODE_ASSIST",
    "MODE_OFF",
    "MODE_SHADOW",
    "STATUS_FAILED",
    "STATUS_SKIPPED",
    "STATUS_SUCCEEDED",
    "STATUS_UNAVAILABLE",
]
