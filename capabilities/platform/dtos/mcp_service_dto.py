import re
from datetime import datetime
from typing import Optional

try:
    from pydantic.v1 import BaseModel, Field, validator
except ImportError:
    from pydantic import BaseModel, Field, validator


class McpServiceListRequest(BaseModel):
    """MCP 服务目录列表查询参数（E6 列表）"""

    search: str | None = Field(default=None, max_length=255)
    space_id: str | None = Field(default=None, max_length=64)
    capability_type: str | None = Field(default=None)
    source: str | None = Field(default=None, max_length=255)
    status: str | None = Field(default=None)

    @validator("search")
    def strip_search(cls, v):
        if isinstance(v, str):
            stripped = v.strip()
            return stripped if stripped else None
        return v

    @validator("capability_type")
    def validate_capability_type(cls, v):
        if v is not None and v not in ("domain", "write"):
            raise ValueError("capability_type 仅接受 'domain' / 'write' / None")
        return v

    @validator("status")
    def validate_status(cls, v):
        if v is not None and v not in ("published", "unpublished", "stopped"):
            raise ValueError("status 仅接受 'published' / 'unpublished' / 'stopped' / None")
        return v


class McpServiceResponse(BaseModel):
    """单条 MCP 服务响应（E6 列表项）

    跨 schema 数据聚合：knowledge_base.services + knowledge_base.spaces
    + platform.mcp_service_publish。不由单一 ORM 直接映射，Service 层手动构造。
    """

    id: str
    name: str
    description: str | None = None
    domain_type: str | None = None
    space_id: str
    space_name: str = ""
    status: str
    kb_count: int = 0
    kb_names: list[str] = []
    #: 关联知识库 ID，与详情接口同源（仓储 SQL 的 LATERAL 聚合已产出，列表直接映射）。
    #: 开放 API 全量授权依赖它取全量快照，不要再挨个服务拉详情（N+1）。
    kb_ids: list[str] = []
    enabled: int = 1
    #: 服务本体状态（knowledge_base.services.status，'active' / 'inactive'）。
    #: 注意与上方 ``status`` 区分：``status`` 是 MCP 发布态（published/unpublished/stopped）。
    #: 开放 API 的可调用判据是 service_status='active' 且 enabled != 0，与发布态无关。
    service_status: str = "active"
    is_published: bool = False
    published_at: datetime | None = None
    published_by: str | None = None
    stopped_at: datetime | None = None
    stopped_by: str | None = None
    last_call_at: datetime | None = None
    created_at: datetime | None = None
    tool: str | None = None
    tool_description: str | None = None
    service_type: str = "domain"
    capability_type: str | None = None
    default_scope: str | None = None
    source: str | None = None


class McpServiceListResponse(BaseModel):
    """MCP 服务目录列表响应（E6）"""

    items: list[McpServiceResponse]
    total: int


class ApiEndpointInfo(BaseModel):
    """开放 API 单个端点的接入信息。

    逐条对应 ``jonex_core.common.open_api_doc_metadata.DOC_ENDPOINTS``：
    ``path`` 已用真实 ``service_id`` 实例化并带 ``/open/v1`` 前缀；任务查询端点
    不含 service_id，保留 ``{operation_id}`` 占位（``operation_id_placeholder``
    为真，``notes`` 中说明取值来源）。文案已按请求语言本地化。
    """

    #: 端点稳定短名（取自元数据的 action，如 open_api_search）。
    key: str
    title: str | None = None
    method: str
    path: str
    summary: str = ""
    description: str = ""
    #: 调用该端点所需的接口权限码。
    permission_code: str | None = None
    #: 资源授权说明（service_scope / kb_scope / summary / checks，已本地化）。
    resource_authorization: dict | None = None
    notes: list[str] = Field(default_factory=list)
    #: path 中是否含 ``{operation_id}`` 占位（取值来自提交响应的 Operation-Location）。
    operation_id_placeholder: bool = False


class ApiAccessInfo(BaseModel):
    """领域服务 API 接入信息（指向真实的开放运行时契约）。

    ``endpoint`` / ``method`` / ``auth`` 为兼容旧前端与既有测试的检索端点摘要，
    与 ``jonex_core.common.open_api_contract`` 同源：
    ``POST /open/v1/services/{service_id}/search``，认证是
    ``Authorization: Bearer yxa_...``。前端直接展示即可，不要再自行拼路径。

    ``endpoints`` 返回全部契约登记的运行时端点模板（不按 Key 权限裁剪）；
    ``base_url`` 为对外公开 origin（未配置且无法推导时为 None，前端回落相对路径）。
    """

    endpoint: str
    method: str = "POST"
    auth: str = "bearer"
    auth_header: str | None = None
    sample_payload: dict | None = None
    endpoints: list[ApiEndpointInfo] = Field(default_factory=list)
    base_url: str | None = None


class McpAccessInfo(BaseModel):
    """领域服务 MCP 接入信息（展示用）。

    transport=streamable-http；tool_name 复用服务 tool 字段；
    auth_scheme=bearer（MCP Key）；server_url 取自 MCP_SERVER_PUBLIC_URL 配置，
    与 WorkBuddy 下发 mcp_config.url 保持一致（未配置时为 None，前端兜底展示）。
    """

    transport: str = "streamable-http"
    tool_name: str | None = None
    auth_scheme: str = "bearer"
    server_url: str | None = None


class ServiceAccessInfo(BaseModel):
    """服务接入方式聚合（API / MCP）。

    系统写服务（system.knowledge_document_write）无 query 语义，api=None 仅 MCP 接入。
    """

    api: ApiAccessInfo | None = None
    mcp: McpAccessInfo | None = None


class McpServiceDetailResponse(McpServiceResponse):
    """单个 MCP 服务详情

    在列表项基础上补充：
    - enabled：服务本体启用状态（1=启用，0=停用），与 is_published 独立
    - updated_at：服务最近更新时间
    - access：接入方式（api/mcp），向后兼容——旧前端忽略该字段不受影响

    ``kb_ids`` 已上移到列表项基类（列表与详情同源），这里不再重复声明。
    """

    enabled: int = 1
    updated_at: datetime | None = None
    access: ServiceAccessInfo | None = None


class ToolConfigRequest(BaseModel):
    """保存领域服务 MCP Tool 配置请求（DS-03）

    tool 命名仅支持英文字母、数字、下划线（^[A-Za-z0-9_]+$），长度 1–128；
    tool_description 最长 255 字符（纵深防御，防 API 直连写超长）；
    同租户内唯一性在 Service 层校验（DTO 层只做格式/长度校验）。
    """

    tool: str = Field(..., max_length=128)
    tool_description: Optional[str] = Field(default=None, max_length=255)

    @validator("tool")
    def validate_tool(cls, v):
        if not re.fullmatch(r"^[A-Za-z0-9_]+$", v):
            raise ValueError("tool 仅支持英文字母、数字、下划线")
        return v


class PublishRequest(BaseModel):
    """发布/取消发布请求（E7/E8 共用）

    操作人从 Authorization header 提取，body 为空。
    """

    pass


class AuthorizedKeyItem(BaseModel):
    """单个领域服务已授权 Key 条目（对齐前端 AuthorizedKeyItem 契约）。

    由 platform.mcp_keys 与 platform.mcp_key_service_mappings 聚合：
    - key_id / key_name / key_prefix 来自 mcp_keys（key_prefix 为脱敏前缀，不含 mcp_ 前缀）
    - permission_level 来自映射表（call / view）
    - key_status 由 McpKey._derive_status 派生（active/revoked/expired/disabled）
    - expires_at 透出 Key 有效期（前端据此展示「永久有效」或到期时间）
    """

    key_id: str
    key_name: str
    key_prefix: str
    permission_level: str
    key_status: str
    expires_at: datetime | None = None
    created_at: datetime | None = None


class AuthorizedKeyListResponse(BaseModel):
    """领域服务已授权 Key 列表响应

    ``service_block_reason`` 表示当前服务整体是否可调用（与
    ``mcp_server/auth.py::service_block_reason`` 口径一致）：
    ``disabled`` / ``stopped`` / ``unpublished``，可调用时为 ``None``。
    前端详情抽屉据此提示「服务已停用/停止/未发布」。
    """

    items: list[AuthorizedKeyItem]
    total: int
    service_block_reason: str | None = None


class AuthorizedKeySummaryResponse(BaseModel):
    """领域服务已授权 Key 数量汇总（MCP Key 与开放 API Key 分开计）。

    只统计**当前可用**的 Key：撤销 / 停用 / 过期 / 软删都不计入。与列表端点
    「返回全量（含已撤销）」口径不同是有意的——列表用于审计与重建，数量用于
    「现在有几个调用方在用这个服务」。
    """

    mcp_key_count: int
    open_api_key_count: int
    total: int
