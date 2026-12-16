import apiClient from './request';

// ══ 领域空间 / 知识库列表类型（来源 /api/v1/knowledge-base/*）══

/** 领域空间简要信息（listSpaces 返回项） */
export interface SpaceItem {
  id: string;
  name: string;
  description?: string | null;
}

/** 知识库简要信息（listKnowledgeBases 返回项） */
export interface KnowledgeBaseBrief {
  id: string;
  name: string;
  space_id?: string | null;
}

/** 知识库目录简要信息（listKbFolders 返回项，来源 knowledge_base.folders） */
export interface KbFolderItem {
  id: string;
  name: string;
  knowledge_base_id: string;
  is_preset?: boolean;
}

// ══ 接口方法（apiClient.get<T> 已解包，返回 data）══

/** 获取当前租户下全部领域空间列表（limit 100 取满） */
export async function listSpaces(): Promise<SpaceItem[]> {
  const data = await apiClient.get<{ items: SpaceItem[]; total: number }>('/knowledge-base/spaces', {
    params: { offset: 0, limit: 100 },
  });
  return data?.items ?? [];
}

/** 知识库分页上限（后端 limit 最大 100） */
const KB_PAGE_SIZE = 100;

/**
 * 获取知识库列表，可按领域空间过滤；spaceId 为空返回全量。
 * 按 total 翻页取全：全量授权要把空间内所有库展开成明细，只取前 100 条会漏授权。
 */
export async function listKnowledgeBases(spaceId?: string): Promise<KnowledgeBaseBrief[]> {
  const items: KnowledgeBaseBrief[] = [];
  let offset = 0;
  for (;;) {
    const data = await apiClient.get<{ items: KnowledgeBaseBrief[]; total: number }>(
      '/knowledge-base/knowledge-info',
      { params: { space_id: spaceId || undefined, offset, limit: KB_PAGE_SIZE } },
    );
    const page = data?.items ?? [];
    items.push(...page);
    // 空页兜底：total 与实际条数不一致时也不能死循环
    if (page.length === 0 || items.length >= (data?.total ?? items.length)) break;
    offset += page.length;
  }
  return items;
}

/** 获取指定知识库下所有目录（平铺 folder_id 列表，无 parent_id） */
export async function listKbFolders(kbId: string): Promise<KbFolderItem[]> {
  const data = await apiClient.get<{ items: KbFolderItem[]; total: number }>('/knowledge-base/folders', {
    params: { knowledge_base_id: kbId },
  });
  return data?.items ?? [];
}
