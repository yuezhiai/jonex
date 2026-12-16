"""Saved editorial changes and frozen publication requests for Jonex Wiki."""

from sqlalchemy import Column, DateTime, Integer, JSON, LargeBinary, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base


class WikiAuthoredDraft(Base):
    __tablename__ = "wiki_authored_drafts"
    __table_args__ = {"schema": "knowledge_base"}

    tenant_id = Column(String(128), primary_key=True)
    knowledge_base_id = Column(String(128), primary_key=True)
    path = Column(String(512), primary_key=True)
    revision = Column(Integer, nullable=False)
    base_revision = Column(String(64), nullable=False)
    actor_id = Column(String(128), nullable=False)
    recent_revisions = Column(JSON().with_variant(JSONB, "postgresql"), nullable=True)
    change = Column(JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql"), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class WikiAuthoredAsset(Base):
    __tablename__ = "wiki_authored_assets"
    __table_args__ = {"schema": "knowledge_base"}

    tenant_id = Column(String(128), primary_key=True)
    knowledge_base_id = Column(String(128), primary_key=True)
    asset_id = Column(String(64), primary_key=True)
    filename = Column(String(255), nullable=False)
    media_type = Column(String(32), nullable=False)
    content = Column(LargeBinary, nullable=False)
    actor_id = Column(String(128), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WikiAuthoredPublication(Base):
    __tablename__ = "wiki_authored_publications"
    __table_args__ = {"schema": "knowledge_base"}

    tenant_id = Column(String(128), primary_key=True)
    knowledge_base_id = Column(String(128), primary_key=True)
    request_id = Column(String(64), primary_key=True)
    actor_id = Column(String(128), nullable=False)
    confirmation = Column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    payload = Column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    result = Column(JSON().with_variant(JSONB, "postgresql"), nullable=True)
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
