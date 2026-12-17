"""Knowledge Base service facade."""
import logging

from .abstract_schema_service import AbstractSchemaService
from .answer_feedback_service import AnswerFeedbackService
from .document_service import DocumentService
from .data_source_service import DataSourceService
from .folder_service import FolderService
from .tag_service import TagService
from .knowledge_info_service import KnowledgeInfoService
from .ontology_compiler import OntologyCompiler
from .ontology_definition_service import OntologyDefinitionService
from .ontology_reasoning.axiom_service import AxiomService
from .ontology_reasoning.rule_service import RuleService
from .ontology_query_service import OntologyQueryService
from .ontology_service import OntologyService
from .ontology_synonym_service import OntologySynonymService
from .ontology_tool_binding_service import OntologyToolBindingService
from .kb_tool_service import KbToolService
from .parse_result_service import ParseResultService
from .parser_setting_service import ParserSettingService
from .model_setting_service import ModelSettingService
from .llm_wiki_schema_service import LlmWikiSchemaService
from .nl2sql import Nl2SqlService
from .wiki_outline_service import WikiOutlineService
from .wiki_browse_service import WikiBrowseService
from .reconciliation_service import ReconciliationService
from .search_feedback_service import SearchFeedbackService
from .search_history_service import SearchHistoryService
from .search_service import SearchService
from .image_query_service import ImageQueryService
from .query_image_service import QueryImageService
from .task_runner_service import TaskRunnerService
from .task_watch_service import TaskWatchService
from .execution_registry import PostgresExecutionRegistry


logger = logging.getLogger(__name__)


class _KnowledgeInfoServiceWithOntologySeed(KnowledgeInfoService):
    """KB 创建成功后补种本体内置 Skill / Action 定义（延迟 import 避免环依赖）。"""

    async def create(self, tenant_id: str, data: dict) -> dict:
        result = await super().create(tenant_id, data)
        kb_type = str(result.get("kb_type") or "lightrag").strip().lower()
        try:
            from .kb_type_service import LLM_WIKI_TYPES

            if kb_type not in LLM_WIKI_TYPES:
                from jonex_core.common.tenant import require_tenant

                from .ontology_definition_seed import ensure_builtin_objects

                await ensure_builtin_objects(require_tenant(tenant_id), result["id"])
        except Exception:  # noqa: BLE001 — 补种失败不阻断 KB 创建，首次定义访问会懒补种
            logger.warning(
                "知识库创建后补种本体内置定义失败 kb=%s", result.get("id"),
                exc_info=True,
            )
        return result


class KnowledgeBaseService:
    def __init__(self):
        self.documents = DocumentService()
        self.folders = FolderService()
        self.tags = TagService()
        self.data_sources = DataSourceService()
        # ② NL→SQL 分源查询（spec 2026-09-28）。无状态，与其它服务同样一次构造。
        self.nl2sql = Nl2SqlService()
        self.knowledge_infos = _KnowledgeInfoServiceWithOntologySeed()
        self.search = SearchService()
        # [jonex] 以图问知识（两步式的第一步 + 图片生命周期）：
        #   `image_query` = 图片 → 查询文本（识别完只在 Redis 暂存，不落盘）
        #   `query_image` = 落盘 / 查看定位 / 释放清理 / 每小时兜底扫描
        # 两者共用同一份 `kb:imgq:*` 键规则（`image_query_service` 里那三个函数），
        # 所以历史服务必须拿到**同一个** query_image 实例，不能各建一个。
        self.query_image = QueryImageService()
        self.image_query = ImageQueryService()
        self.history = SearchHistoryService(query_image=self.query_image)
        self.feedback = SearchFeedbackService()
        self.answer_feedback = AnswerFeedbackService()
        self.parse_results = ParseResultService()
        self.parser_settings = ParserSettingService()
        self.model_settings = ModelSettingService()
        self.ontology_query = OntologyQueryService()
        self.ontology = OntologyService()
        self.reconciliation = ReconciliationService()
        self.compiler = OntologyCompiler()
        # 本体定义层（对象 / 属性 / 关系 / 约束）CRUD + 详情聚合 + 投影
        self.ontology_definitions = OntologyDefinitionService()
        # T4：公理表（KB 级唯一权威，D8）
        self.axioms = AxiomService()
        # T6：推理规则表
        self.reasoning_rules = RuleService()
        self.llm_wiki_schemas = LlmWikiSchemaService()
        # [jonex] Wiki 阅读目录（LLM 起草 + LLM 调整，纯展示投影，不参与检索）
        self.wiki_outlines = WikiOutlineService()
        # [jonex] Wiki 列式浏览（MCP 链接多跳的图源）：类型校验 + 全库图 + 降级
        self.wiki_browse = WikiBrowseService()
        self.synonyms = OntologySynonymService()
        # [jonex] 跨数据源抽象 schema（概念对齐层）：LLM 提候选 → 人工确认 → 检索期概念扩展
        self.abstract_schemas = AbstractSchemaService()
        # 本体 Skill/Action 实例 → 平台可执行工具的绑定 + 执行前解析（执行器唯一入口）
        self.tool_bindings = OntologyToolBindingService()
        # 知识库工具（KB 级工具目录）：本库登记的 API 工具，可绑定到本体实例
        self.kb_tools = KbToolService()
        # [jonex] 任务中心接入（只服务 Ontology 库 —— kb_type == "lightrag"）。
        # `task_runner` 是**运行方**：任务中心派活时进它（经 `_build_dispatch` 里那句
        # `dispatch.update(...bind())`）；`task_watch` 是 30 秒看门狗，盯每一步的下游
        # 跑完没有、替它上报终态（挂在既有对账循环尾部，不新起线程）。
        #
        # ⚠️ 构造 `task_runner` 会**当场**取任务运行时（`RunnerBase.__init__` 的「早失败」
        # 设计），所以这里得是进程里第一个碰它的地方 —— 见 `task_runner_service.
        # _ensure_task_runtime()` 为什么是「只补缺、不覆盖」。
        #
        # ⚠️ **`registry` 必须显式换成持久实现**：`RunnerBase.__init__` 默认给的是
        # `InMemoryExecutionRegistry`，漏传**不报错**、只会静默降级 —— 它的失效表现是
        # 「重启 / 多副本时认不出重派 → 重复建下游任务、重复扣配额、产出重复向量」。
        # 真正的兜底是 `capability.initialize()` 里那句 `registry.persistent` 自检。
        self.task_runner = TaskRunnerService(registry=PostgresExecutionRegistry())
        self.task_watch = TaskWatchService()


__all__ = ["KnowledgeBaseService"]
