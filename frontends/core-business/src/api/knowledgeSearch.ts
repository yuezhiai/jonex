import { consumeWikiSearchStream } from './wikiSearchStream';
import { readAccessToken } from '@jonex/shell-sdk';
import { getLangHeader } from '@jonex/shared-lib';
import { request, getData } from './request';
import { getDomainKnowledgeSpaces, getDomainKnowledgeList } from './domainKnowledge';
import type { DomainServiceItem } from '../types/domainService';
import type { KnowledgeBaseType } from '../types/domainKnowledge';
import {
  listMockKnowledgeSearchHistory,
  saveMockKnowledgeSearchHistory,
  deleteMockKnowledgeSearchHistory,
  clearMockKnowledgeSearchHistory,
} from '../mocks/knowledgeSearchHistoryStore';
import type {
  KnowledgeReference,
  KnowledgeSearchDomain,
  KnowledgeSearchHistoryItem,
  ReasoningTrace,
  KnowledgeSearchMode,
  KnowledgeSearchOverview,
  KnowledgeSearchStrictConfig,
  KnowledgeSearchStreamHandlers,
  KnowledgeSearchStreamMeta,
  KnowledgeSearchStreamParams,
  SaveKnowledgeSearchHistoryPayload,
  SearchFeedbackType,
  CancelSearchFeedbackParams,
  SubmitSearchFeedbackParams,
  SubmitSearchFeedbackResponse,
  SubmitAnswerFeedbackParams,
  SubmitAnswerFeedbackResponse,
  AnswerFeedbackEchoResponse,
  AnswerFeedbackListResponse,
  AnswerFeedbackStats,
  ImageQueryResult,
  PendingActionView,
  ActionExecutionRecord,
  ToolCallResult,
  DataBlock,
  DataReference,
  DataLineageBlock,
} from '../types/knowledgeSearch';

/**
 * 裸 `fetch` 的公共请求头（Authorization + X-Lang）。
 *
 * 本文件的检索/反馈请求都手写 `fetch`（SSE 流式、keepalive 取消），**不经过
 * axios 拦截器**，所以 `X-Lang` 必须显式带上 —— 否则后端按 `DEFAULT_LOCALE`
 * (en-US) 出文案，中英文界面都会错位。
 */
function fetchHeaders(token: string | null | undefined): Record<string, string> {
  return {
    ...(token ? { Authorization: `Bearer ${token}` } : {}),
    'X-Lang': getLangHeader(),
  };
}

type NormalizedSearchParams = {
  query: string;
  mode: KnowledgeSearchMode;
  topK: number;
  domainId: string;
  serviceId?: string;
  domainSpaceId?: string;
  kbIds: string[];
  kbTypes: KnowledgeBaseType[];
  strictConfig?: KnowledgeSearchStrictConfig;
};

interface RawKnowledgeSearchHistoryItem {
  id: string;
  query: string;
  searched_at?: string;
  searchedAt?: string;
  result_count?: number;
  resultCount?: number;
  domain?: string;
  domain_id?: string;
  domainId?: string;
  domain_space_id?: string;
  domainSpaceId?: string;
  status?: KnowledgeSearchHistoryItem['status'];
  answer_preview?: string;
  answerPreview?: string;
  reference_count?: number;
  referenceCount?: number;
  duration_ms?: number;
  durationMs?: number;
  mode?: string | null;
  top_k?: number | null;
  topK?: number | null;
  answer?: string;
  references?: KnowledgeReference[];
  reasoning?: ReasoningTrace | null;
  strictConfig?: KnowledgeSearchStrictConfig | null;
  metadata?: {
    pipeline?: string;
    domain?: string;
    domain_id?: string;
    domainId?: string;
    strict_config?: KnowledgeSearchStrictConfig | null;
    query_outcomes?: KnowledgeSearchHistoryItem['queryOutcomes'];
    thinking_mode?: KnowledgeSearchHistoryItem['wikiThinkingMode'];
    /** [jonex] 以图问知识：用户原话（`query` 存的是识别产出的检索文本） */
    image_question?: string;
    /** 动作提案卡片 / 工具摘要 / 服务端回写的执行结果 */
    pending_actions?: PendingActionView[];
    action_results?: ActionExecutionRecord[];
    tool_results?: ToolCallResult[];
    /** [问数] 数据检索的结构化结果（后端统一落历史，点击历史回放） */
    data_blocks?: DataBlock[] | null;
    data_references?: DataReference[] | null;
    data_lineage?: DataLineageBlock | null;
  };
  /** [jonex] 以图问知识：这条历史附带的查询图片（后端已按顺序返回） */
  query_images?: RawQueryImageRef[];
}

interface RawQueryImageRef {
  id: string;
  mime_type?: string;
  mimeType?: string;
  file_size?: number;
  fileSize?: number;
  view_url?: string | null;
  viewUrl?: string | null;
}

/** 后端识别的回包（snake_case；与 `ImageQueryResponse` 对齐） */
interface RawImageQueryResponse {
  query: string;
  images?: Array<{
    index: number;
    status: string;
    error_code?: number | null;
    image_id?: string | null;
    description?: string;
    ocr_text?: string;
    entities?: string[];
    cached?: boolean;
    persisted?: boolean;
  }>;
  entities?: string[];
  model?: string;
  partial?: boolean;
  duration_ms?: number;
  limits?: {
    max_images?: number;
    max_bytes?: number;
    max_total_bytes?: number;
  };
}

function normalizeSearchParams(params: KnowledgeSearchStreamParams): NormalizedSearchParams {
  return {
    query: params.query,
    mode: params.mode ?? 'mix',
    topK: params.topK ?? 5,
    domainId: params.domainId ?? '',
    serviceId: params.serviceId,
    domainSpaceId: params.domainSpaceId,
    kbIds: params.kbIds ?? [],
    kbTypes: params.kbTypes ?? [],
    strictConfig: params.strictConfig,
  };
}

function normalizeHistoryItem(item: RawKnowledgeSearchHistoryItem): KnowledgeSearchHistoryItem {
  const metadata = item.metadata ?? {};
  return {
    id: item.id,
    query: item.query,
    searchedAt: item.searchedAt ?? item.searched_at ?? new Date().toISOString(),
    resultCount: item.resultCount ?? item.result_count ?? 0,
    domain: item.domain ?? metadata.domain,
    domainId: item.domainId ?? item.domain_id ?? metadata.domainId ?? metadata.domain_id,
    domainSpaceId: item.domainSpaceId ?? item.domain_space_id ?? undefined,
    status: item.status,
    answerPreview: item.answerPreview ?? item.answer_preview,
    referenceCount: item.referenceCount ?? item.reference_count,
    durationMs: item.durationMs ?? item.duration_ms,
    mode: metadata.pipeline !== 'jonex_wiki' && item.mode === 'hybrid' ? 'hybrid' : undefined,
    topK: metadata.pipeline === 'jonex_wiki' ? undefined : item.topK ?? item.top_k ?? undefined,
    answer: item.answer,
    references: item.references,
    reasoning: item.reasoning,
    queryOutcomes: metadata.query_outcomes,
    wikiThinkingMode: metadata.thinking_mode,
    wiki: metadata.pipeline === 'jonex_wiki',
    strictConfig: metadata.pipeline === 'jonex_wiki' ? undefined : item.strictConfig ?? (metadata.strict_config as KnowledgeSearchStrictConfig | null | undefined),
    // [jonex] 以图问知识：缺字段时给空数组（调用方不必判 undefined）
    queryImages: (item.query_images ?? []).map((image) => ({
      id: image.id,
      mimeType: image.mimeType ?? image.mime_type ?? 'image/jpeg',
      fileSize: image.fileSize ?? image.file_size ?? 0,
      viewUrl: image.viewUrl ?? image.view_url ?? null,
    })),
    imageQuestion: metadata.image_question,
    toolResults: metadata.tool_results ?? [],
    pendingActions: metadata.pending_actions ?? [],
    actionResults: metadata.action_results ?? [],
    // [问数] 数据检索的结果产物随 metadata 落库（后端统一写入），点击历史时回放；
    // 老数据没有这些键 ⇒ null（渲染零回归）
    dataBlocks: (metadata.data_blocks as DataBlock[] | null | undefined) ?? null,
    dataReferences: (metadata.data_references as DataReference[] | null | undefined) ?? null,
    dataLineage: (metadata.data_lineage as DataLineageBlock | null | undefined) ?? null,
  };
}

/** 严格模式默认配置（普通 / 深度检索共用前 5 项，深度额外含后 2 项） */
export const DEFAULT_STRICT_CONFIG: KnowledgeSearchStrictConfig = {
  strict_mode: false,
  strict_max_attempts: 3,
  strict_min_score: 0.8,
  strict_require_reference: true,
  strict_require_grounded: true,
  max_subqueries: 6,
  allow_common_sense: true,
};

export const DEFAULT_FAST_STRICT_CONFIG: KnowledgeSearchStrictConfig = {
  strict_mode: false,
  strict_max_attempts: 1,
  strict_min_score: 0.7,
  strict_require_reference: true,
  strict_require_grounded: true,
  max_subqueries: 3,
  allow_common_sense: false,
};

export const DEFAULT_DEEP_STRICT_CONFIG: KnowledgeSearchStrictConfig = {
  strict_mode: false,
  strict_max_attempts: 3,
  strict_min_score: 0.8,
  strict_require_reference: true,
  strict_require_grounded: true,
  max_subqueries: 6,
  allow_common_sense: true,
};

export async function getKnowledgeSearchOverview(): Promise<KnowledgeSearchOverview> {
  // if (useMock) return mockKnowledgeSearchOverview
  return getData<KnowledgeSearchOverview>(request.get('/knowledge-base/search/overview'));
}

export async function getKnowledgeSearchDomains(spaceId?: string): Promise<KnowledgeSearchDomain[]> {
  // [jonex] 检索维度 = 当前领域空间 + 领域服务（双维度并存）：
  // - 空间：只保留「当前领域空间」一项（跟随全局空间切换器），兜底覆盖该空间全部 KB
  //   （含未挂服务的新建 KB）；
  // - 服务：scope="search" 只返回「有可访问 KB 的服务」，且仅保留当前领域空间下的服务，
  //   不显示其他空间下的服务。
  // ⚠️ 本函数是**检索面**：KB 列表必须传 scope="search"（检索口径 = 可见空间 ∪ 授权 KB）。
  //    若用默认的列表口径（我管的空间 ∪ 授权 KB），纯 space member 会拿到 0 个 KB，
  //    空间维度随之变空、快速检索直接 return 发不出请求。**不要**把它改回默认。
  const [spaces, kbResult, servicesResult] = await Promise.all([
    // 检索面要 scope="search"：空间项自带 has_enabled_service（与后端 3029 判定同源）
    getDomainKnowledgeSpaces('search'),
    getDomainKnowledgeList({ page: 1, pageSize: 100, scope: 'search' }),
    getData<{ items: DomainServiceItem[] }>(
      request.get('/knowledge-base/services', { params: { limit: 100, scope: 'search' } }),
    ),
  ]);

  // [jonex] 除按空间分桶外，另建 kb_id → kb_type 索引：领域服务的 kb_ids 只有 id，
  // 端点选择需要它们的引擎类型（jonex_wiki / openkb / lightrag）。
  const kbBySpace = new Map<string, { id: string; name: string; kbType?: KnowledgeBaseType }[]>();
  const kbTypeById = new Map<string, KnowledgeBaseType>();
  kbResult.list.forEach((kb) => {
    const bucket = kbBySpace.get(kb.spaceId) ?? [];
    bucket.push({ id: kb.id, name: kb.name, kbType: kb.kbType });
    kbBySpace.set(kb.spaceId, bucket);
    if (kb.kbType) kbTypeById.set(kb.id, kb.kbType);
  });

  // 空间维度只生成「当前领域空间」一项，不列出所有空间（产品：空间是默认范围，非可枚举筛选）
  const spaceItems: KnowledgeSearchDomain[] = (() => {
    if (!spaceId) return [];
    const currentSpace = spaces.find((s) => s.id === spaceId);
    if (!currentSpace) return [];
    const kbs = kbBySpace.get(currentSpace.id) ?? [];
    return [
      {
        id: currentSpace.id,
        name: currentSpace.name,
        kind: 'space',
        space_id: currentSpace.id,
        kb_ids: kbs.map((k) => k.id),
        kb_names: kbs.map((k) => k.name),
        // 只透传，不自行推导：服务候选已被后端过滤过停用服务，拿它反推空间可用性
        // 会在「空间有启用服务、但该用户没有可见 KB」时误标「暂无启用服务」。
        has_enabled_service: currentSpace.has_enabled_service,
        // 空间下的 KB 类型可能缺失（列表项 kbType 是可选的）：只收已知的，
        // 长度不等即视为「类型不全」，端点选择回落 /search/mix
        kb_types: kbs.map((k) => k.kbType).filter((x): x is KnowledgeBaseType => !!x),
      },
    ];
  })();

  const serviceItems: KnowledgeSearchDomain[] = (servicesResult.items ?? [])
    // [jonex] 只保留当前领域空间下的服务，不显示其他空间下的服务
    .filter((svc) => !!spaceId && svc.space_id === spaceId)
    .map((svc) => ({
      id: svc.id,
      name: svc.name,
      kind: 'service',
      space_id: svc.space_id,
      space_name: svc.space_name,
      kb_ids: svc.kb_ids ?? [],
      kb_names: svc.kb_names ?? [],
      // 类型未知的 kb 不塞占位值：长度不等会被端点选择逻辑判为「类型不全」并回落 /search/mix
      kb_types: (svc.kb_ids ?? [])
        .map((id) => kbTypeById.get(id))
        .filter((x): x is KnowledgeBaseType => !!x),
    }));

  return [...spaceItems, ...serviceItems];
}

/** 检索历史分页查询：按时间倒序，返回列表与总数（支持"查看更多"翻页） */
export async function getKnowledgeSearchHistory(
  knowledgeBaseId: string,
  domainSpaceId?: string,
  page: number = 1,
  pageSize: number = 20,
): Promise<{ items: KnowledgeSearchHistoryItem[]; total: number }> {
  // if (useMock) return { items: listMockKnowledgeSearchHistory(), total: ... }
  const params: Record<string, string | number> = { knowledge_base_id: knowledgeBaseId, page, page_size: pageSize };
  if (domainSpaceId) params.domain_space_id = domainSpaceId;
  const result = await getData<{ items: RawKnowledgeSearchHistoryItem[]; total: number }>(
    // 历史会随执行结果回写变化：禁止浏览器用旧快照
    request.get('/knowledge-base/search/history', {
      params,
      headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache' },
    }),
  );
  return { items: (result.items ?? []).map(normalizeHistoryItem), total: result.total ?? 0 };
}

/**
 * [jonex] 按 id 单取一条历史的**快照**（answer / references / reasoning）。
 *
 * 列表接口默认不再返回快照 —— 实测 18 条历史 222 KB 里 **83% 是
 * `references[].locations[].text`（整段 chunk 正文）**，而侧栏只渲染
 * query / resultCount / 时间，一个字都用不上。点击某条历史要回放时才取这一条。
 *
 * 取不到（老数据没有快照 / 已被清理）返回 `null`，由调用方回退为「重新检索」。
 */
export async function getKnowledgeSearchHistorySnapshot(
  historyId: string,
): Promise<KnowledgeSearchHistoryItem | null> {
  const result = await getData<{ items: RawKnowledgeSearchHistoryItem[] }>(
    request.get('/knowledge-base/search/history', {
      params: { history_id: historyId, page: 1, page_size: 1 },
      // 执行结果由服务端回写历史；打开历史必须拿最新快照
      headers: { 'Cache-Control': 'no-cache', Pragma: 'no-cache' },
    }),
  );
  const item = result.items?.[0];
  return item ? normalizeHistoryItem(item) : null;
}

/**
 * [jonex] 历史快照引用补预签名 URL：快照里 raw_url / asset_url 会过期（COS 约 1 小时），
 * 展示前按 doc_id / image_idx 从 resolve 端点取新的补回快照（点击历史时调用）。
 *
 * ⚠️ 是「补 URL」不是「重取引用」：resolve 侧拿不回原文（`text` 不在 ParsedRef 契约里），
 * 且回传后再按 doc 聚合会把多条 location 塌成一条。整个替换快照 = 引用区闪一下就没，
 * 所以这里以快照为底、只往里填 URL，恢复不到的字段一律保留快照取值。
 */
export async function resolveKnowledgeReferences(
  refs: KnowledgeReference[],
): Promise<KnowledgeReference[]> {
  if (!refs.length) return [];
  const parsed: Array<Record<string, unknown>> = [];
  // Wiki evidence opens through its query handle. Generic enrichment must not
  // reattach the original upload after publication of a correction.
  for (const r of refs) {
    if (!r.doc_id) continue;
    const locs = r.locations?.length ? r.locations : [undefined];
    for (const loc of locs) {
      if (r.query_id && r.evidence_handle && !loc?.asset_id) continue;
      const row = loc as { row_start?: number; row_end?: number; table_idx?: number } | undefined;
      parsed.push({
        doc_id: r.doc_id,
        kb_id: r.kb_id ?? undefined,
        chunk_index: loc?.chunk_index ?? undefined,
        char_start: loc?.char_start ?? undefined,
        char_end: loc?.char_end ?? undefined,
        page_no: loc?.page_no ?? undefined,
        time_start: loc?.time_start ?? undefined,
        time_end: loc?.time_end ?? undefined,
        row_start: row?.row_start ?? undefined,
        row_end: row?.row_end ?? undefined,
        table_idx: row?.table_idx ?? undefined,
        // [jonex] §image-refs B2：回传 image_idx + asset_ext，供后端 resolve 重新
        // 推导对象键并生成新的 asset_url（历史快照里 asset_url 已剥离且会过期）。
        image_idx: loc?.image_idx ?? undefined,
        asset_ext: loc?.asset_ext ?? undefined,
        asset_id: loc?.asset_id ?? undefined,
        bundle_sha: loc?.bundle_sha ?? undefined,
        source_locator: loc?.source_locator ?? undefined,
        usage: loc?.usage ?? undefined,
        association_method: loc?.association_method ?? undefined,
        visual_read_id: loc?.visual_read_id ?? undefined,
      });
    }
  }
  if (!parsed.length) return refs;
  // 端点是 `success_response(data=result)` 且 result 就是 list —— data 是裸数组。
  // 兼容 `{references}` 形状只是防御，不要照它写（旧代码就是这么整块丢掉的）。
  const result = await getData<KnowledgeReference[] | { references?: KnowledgeReference[] }>(
    request.post('/knowledge-base/documents/references/resolve', { refs: parsed }),
  );
  const resolved = Array.isArray(result) ? result : result?.references ?? [];
  if (!resolved.length) return refs;
  return mergeResolvedUrls(refs, resolved);
}

/**
 * 把 resolve 的新 URL 填回快照引用。恢复不到的（doc 被删/越权剔除）原样透传。
 *
 * 图片资产按 `image_idx` 对齐而非下标：resolve 侧 location 经「展开回传 → 按 doc 聚合」
 * 往返，顺序与条数都不保证，只有 image_idx 是稳定标识。
 */
function mergeResolvedUrls(
  snapshot: KnowledgeReference[],
  resolved: KnowledgeReference[],
): KnowledgeReference[] {
  const byDoc = new Map(resolved.map((r) => [`${r.kb_id}:${r.doc_id}`, r]));
  return snapshot.map((ref) => {
    const hit = byDoc.get(`${ref.kb_id}:${ref.doc_id}`);
    if (!hit) return ref;
    const assetByIdx = new Map(
      (hit.locations ?? [])
        .filter((l) => (l.asset_id || l.image_idx != null) && l.asset_url)
        .map((l) => [l.asset_id ? `${l.bundle_sha}:${l.asset_id}` : String(l.image_idx), l.asset_url] as const),
    );
    return {
      ...ref,
      raw_url: ref.query_id && ref.evidence_handle ? ref.raw_url : (hit.raw_url ?? ref.raw_url),
      locations: (ref.locations ?? []).map((loc) => {
        const assetUrl = loc.asset_id || loc.image_idx != null ? assetByIdx.get(loc.asset_id ? `${loc.bundle_sha}:${loc.asset_id}` : String(loc.image_idx)) : undefined;
        return assetUrl ? { ...loc, asset_url: assetUrl } : loc;
      }),
    };
  });
}

export async function saveKnowledgeSearchHistory(
  knowledgeBaseId: string,
  payload: SaveKnowledgeSearchHistoryPayload,
): Promise<KnowledgeSearchHistoryItem> {
  // if (useMock) {
  //   const updated = saveMockKnowledgeSearchHistory(payload)
  //   return updated[0]
  // }
  const result = await getData<RawKnowledgeSearchHistoryItem | { item: RawKnowledgeSearchHistoryItem }>(
    request.post('/knowledge-base/search/history', {
      ...payload,
      knowledge_base_id: knowledgeBaseId,
      ...(payload.historyId ? { history_id: payload.historyId } : {}),
    }),
  );
  return normalizeHistoryItem(('item' in result ? result.item : result) as RawKnowledgeSearchHistoryItem);
}

/**
 * [jonex] 以图问知识：把图片识别成一段可直接检索的文本。
 *
 * 两步式的第一步 —— **它不检索**。拿到 `query` 后照常调 `streamKnowledgeSearch`，
 * 走现成的快速 / 深度 / Wiki 三条链路（那三条一行未改）。
 *
 * ⚠️ **不要手动设 `Content-Type`**：multipart 的 boundary 必须由浏览器生成，
 * 手写会把 boundary 写死，后端解析不出分片。
 * ⚠️ 图片字节在这里、也只在这里上传 —— 后端在「保存历史」那一刻才把它落到对象存储
 * （识别阶段只进 Redis 暂存），所以「识别了但没检索」的图不会留痕。
 */
export async function recognizeImageQuery(
  files: Blob[],
  question?: string,
  signal?: AbortSignal,
): Promise<ImageQueryResult> {
  const form = new FormData();
  files.forEach((file, index) => {
    form.append('files', file, `image_${index + 1}`);
  });
  if (question?.trim()) form.append('question', question.trim());

  const raw = await getData<RawImageQueryResponse>(
    request.post('/knowledge-base/search/image-query', form, {
      signal,
      // 识别比普通请求慢（VLM 往返），但仍是交互场景：实际超时由后端与 dev-gateway 决定
      timeout: 90_000,
    }),
  );
  return {
    query: raw.query,
    images: (raw.images ?? []).map((image) => ({
      index: image.index,
      status: image.status === 'ok' ? 'ok' : 'failed',
      errorCode: image.error_code ?? undefined,
      imageId: image.image_id ?? null,
      description: image.description ?? '',
      ocrText: image.ocr_text ?? '',
      entities: image.entities ?? [],
      cached: Boolean(image.cached),
      persisted: Boolean(image.persisted),
    })),
    entities: raw.entities ?? [],
    model: raw.model ?? '',
    partial: Boolean(raw.partial),
    durationMs: raw.duration_ms ?? 0,
    limits: raw.limits
      ? {
          maxImages: raw.limits.max_images ?? 4,
          maxBytes: raw.limits.max_bytes ?? 5 * 1024 * 1024,
          maxTotalBytes: raw.limits.max_total_bytes ?? 12 * 1024 * 1024,
        }
      : undefined,
  };
}

/**
 * [jonex] 以图问知识：取一张查询图片的短时查看地址。
 *
 * 用于历史条目的图片 `onError` 重试 —— 后端补签的 `viewUrl` 会过期（默认 15 分钟），
 * 而历史列表是快照，长时间停留在页面上就会失效。
 */
export async function getQueryImageViewTicket(
  imageId: string,
): Promise<{ url: string; expiresIn: number }> {
  const result = await getData<{ url: string; expires_in?: number; expiresIn?: number }>(
    request.get(`/knowledge-base/search/query-images/${imageId}/view-ticket`),
  );
  return { url: result.url, expiresIn: result.expires_in ?? result.expiresIn ?? 900 };
}

export async function deleteKnowledgeSearchHistory(knowledgeBaseId: string, id: string): Promise<void> {
  // if (useMock) {
  //   deleteMockKnowledgeSearchHistory(id)
  //   return
  // }
  await getData(
    request.delete(`/knowledge-base/search/history/${id}`, { params: { knowledge_base_id: knowledgeBaseId } }),
  );
}

export async function clearKnowledgeSearchHistory(knowledgeBaseId: string): Promise<void> {
  // if (useMock) {
  //   clearMockKnowledgeSearchHistory()
  //   return
  // }
  await getData(request.delete('/knowledge-base/search/history', { params: { knowledge_base_id: knowledgeBaseId } }));
}

export async function streamKnowledgeSearch(
  params: KnowledgeSearchStreamParams,
  handlers: KnowledgeSearchStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const normalized = normalizeSearchParams(params);

  const token = readAccessToken();
  const baseUrl = (import.meta as any).env?.VITE_API_BASE_URL || '/api/v1';
  // 快速检索默认走混合管线统一入口 /search/mix（后端按 kb_type 分流 lightrag / openkb /
  // jonex_wiki）；深度检索仍走 /search/deep（暂不支持 openkb，见 docs/openkb/llmwiki-reasoning）。
  //
  // [jonex] 但当选择范围明确落在**同一条引擎链路**上时改打该引擎的专用端点，这样前端拿到的
  // 就是该链路自己的检索过程与来源引用（/search/jonex_wiki → 推理链 stage=jonex_wiki_query）。
  // 判据是显式三分支逐类型判断（不用「非 jonex 即 openkb」这类否定式判断），且要求每个
  // kb_id 的类型都已知（kbTypes 与 kbIds 等长），否则无法断言「全库同引擎」，回落 /search/mix。
  const kbTypes = normalized.kbTypes;
  const typesKnown = kbTypes.length > 0 && kbTypes.length === normalized.kbIds.length;
  const engineType = typesKnown && new Set(kbTypes).size === 1 ? kbTypes[0] : '';
  const deep = params.deep === true;
  // [jonex] Wiki 检索（按钮组第三档）：显式走 jonex_wiki 专用端点，不看 kbTypes 的推断结果
  const wiki = params.wiki === true && !deep;
  // [jonex] 「本体 + 数据」档：本体检索后追加数据库查询结果（旧档恢复，与纯数据档并存）
  const ontologyDataRoute = params.ontologyData === true && !deep && !wiki;
  // [jonex] 纯「数据检索」档：直接 NL→SQL，不走本体
  const dataRoute = params.data === true && !deep && !wiki;
  // 专用 wiki 引擎端点：接收 query/mode/top_k/knowledge_base_ids，不接受严格模式参数
  const wikiEndpoint = wiki || (!deep && !!engineType);
  const endpoint = ontologyDataRoute
    ? '/knowledge-base/search/ontology-data'
    : dataRoute
      ? '/knowledge-base/search/data'
      : wiki    ? '/knowledge-base/search/jonex_wiki'
      : deep
        ? '/knowledge-base/search/deep'
        : engineType === 'jonex_wiki'
          ? '/knowledge-base/search/jonex_wiki'
          : engineType === 'openkb'
            ? '/knowledge-base/search/llmwiki'
            : '/knowledge-base/search/mix';
  const wikiStream = endpoint === '/knowledge-base/search/jonex_wiki';
  const url = new URL(`${baseUrl}${endpoint}${wikiStream ? '/stream' : ''}`, window.location.origin);

  // [jonex] 只有两个 wiki 专用端点不接受严格模式参数（它们的请求 DTO 里没有 strict_* 字段）；
  // /search/mix 与 /search/deep 都接受（前者按管线分桶后再透传给 lightrag 一侧）。
  // 不能拿「选中范围是否同一引擎」来判断：全 lightrag 的快速检索同样满足该条件，但它
  // 实际走的是 /search/mix —— 那样判会让面板里保存的严格模式参数在请求体里整段消失。
  const strictUnsupported =
    endpoint === '/knowledge-base/search/jonex_wiki' || endpoint === '/knowledge-base/search/llmwiki';
  const strict = normalized.strictConfig;
  const body: Record<string, unknown> = {
    query: normalized.query,
    ...(!wikiStream ? { mode: normalized.mode, top_k: normalized.topK } : {}),
    with_reasoning: true,
  };
  if (params.queryImageIds?.length && (wikiStream || endpoint === '/knowledge-base/search/mix')) {
    body.query_image_ids = params.queryImageIds;
    body.image_question = params.imageQuestion || undefined;
  }
  if (strict && !strictUnsupported) {
    // 严格模式参数（普通 / 深度检索共用）：strict_mode 关闭时仅传开关，不传其它严格参数
    body.strict_mode = strict.strict_mode;
    if (strict.strict_mode) {
      body.strict_max_attempts = strict.strict_max_attempts;
      body.strict_min_score = strict.strict_min_score;
      body.strict_require_reference = strict.strict_require_reference;
      body.strict_require_grounded = strict.strict_require_grounded;
      if (deep) {
        // 深度检索额外配置
        body.max_subqueries = strict.max_subqueries;
        body.allow_common_sense = strict.allow_common_sense;
      }
    }
  }
  // [jonex] 检索维度改为领域空间后，不再下发 domain_id（后端检索只认 knowledge_base_ids）
  if (normalized.kbIds.length > 0) {
    body.knowledge_base_ids = normalized.kbIds;
  }
  if (wikiStream && normalized.kbIds.length === 1 && params.previousSearchSessionId) {
    body.previous_search_session_id = params.previousSearchSessionId;
  }
  // [jonex] 检索维度：用户选的是服务还是空间（二选一），供后端做领域服务可用性判定。
  // 历史回放时若选中项已不在候选里，调用方不传这两个字段，后端按 kb_ids 的空间兜底。
  if (normalized.serviceId) body.service_id = normalized.serviceId;
  if (normalized.domainSpaceId) body.domain_space_id = normalized.domainSpaceId;
  // [①②] 点名 pin（可选）：给路由层用（钉死 ② 的 entity_name）；路由转发 Jonex 前会剥掉。
  // ⚠️ 走 `params`（`normalize` 是新构造对象、不会带上这个可选键）。
  if (params.pins && Object.keys(params.pins).length > 0) {
    body.entity_pins = params.pins;
  }

  const response = await fetch(url.toString(), {
    method: 'POST',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify(body),
    signal,
  });

  if (response.status === 401) {
    handlers.onError?.(new Error('Session expired, please log in again'));
    return;
  }

  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new Error(failure?.message || failure?.detail || `Search failed: ${response.status}`);
  }

  try {
    if (wikiStream) {
      // [jonex] 断开连接 ≠ 取消检索：这里被 abort 只表示「本地不再读流」，后台任务由
      // 能力服务继续执行（进度/结果在 Redis，凭 session_id 可恢复）。真正的终止只由
      // 用户点「停止」显式调用 cancelWikiSearch。
      await consumeWikiSearchStream(response, handlers, (id) => handlers.onSession?.(id));
      return;
    }
    const result = await response.json();

    if (!result.success || !result.data?.answer) {
      handlers.onDelta('Sorry, no relevant knowledge found.', { source: result.data?.source });
      handlers.onDone?.();
      return;
    }

    const answer = result.data.answer;
    const meta = {
      source: result.data.source,
      references: result.data.references ?? [],
      incomplete: result.data.incomplete ?? null,
      query_outcomes: result.data.query_outcomes ?? [],
      reasoning: result.data.reasoning ?? null,
      rag_used: result.data.rag_used,
      // [jonex] answer-feedback 锚点：后端检索响应下发检索历史记录 id
      history_id: result.data.history_id,
      // 本次检索 Token 总量；后端未就绪时**无键**（保持 undefined，不补 0）
      total_tokens: result.data.total_tokens,
      // [①②] 数据路径结构化块（router 下发；不存在的后端/开关关 ⇒ null，渲染零回归）
      data_blocks: result.data.data_blocks ?? null,
      // [①②] 文档答案 + 数据补充的并置标记（router 补充路径下发）
      data_supplement: result.data.data_supplement === true,
      // [①②] `/search/data` 路线的数据引用（SQL/表格单独展示）
      data_references: result.data.data_references ?? null,
      // [A] 血缘解释块（后端只在有内容时下发；无键 ⇒ null，渲染零回归）
      data_lineage: result.data.data_lineage ?? null,
      // 实时数据：问答调用了动作绑定的外部工具（总闸关 / 未调用时无键 ⇒ null）
      tool_results: result.data.tool_results ?? null,
      // 动作提案卡片：写操作/需确认动作不直接执行，由用户确认后执行
      pending_actions: result.data.pending_actions ?? null,
    };

    // [①②] 数据路径跳过模拟打字：正文与结构化块是 router 纯 Python 一次性渲染的产物
    // （非 LLM 流式生成）——逐字「打字」没有语义，且正文可达数千字（50 行表格 + SQL）
    // 要打几十秒。一次性交付：表格与答案同时呈现；RAG / 本体路径保留下方逐字模拟。
    const isDataPath =
      result.data.source === 'data'
      || (Array.isArray(result.data.data_blocks) && result.data.data_blocks.length > 0
          && result.data.data_supplement !== true);
    if (isDataPath) {
      if (signal?.aborted) return;
      handlers.onDelta(answer, meta);
      handlers.onDone?.(meta);
      return;
    }

    // 模拟流式输出：逐字输出 answer 模拟打字效果（RAG / 本体路径的产品观感，勿动）
    for (let i = 0; i < answer.length; i += 2) {
      if (signal?.aborted) return;
      handlers.onDelta(answer.slice(i, i + 2), meta);
      await new Promise<void>((resolve) => setTimeout(resolve, 25));
    }
    handlers.onDone?.(meta);
  } catch (error) {
    if (signal?.aborted) return;
    handlers.onError?.(error instanceof Error ? error : new Error('Knowledge search failed, please retry'));
  }
}

/**
 * 用户主动停止一次 Wiki 检索。
 *
 * 这是**唯一**会终止后台任务的入口：离开页面、刷新、连接断开都只是停止本地读流。
 */
export async function cancelWikiSearch(sessionId: string): Promise<void> {
  const token = readAccessToken();
  const baseUrl = (import.meta as any).env?.VITE_API_BASE_URL || '/api/v1';
  await fetch(new URL(`${baseUrl}/knowledge-base/search/jonex_wiki/cancel`, window.location.origin).toString(), {
    method: 'POST',
    keepalive: true,
    headers: { ...fetchHeaders(token), 'Content-Type': 'application/json' },
    body: JSON.stringify({ session_id: sessionId }),
  }).catch(() => undefined);
}

/**
 * 按 session_id 重新订阅一次 Wiki 检索。
 *
 * 用于刷新 / 离开页面回来后接着看进度与最终答案；不重新发起检索。
 * 会话失效（过期或不属于本人）时后端下发 `event: error`，由 handlers.onError 收口。
 */
export async function resumeWikiSearchStream(
  sessionId: string,
  handlers: KnowledgeSearchStreamHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const token = readAccessToken();
  const baseUrl = (import.meta as any).env?.VITE_API_BASE_URL || '/api/v1';
  const url = new URL(
    `${baseUrl}/knowledge-base/search/jonex_wiki/sessions/${encodeURIComponent(sessionId)}/stream`,
    window.location.origin,
  );
  const response = await fetch(url.toString(), {
    method: 'POST',
    headers: { ...fetchHeaders(token), 'Content-Type': 'application/json' },
    body: '{}',
    signal,
  });

  if (response.status === 401) {
    handlers.onError?.(new Error('Session expired, please log in again'));
    return;
  }

  if (!response.ok) {
    const failure = await response.json().catch(() => null);
    throw new Error(failure?.message || failure?.detail || `Search resume failed: ${response.status}`);
  }

  try {
    await consumeWikiSearchStream(response, handlers);
  } catch (error) {
    if (signal?.aborted) return;
    handlers.onError?.(error instanceof Error ? error : new Error('Knowledge search resume failed'));
  }
}

/** 提交对当前搜索回答的「有帮助/无帮助」反馈 */
export async function submitSearchFeedback(params: SubmitSearchFeedbackParams): Promise<SubmitSearchFeedbackResponse> {
  const token = readAccessToken();
  const response = await fetch('/api/v1/knowledge-base/search/feedback', {
    method: 'POST',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      query: params.query,
      session_id: params.sessionId,
      answer_preview: params.answerPreview,
      feedback_type: params.feedbackType,
      knowledge_base_ids: params.kbIds,
      searched_at: params.searchedAt,
    }),
  });
  if (!response.ok) {
    throw new Error('Failed to submit feedback');
  }
  const result = await response.json();
  return result.data ?? { success: true, feedbackType: params.feedbackType, likeCount: 1, dislikeCount: 0 };
}

/** 取消对当前搜索回答的反馈（再次点击切换状态） */
export async function cancelSearchFeedback(params: CancelSearchFeedbackParams): Promise<SubmitSearchFeedbackResponse> {
  const token = readAccessToken();
  const response = await fetch('/api/v1/knowledge-base/search/feedback', {
    method: 'DELETE',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      session_id: params.sessionId,
      feedback_type: params.feedbackType,
      knowledge_base_ids: params.kbIds,
    }),
  });
  if (!response.ok) {
    throw new Error('Failed to cancel feedback');
  }
  const result = await response.json();
  return result.data ?? { success: true, feedbackType: params.feedbackType, likeCount: 0, dislikeCount: 0 };
}

// ── answer-feedback（回答反馈，锚点 history_id）API ────────────

/** 提交/更新回答反馈（operation_id 幂等，version 单调递增，切换类型直接覆盖） */
export async function submitAnswerFeedback(params: SubmitAnswerFeedbackParams): Promise<SubmitAnswerFeedbackResponse> {
  const token = readAccessToken();
  const response = await fetch('/api/v1/knowledge-base/search/answer-feedback', {
    method: 'POST',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      history_id: params.historyId,
      operation_id: params.operationId,
      version: params.version,
      feedback_type: params.feedbackType,
      feedback_reason: params.feedbackReason ?? undefined,
      feedback_comment: params.feedbackComment?.trim() ? params.feedbackComment.trim() : undefined,
    }),
  });
  if (!response.ok) {
    throw new Error('Failed to submit feedback');
  }
  const result = await response.json();
  return (
    result.data ?? {
      feedback: {
        id: '',
        history_id: params.historyId,
        version: params.version,
        feedback_type: params.feedbackType,
        feedback_reason: params.feedbackReason ?? null,
        feedback_comment: params.feedbackComment ?? null,
      },
      superseded: false,
      idempotent: false,
    }
  );
}

/** 回显某条检索历史（history_id）的回答反馈，无反馈时 feedback 为 null */
export async function getAnswerFeedback(historyId: string): Promise<AnswerFeedbackEchoResponse> {
  const token = readAccessToken();
  const searchParams = new URLSearchParams({ history_id: historyId });
  const response = await fetch(`/api/v1/knowledge-base/search/answer-feedback?${searchParams}`, {
    headers: { ...fetchHeaders(token) },
  });
  if (!response.ok) throw new Error('Failed to fetch feedback');
  const result = await response.json();
  return result.data ?? { feedback: null };
}

/** 反馈来源筛选：web=浏览器检索、mcp=MCP 客户端检索；缺省不过滤 */
export type AnswerFeedbackSource = 'web' | 'mcp';

/** 按知识库聚合查询回答反馈列表（情况追踪页使用） */
export async function getAnswerFeedbackList(
  knowledgeBaseId: string,
  params?: {
    feedbackType?: SearchFeedbackType;
    source?: AnswerFeedbackSource;
    page?: number;
    pageSize?: number;
  },
): Promise<AnswerFeedbackListResponse> {
  const token = readAccessToken();
  const searchParams = new URLSearchParams({ knowledge_base_id: knowledgeBaseId });
  if (params?.feedbackType) searchParams.set('feedback_type', params.feedbackType);
  if (params?.source) searchParams.set('source', params.source);
  if (params?.page) searchParams.set('page', String(params.page));
  if (params?.pageSize) searchParams.set('page_size', String(params.pageSize));

  const response = await fetch(`/api/v1/knowledge-base/search/answer-feedback/list?${searchParams}`, {
    headers: { ...fetchHeaders(token) },
  });
  if (!response.ok) throw new Error('Failed to fetch answer feedback list');
  const result = await response.json();
  return result.data ?? { items: [], total: 0, like_count: 0, dislike_count: 0, page: 1, page_size: 50 };
}

/** 切换回答反馈采纳状态 */
export async function toggleAnswerFeedbackAdopted(feedbackId: string): Promise<void> {
  const token = readAccessToken();
  const response = await fetch('/api/v1/knowledge-base/search/answer-feedback/toggle-adopt', {
    method: 'POST',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ feedback_id: feedbackId }),
  });
  if (!response.ok) throw new Error('Failed to toggle answer feedback adopted');
}

/** 获取知识库的回答反馈统计 */
export async function getAnswerFeedbackStats(knowledgeBaseId: string): Promise<AnswerFeedbackStats> {
  const token = readAccessToken();
  const response = await fetch(
    `/api/v1/knowledge-base/search/answer-feedback/stats?knowledge_base_id=${knowledgeBaseId}`,
    { headers: { ...fetchHeaders(token) } },
  );
  if (!response.ok) throw new Error('Failed to fetch answer feedback statistics');
  const result = await response.json();
  return result.data ?? { total: 0, like_count: 0, dislike_count: 0 };
}

/** 删除回答反馈记录（软删除） */
export async function deleteAnswerFeedback(feedbackId: string): Promise<void> {
  const token = readAccessToken();
  const response = await fetch(`/api/v1/knowledge-base/search/answer-feedback/${feedbackId}`, {
    method: 'DELETE',
    headers: { ...fetchHeaders(token) },
  });
  if (!response.ok) throw new Error('Failed to delete answer feedback');
}

// ── 情况追踪（搜索反馈管理）API ──────────────────────────────

/** 查询知识库的搜索反馈列表 */
export async function getSearchFeedbackList(
  knowledgeBaseId: string,
  params?: { feedbackType?: SearchFeedbackType; page?: number; pageSize?: number },
): Promise<import('../types/knowledgeSearch').SearchFeedbackListResponse> {
  const token = readAccessToken();
  const searchParams = new URLSearchParams({ knowledge_base_id: knowledgeBaseId });
  if (params?.feedbackType) searchParams.set('feedback_type', params.feedbackType);
  if (params?.page) searchParams.set('page', String(params.page));
  if (params?.pageSize) searchParams.set('page_size', String(params.pageSize));

  const response = await fetch(`/api/v1/knowledge-base/search/feedback?${searchParams}`, {
    headers: { ...fetchHeaders(token) },
  });
  if (!response.ok) throw new Error('Failed to fetch feedback list');
  const result = await response.json();
  return result.data ?? { items: [], total: 0, like_count: 0, dislike_count: 0, page: 1, page_size: 50 };
}

/** 切换反馈采纳状态 */
export async function toggleSearchFeedbackAdopted(feedbackId: string): Promise<void> {
  const token = readAccessToken();
  const response = await fetch('/api/v1/knowledge-base/search/feedback/toggle-adopt', {
    method: 'POST',
    headers: {
      ...fetchHeaders(token),
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({ feedback_id: feedbackId }),
  });
  if (!response.ok) throw new Error('Failed to toggle feedback status');
}

/** 获取知识库的反馈统计 */
export async function getSearchFeedbackStats(
  knowledgeBaseId: string,
): Promise<import('../types/knowledgeSearch').SearchFeedbackStats> {
  const token = readAccessToken();
  const response = await fetch(`/api/v1/knowledge-base/search/feedback/stats?knowledge_base_id=${knowledgeBaseId}`, {
    headers: { ...fetchHeaders(token) },
  });
  if (!response.ok) throw new Error('Failed to fetch feedback statistics');
  const result = await response.json();
  return result.data ?? { total: 0, like_count: 0, dislike_count: 0 };
}

export interface WikiEvidenceView {
  kind: string;
  exact_location: boolean;
  query_id: string;
  bundle_sha: string;
  original_url?: string;
  segments: { text: string; highlight: boolean }[];
  spans?: number[][];
  page_number?: number | null;
  sheet_name?: string | null;
  table_title?: string;
  source_header_stub?: string;
  rows?: number[];
  columns?: number[];
  cells?: { row: number; column: number; coordinate: string; value: string | null; formula?: string | null; highlight: boolean }[];
  truncated?: boolean;
}

export async function resolveWikiEvidence(ref: KnowledgeReference, signal?: AbortSignal): Promise<WikiEvidenceView> {
  return getData<WikiEvidenceView>(request.post('/knowledge-base/search/jonex_wiki/evidence', {
    knowledge_base_id: ref.kb_id, query_id: ref.query_id, handle: ref.evidence_handle,
  }, { signal }));
}
