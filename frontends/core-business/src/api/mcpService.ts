import { request, getData } from './request';

// ══ 领域服务的开放接入信息（来源 /api/v1/platform/mcp-services）══
//
// 服务配置弹窗的「API 接入」页签只读展示这里的数据，不再直连旧的
// service_api_keys 增删接口：Key 的创建/授权/停用统一收敛到生态管理的
// 开放 API Key 管理页。

/** 开放 API 单个端点（后端 access.api.endpoints，path 已含真实 service_id） */
export interface ApiEndpointInfo {
  key: string;
  title?: string | null;
  method: string;
  path: string;
  summary?: string;
  description?: string;
  permission_code?: string | null;
  resource_authorization?: Record<string, unknown> | null;
  notes?: string[];
  operation_id_placeholder?: boolean;
}

/** 开放 API 接入信息（后端 access.api；认证为 Authorization: Bearer yxa_...） */
export interface ApiAccessInfo {
  endpoint: string;
  method: string;
  auth: string;
  auth_header?: string | null;
  sample_payload?: Record<string, unknown> | null;
  endpoints?: ApiEndpointInfo[];
  /** 对外公开 origin；null 时展示相对路径 */
  base_url?: string | null;
}

/** MCP 接入信息（本弹窗不展示，保留结构以便 access 整体透传） */
export interface McpAccessInfo {
  transport: string;
  tool_name: string | null;
  auth_scheme: string;
  server_url?: string | null;
}

/** 服务接入方式聚合（系统写服务 access.api = null） */
export interface ServiceAccessInfo {
  api: ApiAccessInfo | null;
  mcp: McpAccessInfo | null;
}

/** MCP 服务详情（只取本弹窗消费的字段） */
export interface McpServiceDetail {
  id: string;
  status: string;
  /** 服务本体是否可用（1=启用，0=停用），与 MCP 的 is_published 无关 */
  enabled: number;
  access?: ServiceAccessInfo | null;
}

/** 领域服务已授权 Key 数量（MCP Key + 开放 API Key，仅统计当前可用） */
export interface AuthorizedKeySummary {
  mcp_key_count: number;
  open_api_key_count: number;
  total: number;
}

/** 查询领域服务详情（含 access.api 接入信息）；space_id 为空间隔离必填参数 */
export async function getMcpServiceDetail(
  serviceId: string,
  spaceId: string,
): Promise<McpServiceDetail> {
  return getData<McpServiceDetail>(
    request.get(`/platform/mcp-services/${encodeURIComponent(serviceId)}`, { params: { space_id: spaceId } }),
  );
}

/** 查询领域服务当前可用的已授权 Key 数量 */
export async function getAuthorizedKeySummary(serviceId: string): Promise<AuthorizedKeySummary> {
  return getData<AuthorizedKeySummary>(request.get(`/platform/mcp-services/${encodeURIComponent(serviceId)}/authorized-key-summary`));
}
