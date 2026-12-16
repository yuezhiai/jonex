"""Confirmed source changes are durable independently of any in-flight parser."""

from sqlalchemy import Column, DateTime, Index, JSON, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base


OPEN_WIKI_SOURCE_CHANGE_STATES = ("preparing", "submitting", "compiling")
_ACTIVE_CONDITION = text("status IN ('preparing', 'submitting', 'compiling')")


class WikiSourceChange(Base):
    __tablename__ = "wiki_source_changes"
    __table_args__ = (
        Index("uq_wiki_source_changes_open", "tenant_id", "knowledge_base_id", unique=True,
              postgresql_where=_ACTIVE_CONDITION, sqlite_where=_ACTIVE_CONDITION),
        {"schema": "knowledge_base"},
    )

    tenant_id = Column(String(128), primary_key=True)
    knowledge_base_id = Column(String(128), primary_key=True)
    change_id = Column(String(64), primary_key=True)
    parent_bundle = Column(String(64), nullable=False)
    status = Column(String(16), nullable=False)
    added_sources = Column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    removed_sources = Column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    delivery = Column(JSON().with_variant(JSONB, "postgresql"), nullable=True)
    actor_id = Column(String(128), nullable=False)
    compile_task_id = Column(String(128), nullable=True)
    published_bundle = Column(String(64), nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
