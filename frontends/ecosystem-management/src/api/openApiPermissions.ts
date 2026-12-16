import apiClient from './request';

// ══ 开放 API 接口权限目录（来源 /api/v1/platform/open-api-permissions/catalog）══

export interface OpenApiPermissionItem {
  code: string;
  /** 按当前请求语言本地化的展示名 */
  name: string;
  names: Record<string, string>;
  name_key: string;
  category_code: string;
  order: number;
  /** 关联的运行时动作名（兼容字段，等价 runtime_actions） */
  actions: string[];
  /** 兼容字段，恒为 true；判断可授予请用 implemented / grantable */
  selectable: boolean;
  /** 权限适用资源范围：service / knowledge_base / service_kb / space / data_source / ontology / task */
  resource_scopes: string[];
  /** 风险等级：用于风险提示与确认弹窗 */
  risk_level: 'normal' | 'high';
  /** 管理面确认分类标记（唯一事实源）：high_risk / write / destructive */
  confirmation_flags?: Array<'high_risk' | 'write' | 'destructive'>;
  /** 是否已有运行时可执行动作；false 置灰且不参与勾选 */
  implemented: boolean;
  /** 当前是否可授予（等于 implemented） */
  grantable: boolean;
  /** 运行时动作名数组，与 actions 一致 */
  runtime_actions: string[];
}

export interface OpenApiPermissionCategory {
  code: string;
  name: string;
  names: Record<string, string>;
  order: number;
  count: number;
  items: OpenApiPermissionItem[];
}

export interface OpenApiPermissionCatalogResponse {
  total: number;
  locale: string;
  categories: OpenApiPermissionCategory[];
}

/** 获取 6 类 23 项接口权限目录（含本地化展示名与关联动作） */
export async function getOpenApiPermissionCatalog(): Promise<OpenApiPermissionCatalogResponse> {
  return apiClient.get<OpenApiPermissionCatalogResponse>(
    '/platform/open-api-permissions/catalog',
  );
}
