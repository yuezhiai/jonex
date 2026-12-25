"""开放 API（``/open/v1``）对外契约 —— 唯一事实来源。

路径、运行时动作名与必填字段都从这里取：

* 网关路由注册与服务详情的「API 接入」描述取路径；
* Sidecar 白名单、能力层的必填声明 / 空间豁免 / dispatch、运行时动作集合取动作名。

不要再在别处各写一份字符串：改了路由没人改描述，业务方照着页面调就是 404；
动作名单漏改一处，开放 Key 会被 401、参数校验误伤或动作静默不生效，而且没有
任何东西会报错。

守卫在 ``tests/unit/test_open_api_contract.py`` 与
``tests/unit/test_open_api_operation.py``：拿本模块的路径比对网关实际注册的路由，
并比对动作名单与 Sidecar / 能力侧五处是否逐字一致，哪边漏改都会红。
"""
from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

#: 开放运行时统一前缀（网关 include_router 的 prefix 与对外描述共用）。
PREFIX = "/open/v1"

#: 检索（POST）。
SEARCH_PATH = "/services/{service_id}/search"

#: 提交文档（POST）：``multipart/form-data`` 直接上传，或 JSON 确认预签名直传。
SUBMIT_DOCUMENT_PATH = "/services/{service_id}/documents"

#: 申请预签名上传地址（POST，JSON）。调用方拿到 URL 后直传对象存储，
#: 再回到 ``SUBMIT_DOCUMENT_PATH`` 用 ``staging_key`` 确认。
REQUEST_UPLOAD_PATH = "/services/{service_id}/documents/upload-url"

#: 查询任务（GET）。
GET_OPERATION_PATH = "/operations/{operation_id}"

#: 列知识库（GET）。
LIST_KNOWLEDGE_BASES_PATH = "/services/{service_id}/knowledge-bases"

#: 文档列表（GET，空间作用域新能力面）：按空间 + 知识库列出文档，不要求服务绑定。
LIST_DOCUMENTS_PATH = "/spaces/{space_id}/knowledge-bases/{knowledge_base_id}/documents"

#: 编译资产列表（GET，空间作用域）：按空间 + 知识库列出编译产物摘要。
COMPILE_ASSETS_PATH = "/spaces/{space_id}/knowledge-bases/{knowledge_base_id}/compile-assets"

#: 编译资产详情（GET，空间作用域）：{asset_id} 为稳定资产标识。
COMPILE_ASSET_DETAIL_PATH = COMPILE_ASSETS_PATH + "/{asset_id}"

#: 数据资产列表（GET，空间作用域，仅租户级超管 Key）。
DATA_ASSETS_PATH = "/spaces/{space_id}/data-assets"

#: 数据资产详情（GET，空间作用域，仅租户级超管 Key）。
DATA_ASSET_DETAIL_PATH = DATA_ASSETS_PATH + "/{asset_id}"

#: 数据资产列子资源（GET，仅租户级超管 Key）。
DATA_ASSET_COLUMNS_PATH = DATA_ASSET_DETAIL_PATH + "/columns"

#: 数据资产血缘子资源（GET，仅租户级超管 Key）。
DATA_ASSET_LINEAGE_PATH = DATA_ASSET_DETAIL_PATH + "/lineage"

#: 数据资产画像/统计子资源（GET，仅超管 Key）。
DATA_ASSET_PROFILE_PATH = DATA_ASSET_DETAIL_PATH + "/profile"

#: 数据资产管理（POST，仅超管 Key）：覆盖层设置展示名/描述。
DATA_ASSET_MANAGE_PATH = DATA_ASSETS_PATH + "/manage"

#: 数据资产删除（DELETE，仅超管 Key）：覆盖层软删除视图。
DATA_ASSET_DELETE_PATH = DATA_ASSET_DETAIL_PATH + "/delete"

#: 数据资产发布（POST，仅超管 Key）：覆盖层状态置为 published。
DATA_ASSET_PUBLISH_PATH = DATA_ASSET_DETAIL_PATH + "/publish"

#: 数据资产归档（POST，仅超管 Key）：覆盖层状态置为 archived。
DATA_ASSET_ARCHIVE_PATH = DATA_ASSET_DETAIL_PATH + "/archive"

#: 情况追踪基础路径（空间 + 知识库作用域，普通 Key / 超管 Key 共用）。
TRACKING_PATH = "/spaces/{space_id}/knowledge-bases/{knowledge_base_id}/tracking"

#: 搜索反馈列表（GET）。
TRACKING_SEARCH_FEEDBACK_PATH = TRACKING_PATH + "/search-feedback"

#: 搜索反馈统计（GET）。
TRACKING_SEARCH_FEEDBACK_STATS_PATH = TRACKING_SEARCH_FEEDBACK_PATH + "/stats"

#: 搜索反馈采纳切换（POST）。
TRACKING_SEARCH_FEEDBACK_ADOPT_PATH = TRACKING_SEARCH_FEEDBACK_PATH + "/{feedback_id}/toggle-adopt"

#: 搜索反馈删除（DELETE）。
TRACKING_SEARCH_FEEDBACK_DETAIL_PATH = TRACKING_SEARCH_FEEDBACK_PATH + "/{feedback_id}"

#: 回答反馈列表（GET）。
TRACKING_ANSWER_FEEDBACK_PATH = TRACKING_PATH + "/answer-feedback"

#: 回答反馈统计（GET）。
TRACKING_ANSWER_FEEDBACK_STATS_PATH = TRACKING_ANSWER_FEEDBACK_PATH + "/stats"

#: 回答反馈采纳切换（POST）。
TRACKING_ANSWER_FEEDBACK_ADOPT_PATH = TRACKING_ANSWER_FEEDBACK_PATH + "/{feedback_id}/toggle-adopt"

#: 回答反馈删除（DELETE）。
TRACKING_ANSWER_FEEDBACK_DETAIL_PATH = TRACKING_ANSWER_FEEDBACK_PATH + "/{feedback_id}"

#: 归档文档（POST，JSON：``knowledge_base_id``）。对外语义是归档而非物理删除。
ARCHIVE_DOCUMENT_PATH = "/services/{service_id}/documents/{document_id}/archive"

#: 恢复已归档文档（POST，JSON：``knowledge_base_id``）：异步完整重解析，返回 202。
RESTORE_DOCUMENT_PATH = "/services/{service_id}/documents/{document_id}/restore"

#: 文档详情（GET）。
DOCUMENT_DETAIL_PATH = "/services/{service_id}/knowledge-bases/{knowledge_base_id}/documents/{document_id}"

#: 重新解析文档（POST，JSON 可选 force）。
PARSE_DOCUMENT_PATH = DOCUMENT_DETAIL_PATH + "/parse"

#: 文档解析结果（GET）。
DOCUMENT_RESULT_PATH = DOCUMENT_DETAIL_PATH + "/result"

#: 知识库管理（POST，JSON：operation=create|update）。
MANAGE_KNOWLEDGE_BASE_PATH = "/knowledge-bases"

#: 本体只读查询（GET：kind=statistics|entity_types|relation_types|instances|relations|graph|neighbors）。
ONTOLOGY_PATH = "/services/{service_id}/knowledge-bases/{knowledge_base_id}/ontology"

#: 本体模型保存（POST，JSON）。
ONTOLOGY_MODEL_PATH = ONTOLOGY_PATH + "/model"

#: 本体实例/关系管理（POST，JSON：target=instance|relation, operation=create|update|delete）。
ONTOLOGY_INSTANCES_PATH = ONTOLOGY_PATH + "/instances"

#: 已保存规则试跑（POST，JSON）。
ONTOLOGY_REASONING_PATH = ONTOLOGY_PATH + "/reasoning"

#: 本体动作执行计划/执行（POST，JSON）。
ONTOLOGY_ACTION_EXECUTE_PATH = ONTOLOGY_PATH + "/actions/execute"

#: 数据源列表（GET）。
DATA_SOURCES_PATH = "/services/{service_id}/knowledge-bases/{knowledge_base_id}/data-sources"

#: 数据源管理（POST，JSON：operation=create|update|delete）。
MANAGE_DATA_SOURCE_PATH = DATA_SOURCES_PATH + "/manage"

#: 数据源立即同步（POST，异步 operation，返回 202）。
DATA_SOURCE_SYNC_PATH = DATA_SOURCES_PATH + "/{data_source_id}/sync"

#: 领域服务详情（GET）。
SERVICE_DETAIL_PATH = "/services/{service_id}"

#: 领域服务管理（POST，JSON：operation=create|update|delete）。
MANAGE_SERVICE_PATH = "/services"

#: 知识库数据问答（POST，JSON）。
ASK_DATA_PATH = "/services/{service_id}/ask-data"

#: 知识编译（POST，JSON）：默认文档级 scope=document，显式 scope=knowledge_base 才整库编译。
COMPILE_KNOWLEDGE_PATH = "/services/{service_id}/knowledge-bases/{knowledge_base_id}/compile"

#: 开放任务读取（GET，query）：读取本 Key 绑定模板与发起的开放任务（task.read）。
TASK_READ_PATH = "/tasks"

#: 开放任务执行/停止/重试（POST，JSON）：按模板发起或控制本 Key 任务（task.execute）。
TASK_EXECUTE_PATH = "/tasks/execute"

#: 自助签发一次性 IntentToken（POST，JSON：``action`` 与 ``payload``）。
#: 只允许为 7 个强制动作签发，权限按目标动作权限码动态校验。
INTENTS_PATH = "/intents"

#: 全部运行时路径；守卫测试按它逐条比对，新增端点记得加进来。
ALL_PATHS: tuple[str, ...] = (
    SEARCH_PATH,
    SUBMIT_DOCUMENT_PATH,
    REQUEST_UPLOAD_PATH,
    GET_OPERATION_PATH,
    LIST_KNOWLEDGE_BASES_PATH,
    ARCHIVE_DOCUMENT_PATH,
    RESTORE_DOCUMENT_PATH,
    LIST_DOCUMENTS_PATH,
    COMPILE_ASSETS_PATH,
    COMPILE_ASSET_DETAIL_PATH,
    DATA_ASSETS_PATH,
    DATA_ASSET_DETAIL_PATH,
    DATA_ASSET_COLUMNS_PATH,
    DATA_ASSET_LINEAGE_PATH,
    DATA_ASSET_PROFILE_PATH,
    DATA_ASSET_MANAGE_PATH,
    DATA_ASSET_PUBLISH_PATH,
    DATA_ASSET_ARCHIVE_PATH,
    DATA_ASSET_DELETE_PATH,
    TRACKING_SEARCH_FEEDBACK_PATH,
    TRACKING_SEARCH_FEEDBACK_STATS_PATH,
    TRACKING_SEARCH_FEEDBACK_ADOPT_PATH,
    TRACKING_SEARCH_FEEDBACK_DETAIL_PATH,
    TRACKING_ANSWER_FEEDBACK_PATH,
    TRACKING_ANSWER_FEEDBACK_STATS_PATH,
    TRACKING_ANSWER_FEEDBACK_ADOPT_PATH,
    TRACKING_ANSWER_FEEDBACK_DETAIL_PATH,
    DOCUMENT_DETAIL_PATH,
    PARSE_DOCUMENT_PATH,
    DOCUMENT_RESULT_PATH,
    MANAGE_KNOWLEDGE_BASE_PATH,
    ONTOLOGY_PATH,
    ONTOLOGY_MODEL_PATH,
    ONTOLOGY_INSTANCES_PATH,
    ONTOLOGY_REASONING_PATH,
    ONTOLOGY_ACTION_EXECUTE_PATH,
    DATA_SOURCES_PATH,
    MANAGE_DATA_SOURCE_PATH,
    DATA_SOURCE_SYNC_PATH,
    SERVICE_DETAIL_PATH,
    MANAGE_SERVICE_PATH,
    ASK_DATA_PATH,
    COMPILE_KNOWLEDGE_PATH,
    TASK_READ_PATH,
    TASK_EXECUTE_PATH,
    INTENTS_PATH,
)

#: 认证方式：``Authorization: Bearer yxa_...``（与 MCP 的 ``mcp_`` 前缀区分）。
AUTH_SCHEME = "bearer"
AUTH_HEADER_TEMPLATE = "Authorization: Bearer yxa_..."

#: 开放运行时动作契约值对象：每个动作唯一绑定目标能力、所需接口权限码、
#: 对外路径、必填字段与异步/确认语义。
#: 网关按 ``capability_id`` 转发；Sidecar 按 ``(capability_id, action)`` 配对校验；
#: 能力层与目录按 ``permission_code`` 做运行时权限判定。
@dataclass(frozen=True)
class RuntimeActionSpec:
    action: str
    capability_id: str
    #: 所需接口权限码；仅 ``open_api_issue_intent`` 为 ``None``（动态按请求里的
    #: 目标动作权限码校验）。其余 25 个动作必须有具体权限码。
    permission_code: str | None
    path: str | None = None
    required_fields: tuple[str, ...] = ()
    async_operation: bool = False
    #: 运行时确认语义：``none``（无）/ ``confirm`` / ``intent``（一次性 IntentToken）。
    confirmation: str = "none"
    #: 同一动作按请求 ``operation`` 分支的权限码覆盖表（如 create 走空间级
    #: 创建权限，update/delete 走 manage 权限）。``operation`` 未命中时回落
    #: ``permission_code``（fail-closed 到更保守的默认权限）。
    operation_permission_codes: tuple[tuple[str, str], ...] = ()


#: 知识库能力 ID（现有开放运行时动作的承接能力）。
KNOWLEDGE_BASE_CAPABILITY_ID = "business.knowledge_base.v1"

#: 任务中心能力 ID（开放任务动作的承接能力）。
TASK_CENTER_CAPABILITY_ID = "business.task_center.v1"

#: 动作契约唯一事实源：action → (capability_id, permission_code)。
#: 新增开放动作必须在这里登记，并同步路径（``ALL_PATHS``）与必填字段
#: （``REQUIRED_FIELDS``）；守卫测试会比对七处来源并逐动作钉住。
RUNTIME_ACTION_SPECS: Mapping[str, RuntimeActionSpec] = MappingProxyType({
    "open_api_search": RuntimeActionSpec(
        "open_api_search",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.search_qa",
        path=SEARCH_PATH,
        required_fields=("service_id", "query"),
    ),
    "open_api_submit_document": RuntimeActionSpec(
        "open_api_submit_document",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "document.write",
        path=SUBMIT_DOCUMENT_PATH,
        required_fields=(
            "service_id", "knowledge_base_id", "file_name", "staging_key",
        ),
        async_operation=True,
    ),
    "open_api_request_upload": RuntimeActionSpec(
        "open_api_request_upload",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "document.write",
        path=REQUEST_UPLOAD_PATH,
        required_fields=(
            "service_id", "knowledge_base_id", "file_name", "file_size",
        ),
    ),
    "open_api_get_operation": RuntimeActionSpec(
        "open_api_get_operation",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "document.write",
        path=GET_OPERATION_PATH,
        required_fields=("operation_id",),
    ),
    "open_api_list_knowledge_bases": RuntimeActionSpec(
        "open_api_list_knowledge_bases",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.resource_read",
        path=LIST_KNOWLEDGE_BASES_PATH,
        required_fields=("service_id",),
    ),
    "open_api_list_documents": RuntimeActionSpec(
        "open_api_list_documents",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.resource_read",
        path=LIST_DOCUMENTS_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_list_compile_assets": RuntimeActionSpec(
        "open_api_list_compile_assets",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.result_read",
        path=COMPILE_ASSETS_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_get_compile_asset": RuntimeActionSpec(
        "open_api_get_compile_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.result_read",
        path=COMPILE_ASSET_DETAIL_PATH,
        required_fields=("space_id", "knowledge_base_id", "asset_id"),
    ),
    "open_api_list_data_assets": RuntimeActionSpec(
        "open_api_list_data_assets",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_ASSETS_PATH,
        required_fields=("space_id",),
    ),
    "open_api_get_data_asset": RuntimeActionSpec(
        "open_api_get_data_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_ASSET_DETAIL_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_get_data_asset_columns": RuntimeActionSpec(
        "open_api_get_data_asset_columns",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_ASSET_COLUMNS_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_get_data_asset_lineage": RuntimeActionSpec(
        "open_api_get_data_asset_lineage",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_ASSET_LINEAGE_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_get_data_asset_profile": RuntimeActionSpec(
        "open_api_get_data_asset_profile",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_ASSET_PROFILE_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_manage_data_asset": RuntimeActionSpec(
        "open_api_manage_data_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.manage",
        path=DATA_ASSET_MANAGE_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_publish_data_asset": RuntimeActionSpec(
        "open_api_publish_data_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.manage",
        path=DATA_ASSET_PUBLISH_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_archive_data_asset": RuntimeActionSpec(
        "open_api_archive_data_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.manage",
        path=DATA_ASSET_ARCHIVE_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_delete_data_asset": RuntimeActionSpec(
        "open_api_delete_data_asset",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.manage",
        path=DATA_ASSET_DELETE_PATH,
        required_fields=("space_id", "asset_id"),
    ),
    "open_api_list_search_feedback": RuntimeActionSpec(
        "open_api_list_search_feedback",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_SEARCH_FEEDBACK_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_get_search_feedback_stats": RuntimeActionSpec(
        "open_api_get_search_feedback_stats",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_SEARCH_FEEDBACK_STATS_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_toggle_search_feedback_adopted": RuntimeActionSpec(
        "open_api_toggle_search_feedback_adopted",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_SEARCH_FEEDBACK_ADOPT_PATH,
        required_fields=("space_id", "knowledge_base_id", "feedback_id"),
    ),
    "open_api_delete_search_feedback": RuntimeActionSpec(
        "open_api_delete_search_feedback",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_SEARCH_FEEDBACK_DETAIL_PATH,
        required_fields=("space_id", "knowledge_base_id", "feedback_id"),
    ),
    "open_api_list_answer_feedback": RuntimeActionSpec(
        "open_api_list_answer_feedback",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_ANSWER_FEEDBACK_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_get_answer_feedback_stats": RuntimeActionSpec(
        "open_api_get_answer_feedback_stats",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_ANSWER_FEEDBACK_STATS_PATH,
        required_fields=("space_id", "knowledge_base_id"),
    ),
    "open_api_toggle_answer_feedback_adopted": RuntimeActionSpec(
        "open_api_toggle_answer_feedback_adopted",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_ANSWER_FEEDBACK_ADOPT_PATH,
        required_fields=("space_id", "knowledge_base_id", "feedback_id"),
    ),
    "open_api_delete_answer_feedback": RuntimeActionSpec(
        "open_api_delete_answer_feedback",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.tracking",
        path=TRACKING_ANSWER_FEEDBACK_DETAIL_PATH,
        required_fields=("space_id", "knowledge_base_id", "feedback_id"),
    ),
    "open_api_archive_document": RuntimeActionSpec(
        "open_api_archive_document",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "document.delete",
        path=ARCHIVE_DOCUMENT_PATH,
        required_fields=("service_id", "knowledge_base_id", "document_id"),
        confirmation="intent",
    ),
    "open_api_restore_document": RuntimeActionSpec(
        "open_api_restore_document",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "document.restore",
        path=RESTORE_DOCUMENT_PATH,
        required_fields=("service_id", "knowledge_base_id", "document_id"),
        async_operation=True,
        confirmation="intent",
    ),
    "open_api_get_document": RuntimeActionSpec(
        "open_api_get_document",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.resource_read",
        path=DOCUMENT_DETAIL_PATH,
        required_fields=("service_id", "knowledge_base_id", "document_id"),
    ),
    "open_api_parse_document": RuntimeActionSpec(
        "open_api_parse_document",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.parse",
        path=PARSE_DOCUMENT_PATH,
        required_fields=("service_id", "knowledge_base_id", "document_id"),
    ),
    "open_api_get_document_result": RuntimeActionSpec(
        "open_api_get_document_result",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.result_read",
        path=DOCUMENT_RESULT_PATH,
        required_fields=("service_id", "knowledge_base_id", "document_id"),
    ),
    "open_api_manage_knowledge_base": RuntimeActionSpec(
        "open_api_manage_knowledge_base",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.kb_manage",
        path=MANAGE_KNOWLEDGE_BASE_PATH,
        required_fields=("operation",),
        operation_permission_codes=(("create", "knowledge.kb_create"),),
    ),
    "open_api_read_ontology": RuntimeActionSpec(
        "open_api_read_ontology",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "ontology.read",
        path=ONTOLOGY_PATH,
        required_fields=("service_id", "knowledge_base_id"),
    ),
    "open_api_manage_ontology_model": RuntimeActionSpec(
        "open_api_manage_ontology_model",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "ontology.model_manage",
        path=ONTOLOGY_MODEL_PATH,
        required_fields=("service_id", "knowledge_base_id", "schema"),
    ),
    "open_api_manage_ontology_instance": RuntimeActionSpec(
        "open_api_manage_ontology_instance",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "ontology.instance_manage",
        path=ONTOLOGY_INSTANCES_PATH,
        required_fields=("service_id", "knowledge_base_id", "target", "operation"),
    ),
    "open_api_ontology_reasoning": RuntimeActionSpec(
        "open_api_ontology_reasoning",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "ontology.reasoning",
        path=ONTOLOGY_REASONING_PATH,
        required_fields=("service_id", "knowledge_base_id"),
    ),
    "open_api_execute_ontology_action": RuntimeActionSpec(
        "open_api_execute_ontology_action",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "ontology.action_execute",
        path=ONTOLOGY_ACTION_EXECUTE_PATH,
        required_fields=("service_id", "knowledge_base_id", "action_name"),
        confirmation="intent",
    ),
    "open_api_list_data_sources": RuntimeActionSpec(
        "open_api_list_data_sources",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.read",
        path=DATA_SOURCES_PATH,
        required_fields=("service_id", "knowledge_base_id"),
    ),
    "open_api_manage_data_source": RuntimeActionSpec(
        "open_api_manage_data_source",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.manage",
        path=MANAGE_DATA_SOURCE_PATH,
        required_fields=("service_id", "knowledge_base_id", "operation"),
        confirmation="intent",
    ),
    "open_api_sync_data_source": RuntimeActionSpec(
        "open_api_sync_data_source",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "data_source.sync",
        path=DATA_SOURCE_SYNC_PATH,
        required_fields=("service_id", "knowledge_base_id", "data_source_id"),
        async_operation=True,
        confirmation="intent",
    ),
    "open_api_get_service": RuntimeActionSpec(
        "open_api_get_service",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "service.read",
        path=SERVICE_DETAIL_PATH,
        required_fields=("service_id",),
    ),
    "open_api_manage_service": RuntimeActionSpec(
        "open_api_manage_service",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "service.manage",
        path=MANAGE_SERVICE_PATH,
        required_fields=("operation",),
        confirmation="intent",
        operation_permission_codes=(("create", "service.create"),),
    ),
    "open_api_ask_data": RuntimeActionSpec(
        "open_api_ask_data",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.ask_data",
        path=ASK_DATA_PATH,
        required_fields=("service_id", "knowledge_base_id", "question"),
    ),
    "open_api_compile_knowledge": RuntimeActionSpec(
        "open_api_compile_knowledge",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        "knowledge.compile",
        path=COMPILE_KNOWLEDGE_PATH,
        required_fields=("service_id", "knowledge_base_id"),
        async_operation=True,
        confirmation="confirm",
    ),
    "open_api_task_read": RuntimeActionSpec(
        "open_api_task_read",
        TASK_CENTER_CAPABILITY_ID,
        "task.read",
        path=TASK_READ_PATH,
        required_fields=("space_id",),
    ),
    "open_api_task_execute": RuntimeActionSpec(
        "open_api_task_execute",
        TASK_CENTER_CAPABILITY_ID,
        "task.execute",
        path=TASK_EXECUTE_PATH,
        required_fields=("space_id", "action"),
        async_operation=True,
        confirmation="intent",
    ),
    "open_api_issue_intent": RuntimeActionSpec(
        "open_api_issue_intent",
        KNOWLEDGE_BASE_CAPABILITY_ID,
        None,  # 动态：按目标动作权限码校验，本身不新增权限项
        path=INTENTS_PATH,
        required_fields=("action", "payload"),
    ),
})

#: 开放运行时允许的动作名 —— Sidecar 白名单、能力层必填声明 / 空间豁免 /
#: dispatch 与运行时动作集合的共同来源（从动作契约派生）。
RUNTIME_ACTIONS: frozenset[str] = frozenset(RUNTIME_ACTION_SPECS)


def runtime_action_spec(action: str) -> RuntimeActionSpec:
    """返回动作契约；未登记动作 fail-closed 抛 ``KeyError``。"""
    return RUNTIME_ACTION_SPECS[action]


def capability_for_runtime_action(action: str) -> str:
    """返回动作应路由到的能力 ID；未登记动作 fail-closed 抛 ``KeyError``。"""
    return runtime_action_spec(action).capability_id

#: 运行时动作的必填字段（能力层 ``_REQUIRED_FIELDS`` 的 open_api 片段）。
#: 从动作契约的 ``required_fields`` 派生，键集必须与 ``RUNTIME_ACTIONS`` 完全一致。
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    action: spec.required_fields for action, spec in RUNTIME_ACTION_SPECS.items()
}

#: 租户超管 API Key 的静态动作白名单（D-超管白名单）：逐动作登记，缺省拒绝。
#: 只包含对外已开放的运行时业务动作；Key 管理、用户/角色/租户/菜单/审计/监控/
#: 配置、平台管理面、删库与未开放能力一律不在本集合内（见禁止清单）。
SUPER_KEY_ALLOWED_ACTIONS: frozenset[str] = frozenset(
    {
        "open_api_search",
        "open_api_submit_document",
        "open_api_request_upload",
        "open_api_get_operation",
        "open_api_list_knowledge_bases",
        "open_api_list_documents",
        "open_api_list_compile_assets",
        "open_api_get_compile_asset",
        "open_api_list_data_assets",
        "open_api_get_data_asset",
        "open_api_get_data_asset_columns",
        "open_api_get_data_asset_lineage",
        "open_api_get_data_asset_profile",
        "open_api_manage_data_asset",
        "open_api_publish_data_asset",
        "open_api_archive_data_asset",
        "open_api_delete_data_asset",
        "open_api_list_search_feedback",
        "open_api_get_search_feedback_stats",
        "open_api_toggle_search_feedback_adopted",
        "open_api_delete_search_feedback",
        "open_api_list_answer_feedback",
        "open_api_get_answer_feedback_stats",
        "open_api_toggle_answer_feedback_adopted",
        "open_api_delete_answer_feedback",
        "open_api_archive_document",
        "open_api_restore_document",
        "open_api_get_document",
        "open_api_parse_document",
        "open_api_get_document_result",
        "open_api_manage_knowledge_base",
        "open_api_read_ontology",
        "open_api_manage_ontology_model",
        "open_api_manage_ontology_instance",
        "open_api_ontology_reasoning",
        "open_api_execute_ontology_action",
        "open_api_list_data_sources",
        "open_api_manage_data_source",
        "open_api_sync_data_source",
        "open_api_get_service",
        "open_api_manage_service",
        "open_api_ask_data",
        "open_api_compile_knowledge",
        "open_api_task_read",
        "open_api_task_execute",
        "open_api_issue_intent",
    }
)

#: 超管 Key 显式禁止清单（与白名单共同守卫；任何交集都是配置漂移，测试直接红）。
#: 覆盖 Key 自身管理、RBAC/租户/菜单/审计/监控/配置、平台管理面与破坏性动作。
SUPER_KEY_FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {
        "create_open_api_key",
        "list_open_api_keys",
        "get_open_api_key",
        "update_open_api_key",
        "toggle_open_api_key",
        "revoke_open_api_key",
        "recreate_open_api_key",
        "review_open_api_key",
        "get_open_api_key_quota",
        "get_open_api_authorized_key_summary",
        "get_tenant_super_admin_key",
        "create_tenant_super_admin_key",
        "update_tenant_super_admin_key",
        "reset_tenant_super_admin_key",
        "toggle_tenant_super_admin_key",
        "revoke_tenant_super_admin_key",
        "create_user",
        "update_user",
        "delete_user",
        "assign_roles",
        "set_permissions",
        "create_role",
        "delete_role",
        "delete_tenant",
        "delete_knowledge_base",
        "drop_database",
    }
)

#: 仅租户级超管 API Key 可调用的动作（普通 Key 在 Sidecar 与能力层双重拒绝）。
#: 数据资产仅超管 Key 专属；普通 Key 调任意数据资产动作返回稳定 403 且不泄露资源信息。
SUPER_KEY_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "open_api_list_data_assets",
        "open_api_get_data_asset",
        "open_api_get_data_asset_columns",
        "open_api_get_data_asset_lineage",
        "open_api_get_data_asset_profile",
        "open_api_manage_data_asset",
        "open_api_publish_data_asset",
        "open_api_archive_data_asset",
        "open_api_delete_data_asset",
    }
)

#: 超管 Key 自省 grants 的权限模型标识（Sidecar / 运行时按此识别）。
SUPER_KEY_PERMISSION_MODEL = "super_admin"

#: 仅由知识库能力承接的开放运行时动作子集。
#: 能力层的必填跳过 / 空间豁免 / 运行时集合只认本集合，避免其它能力的开放动作
#: 误命中 KB 的通用豁免。
KB_RUNTIME_ACTIONS: frozenset[str] = frozenset(
    action
    for action, spec in RUNTIME_ACTION_SPECS.items()
    if spec.capability_id == KNOWLEDGE_BASE_CAPABILITY_ID
)


def with_prefix(path: str) -> str:
    """把运行时路径拼成完整对外路径。"""
    return f"{PREFIX}{path}"


__all__ = [
    "ALL_PATHS",
    "ARCHIVE_DOCUMENT_PATH",
    "ASK_DATA_PATH",
    "AUTH_HEADER_TEMPLATE",
    "COMPILE_KNOWLEDGE_PATH",
    "COMPILE_ASSET_DETAIL_PATH",
    "COMPILE_ASSETS_PATH",
    "AUTH_SCHEME",
    "DATA_ASSETS_PATH",
    "DATA_ASSET_COLUMNS_PATH",
    "DATA_ASSET_DETAIL_PATH",
    "DATA_ASSET_LINEAGE_PATH",
    "DATA_ASSET_PROFILE_PATH",
    "DATA_ASSET_MANAGE_PATH",
    "DATA_ASSET_DELETE_PATH",
    "TRACKING_PATH",
    "TRACKING_ANSWER_FEEDBACK_PATH",
    "TRACKING_ANSWER_FEEDBACK_STATS_PATH",
    "TRACKING_ANSWER_FEEDBACK_ADOPT_PATH",
    "TRACKING_ANSWER_FEEDBACK_DETAIL_PATH",
    "TRACKING_SEARCH_FEEDBACK_PATH",
    "TRACKING_SEARCH_FEEDBACK_STATS_PATH",
    "TRACKING_SEARCH_FEEDBACK_ADOPT_PATH",
    "TRACKING_SEARCH_FEEDBACK_DETAIL_PATH",
    "DATA_SOURCES_PATH",
    "DATA_SOURCE_SYNC_PATH",
    "DOCUMENT_DETAIL_PATH",
    "DOCUMENT_RESULT_PATH",
    "GET_OPERATION_PATH",
    "INTENTS_PATH",
    "KB_RUNTIME_ACTIONS",
    "KNOWLEDGE_BASE_CAPABILITY_ID",
    "LIST_DOCUMENTS_PATH",
    "LIST_KNOWLEDGE_BASES_PATH",
    "MANAGE_DATA_SOURCE_PATH",
    "MANAGE_KNOWLEDGE_BASE_PATH",
    "MANAGE_SERVICE_PATH",
    "ONTOLOGY_ACTION_EXECUTE_PATH",
    "ONTOLOGY_INSTANCES_PATH",
    "ONTOLOGY_MODEL_PATH",
    "ONTOLOGY_PATH",
    "ONTOLOGY_REASONING_PATH",
    "PARSE_DOCUMENT_PATH",
    "PREFIX",
    "REQUEST_UPLOAD_PATH",
    "REQUIRED_FIELDS",
    "RESTORE_DOCUMENT_PATH",
    "RUNTIME_ACTION_SPECS",
    "RUNTIME_ACTIONS",
    "RuntimeActionSpec",
    "SEARCH_PATH",
    "SERVICE_DETAIL_PATH",
    "SUBMIT_DOCUMENT_PATH",
    "SUPER_KEY_ALLOWED_ACTIONS",
    "SUPER_KEY_FORBIDDEN_ACTIONS",
    "SUPER_KEY_ONLY_ACTIONS",
    "SUPER_KEY_PERMISSION_MODEL",
    "TASK_CENTER_CAPABILITY_ID",
    "TASK_EXECUTE_PATH",
    "TASK_READ_PATH",
    "capability_for_runtime_action",
    "runtime_action_spec",
    "with_prefix",
]
