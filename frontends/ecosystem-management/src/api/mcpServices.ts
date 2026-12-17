import apiClient from './request';

// ══ MCP 服务目录类型（来源 /api/v1/platform/mcp-services，契约见 Phase 08 移交文档）══

export interface McpServiceItem {
  id: string; // 领域服务 ID（系统服务为固定合成 ID system.knowledge_document_write）
  name: string; // 服务名称
  /** MCP Tool 名称（后端统一字段）。领域服务可编辑（PUT /tool 保存），系统服务内置固定不可改 */
  tool?: string | null;
  /** MCP Tool 描述 */
  tool_description?: string | null;
  /** 'domain'（领域服务）| 'system'（系统内置服务，如 knowledge_document_write） */
  service_type?: string;
  description: string | null; // 服务描述
  domain_type: string | null; // 领域类型（如 knowledge_base）
  space_id: string; // 所属空间 ID（系统服务为空串）
  space_name: string; // 所属空间名称（系统服务为空串）
  status: string;
  kb_count: number; // 关联知识库数量
  kb_names: string[]; // 关联知识库名称列表
  /** 关联知识库 ID（列表接口已聚合返回；旧后端可能缺省，缺省时前端需回退详情） */
  kb_ids?: string[];
  is_published: boolean; // 是否已发布
  /** 服务本体是否可用（1=启用，0=停用），与 is_published 独立 */
  enabled: number;
  /**
   * 服务本体状态（'active' | 'inactive'），来自 knowledge_base.services.status。
   * 注意与上方 status（MCP 发布态 published/unpublished/stopped）区分：
   * 开放 API 的可调用判据只看 service_status 与 enabled，不看发布态。
   */
  service_status?: string;
  published_at: string | null; // 发布时间（ISO 8601）
  published_by: string | null; // 发布人
  last_call_at: string | null; // 最后调用时间
  created_at: string | null; // 创建时间
}

/** 开放 API 单个端点的接入信息（后端由开放 API 文档元数据生成） */
export interface ApiEndpointInfo {
  /** 端点稳定短名（取自运行时动作，如 open_api_search） */
  key: string;
  title?: string | null;
  method: string;
  /** 已按真实 service_id 实例化的完整路径（带 /open/v1 前缀） */
  path: string;
  summary?: string;
  description?: string;
  /** 调用该端点所需的接口权限码 */
  permission_code?: string | null;
  /** 资源授权说明（service_scope / kb_scope / summary / checks，已本地化） */
  resource_authorization?: Record<string, unknown> | null;
  notes?: string[];
  /** path 中是否保留 {operation_id} 占位 */
  operation_id_placeholder?: boolean;
}

/** API 接入信息（领域服务标准 REST 出口） */
export interface ApiAccessInfo {
  /** 兼容旧前端的检索端点摘要 */
  endpoint: string;
  method: string;
  /** 认证方式：开放运行时为 'bearer'（Authorization: Bearer yxa_...） */
  auth: string;
  /** 认证头示例（后端下发，如 'Authorization: Bearer yxa_...'） */
  auth_header?: string | null;
  sample_payload?: Record<string, unknown> | null;
  /** 全部开放运行时端点（5 条，路径已带 service_id 与 /open/v1） */
  endpoints?: ApiEndpointInfo[];
  /** 对外公开 origin；未配置且无法推导时为 null，展示相对路径 */
  base_url?: string | null;
}

/** MCP 接入信息（transport 固定 streamable-http，auth_scheme 固定 bearer，server_url 由后端下发） */
export interface McpAccessInfo {
  transport: string;
  tool_name: string | null;
  auth_scheme: string;
  /** MCP 服务地址（详情接口 access.mcp.server_url，取自后端 MCP_SERVER_PUBLIC_URL 配置；未配置为空） */
  server_url?: string | null;
}

/** 服务接入信息（详情响应 access 字段；系统写服务 access.api = null） */
export interface ServiceAccessInfo {
  api: ApiAccessInfo | null;
  mcp: McpAccessInfo | null;
}

/** MCP 服务详情（详情接口在列表项基础上补充 kb_ids / updated_at / access） */
export interface McpServiceDetail extends McpServiceItem {
  kb_ids?: string[];
  updated_at?: string | null;
  access?: ServiceAccessInfo | null;
}

export interface McpServiceListResponse {
  items: McpServiceItem[];
  total: number;
}

export interface AuthorizedKeyItem {
  key_id: string; // Key ID
  key_name: string; // Key 名称
  key_prefix: string; // Key 前缀（脱敏，不含 yxm_ 前缀）
  permission_level: string; // 服务级权限等级（'call' | 'view'）
  key_status: string; // Key 状态（'active' | 'revoked' | 'expired' | 'disabled'）
  expires_at?: string | null; // 有效期（null = 永久有效）
  created_at?: string | null; // 创建时间
}

export interface AuthorizedKeyListResponse {
  items: AuthorizedKeyItem[];
  total: number;
  /** 当前服务不可调用原因（disabled=服务停用 / stopped=已停止 / unpublished=未发布；null=可调用） */
  service_block_reason?: string | null;
}

export interface ListMcpServicesParams {
  space_id: string; // 领域空间（必填：服务目录按空间强制隔离）
  search?: string; // 模糊匹配服务名
  status?: string; // 'published' | 'unpublished'，不传返回全部
}

// ══ API（apiClient.get<T> 已解包，返回 data）══

/** 获取 MCP 服务详情（含 API / MCP 接入信息 access）；space_id 与列表同口径必填 */
export async function getMcpServiceDetail(serviceId: string, spaceId: string): Promise<McpServiceDetail> {
  return apiClient.get<McpServiceDetail>(`/platform/mcp-services/${encodeURIComponent(serviceId)}`, {
    params: { space_id: spaceId },
  });
}

/** 领域服务列表（含发布状态、关联 KB 数量）；space_id 必填，服务目录按空间强制隔离 */
export async function listMcpServices(params: ListMcpServicesParams): Promise<McpServiceListResponse> {
  return apiClient.get<McpServiceListResponse>('/platform/mcp-services', {
    params: {
      space_id: params.space_id,
      search: params.search || undefined,
      status: params.status || undefined,
    },
  });
}

/** 发布领域服务（标记为 MCP 可见） */
export async function publishService(serviceId: string): Promise<McpServiceItem> {
  return apiClient.post<McpServiceItem>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/publish`);
}

/** 取消发布领域服务 */
export async function unpublishService(serviceId: string): Promise<McpServiceItem> {
  return apiClient.post<McpServiceItem>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/unpublish`);
}

/** 服务状态变更响应（publish / unpublish / stop / start 共用的最小返回结构） */
export interface ServiceStatusMutationResponse {
  service_id: string;
  is_published: boolean;
  stopped?: boolean;
  stopped_at?: string | null;
  stopped_by?: string | null;
  published_at?: string | null;
  published_by?: string | null;
}

/** 停用已发布服务（仅 published 态可用；未发布/已停用后端返回 409） */
export async function stopService(serviceId: string): Promise<ServiceStatusMutationResponse> {
  return apiClient.post<ServiceStatusMutationResponse>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/stop`);
}

/** 启用已停用服务（仅 stopped 态可用；未停用/未发布后端返回 409） */
export async function startService(serviceId: string): Promise<ServiceStatusMutationResponse> {
  return apiClient.post<ServiceStatusMutationResponse>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/start`);
}

/** 查看已授权 MCP Key 列表 */
export async function getAuthorizedKeys(serviceId: string): Promise<AuthorizedKeyListResponse> {
  return apiClient.get<AuthorizedKeyListResponse>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/authorized-keys`);
}

// ══ Tool 配置（DS-03：PUT /mcp-services/{service_id}/tool）══

export interface SaveToolConfigParams {
  /** Tool 名称：仅支持字母、数字、下划线（^[A-Za-z0-9_]+$），≤128 字符，同租户内唯一 */
  tool: string;
  /** Tool 描述 */
  tool_description?: string | null;
}

export interface SaveToolConfigResponse {
  service_id: string;
  tool: string;
  tool_description?: string | null;
}

/** 保存领域服务的 MCP Tool 配置（tool 名同租户内唯一，冲突时后端返回 code 1003） */
export async function saveToolConfig(
  serviceId: string,
  params: SaveToolConfigParams,
): Promise<SaveToolConfigResponse> {
  return apiClient.put<SaveToolConfigResponse>(`/platform/mcp-services/${encodeURIComponent(serviceId)}/tool`, {
    tool: params.tool,
    tool_description: params.tool_description || undefined,
  });
}
