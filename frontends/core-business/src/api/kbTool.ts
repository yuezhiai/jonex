// 知识库工具（KB 级工具目录）接口：本库登记的可执行 API 工具。
// 凭据只写不读：保存时传 secret，读取只回 has_secret。
import type { KbTool, KbToolRunResult } from '@/types/domainKnowledge';
import { request, getData, postData } from './request';

interface BackendKbTool {
  id: string;
  knowledge_base_id: string;
  tool_name: string;
  name: string;
  description?: string | null;
  input_schema?: Record<string, any> | null;
  output_schema?: Record<string, any> | null;
  runtime?: Record<string, any> | null;
  runtime_brief?: { type: 'echo' | 'api'; method?: string; url?: string; auth_type?: string } | null;
  has_secret?: boolean;
  enabled: boolean;
  read_only?: boolean;
  kind?: string;
  capability?: Record<string, any> | null;
  last_test_status?: string | null;
  last_test_error_code?: string | null;
  last_test_at?: string | null;
  last_test_config_shape_hash?: string | null;
  run_state?: {
    runner_available: boolean; configured: boolean; reachable: boolean;
    enabled: boolean; resolved_for_kb: boolean | null;
  } | null;
  test_state?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}

interface BackendRunResult {
  status: KbToolRunResult['status'];
  ok: boolean;
  http_status?: number | null;
  output?: unknown;
  output_truncated?: boolean;
  error?: string | null;
  message?: string | null;
  stdout?: string;
  missing_inputs?: string[];
  duration_ms?: number;
}

function mapTool(t: BackendKbTool): KbTool {
  return {
    id: t.id,
    knowledgeBaseId: t.knowledge_base_id,
    toolName: t.tool_name,
    name: t.name,
    description: t.description || '',
    inputSchema: t.input_schema || {},
    outputSchema: t.output_schema || {},
    runtime: t.runtime ?? null,
    runtimeBrief: t.runtime_brief
      ? {
          type: t.runtime_brief.type,
          method: t.runtime_brief.method,
          url: t.runtime_brief.url,
          authType: t.runtime_brief.auth_type,
        }
      : null,
    hasSecret: !!t.has_secret,
    enabled: !!t.enabled,
    readOnly: t.read_only === true,
    kind: t.kind || 'http',
    capability: t.capability || {},
    lastTestStatus: t.last_test_status || '',
    lastTestErrorCode: t.last_test_error_code || '',
    lastTestAt: t.last_test_at ?? null,
    runState: t.run_state ?? undefined,
    testState: t.test_state || '',
    lastTestConfigShapeHash: t.last_test_config_shape_hash || '',
    createdAt: t.created_at ?? null,
    updatedAt: t.updated_at ?? null,
  };
}

const BASE = '/knowledge-base/ontology/kb-tools';

export interface KbToolAiDraft {
  toolName: string;
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
  outputSchema: Record<string, unknown>;
  runtime: Record<string, any> | null;
  readOnlySuggestion: { value: boolean; reason: string } | null;
  assumptions: string[];
  unsupported: string[];
}

export interface KbToolAiProposal {
  assistSessionId: string;
  status: 'ready' | 'invalid' | 'disabled' | 'failed';
  draft: KbToolAiDraft | null;
  warnings: string[];
  error: string | null;
}

interface BackendKbToolAiDraft {
  tool_name?: string;
  name?: string;
  description?: string;
  input_schema?: Record<string, unknown>;
  output_schema?: Record<string, unknown>;
  runtime?: Record<string, any> | null;
  read_only_suggestion?: { value?: boolean; reason?: string } | null;
  assumptions?: string[];
  unsupported?: string[];
}

interface BackendKbToolAiProposal {
  assist_session_id?: string;
  status?: KbToolAiProposal['status'];
  draft?: BackendKbToolAiDraft | null;
  warnings?: string[];
  error?: string | null;
}

/** AI 生成知识库工具草稿；只返回建议，不写库、不联网。 */
export async function proposeKbToolDraft(kbId: string, text: string): Promise<KbToolAiProposal> {
  const res = await postData<BackendKbToolAiProposal>(
    '/knowledge-base/ontology/kb-tools/ai-draft',
    { knowledge_base_id: kbId, text },
    { timeout: 60000 },
  );
  const draft = res.draft
    ? {
        toolName: res.draft.tool_name || '',
        name: res.draft.name || '',
        description: res.draft.description || '',
        inputSchema: res.draft.input_schema || {},
        outputSchema: res.draft.output_schema || {},
        runtime: res.draft.runtime ?? null,
        readOnlySuggestion: res.draft.read_only_suggestion
          ? {
              value: res.draft.read_only_suggestion.value === true,
              reason: res.draft.read_only_suggestion.reason || '',
            }
          : null,
        assumptions: res.draft.assumptions || [],
        unsupported: res.draft.unsupported || [],
      }
    : null;
  return {
    assistSessionId: res.assist_session_id || '',
    status: res.status || 'failed',
    draft,
    warnings: res.warnings || [],
    error: res.error ?? null,
  };
}

export async function listKbTools(kbId: string, keyword?: string): Promise<{ items: KbTool[]; total: number }> {
  const res = await getData<{ items: BackendKbTool[]; total: number }>(
    request.get(BASE, { params: { knowledge_base_id: kbId, page: 1, page_size: 200, keyword: keyword || undefined } }),
  );
  return { items: (res.items || []).map(mapTool), total: res.total ?? 0 };
}

/** 新建 / 编辑共用的提交体（snake_case，与后端一致） */
export interface SaveKbToolPayload {
  tool_name?: string;
  name?: string;
  description?: string | null;
  input_schema?: Record<string, unknown>;
  output_schema?: Record<string, unknown>;
  runtime?: Record<string, unknown> | null;
  secret?: string;
  clear_secret?: boolean;
  enabled?: boolean;
  /** 只读声明（显式勾选，默认 false = 写操作） */
  read_only?: boolean;
  /** 统一工具注册表：类型与能力配置 */
  kind?: string;
  capability?: Record<string, unknown>;
}

export async function createKbTool(kbId: string, payload: SaveKbToolPayload): Promise<KbTool> {
  const res = await postData<BackendKbTool>(BASE, { ...payload, knowledge_base_id: kbId });
  return mapTool(res);
}

export async function updateKbTool(toolId: string, payload: SaveKbToolPayload): Promise<KbTool> {
  const res = await getData<BackendKbTool>(request.patch(`${BASE}/${toolId}`, payload));
  return mapTool(res);
}

export async function deleteKbTool(toolId: string): Promise<void> {
  await getData(request.delete(`${BASE}/${toolId}`));
}

export async function testKbTool(toolId: string, args: Record<string, unknown>): Promise<KbToolRunResult> {
  const res = await postData<BackendRunResult>(`${BASE}/${toolId}/test`, { arguments: args });
  return {
    status: res.status,
    ok: !!res.ok,
    httpStatus: res.http_status ?? null,
    output: res.output,
    outputTruncated: !!res.output_truncated,
    error: res.error ?? null,
    message: res.message ?? null,
    stdout: res.stdout || undefined,
    missingInputs: res.missing_inputs || [],
    durationMs: res.duration_ms,
  };
}
