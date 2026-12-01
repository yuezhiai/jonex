import apiClient from './request';

// ══ 开放 API Key 管理面（来源 /api/v1/platform/open-api-keys）══

export type OpenApiKeyStatus = 'active' | 'disabled' | 'expired' | 'revoked';
export type OpenApiReviewStatus = 'normal' | 'needs_review';
export type OpenApiPermissionLevel = 'call' | 'view';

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
  created_at: string | null;
  expires_at: string | null;
  disabled_at: string | null;
  revoked_at: string | null;
  revoked_by: string | null;
  last_used_at: string | null;
  last_used_ip: string | null;
  can_manage?: boolean | null;
}

export interface OpenApiKeyListResponse {
  items: OpenApiKeyItem[];
  total: number;
  quota?: OpenApiKeyQuota;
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
  service_permissions: OpenApiServiceGrant[];
  kb_grants: OpenApiKbGrant[];
  expires_at: string | null;
  client_request_id: string;
}

export interface OpenApiKeyUpdateInput {
  name?: string;
  note?: string | null;
  service_permissions?: OpenApiServiceGrant[];
  kb_grants?: OpenApiKbGrant[];
  expires_at?: string | null;
}

export interface OpenApiKeyRecreateInput {
  name?: string;
  expires_at?: string | null;
}

export interface OpenApiKeyReviewInput {
  decision: 'keep' | 'narrow';
  service_permissions?: OpenApiServiceGrant[];
  kb_grants?: OpenApiKbGrant[];
}

export interface AuthorizedKeySummary {
  mcp_key_count: number;
  open_api_key_count: number;
  total: number;
}

export async function createOpenApiKey(input: OpenApiKeyCreateInput): Promise<OpenApiKeyCreateResult> {
  return apiClient.post<OpenApiKeyCreateResult>('/platform/open-api-keys', input);
}

export async function listOpenApiKeys(): Promise<OpenApiKeyListResponse> {
  return apiClient.get<OpenApiKeyListResponse>('/platform/open-api-keys');
}

export async function getOpenApiKey(keyId: string): Promise<OpenApiKeyItem> {
  return apiClient.get<OpenApiKeyItem>(`/platform/open-api-keys/${keyId}`);
}

export async function updateOpenApiKey(
  keyId: string,
  input: OpenApiKeyUpdateInput,
): Promise<OpenApiKeyItem> {
  return apiClient.put<OpenApiKeyItem>(`/platform/open-api-keys/${keyId}`, input);
}

export async function toggleOpenApiKey(keyId: string): Promise<OpenApiKeyItem> {
  return apiClient.post<OpenApiKeyItem>(`/platform/open-api-keys/${keyId}/toggle`);
}

export async function revokeOpenApiKey(keyId: string): Promise<{ status: string }> {
  return apiClient.post<{ status: string }>(`/platform/open-api-keys/${keyId}/revoke`);
}

export async function recreateOpenApiKey(
  keyId: string,
  body: OpenApiKeyRecreateInput = {},
): Promise<OpenApiKeyCreateResult> {
  return apiClient.post<OpenApiKeyCreateResult>(`/platform/open-api-keys/${keyId}/recreate`, body);
}

export async function reviewOpenApiKey(
  keyId: string,
  input: OpenApiKeyReviewInput,
): Promise<OpenApiKeyItem> {
  return apiClient.post<OpenApiKeyItem>(`/platform/open-api-keys/${keyId}/review`, input);
}

/** 领域服务已授权 Key 数量（MCP + 开放 API），两个权限码都要求 */
export async function getAuthorizedKeySummary(serviceId: string): Promise<AuthorizedKeySummary> {
  return apiClient.get<AuthorizedKeySummary>(
    `/platform/mcp-services/${serviceId}/authorized-key-summary`,
  );
}
