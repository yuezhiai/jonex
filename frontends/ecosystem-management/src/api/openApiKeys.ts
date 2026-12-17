import apiClient from './request';

/** 开放 API Key ID 白名单：32 位小写 hex，与后端 fullmatch 校验同口径 */
export const OPEN_API_KEY_ID_PATTERN = /^[0-9a-f]{32}$/;

export function isValidOpenApiKeyId(keyId: string): boolean {
  return OPEN_API_KEY_ID_PATTERN.test(keyId);
}

// ══ 开放 API Key 管理面（来源 /api/v1/platform/open-api-keys）══

export type OpenApiKeyStatus = 'active' | 'disabled' | 'expired' | 'revoked';
export type OpenApiReviewStatus = 'normal' | 'needs_review';
export type OpenApiPermissionLevel = 'call' | 'view';
export type OpenApiPermissionModel = 'legacy' | 'resource';
export type OpenApiResourceType = 'service' | 'knowledge_base' | 'service_kb';

export interface OpenApiServiceGrant {
  service_id: string;
  permission_level: OpenApiPermissionLevel;
}

export interface OpenApiKbGrant {
  service_id: string;
  knowledge_base_id: string;
  /** 1 = 允许写入；0 = 只读 */
  can_write: 0 | 1;
}

export interface OpenApiResourcePermission {
  resource_type: OpenApiResourceType;
  service_id: string | null;
  knowledge_base_id: string | null;
  /** 当前生效权限（按目录顺序稳定排序）；继承节点也返回推导结果 */
  permissions: string[];
  /** false = 沿用默认权限；true = 自定义 */
  custom: boolean;
}

export interface OpenApiResourcePermissionInput {
  resource_type: OpenApiResourceType;
  service_id: string | null;
  knowledge_base_id: string | null;
  permissions: string[];
  custom: boolean;
}

export interface OpenApiKeyQuota {
  /** 0 = 不限量 */
  limit: number;
  used: number;
  /** limit=0 时恒为 -1 */
  remaining: number;
}

export interface OpenApiKeyItem {
  id: string;
  name: string;
  note: string | null;
  key_prefix: string;
  space_id: string | null;
  service_permissions: OpenApiServiceGrant[];
  kb_grants: OpenApiKbGrant[];
  status: OpenApiKeyStatus;
  review_status: OpenApiReviewStatus;
  client_request_id: string | null;
  created_by: string | null;
  /** 创建人展示名（display_name 优先）；查无此人时为 null，回落到 created_by */
  created_by_name: string | null;
  created_at: string | null;
  expires_at: string | null;
  disabled_at: string | null;
  revoked_at: string | null;
  revoked_by: string | null;
  last_used_at: string | null;
  last_used_ip: string | null;
  can_manage?: boolean | null;
  /** 已授权的接口权限码（按目录顺序稳定排序；空数组表示显式无权限） */
  permissions: string[];
  /** 为 false 表示历史未初始化行，permissions 按兼容集合解析 */
  permissions_initialized: boolean;
  /** legacy=旧三字段语义；resource=每资源权限快照 */
  permission_model: OpenApiPermissionModel;
  /** 每资源有效权限视图（legacy 为读时展开，resource 为落库快照） */
  resource_permissions: OpenApiResourcePermission[];
}

export interface OpenApiKeyListResponse {
  items: OpenApiKeyItem[];
  total: number;
  quota?: OpenApiKeyQuota;
}

/** 两级配额快照：租户级 + 当前领域空间级（未传 space_id 时 space 为 null） */
export interface OpenApiKeyQuotaSummary {
  tenant: OpenApiKeyQuota;
  space: OpenApiKeyQuota | null;
}

export interface OpenApiKeyCreateResult extends OpenApiKeyItem {
  /** 仅创建/重建响应返回；幂等重放时为 null */
  plaintext: string | null;
  idempotent: boolean;
  quota?: OpenApiKeyQuota;
}

export interface OpenApiKeyCreateInput {
  name: string;
  note: string | null;
  space_id: string;
  /** legacy 模型必填；resource 模型不要传 */
  service_permissions?: OpenApiServiceGrant[];
  /** legacy 模型必填；resource 模型不要传 */
  kb_grants?: OpenApiKbGrant[];
  expires_at: string | null;
  client_request_id: string;
  /** 授权来源，仅进审计：manual=逐项手选，full=按空间全量展开 */
  grant_source?: 'manual' | 'full' | 'full_readonly' | 'full_with_write_confirm';
  /** 接口权限码（6 类 23 项）；创建时始终显式提交，含空数组 */
  permissions: string[];
  /** 每资源权限完整快照；显式提交即创建为 resource 模型 */
  resource_permissions?: OpenApiResourcePermissionInput[];
  confirm_high_risk?: boolean;
  confirm_write?: boolean;
}

export interface OpenApiKeyUpdateInput {
  name?: string;
  note?: string | null;
  service_permissions?: OpenApiServiceGrant[];
  kb_grants?: OpenApiKbGrant[];
  expires_at?: string | null;
  grant_source?: 'manual' | 'full' | 'full_readonly' | 'full_with_write_confirm';
  permissions?: string[];
  /** 每资源权限完整快照；显式提交才升级/保持 resource 模型，不修改请省略 */
  resource_permissions?: OpenApiResourcePermissionInput[];
  confirm_high_risk?: boolean;
  confirm_write?: boolean;
}

export interface OpenApiKeyRecreateInput {
  name?: string;
  expires_at?: string | null;
}

export interface OpenApiKeyReviewInput {
  decision: 'keep' | 'narrow';
  /** legacy 模型使用；resource 模型不要传 */
  service_permissions?: OpenApiServiceGrant[];
  /** legacy 模型使用；resource 模型不要传 */
  kb_grants?: OpenApiKbGrant[];
  permissions?: string[];
  /** resource 模型收窄必须提交的完整快照（只减不增） */
  resource_permissions?: OpenApiResourcePermissionInput[];
}

export interface AuthorizedKeySummary {
  mcp_key_count: number;
  open_api_key_count: number;
  total: number;
}

export async function createOpenApiKey(input: OpenApiKeyCreateInput): Promise<OpenApiKeyCreateResult> {
  return apiClient.post<OpenApiKeyCreateResult>('/platform/open-api-keys', input);
}

/** 列出 Key；space_id 由服务端与可见空间求交集收敛，不能扩大可见范围 */
export async function listOpenApiKeys(params?: {
  space_id?: string;
}): Promise<OpenApiKeyListResponse> {
  return apiClient.get<OpenApiKeyListResponse>('/platform/open-api-keys', {
    params: params?.space_id ? { space_id: params.space_id } : undefined,
  });
}

/** 创建前校验用：租户与领域空间两级配额快照（实时查询） */
export async function getOpenApiKeyQuota(
  spaceId?: string,
): Promise<OpenApiKeyQuotaSummary> {
  return apiClient.get<OpenApiKeyQuotaSummary>('/platform/open-api-keys/quota', {
    params: spaceId ? { space_id: spaceId } : undefined,
  });
}

export async function getOpenApiKey(keyId: string): Promise<OpenApiKeyItem> {
  return apiClient.get<OpenApiKeyItem>(`/platform/open-api-keys/${encodeURIComponent(keyId)}`);
}

export async function updateOpenApiKey(
  keyId: string,
  input: OpenApiKeyUpdateInput,
): Promise<OpenApiKeyItem> {
  return apiClient.put<OpenApiKeyItem>(`/platform/open-api-keys/${encodeURIComponent(keyId)}`, input);
}

export async function toggleOpenApiKey(keyId: string): Promise<OpenApiKeyItem> {
  return apiClient.post<OpenApiKeyItem>(`/platform/open-api-keys/${encodeURIComponent(keyId)}/toggle`);
}

export async function revokeOpenApiKey(keyId: string): Promise<{ status: string }> {
  return apiClient.post<{ status: string }>(`/platform/open-api-keys/${encodeURIComponent(keyId)}/revoke`);
}

export async function recreateOpenApiKey(
  keyId: string,
  body: OpenApiKeyRecreateInput = {},
): Promise<OpenApiKeyCreateResult> {
  return apiClient.post<OpenApiKeyCreateResult>(`/platform/open-api-keys/${encodeURIComponent(keyId)}/recreate`, body);
}

export async function reviewOpenApiKey(
  keyId: string,
  input: OpenApiKeyReviewInput,
): Promise<OpenApiKeyItem> {
  return apiClient.post<OpenApiKeyItem>(`/platform/open-api-keys/${encodeURIComponent(keyId)}/review`, input);
}

/** 领域服务已授权 Key 数量（MCP + 开放 API），两个权限码都要求 */
export async function getAuthorizedKeySummary(serviceId: string): Promise<AuthorizedKeySummary> {
  return apiClient.get<AuthorizedKeySummary>(
    `/platform/mcp-services/${encodeURIComponent(serviceId)}/authorized-key-summary`,
  );
}
