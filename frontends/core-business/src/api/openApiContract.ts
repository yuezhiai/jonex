/**
 * 开放 API（`/open/v1`）对外路径契约。
 *
 * 与后端 `jonex_core/common/open_api_contract.py` 同源；前端只在这一处集中
 * 维护路径模板，不散落到组件里硬编码。
 *
 * 「服务配置 → API 接入」页签里的端点表是接口目录：展示时把 `{service_id}`
 * 替换为当前服务真实 ID，并用页面 origin 补成完整地址，便于直接复制调用。
 * 该页签只有在 `mcp:service:view` 通过后才渲染，无权限时不会拼地址兜底。
 */
export const OPEN_API_PREFIX = '/open/v1';

export const OPEN_API_AUTH_HEADER_TEMPLATE = 'Authorization: Bearer yxa_...';

export interface OpenApiEndpointContract {
  /** 稳定标识，用于取说明文案 */
  key: string;
  method: 'GET' | 'POST';
  /** 路径模板（`{service_id}` / `{operation_id}` 为占位符） */
  path: string;
}

export const OPEN_API_ENDPOINTS: OpenApiEndpointContract[] = [
  { key: 'search', method: 'POST', path: '/services/{service_id}/search' },
  { key: 'submitDocument', method: 'POST', path: '/services/{service_id}/documents' },
  { key: 'requestUploadUrl', method: 'POST', path: '/services/{service_id}/documents/upload-url' },
  { key: 'getOperation', method: 'GET', path: '/operations/{operation_id}' },
  { key: 'listKnowledgeBases', method: 'GET', path: '/services/{service_id}/knowledge-bases' },
];

/** 补全对外路径前缀；已带前缀的路径不重复拼接 */
export function withOpenApiPrefix(path: string): string {
  return path.startsWith(OPEN_API_PREFIX) ? path : `${OPEN_API_PREFIX}${path}`;
}

/** 用真实 service_id 替换路径模板里的 `{service_id}`；缺失时保留占位符 */
export function resolveOpenApiPath(path: string, serviceId?: string | null): string {
  if (!serviceId) return path;
  return path.split('{service_id}').join(serviceId);
}

/**
 * 把相对路径补成可直接调用的完整地址。
 *
 * 开放 API 与前端同源（同一网关域名下的 `/open/v1`），默认用当前页面 origin
 * 补全；已是绝对地址则原样返回，非浏览器环境返回相对路径。
 */
export function toAbsoluteOpenApiUrl(path: string, origin?: string): string {
  if (/^https?:\/\//i.test(path)) return path;
  const prefixed = withOpenApiPrefix(path);
  const base = origin ?? (typeof window !== 'undefined' ? (window.location?.origin ?? '') : '');
  if (!base) return prefixed;
  return `${base}${prefixed.startsWith('/') ? '' : '/'}${prefixed}`;
}

/** 端点表展示/复制用：替换真实 service_id 并补全 origin */
export function buildOpenApiUrl(
  path: string,
  serviceId?: string | null,
  origin?: string,
): string {
  return toAbsoluteOpenApiUrl(resolveOpenApiPath(path, serviceId), origin);
}
