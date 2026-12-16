import apiClient from './request';
import type { ApiAccessInfo } from './mcpServices';

// ══ 开放 API 服务目录（来源 /api/v1/platform/open-api-catalog）══
// 专用目录接口，权限为 openapi:key:view/manage/grant，不依赖 MCP 或知识库目录权限。

/** 知识库 ID 与名称的权威配对 */
export interface OpenApiCatalogKb {
  id: string;
  name: string;
}

/** 可授权的领域空间 */
export interface OpenApiCatalogSpace {
  id: string;
  name: string;
}

export interface OpenApiCatalogItem {
  id: string;
  name: string;
  space_id: string;
  space_name: string;
  /** 服务本体是否启用（1=启用，0=停用） */
  enabled: number;
  /** 服务本体状态（active / inactive），开放 API 可调用判据之一 */
  service_status: string;
  /** 可授权判据：service_status === 'active' && enabled !== 0 */
  selectable: boolean;
  /** 关联知识库权威配对，缺失视为目录契约异常 */
  kbs: OpenApiCatalogKb[];
  /** 开放 API 接入描述（含 5 条端点与 base_url） */
  access?: ApiAccessInfo | null;
}

export interface OpenApiCatalogResponse {
  space_id: string;
  /** 对外公开 origin，未配置时为 null */
  base_url?: string | null;
  spaces: OpenApiCatalogSpace[];
  items: OpenApiCatalogItem[];
  total: number;
}

/** 获取指定领域空间下可被开放 API Key 授权的服务与知识库目录 */
export async function getOpenApiCatalog(spaceId: string): Promise<OpenApiCatalogResponse> {
  return apiClient.get<OpenApiCatalogResponse>('/platform/open-api-catalog', {
    params: { space_id: spaceId },
  });
}
