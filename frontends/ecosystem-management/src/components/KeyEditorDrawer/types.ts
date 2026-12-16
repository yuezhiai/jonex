export type ServicePermissionLevel = 'view' | 'call';

export interface KeyEditorSpace {
  id: string;
  name: string;
}

export interface KeyEditorService {
  id: string;
  name: string;
  space_id: string;
  /** MCP Tool 名称；只有 MCP 服务有值时表格才展示该列 */
  tool?: string | null;
  /** 服务关联知识库：知识库授权选项只能落在已选服务的关联库内 */
  kb_ids?: string[];
}

export interface KeyEditorKnowledgeBase {
  id: string;
  name: string;
  space_id: string;
}

export interface KeyEditorServicePermission {
  service_id: string;
  permission_level: ServicePermissionLevel;
}

/** 表单提交值：调用方负责映射成各自的接口载荷 */
export interface KeyEditorSubmitValue {
  name: string;
  note: string;
  space_id: string;
  expires_at: string | null;
  service_permissions: KeyEditorServicePermission[];
  /** 空数组 = 全部关联知识库 */
  allowed_kb_ids: string[];
  /** 空数组 = 未开启写入 */
  write_kb_ids: string[];
}

export interface KeyEditorInitialValue {
  name?: string;
  note?: string;
  space_id?: string | null;
  expires_at?: string | null;
  service_permissions?: KeyEditorServicePermission[];
  allowed_kb_ids?: string[];
  write_kb_ids?: string[];
}
