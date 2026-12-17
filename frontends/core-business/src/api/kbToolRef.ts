// 知识库引用平台/租户工具（kb_tool_refs）：引用后本库才能在绑定、抽取、审查缺口补抽里用到它。
// 引用不带凭据（凭据始终在 business_domain 工具自己那里）。
import type { KbToolRef } from '@/types/domainKnowledge';
import { request, getData, postData } from './request';

interface BackendKbToolRef {
  id: string;
  knowledge_base_id: string;
  tool_provider: string;
  tool_id: string;
  params_override?: Record<string, unknown> | null;
  enabled: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

const BASE = '/knowledge-base/ontology/kb-tool-refs';

function mapRef(r: BackendKbToolRef): KbToolRef {
  return {
    id: r.id,
    knowledgeBaseId: r.knowledge_base_id,
    toolProvider: r.tool_provider || 'business_domain',
    toolId: r.tool_id,
    paramsOverride: r.params_override || {},
    enabled: !!r.enabled,
    createdAt: r.created_at ?? null,
    updatedAt: r.updated_at ?? null,
  };
}

export async function listKbToolRefs(kbId: string): Promise<KbToolRef[]> {
  const res = await getData<{ items: BackendKbToolRef[]; total: number }>(
    request.get(BASE, { params: { knowledge_base_id: kbId } }),
  );
  return (res.items || []).map(mapRef);
}

export async function createKbToolRef(
  kbId: string,
  toolId: string,
  paramsOverride?: Record<string, unknown>,
): Promise<KbToolRef> {
  const res = await postData<BackendKbToolRef>(BASE, {
    knowledge_base_id: kbId,
    tool_provider: 'business_domain',
    tool_id: toolId,
    ...(paramsOverride ? { params_override: paramsOverride } : {}),
  });
  return mapRef(res);
}

export async function updateKbToolRef(
  refId: string,
  kbId: string,
  payload: { enabled?: boolean; params_override?: Record<string, unknown> },
): Promise<KbToolRef> {
  const res = await getData<BackendKbToolRef>(
    request.patch(BASE + '/' + refId, { knowledge_base_id: kbId, ...payload }),
  );
  return mapRef(res);
}

export async function deleteKbToolRef(refId: string, kbId: string): Promise<void> {
  await getData(request.delete(BASE + '/' + refId, { params: { knowledge_base_id: kbId } }));
}
