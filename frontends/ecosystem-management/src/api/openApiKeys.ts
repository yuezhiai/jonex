import apiClient from './request';

/** 开放 API Key ID 白名单：32 位小写 hex，与后端 fullmatch 校验同口径 */
export const OPEN_API_KEY_ID_PATTERN = /^[0-9a-f]{32}$/;

export function isValidOpenApiKeyId(keyId: string): boolean {
  return OPEN_API_KEY_ID_PATTERN.test(keyId);
}

// ══ 开放 API Key 管理面（来源 /api/v1/platform/open-api-keys）══

export type OpenApiKeyStatus = 'active' | 'disabled' | 'expired' | 'revoked';
export type OpenApiReviewStatus = 'normal' | 'needs_review';
export type OpenApiResourceType = 'service' | 'knowledge_base';

export interface OpenApiResourcePermission {
  resource_type: OpenApiResourceType;
  /** service 节点带 service_id；knowledge_base 节点带 knowledge_base_id，两者互斥 */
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
  /** 每资源有效权限视图（落库快照） */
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
  expires_at: string | null;
  client_request_id: string;
  /** 授权来源，仅进审计：manual=逐项手选，full=按空间全量展开 */
  grant_source?: 'manual' | 'full' | 'full_readonly' | 'full_with_write_confirm';
  /** 接口权限码；创建时始终显式提交，含空数组 */
  permissions: string[];
  /** 每资源权限完整快照；创建时必须显式提交 */
  resource_permissions: OpenApiResourcePermissionInput[];
  confirm_high_risk?: boolean;
  confirm_write?: boolean;
}

export interface OpenApiKeyUpdateInput {
  name?: string;
  note?: string | null;
  expires_at?: string | null;
  grant_source?: 'manual' | 'full' | 'full_readonly' | 'full_with_write_confirm';
  permissions?: string[];
  /** 每资源权限完整快照；不修改请省略 */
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
  permissions?: string[];
  /** 收窄时必须提交的完整资源权限快照（只减不增） */
  resource_permissions?: OpenApiResourcePermissionInput[];
}

// ══ 租户级超管 API Key（来源 /api/v1/platform/open-api-keys/tenant-super）══

export type TenantSuperKeyStatus = 'active' | 'disabled' | 'expired' | 'revoked';

/** 停用原因：manual=管理员手动停用；no_tenant_admin=租户无可用租户管理员被系统自动停用 */
export type TenantSuperKeyDisabledReason = 'manual' | 'no_tenant_admin';

export interface TenantSuperKeyWarning {
  code: string;
  message: string;
}

export interface TenantSuperKeyItem {
  id: string;
  key_kind: 'tenant_super_admin' | string;
  name: string;
  note: string | null;
  key_prefix: string;
  status: TenantSuperKeyStatus;
  purpose: string | null;
  owner: string | null;
  created_by: string;
  created_at: string;
  updated_at: string | null;
  expires_at: string | null;
  disabled_at: string | null;
  disabled_reason: TenantSuperKeyDisabledReason | null;
  revoked_at: string | null;
  revoked_by: string | null;
  last_used_at: string | null;
  secret_version: number;
  retiring_until: string | null;
  can_manage: boolean;
  warnings: TenantSuperKeyWarning[];
}

export interface TenantSuperKeyGetResponse {
  key: TenantSuperKeyItem | null;
}

export interface TenantSuperKeyCreateInput {
  name?: string;
  note?: string | null;
  expires_at?: string | null;
  confirm_never_expire?: boolean;
  purpose?: string;
  owner?: string;
}

export type TenantSuperKeyUpdateInput = TenantSuperKeyCreateInput;

export interface TenantSuperKeyCreateResponse {
  key: TenantSuperKeyItem;
  /** 仅创建成功时一次性返回 */
  secret: string;
}

export interface TenantSuperKeyResetResponse {
  key: TenantSuperKeyItem;
  /** 仅重置成功时一次性返回 */
  secret: string;
  retiring_until: string | null;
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

// ══ 租户级超管 API Key（所有领域空间共用同一张）══

const TENANT_SUPER_KEY_BASE = '/platform/open-api-keys/tenant-super';

export async function getTenantSuperAdminKey(): Promise<TenantSuperKeyGetResponse> {
  return apiClient.get<TenantSuperKeyGetResponse>(TENANT_SUPER_KEY_BASE);
}

function stepUpConfig(stepUpToken?: string | null) {
  return stepUpToken ? { headers: { 'X-Step-Up-Token': stepUpToken } } : undefined;
}

/** 高危操作重新认证：校验当前账号密码并换取短期步进凭证。 */
export async function requestStepUp(password: string): Promise<string> {
  const result = await apiClient.post<{ step_up_token: string; expires_in: number }>(
    '/auth/step-up',
    { password },
  );
  return result.step_up_token;
}

export async function createTenantSuperAdminKey(
  input: TenantSuperKeyCreateInput,
  stepUpToken?: string | null,
): Promise<TenantSuperKeyCreateResponse> {
  return apiClient.post<TenantSuperKeyCreateResponse>(
    TENANT_SUPER_KEY_BASE,
    input,
    stepUpConfig(stepUpToken),
  );
}

export async function updateTenantSuperAdminKey(
  input: TenantSuperKeyUpdateInput,
  stepUpToken?: string | null,
): Promise<TenantSuperKeyItem> {
  return apiClient.put<TenantSuperKeyItem>(
    TENANT_SUPER_KEY_BASE,
    input,
    stepUpConfig(stepUpToken),
  );
}

export async function resetTenantSuperAdminKey(
  immediate = false,
  stepUpToken?: string | null,
): Promise<TenantSuperKeyResetResponse> {
  return apiClient.post<TenantSuperKeyResetResponse>(
    `${TENANT_SUPER_KEY_BASE}/reset`,
    { immediate },
    stepUpConfig(stepUpToken),
  );
}

export async function toggleTenantSuperAdminKey(
  enabled: boolean,
  stepUpToken?: string | null,
): Promise<TenantSuperKeyItem> {
  return apiClient.post<TenantSuperKeyItem>(
    `${TENANT_SUPER_KEY_BASE}/toggle`,
    { enabled },
    stepUpConfig(stepUpToken),
  );
}

export async function revokeTenantSuperAdminKey(
  stepUpToken?: string | null,
): Promise<TenantSuperKeyItem> {
  return apiClient.post<TenantSuperKeyItem>(
    `${TENANT_SUPER_KEY_BASE}/revoke`,
    {},
    stepUpConfig(stepUpToken),
  );
}

/** 领域服务已授权 Key 数量（MCP + 开放 API），两个权限码都要求 */
export async function getAuthorizedKeySummary(serviceId: string): Promise<AuthorizedKeySummary> {
  return apiClient.get<AuthorizedKeySummary>(
    `/platform/mcp-services/${encodeURIComponent(serviceId)}/authorized-key-summary`,
  );
}
