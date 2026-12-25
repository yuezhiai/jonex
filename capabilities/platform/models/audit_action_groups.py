"""审计动作大类与内部子类静态注册表。

操作日志页的「操作」筛选按业务大类聚合。大类只用于筛选与展示分组，
具体动作名（``action``）仍保持原值；内部子类只登记在后端，供以后需要时
展示二级分组，不在当前接口中单独暴露。

约束：
- 本模块只维护静态映射，不接收外部输入拼 SQL；
- 分类顺序固定：精确登记 → 动作前缀 → ``http.*`` 的 ``path`` 规则 → 兜底 ``other``；
- 各规则的集合互不重叠，仓储层会按同一份注册表生成参数绑定的 SQL 条件。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

# ============ 大类 ============

GROUP_OPEN_API = "open_api"
GROUP_MCP = "mcp"
GROUP_AUTH_ACCOUNT = "auth_account"
GROUP_PLATFORM_MANAGEMENT = "platform_management"
GROUP_KNOWLEDGE_BASE = "knowledge_base"
GROUP_TASK_CENTER = "task_center"
GROUP_OTHER = "other"


@dataclass(frozen=True)
class ActionGroupDef:
    code: str
    label_zh: str
    label_en: str
    sort_order: int


ACTION_GROUPS: tuple[ActionGroupDef, ...] = (
    ActionGroupDef(GROUP_OPEN_API, "Open API", "Open API", 10),
    ActionGroupDef(GROUP_MCP, "MCP", "MCP", 20),
    ActionGroupDef(
        GROUP_AUTH_ACCOUNT, "认证与账号", "Authentication & Accounts", 30
    ),
    ActionGroupDef(
        GROUP_PLATFORM_MANAGEMENT, "平台管理", "Platform Management", 40
    ),
    ActionGroupDef(
        GROUP_KNOWLEDGE_BASE,
        "知识库与数据治理",
        "Knowledge Base & Data Governance",
        50,
    ),
    ActionGroupDef(GROUP_TASK_CENTER, "任务中心", "Task Center", 60),
    ActionGroupDef(GROUP_OTHER, "其他", "Other", 70),
)

GROUP_CODES: frozenset[str] = frozenset(group.code for group in ACTION_GROUPS)
NAMED_GROUP_CODES: tuple[str, ...] = tuple(
    group.code for group in ACTION_GROUPS if group.code != GROUP_OTHER
)

# 内部子类（当前仅后端登记，接口不单独暴露）
SUBGROUP_TEMPLATE = "template"
SUBGROUP_PROMPT = "prompt"
SUBGROUP_PARSER_ADAPTER = "parser_adapter"
SUBGROUP_LOGIC_RULE = "logic_rule"
SUBGROUP_SKILL_CATALOG = "skill_catalog"
SUBGROUP_KB_TOOL = "kb_tool"


@dataclass(frozen=True)
class ActionClassification:
    group: str
    subgroup: Optional[str] = None


# ============ 精确登记：动作名 → (大类, 内部子类) ============

ExactRule = tuple[str, Optional[str], frozenset[str]]
PrefixRule = tuple[str, str, Optional[str]]
HttpPathRule = tuple[str, str, Optional[str]]


def _exact(
    group: str, subgroup: Optional[str], *actions: str
) -> ExactRule:
    return group, subgroup, frozenset(actions)


# Open API：业务动作前缀之外，另有 Sidecar 直接采集的同义动作
_OPEN_API_EXACT = _exact(
    GROUP_OPEN_API,
    None,
    "create_open_api_key",
    "update_open_api_key",
    "review_open_api_key",
    "create_tenant_super_admin_key",
    "update_tenant_super_admin_key",
    "reset_tenant_super_admin_key",
)

_MCP_EXACT = _exact(
    GROUP_MCP,
    None,
    "list_enabled_mcp_tools",
)

_AUTH_ACCOUNT_EXACT = _exact(
    GROUP_AUTH_ACCOUNT,
    None,
    "sync_identity_integration",
    "test_identity_integration_connection",
    "update_identity_integration",
)

_TASK_CENTER_EXACT = _exact(
    GROUP_TASK_CENTER,
    None,
    "remove_task",
    "cancel_task",
)

# 平台管理下的配置类动作：按菜单/职责归类，内部子类保留给后续二级分组
_PLATFORM_PROMPT_EXACT = _exact(
    GROUP_PLATFORM_MANAGEMENT,
    SUBGROUP_PROMPT,
    "check_prompt_template_name",
    "copy_prompt_template",
    "create_prompt",
    "create_prompt_template",
    "delete_prompt",
    "delete_prompt_template",
    "get_prompt",
    "get_prompt_template",
    "list_prompt_template_versions",
    "list_prompt_templates",
    "rollback_prompt_template",
    "update_prompt",
    "update_prompt_template",
)

_PLATFORM_PARSER_ADAPTER_EXACT = _exact(
    GROUP_PLATFORM_MANAGEMENT,
    SUBGROUP_PARSER_ADAPTER,
    "connect_adapter",
    "disconnect_adapter",
    "create_access_method",
    "update_access_method",
    "list_access_methods",
    "create_adapter",
    "update_adapter",
    "list_adapters",
    "create_parser",
    "update_parser",
    "list_parsers",
    "create_parser_setting",
    "update_parser_setting",
    "delete_parser_setting",
    "list_parser_settings",
    "create_provider",
    "update_provider",
    "test_provider",
    "list_providers",
)

_PLATFORM_LOGIC_RULE_EXACT = _exact(
    GROUP_PLATFORM_MANAGEMENT,
    SUBGROUP_LOGIC_RULE,
    "create_logic_batch",
    "check_logic_regulation_publishable",
    "publish_logic_regulation",
    "bind_logic_domain_package",
    "publish_logic_resolved_release",
    "update_logic_rule_settings",
    "upload_logic_document",
    "import_logic_domain_package",
    "create_logic_domain_package",
    "save_logic_domain_package_version",
    "set_logic_review_profile_template",
    # logic_engine 其余写动作（Sidecar 关键字过滤可命中的动作全部显式登记）
    "add_logic_review_profile_regulation",
    "capture_logic_review_snapshot",
    "claim_logic_review_job",
    "create_logic_assertion",
    "create_logic_document_category",
    "create_logic_review_profile",
    "create_logic_rule",
    "delete_logic_assertion",
    "delete_logic_batch",
    "delete_logic_document",
    "delete_logic_domain_package",
    "delete_logic_regulation",
    "delete_logic_review_profile_regulation",
    "delete_logic_rule",
    "execute_logic_review_job",
    "finish_logic_review_job",
    "heartbeat_logic_review_job",
    "import_logic_regulation",
    "materialize_logic_review_profile_regulations",
    "publish_logic_applicability_revision",
    "replay_logic_review_run",
    "retry_logic_regulation_preview",
    "save_logic_kb_constants",
    "save_logic_review_profile_version",
    "set_logic_domain_package_enabled",
    "set_logic_rule_override_status",
    "set_logic_rule_source_enabled",
    "submit_logic_regulation_review",
    "update_logic_document_category",
    "update_logic_regulation_applicability",
    "update_logic_regulation_ruleset",
    "update_logic_rule_metadata",
    "upload_logic_regulation",
)

_PLATFORM_SKILL_CATALOG_EXACT = _exact(
    GROUP_PLATFORM_MANAGEMENT,
    SUBGROUP_SKILL_CATALOG,
    "create_skill_catalog",
    "update_skill_catalog",
    "enable_skill",
    "disable_skill",
    "get_skill_catalog",
    "get_skill",
    "list_skill_catalog",
    "list_skills",
)

_KB_MODEL_SETTINGS_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "list_model_settings",
    "save_model_settings",
    "start_model_update",
    "get_model_update_status",
    "apply_model_update",
)

_KB_INTERNAL_SHORT_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "delete",
    "delete_batch",
    "retry",
    "remove_document",
    "authored_edit",
    "parse_status",
    "recompile",
    "recompile_schema",
    "delete_projection",
)

_KB_TEMPLATE_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    SUBGROUP_TEMPLATE,
    "create_template_scenario",
    "update_template_scenario",
    "delete_template_scenario",
    "get_template_scenario",
    "list_template_scenarios",
    "publish_template_scenario",
    "mark_template_scenario_published",
    "create_template_domain",
    "update_template_domain",
    "delete_template_domain",
    "get_template_domain",
    "list_template_domains",
    "create_template_object",
    "update_template_object",
    "delete_template_object",
    "list_template_objects",
    "create_template_relation",
    "update_template_relation",
    "delete_template_relation",
    "list_template_relations",
    "create_template_constraint",
    "update_template_constraint",
    "delete_template_constraint",
    "list_template_constraints",
    "import_template_ontology_yaml",
    "export_template_ontology_yaml",
    "submit_publish_request",
    "list_publish_requests",
    "approve_publish_request",
    "reject_publish_request",
    "cancel_publish_request",
)

_KB_TOOL_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    SUBGROUP_KB_TOOL,
    "create_kb_tool",
    "update_kb_tool",
    "delete_kb_tool",
    "test_kb_tool",
    "preview_extract_tool",
    "ontology_extract_tool",
    "ontology_call_tool",
    "create_kb_tool_ref",
    "update_kb_tool_ref",
    "create_tool_binding",
    "update_tool_binding",
    "delete_tool_binding",
    "propose_tool_binding_mapping",
    "preview_tool_binding_mapping",
    "refine_tool_binding_mapping",
    "propose_extract_tool_declaration",
    "refine_extract_tool_declaration",
    "propose_kb_tool_draft",
    "run_kb_tool",
    "run_catalog_tool",
    "execute_ontology_action",
    "prepare_action_execution",
    "resolve_action_execution",
    "list_kb_tools",
    "list_tool_bindings",
    "list_bindable_tools",
    "delete_kb_tool_ref",
)

_KB_DOCUMENT_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "upload_document",
    "upload_document_only",
    "upload_document_version",
    "generate_upload_url",
    "delete_document",
    "reparse_document",
    "archive_document",
    "restore_document",
    "destroy_document",
    "activate_document_version",
    "discard_document_version_upload",
    "merge_document_version",
    "batch_set_document_folder",
    "set_document_folder",
    "set_document_tags",
    "add_document_tag",
    "remove_document_tag",
    "get_document_tags",
    "save_search_history",
    "delete_search_history",
    "clear_search_history",
    "list_search_history",
    "cancel_query",
    "submit_search_feedback",
    "toggle_search_feedback_adopted",
    "delete_search_feedback",
    "cancel_search_feedback",
    "list_search_feedback",
    "deep_query",
    "query_with_ontology",
    "create_knowledge_info",
    "update_knowledge_info",
    "delete_knowledge_info",
    "get_knowledge_info",
    "list_knowledge_info",
    "set_kb_permissions",
    "get_kb_permissions",
    # 文档、解析结果与原文读取
    "documents_stats",
    "get_document",
    "list_documents",
    "get_document_chunks",
    "get_chunk",
    "get_document_parse_result",
    "get_document_status",
    "get_document_source_spans",
    "get_raw_content",
    "get_raw_location",
    "get_raw_url",
    "get_asset_raw_location",
    "get_parse_result_documents",
    "get_parse_result_entities",
    "get_parse_result_graph",
    "get_parse_result_graph_summary",
    "get_parse_result_relationships",
    "get_parse_result_summary",
    "resolve_references",
    "list_impacted_knowledge_bases",
    # 文档维护与配额
    "reconcile_documents",
    "reextract_kb_documents",
    "scan_stale_chunks",
    "purge_stale_chunks",
    "get_quota_view",
    # 搜索/答案反馈
    "delete_answer_feedback",
    "get_answer_feedback",
    "get_answer_feedback_stats",
    "get_search_feedback_stats",
    "get_search_overview",
    "list_answer_feedback",
    "submit_answer_feedback",
    "toggle_answer_feedback_adopted",
)

_KB_SERVICE_SPACE_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "create_service",
    "update_service",
    "delete_service",
    "enable_service",
    "disable_service",
    "get_service",
    "list_services",
    "create_service_api_key",
    "rotate_service_api_key",
    "delete_service_api_key",
    "list_service_api_keys",
    "update_service_configs",
    "get_service_configs",
    "create_space",
    "update_space",
    "delete_space",
    "get_space",
    "list_spaces",
    "set_space_permissions",
    "get_space_permissions",
    "create_folder",
    "delete_folder",
    "rename_folder",
    "list_folders",
    "create_tag",
    "delete_tag",
    "update_tag",
    "list_tags",
    "create_synonym",
    "update_synonym",
    "delete_synonym",
    "import_synonyms",
    "list_synonyms",
)

_KB_DATA_SOURCE_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "create_data_source",
    "update_data_source",
    "delete_data_source",
    "get_data_source",
    "list_data_sources",
    "test_data_source",
    "reset_ingest_key",
    "ingest_push",
    "sync_data_source",
    "data_source.ask",
    "create_ds_connection",
    "update_ds_connection",
    "delete_ds_connection",
    "save_verified_query",
    "delete_verified_query",
)

_KB_ONTOLOGY_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "create_ontology_instance",
    "update_ontology_instance",
    "delete_ontology_instance",
    "create_ontology_relation",
    "update_ontology_relation",
    "delete_ontology_relation",
    "create_ontology_axiom",
    "delete_ontology_object",
    "delete_ontology_relation_def",
    "retry_ontology_extract",
    "expand_ontology_neighbors",
    "search_ontology_entities",
    "set_ontology_alignment_status",
    "suggest_ontology_alignments",
    "rebuild_ontology_data_assets",
    "reconcile_ontology",
    "get_ontology_graph",
    "get_ontology_statistics",
    "list_ontology_alignments",
    "list_ontology_data_assets",
    "list_ontology_entity_types",
    "list_ontology_instances",
    "list_ontology_relation_types",
    "list_ontology_relations",
    "create_reasoning_rule",
    "import_reasoning_rules",
    "save_abstract_schema",
    "import_abstract_schema",
    "merge_abstract_schema",
    "save_compiled_schema",
    "import_compiled_schema_yaml",
    "export_compiled_schema_yaml",
    "reseed_compiled_schema",
    "preview_compiled_schema",
    "get_compiled_schema",
    "get_compiled_schema_snapshot",
    "list_compiled_schema_snapshots",
    "restore_compiled_schema_snapshot",
    "migrate_compiled_schema_identity",
    "save_llm_wiki_schema",
    "get_llm_wiki_schema",
    "apply_llm_wiki_schema",
    "export_llm_wiki_schema_yaml",
    "import_llm_wiki_schema_yaml",
    "recompile_llm_wiki_schema_outdated_documents",
    "save_wiki_authored_article",
    "save_wiki_authored_outline",
    "publish_wiki_authored",
    "publish_wiki_decision",
    "guide_wiki_review",
    "cancel_jonex_wiki_search",
    "get_editor_state",
    # 本体定义 / 公理 / 推理规则写动作
    "create_ontology_object",
    "update_ontology_object",
    "create_ontology_attribute",
    "update_ontology_attribute",
    "delete_ontology_attribute",
    "create_ontology_relation_def",
    "update_ontology_relation_def",
    "set_ontology_relation_enabled",
    "create_ontology_constraint_def",
    "update_ontology_constraint_def",
    "delete_ontology_constraint_def",
    "update_ontology_axiom",
    "delete_ontology_axiom",
    "import_ontology_axioms",
    "set_axiom_status",
    "update_reasoning_rule",
    "delete_reasoning_rule",
    "set_reasoning_rule_enabled",
    "set_reasoning_rule_status",
    "project_logic_review_instances",
    "realize_logic_review_abox",
)

_KB_GOVERNANCE_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "update_asset_metadata",
    "asset_metadata_update",
    "publish_structured_data_asset",
    "create_managed_semantic_publication",
    "publish_virtual_semantic_publication",
    "classification_access_denied",
    "classification_clearance_update",
    "classification_config_update",
    "classification_default_update",
    "classification_batch_update",
    "batch_update_classification",
    "retention_policy_update",
    "create_governance_label",
    "create_governance_policy",
    "create_lineage_edge",
    "update_lineage_edge",
    "delete_lineage_edge",
    "import_lineage_file",
    "ingest_lineage_event",
    "list_lineage_edges",
    "list_lineage_paths",
    "evolution_status",
    # 数据治理（data_governance 能力）写动作
    "create_data_contract_draft",
    "update_data_contract_draft",
    "delete_data_contract_draft",
    "publish_data_contract",
    "import_data_contract",
    "create_quality_rule",
    "update_quality_rule",
    "delete_quality_rule",
    "create_quality_run",
    "import_quality_rules_from_contract",
    "update_quality_issue_status",
    "create_standard_draft",
    "update_standard_draft",
    "delete_standard_draft",
    "publish_standard_asset",
    "create_standard_binding",
    "update_standard_binding",
    "delete_standard_binding",
    # 数据治理与指标/血缘补充写动作
    "approve_metric_call",
    "create_governance_tag",
    "delete_governance_label",
    "delete_governance_policy",
    "delete_governance_tag",
    "update_governance_label",
    "update_governance_policy",
    "update_governance_tag",
    "create_lineage_forbidden_pair",
    "delete_lineage_forbidden_pair",
    "update_lineage_forbidden_pair",
)

_KB_WIKI_EXACT = _exact(
    GROUP_KNOWLEDGE_BASE,
    None,
    "get_wiki_page",
    "list_wiki_contents",
    "list_wiki_scenarios",
    "read_wiki_scenario_resources",
    "read_wiki_scenario_materials",
    "read_wiki_scenario_material",
    "review_wiki_scenario",
    "run_wiki_scenario",
    "configure_wiki_scenario",
    "select_wiki_scenario_resources",
    "annotate_wiki_scenario",
    "upload_wiki_authored_asset",
)

EXACT_GROUP_RULES: tuple[ExactRule, ...] = (
    _OPEN_API_EXACT,
    _MCP_EXACT,
    _AUTH_ACCOUNT_EXACT,
    _TASK_CENTER_EXACT,
    _PLATFORM_PROMPT_EXACT,
    _PLATFORM_PARSER_ADAPTER_EXACT,
    _PLATFORM_LOGIC_RULE_EXACT,
    _PLATFORM_SKILL_CATALOG_EXACT,
    _KB_MODEL_SETTINGS_EXACT,
    _KB_INTERNAL_SHORT_EXACT,
    _KB_TEMPLATE_EXACT,
    _KB_TOOL_EXACT,
    _KB_DOCUMENT_EXACT,
    _KB_SERVICE_SPACE_EXACT,
    _KB_DATA_SOURCE_EXACT,
    _KB_ONTOLOGY_EXACT,
    _KB_GOVERNANCE_EXACT,
    _KB_WIKI_EXACT,
)

# ============ 动作前缀规则 ============

PREFIX_GROUP_RULES: tuple[PrefixRule, ...] = (
    ("open_api_", GROUP_OPEN_API, None),
    ("open_api.", GROUP_OPEN_API, None),
    ("openapi_key.", GROUP_OPEN_API, None),
    ("tenant_super_admin_key.", GROUP_OPEN_API, None),
    ("mcp_key.", GROUP_MCP, None),
    ("mcp.", GROUP_MCP, None),
    ("auth.", GROUP_AUTH_ACCOUNT, None),
    ("impersonate_", GROUP_AUTH_ACCOUNT, None),
    ("identity_sync.", GROUP_AUTH_ACCOUNT, None),
    ("identity_", GROUP_AUTH_ACCOUNT, None),
    ("tenant_admin.", GROUP_AUTH_ACCOUNT, None),
    ("user.", GROUP_AUTH_ACCOUNT, None),
    ("task.", GROUP_TASK_CENTER, None),
    ("open_task.", GROUP_TASK_CENTER, None),
    ("def.", GROUP_TASK_CENTER, None),
    ("runner.", GROUP_TASK_CENTER, None),
    ("system.", GROUP_PLATFORM_MANAGEMENT, None),
    ("monitor.", GROUP_PLATFORM_MANAGEMENT, None),
    ("document.", GROUP_KNOWLEDGE_BASE, None),
    ("data_source.", GROUP_KNOWLEDGE_BASE, None),
    ("evolution.", GROUP_KNOWLEDGE_BASE, None),
    ("evolution_", GROUP_KNOWLEDGE_BASE, None),
    ("ontology_", GROUP_KNOWLEDGE_BASE, None),
    ("search", GROUP_KNOWLEDGE_BASE, None),
)

# ============ HTTP 路径规则（按顺序匹配，最长前缀在前） ============

HTTP_PATH_RULES: tuple[HttpPathRule, ...] = (
    ("platform/open-api-keys", GROUP_OPEN_API, None),
    ("platform/mcp-keys", GROUP_MCP, None),
    ("platform/mcp-services", GROUP_MCP, None),
    ("platform/role-permissions", GROUP_AUTH_ACCOUNT, None),
    ("platform/user-roles", GROUP_AUTH_ACCOUNT, None),
    ("platform/permissions", GROUP_AUTH_ACCOUNT, None),
    ("platform/tenant-security-config", GROUP_AUTH_ACCOUNT, None),
    ("platform/users", GROUP_AUTH_ACCOUNT, None),
    ("platform/roles", GROUP_AUTH_ACCOUNT, None),
    ("platform/tenants", GROUP_AUTH_ACCOUNT, None),
)

HTTP_PLATFORM_PATH_PREFIX = "platform/"

# 为保持 import 期确定性，构造精确查找表并检查冲突
_EXACT_LOOKUP: dict[str, tuple[str, Optional[str]]] = {}
for _group, _subgroup, _actions in EXACT_GROUP_RULES:
    for _action in _actions:
        if _action in _EXACT_LOOKUP:
            raise ValueError(f"审计动作重复登记: {_action}")
        _EXACT_LOOKUP[_action] = (_group, _subgroup)


def _match_path_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/")


def normalize_action_path(path: Optional[str]) -> str:
    """把审计 path 归一成 ``platform/...`` 形态。

    Sidecar 通常写入相对路径；这里额外兼容 HTTPS/HTTP 绝对 URL、反向代理
    写入的 ``/api/v1/`` 前缀、前导 ``/`` 与查询串，避免不同部署协议下同一
    路径被分到不同大类。
    """
    if not path:
        return ""
    candidate = str(path).strip()
    if not candidate:
        return ""
    if "://" in candidate:
        parsed = urlsplit(candidate)
        candidate = parsed.path or ""
    candidate = candidate.split("?", 1)[0]
    candidate = candidate.lstrip("/")
    if candidate.lower().startswith("api/v1/"):
        candidate = candidate[len("api/v1/"):]
    return candidate.rstrip("/")


def _classify_http_path(path: Optional[str]) -> ActionClassification:
    normalized = normalize_action_path(path)
    if not normalized:
        return ActionClassification(GROUP_OTHER)
    for prefix, group, subgroup in HTTP_PATH_RULES:
        if _match_path_prefix(normalized, prefix):
            return ActionClassification(group, subgroup)
    if _match_path_prefix(normalized, "platform"):
        return ActionClassification(GROUP_PLATFORM_MANAGEMENT)
    return ActionClassification(GROUP_OTHER)


def classify_action(
    action: Optional[str], path: Optional[str] = None
) -> ActionClassification:
    """按静态规则返回动作的大类与内部子类。"""
    if not action:
        return ActionClassification(GROUP_OTHER)
    exact = _EXACT_LOOKUP.get(action)
    if exact:
        return ActionClassification(exact[0], exact[1])
    for prefix, group, subgroup in PREFIX_GROUP_RULES:
        if action.startswith(prefix):
            return ActionClassification(group, subgroup)
    if action.startswith("http."):
        return _classify_http_path(path)
    return ActionClassification(GROUP_OTHER)


def list_action_groups() -> list[dict[str, str]]:
    """返回对外暴露的大类定义（按固定顺序）。"""
    return [
        {
            "group_code": group.code,
            "label_zh": group.label_zh,
            "label_en": group.label_en,
        }
        for group in ACTION_GROUPS
    ]
