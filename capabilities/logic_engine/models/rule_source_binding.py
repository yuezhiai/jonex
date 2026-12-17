"""规则来源 binding：显式登记哪些不可变 release 参与某 scope 的解析。

为什么不靠"把该 scope 下所有已发布规制都捞进来"：
- 多份规制并存时需要能单独启停某个来源；
- 发布新版本时必须原子地把 binding 指向新 release，否则会出现"发布了新版、
  执行仍用旧 release"且不报错；
- 解析入口只读 enabled binding 指向的 release，来源集合因此可解释、可审计。
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, String, func
from sqlalchemy.dialects.postgresql import JSONB  # noqa: F401  （与同目录模型保持一致的导入面）

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicRuleSourceBinding(Base, TimestampMixin):
    """一条 = 某个 scope 下「这份规制」当前生效的 release。"""

    __tablename__ = "logic_rule_source_bindings"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False)
    regulation_id = Column(String(64), nullable=False)
    regulation_release_id = Column(String(64), nullable=False)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    activated_by = Column(String(64), nullable=False, default="", server_default="")
    activated_at = Column(DateTime, nullable=True, server_default=func.now())
    deactivated_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "regulation_id": self.regulation_id,
            "regulation_release_id": self.regulation_release_id,
            "enabled": bool(self.enabled),
            "activated_by": self.activated_by or "",
            "activated_at": self.activated_at.isoformat() if self.activated_at else None,
            "deactivated_at": self.deactivated_at.isoformat() if self.deactivated_at else None,
        }
