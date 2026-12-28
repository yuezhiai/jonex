"""审计日志枚举与动作常量

跨能力共享的审计枚举类型。所有 capability 容器都包含 jonex_core，
因此此处定义的枚举可在任意能力服务中安全导入，无需 try-except 保护。

包含:
    - ResourceType: 资源类型枚举
    - _ACTION_TO_RESOURCE: action → resource_type 推导映射
    - HTTP_METHOD_TEMPLATE: HTTP 方法模板常量
"""

from enum import Enum
from typing import Optional


class ResourceType(str, Enum):
    """资源类型枚举，与 action 的分类对应。

    枚举值即 DB 中 resource 列的原始值，_RESOURCE_LABEL_ZH/_RESOURCE_LABEL_EN
    提供中英文显示名。

    使用:
        ResourceType.DOCUMENT.value        # "document"
        ResourceType.DOCUMENT.label_zh     # "文档"
        ResourceType.DOCUMENT.label_en     # "Document"
        ResourceType.HTTP.label_zh         # "HTTP 请求"
    """

    # ---- 文档 ----
    DOCUMENT = "document"
    DATA_SOURCE = "data_source"
    # ---- 派生资产（数据治理目录） ----
    TABLE = "table"
    COLUMN = "column"
    METRIC = "metric"
    FOLDER = "folder"
    SPACE = "space"
    TAG = "tag"
    SYNONYM = "synonym"
    LINEAGE_EDGE = "lineage_edge"
    LINEAGE_FORBIDDEN_PAIR = "lineage_forbidden_pair"
    STANDARD_ASSET = "standard_asset"
    STANDARD_BINDING = "standard_binding"
    DATA_CONTRACT = "data_contract"
    QUALITY_RULE = "quality_rule"
    QUALITY_RUN = "quality_run"
    QUALITY_ISSUE = "quality_issue"
    GOVERNANCE_LABEL = "governance_label"
    GOVERNANCE_TAG = "governance_tag"
    GOVERNANCE_POLICY = "governance_policy"
    GOVERNANCE_CLEARANCE = "governance_clearance"
    ONTOLOGY_DATA_ALIGNMENT = "ontology_data_alignment"
    ONTOLOGY_TOOL_BINDING = "ontology_tool_binding"
    KB_TOOL = "kb_tool"

    # ---- 本体 ----
    ONTOLOGY_INSTANCE = "ontology_instance"
    ONTOLOGY_RELATION = "ontology_relation"
    ONTOLOGY_GRAPH = "ontology_graph"
    ONTOLOGY_STATISTICS = "ontology_statistics"
    ONTOLOGY_QUERY = "ontology_query"
    ONTOLOGY_AXIOM = "ontology_axiom"
    REASONING_RULE = "reasoning_rule"
    ONTOLOGY_OBJECT_DEF = "ontology_object_def"
    ONTOLOGY_ATTRIBUTE_DEF = "ontology_attribute_def"
    ONTOLOGY_RELATION_DEF = "ontology_relation_def"
    ONTOLOGY_CONSTRAINT_DEF = "ontology_constraint_def"

    # ---- 解析/编译 ----
    PARSER_SETTING = "parser_setting"
    CHUNK = "chunk"
    COMPILED_SCHEMA = "compiled_schema"
    RAW_CONTENT = "raw_content"

    # ---- 服务 ----
    SERVICE = "service"
    SERVICE_API_KEY = "service_api_key"
    KNOWLEDGE_INFO = "knowledge_info"

    # ---- 业务域 ----
    PROMPT_TEMPLATE = "prompt_template"
    ADAPTER = "adapter"
    PARSER = "parser"
    ACCESS_METHOD = "access_method"
    TEMPLATE_CONSTRAINT = "template_constraint"
    TEMPLATE_DOMAIN = "template_domain"
    TEMPLATE_OBJECT = "template_object"
    TEMPLATE_RELATION = "template_relation"
    TEMPLATE_SCENARIO = "template_scenario"
    PROVIDER = "provider"
    SKILL = "skill"
    PROMPT = "prompt"

    # ---- 权限 ----
    USER = "user"
    ROLE = "role"
    PERMISSION = "permission"
    MENU = "menu"
    APPLICATION = "application"
    SYSTEM_CONFIG = "system_config"
    TASK_SCHEDULE = "task_schedule"

    # ---- 认证/搜索 ----
    AUTH = "auth"
    SEARCH = "search"
    SEARCH_FEEDBACK = "search_feedback"
    SEARCH_HISTORY = "search_history"

    # ---- 编辑器 ----
    EDITOR_STATE = "editor_state"

    # ---- 企业身份集成 ----
    IDENTITY_INTEGRATION = "identity_integration"
    IDENTITY_SYNC = "identity_sync"

    # ---- 通用 ----
    HTTP = "http"
    MCP_KEY = "mcp_key"
    OPEN_API_KEY = "open_api_key"
    OPERATION = "operation"
    TASK = "task"

    @property
    def label_zh(self) -> str:
        """中文标签，未知值返回原值"""
        return _RESOURCE_LABEL_ZH.get(self.value, self.value)

    @property
    def label_en(self) -> str:
        """英文标签，未知值返回原值"""
        return _RESOURCE_LABEL_EN.get(self.value, self.value)

    @classmethod
    def get_labels(cls, resource: str) -> dict[str, str]:
        """返回指定 resource_type 的中英文标签。

        用于 /audit-logs/resource-types API 将原始 resource 值映射为结构化标签。
        未知值返回原值作为 label_zh 和 label_en。
        """
        return {
            "label_zh": _RESOURCE_LABEL_ZH.get(resource, resource),
            "label_en": _RESOURCE_LABEL_EN.get(resource, resource),
        }

    @classmethod
    def resolve(cls, action: str) -> str | None:
        """从 action 推导对应的 resource_type。

        用于 collect() 和 @audit_action 装饰器自动填充 resource 字段。
        未知 action 返回 None。
        """
        if not action:
            return None
        return _ACTION_TO_RESOURCE.get(action)


# ============ 资源类型中文标签映射 ============

_RESOURCE_LABEL_ZH: dict[str, str] = {
    # ---- 文档 ----
    "document": "文档",
    "data_source": "数据源",
    "table": "表",
    "column": "列",
    "metric": "指标",
    "folder": "文件夹",
    "space": "空间",
    "tag": "标签",
    "synonym": "同义词",
    "lineage_edge": "血缘边",
    "lineage_forbidden_pair": "禁止同查表对",
    "standard_asset": "标准资产",
    "standard_binding": "标准落标绑定",
    "data_contract": "数据合同",
    "quality_rule": "质量规则",
    "quality_run": "质量巡检",
    "quality_issue": "质量问题工单",
    "governance_label": "治理标签",
    "governance_tag": "治理标签字典",
    "governance_policy": "治理策略",
    "governance_clearance": "用户数据密级",
    "ontology_data_alignment": "跨模态对齐",
    "ontology_tool_binding": "工具绑定",
    "kb_tool": "知识库工具",
    # ---- 本体 ----
    "ontology_instance": "本体实例",
    "ontology_relation": "本体关系",
    "ontology_graph": "本体图",
    "ontology_statistics": "本体统计",
    "ontology_query": "本体查询",
    "ontology_axiom": "本体公理",
    "reasoning_rule": "推理规则",
    "ontology_object_def": "本体对象定义",
    "ontology_attribute_def": "本体属性定义",
    "ontology_relation_def": "本体关系定义",
    "ontology_constraint_def": "本体约束定义",
    # ---- 解析/编译 ----
    "parser_setting": "解析器设置",
    "chunk": "切片",
    "compiled_schema": "编译模式",
    "raw_content": "原始内容",
    # ---- 服务 ----
    "service": "服务",
    "service_api_key": "服务 API 密钥",
    "knowledge_info": "知识信息",
    # ---- 业务域 ----
    "prompt_template": "提示词模板",
    "adapter": "适配器",
    "parser": "解析器",
    "access_method": "数据接入",
    "template_constraint": "模板约束",
    "template_domain": "模板领域",
    "template_object": "模板对象",
    "template_relation": "模板关系",
    "template_scenario": "模板场景",
    "provider": "提供商",
    "skill": "技能",
    "prompt": "提示词",
    # ---- 权限 ----
    "user": "用户",
    "role": "角色",
    "permission": "权限",
    "menu": "菜单",
    "application": "应用",
    "system_config": "系统配置",
    "task_schedule": "任务调度",
    # ---- 认证/搜索 ----
    "auth": "认证",
    "search": "搜索",
    "search_feedback": "搜索反馈",
    "search_history": "搜索历史",
    # ---- 编辑器 ----
    "editor_state": "编辑器状态",
    # ---- 企业身份集成 ----
    "identity_integration": "企业身份集成配置",
    "identity_sync": "同步任务",
    # ---- 通用 ----
    "http": "HTTP 请求",
    "mcp_key": "MCP Key",
    "open_api_key": "开放 API Key",
    "operation": "异步操作",
    "task": "任务",
}

_RESOURCE_LABEL_EN: dict[str, str] = {
    # ---- 文档 ----
    "document": "Document",
    "data_source": "Data Source",
    "table": "Table",
    "column": "Column",
    "metric": "Metric",
    "folder": "Folder",
    "space": "Space",
    "tag": "Tag",
    "synonym": "Synonym",
    "lineage_edge": "Lineage Edge",
    "lineage_forbidden_pair": "Forbidden Lineage Pair",
    "standard_asset": "Standard Asset",
    "standard_binding": "Standard Asset Binding",
    "data_contract": "Data Contract",
    "quality_rule": "Quality Rule",
    "quality_run": "Quality Run",
    "quality_issue": "Quality Issue",
    "governance_label": "Governance Label",
    "governance_tag": "Governance Tag",
    "governance_policy": "Governance Policy",
    "governance_clearance": "User Data Clearance",
    "ontology_data_alignment": "Cross-modal Alignment",
    "ontology_tool_binding": "Tool Binding",
    "kb_tool": "Knowledge Base Tool",
    # ---- 本体 ----
    "ontology_instance": "Ontology Instance",
    "ontology_relation": "Ontology Relation",
    "ontology_graph": "Ontology Graph",
    "ontology_statistics": "Ontology Statistics",
    "ontology_query": "Ontology Query",
    "ontology_axiom": "Ontology Axiom",
    "reasoning_rule": "Reasoning Rule",
    "ontology_object_def": "Ontology Object Definition",
    "ontology_attribute_def": "Ontology Attribute Definition",
    "ontology_relation_def": "Ontology Relation Definition",
    "ontology_constraint_def": "Ontology Constraint Definition",
    # ---- 解析/编译 ----
    "parser_setting": "Parser Setting",
    "chunk": "Chunk",
    "compiled_schema": "Compiled Schema",
    "raw_content": "Raw Content",
    # ---- 服务 ----
    "service": "Service",
    "service_api_key": "Service API Key",
    "knowledge_info": "Knowledge Info",
    # ---- 业务域 ----
    "prompt_template": "Prompt Template",
    "adapter": "Adapter",
    "parser": "Parser",
    "access_method": "Access Method",
    "template_constraint": "Template Constraint",
    "template_domain": "Template Domain",
    "template_object": "Template Object",
    "template_relation": "Template Relation",
    "template_scenario": "Template Scenario",
    "provider": "Provider",
    "skill": "Skill",
    "prompt": "Prompt",
    # ---- 权限 ----
    "user": "User",
    "role": "Role",
    "permission": "Permission",
    "menu": "Menu",
    "application": "Application",
    "system_config": "System Config",
    "task_schedule": "Task Schedule",
    # ---- 认证/搜索 ----
    "auth": "Authentication",
    "search": "Search",
    "search_feedback": "Search Feedback",
    "search_history": "Search History",
    # ---- 编辑器 ----
    "editor_state": "Editor State",
    # ---- 企业身份集成 ----
    "identity_integration": "Identity Integration Config",
    "identity_sync": "Sync Task",
    # ---- 通用 ----
    "http": "HTTP Request",
    "mcp_key": "MCP Key",
    "open_api_key": "Open API Key",
    "operation": "Operation",
    "task": "Task",
}

# ============ Action → ResourceType 映射 ============

_ACTION_TO_RESOURCE: dict[str, str] = {
    # ---- 认证 → auth ----
    "auth.login": "auth",
    "auth.exchange_ticket": "auth",
    "auth.logout": "auth",
    "auth.backchannel_logout": "auth",
    "impersonate_start": "auth",
    "impersonate_end": "auth",
    "impersonate_expired": "auth",
    # ---- 文档 → document ----
    "document.upload": "document",
    "document.parse": "document",
    "document.parse_done": "document",
    "document.parse_failed": "document",
    "document.parse_recover": "document",
    "document.reparse": "document",
    "document.delete": "document",
    # ---- HTTP → http ----
    "http.get": "http",
    "http.post": "http",
    "http.put": "http",
    "http.delete": "http",
    "http.patch": "http",
    # ---- 提示词模板 → prompt_template ----
    "create_prompt_template": "prompt_template",
    "update_prompt_template": "prompt_template",
    "delete_prompt_template": "prompt_template",
    "copy_prompt_template": "prompt_template",
    "get_prompt_template": "prompt_template",
    "rollback_prompt_template": "prompt_template",
    "list_prompt_templates": "prompt_template",
    "list_prompt_template_versions": "prompt_template",
    # ---- 适配器 → adapter ----
    "create_adapter": "adapter",
    "update_adapter": "adapter",
    "connect_adapter": "adapter",
    "disconnect_adapter": "adapter",
    "list_adapters": "adapter",
    # ---- 解析器 → parser ----
    "create_parser": "parser",
    "update_parser": "parser",
    "list_parsers": "parser",
    # ---- 数据接入 → access_method ----
    "create_access_method": "access_method",
    "update_access_method": "access_method",
    "list_access_methods": "access_method",
    # ---- 模板约束 → template_constraint ----
    "create_template_constraint": "template_constraint",
    "delete_template_constraint": "template_constraint",
    "update_template_constraint": "template_constraint",
    "list_template_constraints": "template_constraint",
    # ---- 模板领域 → template_domain ----
    "create_template_domain": "template_domain",
    "delete_template_domain": "template_domain",
    "update_template_domain": "template_domain",
    "get_template_domain": "template_domain",
    "list_template_domains": "template_domain",
    # ---- 模板对象 → template_object ----
    "create_template_object": "template_object",
    "delete_template_object": "template_object",
    "update_template_object": "template_object",
    "list_template_objects": "template_object",
    # ---- 模板关系 → template_relation ----
    "create_template_relation": "template_relation",
    "delete_template_relation": "template_relation",
    "update_template_relation": "template_relation",
    "list_template_relations": "template_relation",
    # ---- 模板场景 → template_scenario ----
    "create_template_scenario": "template_scenario",
    "delete_template_scenario": "template_scenario",
    "update_template_scenario": "template_scenario",
    "get_template_scenario": "template_scenario",
    "list_template_scenarios": "template_scenario",
    # ---- 提供商 → provider ----
    "create_provider": "provider",
    "update_provider": "provider",
    "test_provider": "provider",
    "list_providers": "provider",
    # ---- 技能 → skill ----
    "enable_skill": "skill",
    "disable_skill": "skill",
    "get_skill": "skill",
    "list_skills": "skill",
    "list_enabled_mcp_tools": "skill",
    # ---- 知识库 → knowledge_info / document / folder / data_source / tag / synonym / lineage_edge / service / space / chunk / parser_setting / compiled_schema / raw_content / editor_state / ontology_* ----
    # 工具目录管理（平台管理员）：资源仍是 skill_catalog 的行
    "list_skill_catalog": "skill",
    "get_skill_catalog": "skill",
    "create_skill_catalog": "skill",
    "update_skill_catalog": "skill",
    # 执行器自己落审计（action 名不含审计关键字，Sidecar 不会自动采集）
    "execute_ontology_action": "skill",
    # ---- 本体实例 → 可执行工具绑定 ----
    "list_tool_bindings": "ontology_tool_binding",
    "list_bindable_tools": "ontology_tool_binding",
    "create_tool_binding": "ontology_tool_binding",
    "update_tool_binding": "ontology_tool_binding",
    "delete_tool_binding": "ontology_tool_binding",
    "resolve_action_execution": "ontology_tool_binding",
    # 只读预览未保存的参数映射（不调用工具）
    "preview_tool_binding_mapping": "ontology_tool_binding",
    # AI 辅助参数映射：只生成建议，不写库
    "propose_tool_binding_mapping": "ontology_tool_binding",
    "refine_tool_binding_mapping": "ontology_tool_binding",
    "propose_extract_tool_declaration": "kb_tool",
    "refine_extract_tool_declaration": "kb_tool",
    "propose_kb_tool_draft": "kb_tool",
    # 执行器代用户取执行计划（按知识库写权限判定）
    "prepare_action_execution": "ontology_tool_binding",
    # 知识库问答自动调用绑定工具（服务内自己落审计）
    "ontology_call_tool": "ontology_tool_binding",
    # 写图前调用抽取期工具（catalog: 声明；服务内自己落审计）
    "ontology_extract_tool": "kb_tool",
    # 编辑对象弹窗试跑抽取期工具声明（服务内自己落审计）
    "preview_extract_tool": "kb_tool",
    # ---- 知识库工具（KB 级工具目录）----
    "list_kb_tools": "kb_tool",
    "create_kb_tool": "kb_tool",
    "update_kb_tool": "kb_tool",
    "delete_kb_tool": "kb_tool",
    "test_kb_tool": "kb_tool",
    "run_kb_tool": "kb_tool",
    # ---- 知识库 → knowledge_info / document / folder / data_source / tag / synonym / service / space / chunk / parser_setting / compiled_schema / raw_content / editor_state / ontology_* ----
    "add_document_tag": "document",
    "cancel_search_feedback": "search_feedback",
    "clear_search_history": "search_history",
    "create_data_source": "data_source",
    "create_folder": "folder",
    "create_knowledge_info": "knowledge_info",
    "create_lineage_edge": "lineage_edge",
    # 血缘导入 / 读取 / OpenLineage 摄入（此前漏登记 ⇒ 审计资源列为空）
    "import_lineage_file": "lineage_edge",
    "list_lineage_edges": "lineage_edge",
    "list_lineage_paths": "lineage_edge",
    "ingest_lineage_event": "data_source",
    # 禁止同查表对（roadmap #10）
    "list_lineage_forbidden_pairs": "lineage_forbidden_pair",
    "create_lineage_forbidden_pair": "lineage_forbidden_pair",
    "update_lineage_forbidden_pair": "lineage_forbidden_pair",
    "delete_lineage_forbidden_pair": "lineage_forbidden_pair",
    "suggest_lineage_forbidden_pairs": "lineage_forbidden_pair",
    # 标准资产（W2.2）：只登记写动作；读动作不产生审计
    "create_standard_draft": "standard_asset",
    "update_standard_draft": "standard_asset",
    "publish_standard_asset": "standard_asset",
    "retire_standard_asset": "standard_asset",
    "delete_standard_draft": "standard_asset",
    # 标准落标绑定（W2.6）：只登记写动作；读视图不产生审计
    "standard_binding_create": "standard_binding",
    "standard_binding_update": "standard_binding",
    "standard_binding_delete": "standard_binding",
    # Sidecar 用能力 action 名推导资源；两套命名都要登记。
    "create_standard_binding": "standard_binding",
    "update_standard_binding": "standard_binding",
    "delete_standard_binding": "standard_binding",
    # 数据合同（W2.3）：只登记写动作；读动作不产生审计
    "create_data_contract_draft": "data_contract",
    "update_data_contract_draft": "data_contract",
    "publish_data_contract": "data_contract",
    "retire_data_contract": "data_contract",
    "delete_data_contract_draft": "data_contract",
    "import_data_contract": "data_contract",
    # 数据质量闭环（W2.5）：只登记写动作；读动作不产生审计
    "quality_rule_create": "quality_rule",
    "quality_rule_update": "quality_rule",
    "quality_rule_delete": "quality_rule",
    "quality_rule_import": "quality_rule",
    "quality_run_create": "quality_run",
    "quality_run_submit": "quality_run",
    "quality_run_fail": "quality_run",
    "quality_issue_assign": "quality_issue",
    "quality_issue_status": "quality_issue",
    "quality_issue_verify": "quality_issue",
    "quality_issue_comment": "quality_issue",
    # 数据治理控制面 P1（#11）
    "list_governance_labels": "governance_label",
    "create_governance_label": "governance_label",
    "update_governance_label": "governance_label",
    "delete_governance_label": "governance_label",
    "list_governance_tags": "governance_tag",
    "create_governance_tag": "governance_tag",
    "update_governance_tag": "governance_tag",
    "delete_governance_tag": "governance_tag",
    "list_governance_clearance": "governance_clearance",
    "set_governance_clearance": "governance_clearance",
    "list_governance_policies": "governance_policy",
    "create_governance_policy": "governance_policy",
    "update_governance_policy": "governance_policy",
    "delete_governance_policy": "governance_policy",
    "list_governance_audit": "governance_label",
    "evaluate_governance_policy": "governance_policy",
    # 结构化数据资产投影与跨模态对齐（P1.5a/P1.5b）
    "rebuild_ontology_data_assets": "data_source",
    "list_ontology_data_assets": "data_source",
    "suggest_ontology_alignments": "ontology_data_alignment",
    "list_ontology_alignments": "ontology_data_alignment",
    "set_ontology_alignment_status": "ontology_data_alignment",
    "create_ontology_instance": "ontology_instance",
    "create_ontology_relation": "ontology_relation",
    "create_parser_setting": "parser_setting",
    "create_service": "service",
    "create_service_api_key": "service_api_key",
    "create_space": "space",
    "create_synonym": "synonym",
    "create_tag": "tag",
    "delete_data_source": "data_source",
    "delete_document": "document",
    "delete_folder": "folder",
    "delete_knowledge_info": "knowledge_info",
    "delete_lineage_edge": "lineage_edge",
    "delete_ontology_instance": "ontology_instance",
    "delete_ontology_relation": "ontology_relation",
    "delete_parser_setting": "parser_setting",
    "delete_search_history": "search_history",
    "delete_service": "service",
    "delete_service_api_key": "service_api_key",
    "delete_space": "space",
    "delete_synonym": "synonym",
    "delete_tag": "tag",
    "documents_stats": "document",
    "expand_ontology_neighbors": "ontology_instance",
    "generate_upload_url": "document",
    "get_chunk": "chunk",
    "get_compiled_schema": "compiled_schema",
    "get_data_source": "data_source",
    "get_document": "document",
    "get_document_chunks": "document",
    "get_document_parse_result": "document",
    "get_document_source_spans": "document",
    "get_document_tags": "document",
    "get_editor_state": "editor_state",
    "get_knowledge_info": "knowledge_info",
    "get_ontology_graph": "ontology_graph",
    "get_ontology_statistics": "ontology_statistics",
    # ---- 公理 / 推理规则（T4 起）----
    "list_ontology_axioms": "ontology_axiom",
    "get_ontology_axiom": "ontology_axiom",
    "validate_ontology_axioms": "ontology_axiom",
    "import_ontology_axioms": "ontology_axiom",
    "export_ontology_axioms": "ontology_axiom",
    "preview_axiom_status": "ontology_axiom",
    "set_axiom_status": "ontology_axiom",
    "create_ontology_axiom": "ontology_axiom",
    "update_ontology_axiom": "ontology_axiom",
    "delete_ontology_axiom": "ontology_axiom",
    "list_reasoning_rules": "reasoning_rule",
    "get_reasoning_rule": "reasoning_rule",
    "validate_reasoning_rules": "reasoning_rule",
    "create_reasoning_rule": "reasoning_rule",
    "update_reasoning_rule": "reasoning_rule",
    "delete_reasoning_rule": "reasoning_rule",
    "set_reasoning_rule_enabled": "reasoning_rule",
    "set_reasoning_rule_status": "reasoning_rule",
    "get_reasoning_rule_conflicts": "reasoning_rule",
    "export_reasoning_rules": "reasoning_rule",
    "import_reasoning_rules": "reasoning_rule",
    "preview_reasoning": "reasoning_rule",
    # ---- 本体定义（对象 / 属性 / 关系 / 约束）----
    "get_ontology_definition_tree": "ontology_object_def",
    "list_ontology_objects": "ontology_object_def",
    "get_ontology_object": "ontology_object_def",
    "create_ontology_object": "ontology_object_def",
    "update_ontology_object": "ontology_object_def",
    "delete_ontology_object": "ontology_object_def",
    "get_ontology_object_delete_impact": "ontology_object_def",
    "list_ontology_attributes": "ontology_attribute_def",
    "create_ontology_attribute": "ontology_attribute_def",
    "update_ontology_attribute": "ontology_attribute_def",
    "delete_ontology_attribute": "ontology_attribute_def",
    "get_ontology_attribute_delete_impact": "ontology_attribute_def",
    "list_ontology_relation_defs": "ontology_relation_def",
    "get_ontology_relation_def": "ontology_relation_def",
    "create_ontology_relation_def": "ontology_relation_def",
    "update_ontology_relation_def": "ontology_relation_def",
    "delete_ontology_relation_def": "ontology_relation_def",
    "set_ontology_relation_enabled": "ontology_relation_def",
    "get_ontology_relation_delete_impact": "ontology_relation_def",
    "list_ontology_constraint_defs": "ontology_constraint_def",
    "get_ontology_constraint_def": "ontology_constraint_def",
    "create_ontology_constraint_def": "ontology_constraint_def",
    "update_ontology_constraint_def": "ontology_constraint_def",
    "delete_ontology_constraint_def": "ontology_constraint_def",
    "get_parse_result_documents": "document",
    "get_parse_result_entities": "document",
    "get_parse_result_graph": "document",
    "get_parse_result_graph_summary": "document",
    "get_parse_result_relationships": "document",
    "get_parse_result_summary": "document",
    "get_raw_content": "raw_content",
    "get_raw_location": "document",
    "get_raw_url": "document",
    "get_search_feedback_stats": "search_feedback",
    "get_search_overview": "search",
    "get_service": "service",
    "get_service_configs": "service",
    "get_service_permissions": "service",
    "get_space": "space",
    "get_space_permissions": "space",
    "import_synonyms": "synonym",
    "ingest_push": "data_source",
    "list_data_sources": "data_source",
    "list_documents": "document",
    "list_folders": "folder",
    "list_knowledge_info": "knowledge_info",
    "list_ontology_entity_types": "ontology_instance",
    "list_ontology_instances": "ontology_instance",
    "list_ontology_relation_types": "ontology_relation",
    "list_ontology_relations": "ontology_relation",
    "list_parser_settings": "parser_setting",
    "list_search_feedback": "search_feedback",
    "list_search_history": "search_history",
    "list_service_api_keys": "service_api_key",
    "list_services": "service",
    "list_spaces": "space",
    "list_synonyms": "synonym",
    "list_tags": "tag",
    "query_with_ontology": "ontology_query",
    "recompile_schema": "compiled_schema",
    "reconcile_documents": "document",
    "reconcile_ontology": "ontology_instance",
    "reextract_kb_documents": "document",
    "remove_document_tag": "document",
    "rename_folder": "folder",
    "reparse_document": "document",
    "reseed_compiled_schema": "compiled_schema",
    "reset_ingest_key": "data_source",
    "resolve_references": "document",
    "retry_ontology_extract": "ontology_instance",
    "rotate_service_api_key": "service_api_key",
    "save_compiled_schema": "compiled_schema",
    "save_search_history": "search_history",
    "search": "search",
    "search_enhanced": "search",
    "search_ontology_entities": "search",
    "search_service": "service",
    "batch_set_document_folder": "document",
    "set_document_folder": "document",
    "set_document_tags": "document",
    "set_service_permissions": "service",
    "set_space_permissions": "space",
    "submit_search_feedback": "search_feedback",
    "sync_data_source": "data_source",
    "test_data_source": "data_source",
    "toggle_search_feedback_adopted": "search_feedback",
    "update_data_source": "data_source",
    "update_knowledge_info": "knowledge_info",
    "update_lineage_edge": "lineage_edge",
    "update_ontology_instance": "ontology_instance",
    "update_ontology_relation": "ontology_relation",
    "update_parser_setting": "parser_setting",
    "update_service": "service",
    "update_service_configs": "service",
    "update_space": "space",
    "update_synonym": "synonym",
    "update_tag": "tag",
    "upload_document": "document",
    # ---- 原子能力 → prompt ----
    "create_prompt": "prompt",
    "update_prompt": "prompt",
    "delete_prompt": "prompt",
    "get_prompt": "prompt",
    "retry": "prompt",
    # ---- MCP Key → MCP_KEY ----
    "mcp_key.create": "mcp_key",
    "mcp_key.revoke": "mcp_key",
    "mcp_key.enable": "mcp_key",
    "mcp_key.disable": "mcp_key",
    "mcp_key.recreate": "mcp_key",
    "mcp_key.delete": "mcp_key",
    "mcp_key.update": "mcp_key",
    # ---- 开放 API Key → OPEN_API_KEY ----
    "openapi_key.create": "open_api_key",
    "openapi_key.update": "open_api_key",
    "openapi_key.enable": "open_api_key",
    "openapi_key.disable": "open_api_key",
    "openapi_key.revoke": "open_api_key",
    "openapi_key.recreate": "open_api_key",
    "openapi_key.grant_change": "open_api_key",
    "openapi_key.review": "open_api_key",
    "tenant_super_admin_key.create": "open_api_key",
    "tenant_super_admin_key.read": "open_api_key",
    "tenant_super_admin_key.update": "open_api_key",
    "tenant_super_admin_key.reset": "open_api_key",
    "tenant_super_admin_key.disable": "open_api_key",
    "tenant_super_admin_key.enable": "open_api_key",
    "tenant_super_admin_key.toggle": "open_api_key",
    "tenant_super_admin_key.revoke": "open_api_key",
    "tenant_super_admin_key.auto_disable": "open_api_key",
    "tenant_super_admin_key.access_denied": "open_api_key",
    # ---- 账号停用/启用 → user ----
    "user.disable": "user",
    "user.enable": "user",
    # ---- 服务启停 → service ----
    "enable_service": "service",
    "disable_service": "service",
    # ---- LLM Wiki / 编译模式 → compiled_schema ----
    "apply_llm_wiki_schema": "compiled_schema",
    "get_llm_wiki_schema": "compiled_schema",
    "save_llm_wiki_schema": "compiled_schema",
    "export_llm_wiki_schema_yaml": "compiled_schema",
    "import_llm_wiki_schema_yaml": "compiled_schema",
    "recompile_llm_wiki_schema_outdated_documents": "compiled_schema",
    "list_wiki_contents": "compiled_schema",
    "get_wiki_page": "compiled_schema",
    "list_wiki_scenarios": "compiled_schema",
    "read_wiki_scenario_resources": "compiled_schema",
    "select_wiki_scenario_resources": "compiled_schema",
    "configure_wiki_scenario": "compiled_schema",
    "run_wiki_scenario": "compiled_schema",
    "review_wiki_scenario": "compiled_schema",
    "read_wiki_scenario_materials": "compiled_schema",
    "read_wiki_scenario_material": "compiled_schema",
    "annotate_wiki_scenario": "compiled_schema",
    "export_compiled_schema_yaml": "compiled_schema",
    "import_compiled_schema_yaml": "compiled_schema",
    "preview_compiled_schema": "compiled_schema",
    # ---- 本体模板 → ontology_instance ----
    "export_template_ontology_yaml": "ontology_instance",
    "import_template_ontology_yaml": "ontology_instance",
    # ---- 检索 → search ----
    "deep_query": "search",
    "search_mix": "search",
    "search_llmwiki": "search",
    # ---- 答案反馈 → search_feedback ----
    "get_answer_feedback": "search_feedback",
    "get_answer_feedback_stats": "search_feedback",
    "list_answer_feedback": "search_feedback",
    "delete_answer_feedback": "search_feedback",
    "submit_answer_feedback": "search_feedback",
    "toggle_answer_feedback_adopted": "search_feedback",
    # ---- 知识库权限 → knowledge_info ----
    "get_kb_permissions": "knowledge_info",
    "set_kb_permissions": "knowledge_info",
    # ---- 文档状态 / 资产 / 配额 ----
    "get_document_status": "document",
    "get_asset_raw_location": "document",
    "get_quota_view": "knowledge_info",
    # ---- 分块维护 → chunk ----
    "scan_stale_chunks": "chunk",
    "purge_stale_chunks": "chunk",
    # ---- 提示词模板 / 场景 ----
    "check_prompt_template_name": "prompt_template",
    "publish_template_scenario": "template_scenario",
    "list_impacted_knowledge_bases": "knowledge_info",
    # ---- 企业身份集成 → identity_integration / identity_sync ----
    "update_identity_integration": "identity_integration",
    "test_identity_integration_connection": "identity_integration",
    "sync_identity_integration": "identity_sync",
    "identity_sync.user_disabled": "user",
    "identity_sync.user_enabled": "user",
    "identity_sync.user_deleted": "user",
    "identity_sync.user_restored": "user",
    "identity_sync.missing_admin_credentials": "user",
    "identity_sync.upstream_user_not_found": "user",
    "identity_sync.keycloak_user_absent": "user",

    "tenant_admin.grant": "user",
    "tenant_admin.revoke": "user",
    # ---- 开放 API 运行时动作 → 审计资源类型 ----
    "open_api_search": "search",
    "open_api_submit_document": "document",
    "open_api_request_upload": "document",
    "open_api_get_operation": "operation",
    "open_api_list_knowledge_bases": "knowledge_info",
    "open_api_list_documents": "document",
    "open_api_list_compile_assets": "knowledge_info",
    "open_api_get_compile_asset": "compiled_schema",
    "open_api_list_data_assets": "knowledge_info",
    "open_api_get_data_asset": "data_source",
    "open_api_get_data_asset_columns": "column",
    "open_api_get_data_asset_lineage": "lineage_edge",
    "open_api_get_data_asset_profile": "data_source",
    "open_api_manage_data_asset": "data_source",
    "open_api.access_denied": "open_api_key",
    "open_api_publish_data_asset": "data_source",
    "open_api_archive_data_asset": "data_source",
    "open_api_delete_data_asset": "data_source",
    "open_api_list_search_feedback": "search_feedback",
    "open_api_get_search_feedback_stats": "search_feedback",
    "open_api_toggle_search_feedback_adopted": "search_feedback",
    "open_api_delete_search_feedback": "search_feedback",
    "open_api_list_answer_feedback": "search_feedback",
    "open_api_get_answer_feedback_stats": "search_feedback",
    "open_api_toggle_answer_feedback_adopted": "search_feedback",
    "open_api_delete_answer_feedback": "search_feedback",
    "open_api_archive_document": "document",
    "open_api_restore_document": "document",
    "open_api_get_document": "document",
    "open_api_parse_document": "document",
    "open_api_get_document_result": "document",
    "open_api_manage_knowledge_base": "knowledge_info",
    "open_api_read_ontology": "ontology_graph",
    "open_api_manage_ontology_model": "compiled_schema",
    "open_api_manage_ontology_instance": "ontology_instance",
    "open_api_ontology_reasoning": "ontology_query",
    "open_api_execute_ontology_action": "skill",
    "open_api_list_data_sources": "data_source",
    "open_api_manage_data_source": "data_source",
    "open_api_sync_data_source": "data_source",
    "open_api_get_service": "service",
    "open_api_manage_service": "service",
    "open_api_ask_data": "search",
    "open_api_compile_knowledge": "knowledge_info",
    "open_api_task_read": "task",
    "open_api_task_execute": "task",
    "open_api_issue_intent": "open_api_key",
    # ---- 审计动作资源映射补录 ----
    "activate_document_version": "document",
    "approve_publish_request": "template_scenario",
    "archive_document": "document",
    "asset_metadata_update": "operation",
    "authored_edit": "document",
    "batch_update_classification": "operation",
    "bind_logic_domain_package": "operation",
    "cancel_jonex_wiki_search": "search",
    "cancel_publish_request": "template_scenario",
    "cancel_query": "search",
    "cancel_task": "task",
    "check_logic_regulation_publishable": "operation",
    "classification_batch_update": "operation",
    "classification_config_update": "operation",
    "classification_default_update": "operation",
    "create_ds_connection": "data_source",
    "create_kb_tool_ref": "kb_tool",
    "create_logic_batch": "operation",
    "create_logic_domain_package": "operation",
    "create_managed_semantic_publication": "operation",
    "create_open_api_key": "open_api_key",
    "def.create": "task",
    "def.delete": "task",
    "def.disable": "task",
    "def.orchestration_save": "task",
    "def.publish": "task",
    "def.run_bindings": "task",
    "def.update": "task",
    "delete": "operation",
    "delete_batch": "operation",
    "delete_ds_connection": "data_source",
    "delete_projection": "operation",
    "discard_document_version_upload": "document",
    "document.download": "document",
    "evolution.adhoc_fail": "operation",
    "evolution.adopt": "operation",
    "evolution.adopt_accept": "operation",
    "evolution.adopt_override": "operation",
    "evolution_create_corpus_case": "operation",
    "evolution.rollback": "operation",
    "evolution.smoke_fail": "operation",
    "evolution_status": "operation",
    "import_abstract_schema": "compiled_schema",
    "import_logic_domain_package": "operation",
    "list_publish_requests": "template_scenario",
    "mark_template_scenario_published": "template_scenario",
    "merge_document_version": "document",
    "open_task.binding_create": "task",
    "open_task.binding_list": "task",
    "open_task.template_create": "task",
    "open_task.template_update": "task",
    "parse_status": "document",
    "publish_logic_regulation": "operation",
    "publish_logic_resolved_release": "operation",
    "publish_structured_data_asset": "operation",
    "publish_virtual_semantic_publication": "operation",
    "publish_wiki_authored": "document",
    "recompile": "compiled_schema",
    "reject_publish_request": "template_scenario",
    "remove_document": "document",
    "remove_task": "task",
    "save_abstract_schema": "compiled_schema",
    "save_logic_domain_package_version": "operation",
    "save_model_settings": "operation",
    "save_verified_query": "data_source",
    "save_wiki_authored_article": "document",
    "save_wiki_authored_outline": "document",
    "set_logic_review_profile_template": "operation",
    "start_model_update": "operation",
    "submit_publish_request": "template_scenario",
    "task.console_subtask_retry": "task",
    "task.console_task_retry": "task",
    "task.delete": "task",
    "task.delete_batch": "task",
    "task.report_status": "task",
    "task.subtask_retry": "task",
    "task.subtask_retry_batch": "task",
    "update_asset_metadata": "operation",
    "update_ds_connection": "data_source",
    "update_kb_tool_ref": "kb_tool",
    "update_logic_rule_settings": "operation",
    "upload_document_only": "document",
    "upload_document_version": "document",
    "upload_logic_document": "document",
    "classification_access_denied": "operation",
    "classification_clearance_update": "operation",
    "data_source.ask": "data_source",
    "get_compiled_schema_snapshot": "compiled_schema",
    "list_compiled_schema_snapshots": "compiled_schema",
    "mcp.access_denied": "operation",
    "merge_abstract_schema": "compiled_schema",
    "migrate_compiled_schema_identity": "compiled_schema",
    "monitor.access_denied": "operation",
    "restore_compiled_schema_snapshot": "compiled_schema",
}

#: 开放 API 运行时写动作集合（Sidecar 审计关键字白名单用；读动作不强制采集）。
OPEN_API_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "open_api_submit_document",
        "open_api_request_upload",
        "open_api_archive_document",
        "open_api_restore_document",
        "open_api_parse_document",
        "open_api_manage_knowledge_base",
        "open_api_manage_ontology_model",
        "open_api_manage_ontology_instance",
        "open_api_execute_ontology_action",
        "open_api_manage_data_source",
        "open_api_sync_data_source",
        "open_api_manage_service",
        "open_api_compile_knowledge",
        "open_api_task_execute",
        "open_api_issue_intent",
        "open_api_toggle_search_feedback_adopted",
        "open_api_delete_search_feedback",
        "open_api_toggle_answer_feedback_adopted",
        "open_api_delete_answer_feedback",
        "open_api_manage_data_asset",
        "open_api_publish_data_asset",
        "open_api_archive_data_asset",
        "open_api_delete_data_asset",
    }
)

#: 高危审计动作静态白名单（审计页高危告警与前端标识共用；未知动作 fail-closed 视为非高危）。
HIGH_RISK_AUDIT_ACTIONS: frozenset[str] = frozenset(
    {
        "tenant_super_admin_key.create",
        "tenant_super_admin_key.update",
        "tenant_super_admin_key.reset",
        "tenant_super_admin_key.disable",
        "tenant_super_admin_key.enable",
        "tenant_super_admin_key.toggle",
        "tenant_super_admin_key.revoke",
        "tenant_super_admin_key.auto_disable",
        "tenant_super_admin_key.access_denied",
        "tenant_admin.grant",
        "tenant_admin.revoke",
        "open_api_archive_document",
        "open_api_restore_document",
        "open_api_parse_document",
        "open_api_manage_knowledge_base",
        "open_api_manage_ontology_model",
        "open_api_manage_ontology_instance",
        "open_api_execute_ontology_action",
        "open_api_manage_data_source",
        "open_api_sync_data_source",
        "open_api_manage_service",
        "open_api_compile_knowledge",
        "open_api_task_execute",
        "open_api_manage_data_asset",
        "open_api_delete_data_asset",
        "open_api_publish_data_asset",
        "open_api_archive_data_asset",
        "open_api_list_data_assets",
        "open_api_get_data_asset",
        "open_api_get_data_asset_columns",
        "open_api_get_data_asset_lineage",
        "open_api_get_data_asset_profile",
        "open_api_delete_search_feedback",
        "open_api_delete_answer_feedback",
    }
)


def is_high_risk_audit_action(action: object) -> bool:
    """判断审计动作是否属于高危动作；非字符串或未登记一律 False（fail-closed）。"""
    return isinstance(action, str) and action in HIGH_RISK_AUDIT_ACTIONS


# ============ ResourceType → ID 字段名映射 ============

_RESOURCE_TO_ID_FIELD: dict[str, str] = {
    "space": "space_id",
    "document": "doc_id",
    "knowledge_info": "knowledge_base_id",
    "data_source": "ds_id",
    "table": "asset_id",
    "column": "asset_id",
    "metric": "asset_id",
    "folder": "folder_id",
    "service": "service_id",
    "tag": "tag_id",
    "synonym": "synonym_id",
    "lineage_edge": "edge_id",
    "lineage_forbidden_pair": "pair_id",
    "standard_asset": "asset_id",
    "standard_binding": "binding_id",
    "data_contract": "contract_id",
    "quality_rule": "rule_id",
    "quality_run": "run_id",
    "quality_issue": "issue_id",
    "governance_label": "label_id",
    "governance_tag": "tag_id",
    "governance_policy": "policy_id",
    "governance_clearance": "user_id",
    "ontology_data_alignment": "alignment_id",
    "ontology_tool_binding": "binding_id",
    "kb_tool": "tool_id",
    "prompt": "prompt_id",
    "provider": "provider_id",
    "adapter": "adapter_id",
    "parser": "parser_id",
    "knowledge_base": "kb_id",
    "ontology_instance": "instance_id",
    "ontology_relation": "relation_id",
    "compiled_schema": "schema_id",
    "parser_setting": "setting_id",
    "prompt_template": "template_id",
    "template_constraint": "constraint_id",
    "template_domain": "domain_id",
    "template_object": "object_id",
    "template_relation": "relation_id",
    "template_scenario": "scenario_id",
    "access_method": "method_id",
    "search_history": "history_id",
    "search_feedback": "feedback_id",
    "service_api_key": "api_key_id",
    "editor_state": "editor_id",
    "chunk": "chunk_id",
    "ontology_graph": "graph_id",
    "ontology_statistics": "stats_id",
    "ontology_query": "query_id",
    "ontology_axiom": "axiom_key",
    "reasoning_rule": "rule_key",
    "ontology_object_def": "object_code",
    "ontology_attribute_def": "attribute_code",
    "ontology_relation_def": "relation_code",
    "ontology_constraint_def": "constraint_id",
    "operation": "operation_id",
    "task": "task_id",
}

# ============ ResourceType → DB 名称查询映射 ============
# 用于 ResourceNameEnricher 查询资源实例的显示名称。
# 格式：resource_type → (schema, table, id_column, name_column)
# 仅包含有对应 DB 实体表且存在 display-name 列的 resource_type。

_RESOURCE_NAME_LOOKUP: dict[str, tuple[str, str, str, str]] = {
    # ---- Platform ----
    "user": ("platform", "users", "id", "display_name"),
    "role": ("platform", "roles", "id", "name"),
    "permission": ("platform", "permissions", "id", "name"),
    "menu": ("platform", "menus", "id", "name"),
    "application": ("platform", "applications", "id", "name"),
    "system_config": ("platform", "system_configs", "id", "config_key"),
    "task_schedule": ("platform", "task_schedules", "id", "name"),
    # 只读展示用名称列；open_api_keys 的 key_hash 等凭据列不得出现在这里
    "open_api_key": ("ecosystem_management", "open_api_keys", "id", "name"),
    # ---- Knowledge Base ----
    "space": ("knowledge_base", "spaces", "id", "name"),
    "knowledge_info": ("knowledge_base", "knowledge_info", "id", "name"),
    "document": ("knowledge_base", "knowledge_documents", "id", "file_name"),
    "data_source": ("knowledge_base", "knowledge_data_sources", "id", "name"),
    "folder": ("knowledge_base", "folders", "id", "name"),
    "tag": ("knowledge_base", "tags", "id", "name"),
    "synonym": ("knowledge_base", "ontology_synonyms", "id", "canonical"),
    "ontology_tool_binding": ("knowledge_base", "ontology_tool_bindings", "id", "canonical_name"),
    "kb_tool": ("knowledge_base", "kb_tools", "id", "name"),
    "ontology_axiom": ("knowledge_base", "ontology_axioms", "axiom_key", "axiom_key"),
    "reasoning_rule": ("knowledge_base", "ontology_reasoning_rules", "rule_key", "name"),
    "ontology_object_def": ("knowledge_base", "ontology_object_defs", "code", "name"),
    "ontology_attribute_def": ("knowledge_base", "ontology_attribute_defs", "code", "name"),
    "ontology_relation_def": ("knowledge_base", "ontology_relation_defs", "code", "name"),
    "ontology_constraint_def": ("knowledge_base", "ontology_constraint_defs", "id", "name"),
    "service": ("knowledge_base", "services", "id", "name"),
    "service_api_key": ("knowledge_base", "service_api_keys", "id", "key_prefix"),
    "parser_setting": ("knowledge_base", "knowledge_parser_settings", "id", "parser_type"),
    # ---- Business Domain ----
    "prompt_template": ("business_domain", "prompt_templates", "id", "name"),
    "template_domain": ("business_domain", "template_domains", "id", "name"),
    "template_scenario": ("business_domain", "template_scenarios", "id", "name"),
    "template_object": ("business_domain", "template_objects", "id", "name"),
    "template_relation": ("business_domain", "template_relations", "id", "name"),
    "template_constraint": ("business_domain", "template_constraints", "id", "name"),
    "provider": ("business_domain", "model_providers", "id", "name"),
    "adapter": ("business_domain", "adapters", "id", "name"),
    "parser": ("business_domain", "parser_configs", "id", "name"),
    "access_method": ("business_domain", "data_access_methods", "id", "name"),
    "skill": ("business_domain", "skill_catalog", "id", "name"),
}

#: 资源名称富化的隔离列：resource_type -> (tenant 列, knowledge_base 列)。
#: 仅登记真实拥有该列的表；tenant 列存在时查询必须带 tenant_id，KB 列存在且
#: 审计条目提供 knowledge_base_id 时再按 KB 收窄，避免非全局唯一 code 串名。
_RESOURCE_NAME_SCOPE: dict[str, tuple[Optional[str], Optional[str]]] = {
    # ---- Platform ----
    "user": ("tenant_id", None),
    "role": ("tenant_id", None),
    "task_schedule": ("tenant_id", None),
    "open_api_key": ("tenant_id", None),
    # ---- Knowledge Base ----
    "space": ("tenant_id", None),
    "knowledge_info": ("tenant_id", None),
    "document": ("tenant_id", "knowledge_base_id"),
    "data_source": ("tenant_id", "knowledge_base_id"),
    "folder": ("tenant_id", "knowledge_base_id"),
    "tag": ("tenant_id", "knowledge_base_id"),
    "synonym": ("tenant_id", "knowledge_base_id"),
    "ontology_tool_binding": ("tenant_id", "knowledge_base_id"),
    "kb_tool": ("tenant_id", "knowledge_base_id"),
    "ontology_axiom": ("tenant_id", "knowledge_base_id"),
    "reasoning_rule": ("tenant_id", "knowledge_base_id"),
    "ontology_object_def": ("tenant_id", "knowledge_base_id"),
    "ontology_attribute_def": ("tenant_id", "knowledge_base_id"),
    "ontology_relation_def": ("tenant_id", "knowledge_base_id"),
    "ontology_constraint_def": ("tenant_id", "knowledge_base_id"),
    "service": ("tenant_id", None),
    "service_api_key": ("tenant_id", None),
    "parser_setting": ("tenant_id", "knowledge_base_id"),
    # ---- Business Domain ----
    "prompt_template": ("tenant_id", None),
    "template_domain": ("tenant_id", None),
    "template_scenario": ("tenant_id", None),
    "template_object": ("tenant_id", None),
    "template_relation": ("tenant_id", None),
    "template_constraint": ("tenant_id", None),
    "adapter": ("tenant_id", None),
}

#: 资源 ID 非全局唯一、需在审计入参中携带 knowledge_base_id 才能可靠富化的类型。
_RESOURCE_KB_CONTEXT_TYPES: frozenset[str] = frozenset({
    "ontology_axiom",
    "reasoning_rule",
    "ontology_object_def",
    "ontology_attribute_def",
    "ontology_relation_def",
    "ontology_constraint_def",
})

# ============ HTTP 方法模板常量 ============

# 非枚举成员，仅供动态拼接 HTTP action 时使用
HTTP_METHOD_TEMPLATE = "http.{method}"
