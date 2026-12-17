#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""Knowledge Base — 知识库工具（本库登记的可执行 API 工具）。

对应表：knowledge_base.kb_tools（deploy/postgres/update/084_ontology_skill_action_tools.sql）
"""
from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import SoftDeleteMixin, TenantMixin, TimestampMixin
from jonex_core.common.tool_runtime import runtime_brief


class KbTool(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    """一个知识库内的可执行工具；运行时与平台工具同格式，凭据加密存储。"""

    __tablename__ = "kb_tools"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    tool_name = Column(String(128), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    input_schema = Column(JSONB, nullable=False, default=dict)
    output_schema = Column(JSONB, nullable=False, default=dict)
    runtime = Column(JSONB, nullable=True)
    secret_encrypted = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)

    # ── 统一工具注册表（阶段 A 加列）：KB 自有工具的类型与非密钥配置 ──
    # kind = http | echo | model | vision | ocr；凭据仍只在 secret_encrypted（不写 capability_json）
    kind = Column(String(16), nullable=False, default="http")
    capability_json = Column(JSONB, nullable=False, default=dict)
    config_shape_hash = Column(String(64), nullable=False, default="")
    last_test_at = Column(DateTime, nullable=True)
    last_test_status = Column(String(32), nullable=False, default="")
    last_test_error_code = Column(String(64), nullable=False, default="")
    last_test_duration_ms = Column(Integer, nullable=True)
    last_test_config_shape_hash = Column(String(64), nullable=False, default="")
    # 登记人显式声明「调用不改变对方系统数据」；默认 false（按写操作对待）
    read_only = Column(Boolean, nullable=False, default=False)
    created_by = Column(String(64), nullable=True)
    updated_by = Column(String(64), nullable=True)

    def _run_state(self) -> dict:
        from jonex_core.common.tool_view import build_run_state, compute_configured  # noqa: PLC0415

        kind = self.kind or "http"
        configured = compute_configured(
            kind, self.capability_json or {}, self.runtime, bool(self.secret_encrypted),
        )
        # 本库自有工具：在本 KB 内的可用性即 enabled（不引用、无需 ref）
        return build_run_state(
            kind, configured=configured, enabled=bool(self.enabled),
            resolved_for_kb=bool(self.enabled),
            last_test_status=self.last_test_status or "",
            last_test_config_shape_hash=self.last_test_config_shape_hash or "",
            config_shape_hash=self.config_shape_hash or "",
        )

    def _test_state(self) -> str:
        from jonex_core.common.tool_view import test_state  # noqa: PLC0415

        return test_state(
            last_test_status=self.last_test_status or "",
            last_test_config_shape_hash=self.last_test_config_shape_hash or "",
            config_shape_hash=self.config_shape_hash or "",
        )

    def to_dict(self) -> dict:
        # 对外不泄漏 tenant_id 与凭据（明文、密文都不回）
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "tool_name": self.tool_name,
            "name": self.name,
            "description": self.description or "",
            "input_schema": self.input_schema or {},
            "output_schema": self.output_schema or {},
            "runtime": self.runtime,
            "runtime_brief": runtime_brief(self.runtime),
            "has_secret": bool(self.secret_encrypted),
            # 统一工具注册表（阶段 A）
            "kind": self.kind or "http",
            "capability": self.capability_json or {},
            "config_shape_hash": self.config_shape_hash or "",
            "last_test_at": self.last_test_at.isoformat() if self.last_test_at else None,
            "last_test_status": self.last_test_status or "",
            "last_test_error_code": self.last_test_error_code or "",
            "last_test_duration_ms": self.last_test_duration_ms,
            "last_test_config_shape_hash": self.last_test_config_shape_hash or "",
            "run_state": self._run_state(),
            "test_state": self._test_state(),
            "enabled": bool(self.enabled),
            "read_only": bool(self.read_only),
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = ["KbTool"]
