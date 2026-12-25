import apiClient from './request';

// ══ 开放 API 接入文档（来源 /api/v1/platform/open-api-docs）══

export interface OpenApiDocSchema {
  type?: string | string[];
  description?: string;
  required?: string[];
  properties?: Record<string, OpenApiDocSchema>;
  items?: OpenApiDocSchema;
  nullable?: boolean;
  default?: unknown;
  example?: unknown;
  [key: string]: unknown;
}

export interface OpenApiDocParameter {
  name: string;
  in: string;
  type: string;
  required: boolean;
  default?: unknown;
  minimum?: number | null;
  maximum?: number | null;
  max_length?: number | null;
  clamp?: boolean;
  clamp_behavior?: string | null;
  description?: string;
  example?: unknown;
}

export interface OpenApiDocRequestMode {
  schema?: OpenApiDocSchema | null;
  example?: unknown;
}

export interface OpenApiDocRequestBody {
  content_types?: string[];
  schema?: OpenApiDocSchema | null;
  example?: unknown;
  modes?: Record<string, OpenApiDocRequestMode>;
}

export interface OpenApiDocResponse {
  status: string;
  description?: string;
  schema?: OpenApiDocSchema | null;
}

export interface OpenApiDocResourceAuthorization {
  service_scope?: string;
  kb_scope?: string;
  summary?: string;
  checks?: string[];
}

export interface OpenApiDocEndpoint {
  action: string;
  method: string;
  path: string;
  full_path: string;
  group: string;
  group_name: string;
  title: string;
  summary?: string;
  description?: string;
  permission_code?: string | null;
  /** 按 operation 分支覆盖的接口权限码（如 create 走空间级创建权限） */
  operation_permission_codes?: Record<string, string> | null;
  resource_authorization?: OpenApiDocResourceAuthorization | null;
  parameters: OpenApiDocParameter[];
  request_body?: OpenApiDocRequestBody | null;
  responses: OpenApiDocResponse[];
  notes?: string[];
  examples?: {
    request?: Record<string, unknown>;
    response?: unknown;
  } | null;
}

export interface OpenApiDocAuth {
  scheme?: string;
  header_name?: string;
  header_template?: string;
  key_prefix?: string;
  key_format?: string;
  key_source?: string;
  description?: string;
  tenant_resolution?: string;
  client_tenant_header_ignored?: boolean;
  required_headers?: string[];
  optional_headers?: string[];
  on_invalid?: string;
  scope?: string;
  notes?: string[];
}

export interface OpenApiDocResponseFormat {
  success?: string;
  error?: string;
  error_envelope?: {
    schema?: unknown;
    example?: unknown;
    request_id?: string;
  };
  request_id?: {
    optional_in_error_body?: boolean;
    header?: string;
    description?: string;
  };
  headers?: Record<
    string,
    { description?: string; schema?: unknown; example?: unknown }
  >;
  notes?: string[];
}

export interface OpenApiDocErrorCode {
  code: string;
  http_status: number;
  category: string;
  retryable: boolean;
  description: string;
  message: string;
}

export interface OpenApiDocsResponse {
  version: string;
  updated_at: string;
  locale: string;
  base_url: string | null;
  prefix: string;
  auth: OpenApiDocAuth;
  response_format: OpenApiDocResponseFormat;
  endpoints: OpenApiDocEndpoint[];
  error_codes: OpenApiDocErrorCode[];
}

/** 获取开放 API 接入文档元数据（端点、参数、响应、错误码，按当前语言本地化） */
export async function getOpenApiDocs(): Promise<OpenApiDocsResponse> {
  return apiClient.get<OpenApiDocsResponse>('/platform/open-api-docs');
}
