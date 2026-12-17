"""审查配置 ORM：领域包、KB 实例行、规制与覆盖。

对应迁移 `deploy/postgres/migrations/011_logic_engine.sql`（schema `logic_engine`）。
这四张表只存**声明与配置**，不存审查产物（job / snapshot / 账本在后续阶段加）。
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TenantMixin, TimestampMixin


class LogicDomainPackage(Base, TimestampMixin):
    """平台内置领域包（镜像内 YAML 导入为默认行）。"""

    __tablename__ = "logic_domain_packages"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    scope = Column(String(128), nullable=False, index=True)
    package_version = Column(Integer, nullable=False, default=1)
    content_hash = Column(String(64), nullable=False, default="")
    constants_json = Column(JSONB, nullable=False, default=dict)
    # 抽取档位不在这里：它是执行侧的事（确定性 reader 起底 + 缺口补抽），
    # 包只带常量。曾经的 reader_json 谁也没读，属于看起来能配、实际无效的字段。
    enabled = Column(Boolean, nullable=False, default=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope": self.scope,
            "package_version": self.package_version,
            "content_hash": self.content_hash,
            "constants": self.constants_json or {},
            "enabled": bool(self.enabled),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class LogicReviewProfile(Base, TimestampMixin):
    """审查方案：一个 scope 的判定口径（常量），可关联本体模板。

    与领域包的区别只是归属与命名：本体基线在 business_domain.template_domains，
    审查口径在这里，两边是"可关联"而不是"包含"关系。
    """

    __tablename__ = "logic_review_profiles"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, default="", index=True)
    template_domain_id = Column(String(64), nullable=True, index=True)
    template_scenario_id = Column(String(64), nullable=True)
    scope = Column(String(128), nullable=False, index=True)
    profile_version = Column(Integer, nullable=False, default=1)
    content_hash = Column(String(64), nullable=False, default="")
    constants_json = Column(JSONB, nullable=False, default=dict)
    enabled = Column(Boolean, nullable=False, default=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope": self.scope,
            # 兼容别名：前端与既有接口仍用 package_* 命名，切到方案口径后再统一改名
            "package_id": self.id,
            "package_version": int(self.profile_version or 1),
            "profile_version": int(self.profile_version or 1),
            "content_hash": self.content_hash,
            "constants": self.constants_json or {},
            "template_domain_id": self.template_domain_id or "",
            "template_scenario_id": self.template_scenario_id or "",
            "enabled": bool(self.enabled),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class LogicReviewProfileRegulation(Base, TimestampMixin):
    """审查方案的基线规制条目（可选）：绑定时据此生成草稿规制。"""

    __tablename__ = "logic_review_profile_regulations"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    profile_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    folder = Column(String(255), nullable=False, default="")
    yaml_text = Column(Text, nullable=False, default="")
    seq = Column(Integer, nullable=False, default=0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "profile_id": self.profile_id,
            "name": self.name,
            "folder": self.folder,
            "yaml_text": self.yaml_text,
            "seq": int(self.seq or 0),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }

class LogicDomain(Base, TenantMixin, TimestampMixin):
    """KB 绑定的审查方案实例行：生效内容 = profile ⊕ overrides。"""

    __tablename__ = "logic_domains"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False)
    package_id = Column(String(64), nullable=True)
    # 审查方案：与 package_id 并存（切换期两边都写，读优先 profile_id）
    profile_id = Column(String(64), nullable=True)
    overrides_json = Column(JSONB, nullable=False, default=dict)
    enabled = Column(Boolean, nullable=False, default=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "package_id": self.package_id,
            "profile_id": self.profile_id or self.package_id or "",
            "overrides": self.overrides_json or {},
            "enabled": bool(self.enabled),
        }


class LogicRegulation(Base, TimestampMixin):
    """规制：`tenant_id`/`knowledge_base_id` 为空表示平台基线包。"""

    __tablename__ = "logic_regulations"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=True, index=True)
    knowledge_base_id = Column(String(128), nullable=True, index=True)
    name = Column(String(255), nullable=False)
    scope = Column(String(128), nullable=False, default="")
    # 规制文件目录的分组名（自由文本，'' = 未分组）；同名视为同一组，不做层级
    folder = Column(Text, nullable=False, default="")
    status = Column(String(32), nullable=False, default="draft")
    published = Column(Boolean, nullable=False, default=False)
    ruleset = Column(JSONB, nullable=False, default=dict)
    ruleset_hash = Column(String(64), nullable=False, default="")
    rule_source_manifest = Column(JSONB, nullable=False, default=list)
    # 治理元数据：按 rule_id 组织的技术标签 / 抽取质量 / 审阅标记 / 规则级适用范围。
    # **不进 ruleset payload**（否则 ruleset_hash 与既有裁决全部失效），见 regulation_metadata。
    rule_metadata_json = Column(JSONB, nullable=False, default=dict)
    applicability_json = Column(
        JSONB, nullable=False, default=lambda: {"mode": "general", "document_category_codes": []},
    )
    rule_metadata_hash = Column(String(64), nullable=False, default="")
    regulation_applicability_hash = Column(String(64), nullable=False, default="")
    # 文件优先：一条规制对应一份上传的文件，原文由 logic_engine 自己持有
    file_name = Column(String(255), nullable=False, default='')
    file_size = Column(Integer, nullable=False, default=0)
    mime_type = Column(String(128), nullable=False, default='')
    content_hash = Column(String(64), nullable=False, default='')
    storage_backend = Column(String(32), nullable=False, default='')
    storage_key = Column(String(512), nullable=False, default='')
    has_content = Column(Boolean, nullable=False, default=False)
    parsed_text = Column(Text, nullable=True)
    extractor_version = Column(String(64), nullable=False, default='')
    quality_score = Column(Integer, nullable=True)
    quality_issues = Column(JSONB, nullable=False, default=list)
    # 异步抽取状态：running / succeeded / failed（空 = 从未异步跑过）
    extract_status = Column(String(32), nullable=False, default='')
    extract_error = Column(Text, nullable=False, default='')
    extract_started_at = Column(DateTime, nullable=True)
    extract_finished_at = Column(DateTime, nullable=True)

    def to_dict(self, *, with_ruleset: bool = False) -> dict:
        payload = {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "name": self.name,
            "scope": self.scope,
            "folder": self.folder or "",
            "status": self.status,
            "published": bool(self.published),
            "ruleset_hash": self.ruleset_hash,
            # 规则数：界面/接口都靠它显示，之前只有 list 接口单独算，单条返回里没有
            "rule_count": len((self.ruleset or {}).get("rules") or []),
            # 来源：手工导入 / 抽取自哪份文档 —— 界面要能回答「这条规制是哪来的」
            "rule_source_manifest": self.rule_source_manifest or [],
            "file_name": self.file_name or "",
            "file_size": int(self.file_size or 0),
            "mime_type": self.mime_type or "",
            "content_hash": self.content_hash or "",
            "has_content": bool(self.has_content),
            "extractor_version": self.extractor_version or "",
            "quality_score": self.quality_score,
            "quality_issues": self.quality_issues or [],
            "extract_status": self.extract_status or "",
            "extract_error": self.extract_error or "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if with_ruleset:
            payload["ruleset"] = self.ruleset or {}
        return payload


class LogicRegulationOverride(Base, TenantMixin, TimestampMixin):
    """KB 对基线规制的覆盖：disable / patch / append。"""

    __tablename__ = "logic_regulation_overrides"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    regulation_id = Column(String(64), nullable=False, index=True)
    rule_id = Column(String(128), nullable=False)
    action = Column(String(16), nullable=False)
    patch_json = Column(JSONB, nullable=False, default=dict)
    created_by = Column(String(64), nullable=True)
    # Phase 4 / D6：覆盖有独立审批状态，只有 approved 的进入生效规则集
    status = Column(String(32), nullable=False, default='approved')
    submitted_by = Column(String(128), nullable=False, default='')
    approved_by = Column(String(128), nullable=False, default='')
    approved_at = Column(DateTime, nullable=True)
    reason = Column(Text, nullable=False, default='')

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "regulation_id": self.regulation_id,
            "rule_id": self.rule_id,
            "status": self.status or "approved",
            "submitted_by": self.submitted_by or "",
            "approved_by": self.approved_by or "",
            "approved_at": self.approved_at.isoformat() if self.approved_at else None,
            "reason": self.reason or "",
            "action": self.action,
            "patch_json": self.patch_json or {},
        }


__all__ = [
    "LogicDomain",
    "LogicDomainPackage",
    "LogicRegulation",
    "LogicRegulationOverride",
]
