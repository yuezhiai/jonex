"""
知识库信息模型 — KnowledgeInfo
"""
import uuid

from sqlalchemy import Boolean, Column, Integer, String, Text
from sqlalchemy import Boolean, Column, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import SoftDeleteMixin, TenantMixin, TimestampMixin


class KnowledgeInfo(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    """知识库信息 — 领域知识管理的元数据主表"""

    __tablename__ = "knowledge_info"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    space_id = Column(String(64), nullable=False, index=True)
    name = Column(String(255), nullable=False)
    description = Column(Text)
    data_source_types = Column(JSONB, default=list)
    document_count = Column(Integer, default=0)
    status = Column(String(32), default="synced")
    owner_id = Column(String(64))
    # [jonex] 知识库类型：lightrag（标准检索型：向量+图谱+本体）
    #                  / openkb / jonex_wiki（Wiki 编译型：LLM 编译为结构化 Wiki）
    # 创建时选定，之后不可变（改类型意味着旧数据全部失效）。
    # 原名 pipeline_type，位于 service_knowledge_bases。
    kb_type = Column(String(16), nullable=False, default="lightrag")
    # [jonex] 库级派单值（2026-10-09）：这个库走哪条入库链，`rag` / `jonex_anything`。
    # **NULL 是合法值** = 没表态、跟随服务端开关（`KB_INGEST_BACKEND`）—— 存量库全是
    # NULL；P3a（2026-10-17）起该开关缺省已翻为 `jonex_anything`，故 NULL 的
    # **cos/s3/local 存储**的库现在未设库值即默认走新链（回滚 = 显式设
    # `KB_INGEST_BACKEND=rag`）。**仅剩一条硬回落**不受开关影响、恒走 `rag`：
    # 未知存储后端（既没有预签名 URL 也没有本地共享卷路径）。`local` 自 P4b
    # （2026-10-17）起放行（引擎直读共享卷）；`jonex_wiki`（P3b）与 `openkb`（P4b）
    # 也都受开关/库值管辖 —— 走 jxa 时引擎分别交付 `content_list.json` / `content.md`。
    # 起因：ESWiki（要 jxa）与 raganything（要 rag）的需求
    # 撞在同一个全局 env 上，改谁伤谁；下沉到库上后两边各自就地设置。
    # 建列脚本：`deploy/postgres/update/045_knowledge_info_ingest_backend.sql`。
    ingest_backend = Column(String(32), nullable=True)
    wiki_generation_requested = Column(Boolean, nullable=False, default=True)
    # [jonex] P2 库级派单值：这个库的 **compile 步**（本体编译）走哪个后端，
    # `rag`（atomic-rag 现状）/ `ontology_compile`（独立编译服务）。
    # **NULL 是合法值** = 没表态、跟随服务端开关（`ONTOLOGY_COMPILE_BACKEND`）—— 存量库全是
    # NULL ⇒ 未设库值即跟随开关（P4a 2026-10-17 起开关缺省已翻为 `ontology_compile`）。
    # ⚠ 与上一列是**两把钥匙、两个语义**：`ingest_backend` 管解析链，本列管 compile 步；
    # 前者写进 `extra_metadata["ingest_backend"]`，后者写进 `extra_metadata["ontology_compile_backend"]`。
    # 建列脚本：`deploy/postgres/update/057_knowledge_info_ontology_compile_backend.sql`。
    # ⚠ 刻意**不进 `to_dict`**：库级 API 暴露（前端/接口层）是设计 §5.5 的独立项，本期不做
    # （本期只有列 + env）；读取走 `kb_type_service.get_kb_ontology_compile_backend` 直查列。
    ontology_compile_backend = Column(String(32), nullable=True)
    # [jonex] 库级 procedural（Skill/Action 规程）抽取开关：TRUE = 参与；NULL/FALSE = 不参与。
    # 与进程级总闸 ONTOLOGY_PROCEDURAL_EXTRACT_ENABLED AND 生效。需要库级开关的原因：
    # 内置 TBox 都含 Action，「schema 含 Action」不能再当灰度条件。派单时读、随 schema 下发
    # （kb_type_service.get_kb_procedural_extract）。to_dict 按「明确为 TRUE」输出布尔，
    # 与读取侧同口径；可经 update_knowledge_info 设置（知识库设计界面的动态本体开关）。
    # 建列脚本：deploy/postgres/update/082_ontology_skill_action_tools.sql。
    procedural_extract = Column(Boolean, nullable=True)
    # 库级「抽取期调用工具」开关：TRUE = 写图前按 TBox 的 `catalog:` 抽取技能声明调用登记的只读工具
    # 补充 / 校验抽取结果；NULL / FALSE = 不调用。与进程总闸 ONTOLOGY_EXTRACT_TOOL_ENABLED AND 生效
    # （见 services/extract_tool_service.py）。建列脚本：deploy/postgres/update/090_ontology_tool_read_only_qa_callable.sql。
    extract_tool_calls = Column(Boolean, nullable=True)
    # [jonex] 解析后相似检测：KB 级开关 + 阈值覆盖（NULL = 跟随 env）
    similarity_check_enabled = Column(Boolean, nullable=False, default=False)
    similarity_check_threshold = Column(Numeric(4, 3), nullable=True)

    # 结构化数据支持（数据源 / schema / 抽象 schema / 血缘 / 治理 / ETL / ②）。
    # 新建默认关闭；存量由 015 迁移置为开启；关闭不删除任何数据。
    structured_enabled = Column(Boolean, nullable=False, default=False)
    # [阶段 1.5] 解析完成后自动发布 verified 简单单表（默认开，KB 级可关）。
    # 复杂/降级表不自动转换，仍走转换预览确认。
    auto_publish_verified_tables = Column(Boolean, nullable=False, default=True)
    # 本体闸门（D9）：独立于 structured_enabled，默认开启。控制抽象 schema 的
    # get/save/import/merge/快照，以及公理与规则动作；关闭不删除任何数据。
    ontology_enabled = Column(Boolean, nullable=False, default=True)
    # 推理链开关（D11）：只控制检索时的规则推导展示，默认关闭；只有 TRUE 算开。
    reasoning_enabled = Column(Boolean, nullable=False, default=False)
    # 抽象 schema 自动增量：数据源 Schema 变更后，自动跑增量构造并直接 active。
    # 只增不删（mode=append / incremental_only）；新知识库默认开启。
    abstract_auto_incremental = Column(Boolean, nullable=False, default=True)

    def to_dict(self, space_name: str = None):
        result = {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id,
            "name": self.name,
            "description": self.description,
            "data_source_types": self.data_source_types or [],
            "document_count": self.document_count or 0,
            "status": self.status,
            "owner_id": self.owner_id,
            "kb_type": self.kb_type,  # [jonex]
            "wiki_generation_requested": self.wiki_generation_requested is not False,
            "structured_enabled": bool(self.structured_enabled),
            "auto_publish_verified_tables": bool(self.auto_publish_verified_tables),
            # 本体闸门（D9）：独立于结构化开关
            "ontology_enabled": bool(self.ontology_enabled),
            # 推理链开关（D11）：只有 TRUE 算开
            "reasoning_enabled": bool(self.reasoning_enabled),
            "abstract_auto_incremental": bool(self.abstract_auto_incremental),
            "ingest_backend": self.ingest_backend,  # [jonex] NULL = 跟随服务端开关
            # [jonex] 动态本体（技能 / 动作抽取）库级开关；NULL 与 FALSE 都是关
            "procedural_extract": self.procedural_extract is True,
            # 抽取期调用工具库级开关；NULL 与 FALSE 都是关
            "extract_tool_calls": self.extract_tool_calls is True,
            "similarity_check_enabled": bool(self.similarity_check_enabled),
            "similarity_check_threshold": (
                float(self.similarity_check_threshold)
                if self.similarity_check_threshold is not None else None
            ),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
        if space_name:
            result["space_name"] = space_name
        return result
