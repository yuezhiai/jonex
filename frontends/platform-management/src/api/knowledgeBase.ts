import apiClient from './request';

/**
 * 知识库空间列表。任务中心的「知识库」筛选项用它拉选项。
 *
 * 与 core-business 的 `getDomainKnowledgeSpaces` 是同一个接口，但**不能跨子应用 import** ——
 * 子应用之间各自独立，共享代码只走 `@jonex/shell-sdk` 与 `@jonex/platform-theme`。
 */

export interface KnowledgeBaseSpace {
  id: string;
  name: string;
}

/**
 * 拉全部知识库空间。`limit: 100` 与 core-business 同口径：该接口不回总数、不做真分页，
 * 下拉一次拉满即可。
 *
 * 不吞异常 —— 调用方要把「拉不到」和「拉到了空」分开处理（前者下拉退化成只有「全部」）。
 */
export async function listKnowledgeBaseSpaces(): Promise<KnowledgeBaseSpace[]> {
  const res = await apiClient.get<{ items: KnowledgeBaseSpace[] }>('/knowledge-base/spaces', {
    params: { limit: 100 },
  });
  return res.items ?? [];
}

/** 「执行任务」弹窗里知识库变量的候选项。 */
export interface KnowledgeBaseOption {
  id: string;
  name: string;
  status?: string;
}

/**
 * 拉某个空间下的知识库列表（执行弹窗的知识库下拉）。
 *
 * 执行会把上传的文件落进这个库，所以只列**该定义所在空间**的库；后端不真分页，
 * 一次拉满即可。不吞异常：拉不到要让调用方把下拉显示成错误而不是空。
 */
export async function listKnowledgeBases(spaceId: string): Promise<KnowledgeBaseOption[]> {
  const res = await apiClient.get<{ items: KnowledgeBaseOption[] }>('/knowledge-base/knowledge-info', {
    params: { space_id: spaceId, offset: 0, limit: 100 },
  });
  return res.items ?? [];
}
