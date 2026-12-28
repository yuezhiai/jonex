import { getData, postData, request } from './request';

const BASE = '/logic-engine';

// 阶段是 job 上的真实状态（可单独重试）：capturing_inputs → materializing_evidence → planning → running
export type LogicJobStatus =
  | 'queued'
  | 'capturing_inputs'
  | 'materializing_evidence'
  | 'planning'
  | 'running'
  | 'succeeded'
  | 'failed';
export type LogicRegulationStatus = 'draft' | 'reviewed' | 'published';
export type LogicDecision = 'pass' | 'reject' | 'manual_review' | 'not_applicable';

export interface LogicBatch {
  id: string;
  knowledgeBaseId: string;
  folderId: string;
  name: string;
  /** 批次归属的规则 scope：材料清单按它取当前态 */
  scope: string;
  status: string;
  createdAt?: string | null;
}

/** 工作台统计：一行材料 = 一个任务，口径与列表同一出处 */
export interface LogicMaterialCounts {
  total: number;
  pending: number;
  reviewing: number;
  manual_review: number;
  completed: number;
  failed: number;
}

export interface LogicMaterialsSummary {
  batches: (LogicBatch & { counts: LogicMaterialCounts })[];
  totals: LogicMaterialCounts;
}

export interface LogicReviewJob {
  id: string;
  batchId: string;
  status: LogicJobStatus;
  attempts: number;
  maxAttempts: number;
  requestedGeneration: number;
  processedGeneration: number;
  errorCode?: string | null;
  errorMessage?: string | null;
  startedAt?: string | null;
  finishedAt?: string | null;
}

export interface LogicRuleDecision {
  ruleId: string;
  decision: LogicDecision;
  reason: string;
  usedFacts: string[];
  /** 人工改判：机器原判（autoDecision）+ 改判信息 */
  autoDecision?: string;
  manualOverride?: { decidedBy?: string; reason?: string; decidedAt?: string } | null;
  /** 报告补全：规则出处 / 来源定位 */
  ruleTitle?: string;
  ruleContent?: string;
  ruleSourceQuote?: string;
  ruleSourceLocator?: string;
  regulationId?: string;
  regulationName?: string;
  regulationFileName?: string;
  sourceLocator?: string;
  sourceQuote?: string;
}

export interface LogicDocumentWarning {
  kind?: string;
  path?: string;
  message?: string;
}

export interface LogicOntologyExplanation {
  enabled: boolean;
  note?: string;
  semanticFingerprint?: string;
  axiomFingerprint?: string;
  ruleFingerprint?: string;
  factCatalogHash?: string;
  canonicalizerVersion?: string;
  counts?: Record<string, number>;
}

export interface LogicDocumentResult {
  documentId?: string | null;
  fileName?: string | null;
  observations: number;
  overall: LogicDecision | string;
  decisions: LogicRuleDecision[];
  ontologyExplanation?: LogicOntologyExplanation;
  classification?: { status?: string; codes?: string[]; names?: string[] };
  categoryCodes?: string[];
  categoryNames?: string[];
  warnings?: LogicDocumentWarning[];
}

export interface LogicReviewReport {
  id: string;
  batchId: string;
  jobId: string;
  snapshotId: string;
  overall: string;
  documents: LogicDocumentResult[];
  stats: Record<string, unknown>;
  createdAt?: string | null;
}

export interface LogicRegulationSource {
  kind: string;
  documentId?: string;
  documentName?: string;
  name?: string;
  promptVersion?: string;
}

export interface LogicRegulation {
  id: string;
  name: string;
  scope: string;
  /** 规制文件目录的分组名（自由文本，'' = 未分组） */
  folder: string;
  status: LogicRegulationStatus;
  published: boolean;
  rulesetHash: string;
  ruleCount?: number | null;
  fileName?: string;
  fileSize?: number;
  hasContent?: boolean;
  qualityScore?: number | null;
  contentHash?: string;
  /** 异步重抽取状态：running / succeeded / failed / 空 */
  extractStatus?: string;
  extractError?: string;
  source?: LogicRegulationSource | null;
  updatedAt?: string | null;
}

export interface LogicDomainPackage {
  id: string;
  scope: string;
  /** 领域显示名称（scope 是标识，name 只用于展示；空则回落 scope） */
  name?: string;
  packageVersion: number;
  contentHash: string;
  /** 平台侧是否启用（版本清单里停用的历史版本为 false） */
  enabled?: boolean;
}

export interface LogicExtractionResult {
  rulesetHash: string;
  regulationId?: string | null;
  stats: Record<string, unknown>;
  issues: { code: string; message?: string; ruleId?: string; index?: number }[];
  gateIssues: { code: string; ruleId?: string; message: string }[];
}

type Raw = Record<string, unknown>;

function str(value: unknown, fallback = ''): string {
  return typeof value === 'string' ? value : fallback;
}

function num(value: unknown, fallback = 0): number {
  return typeof value === 'number' ? value : fallback;
}

function mapBatch(raw: Raw): LogicBatch {
  return {
    id: str(raw.id),
    knowledgeBaseId: str(raw.knowledge_base_id),
    folderId: str(raw.folder_id),
    name: str(raw.name),
    scope: str(raw.scope),
    status: str(raw.status, 'idle'),
    createdAt: (raw.created_at as string | null) ?? null,
  };
}

function mapJob(raw: Raw): LogicReviewJob {
  return {
    id: str(raw.id),
    batchId: str(raw.batch_id),
    status: str(raw.status, 'queued') as LogicJobStatus,
    attempts: num(raw.attempts),
    maxAttempts: num(raw.max_attempts, 3),
    requestedGeneration: num(raw.requested_generation, 1),
    processedGeneration: num(raw.processed_generation),
    errorCode: (raw.error_code as string | null) ?? null,
    errorMessage: (raw.error_message as string | null) ?? null,
    startedAt: (raw.started_at as string | null) ?? null,
    finishedAt: (raw.finished_at as string | null) ?? null,
  };
}

function mapExplanation(raw: unknown): LogicOntologyExplanation | undefined {
  if (!raw || typeof raw !== 'object') return undefined;
  const data = raw as Raw;
  return {
    enabled: data.enabled === true,
    note: (data.note as string | undefined) ?? undefined,
    semanticFingerprint: (data.semantic_fingerprint as string | undefined) ?? undefined,
    axiomFingerprint: (data.axiom_fingerprint as string | undefined) ?? undefined,
    ruleFingerprint: (data.rule_fingerprint as string | undefined) ?? undefined,
    factCatalogHash: (data.fact_catalog_hash as string | undefined) ?? undefined,
    canonicalizerVersion: (data.canonicalizer_version as string | undefined) ?? undefined,
    counts: (data.counts as Record<string, number> | undefined) ?? undefined,
  };
}

function mapDocument(raw: Raw): LogicDocumentResult {
  const decisions = Array.isArray(raw.decisions) ? (raw.decisions as Raw[]) : [];
  return {
    documentId: (raw.document_id as string | null) ?? null,
    fileName: (raw.file_name as string | null) ?? null,
    observations: num(raw.observations),
    overall: str(raw.overall, 'empty'),
    ontologyExplanation: mapExplanation(raw.ontology_explanation),
    classification: (() => {
      const cls = raw.classification && typeof raw.classification === 'object'
        ? (raw.classification as Raw)
        : {};
      return {
        status: str(cls.status),
        codes: asArray<string>(cls.codes),
        names: asArray<string>(cls.names),
      };
    })(),
    categoryCodes: asArray<string>(raw.category_codes),
    categoryNames: asArray<string>(raw.category_names),
    warnings: asArray<Raw>(raw.warnings).map((item) => ({
      kind: str(item.kind),
      path: str(item.path),
      message: str(item.message),
    })),
    decisions: decisions.map((item) => {
      const override = item.manual_override && typeof item.manual_override === 'object'
        ? (item.manual_override as Raw)
        : null;
      return {
        ruleId: str(item.rule_id),
        decision: str(item.decision, 'manual_review') as LogicDecision,
        reason: str(item.reason),
        usedFacts: Array.isArray(item.used_facts) ? (item.used_facts as string[]) : [],
        autoDecision: str(item.auto_decision) || undefined,
        manualOverride: override
          ? {
              decidedBy: str(override.decided_by),
              reason: str(override.reason),
              decidedAt: str(override.decided_at),
            }
          : null,
        ruleTitle: str(item.rule_title) || undefined,
        ruleContent: str(item.rule_content) || undefined,
        ruleSourceQuote: str(item.rule_source_quote) || undefined,
        ruleSourceLocator: str(item.rule_source_locator) || undefined,
        regulationId: str(item.regulation_id) || undefined,
        regulationName: str(item.regulation_name) || undefined,
        regulationFileName: str(item.regulation_file_name) || undefined,
        sourceLocator: str(item.source_locator) || undefined,
        sourceQuote: str(item.source_quote) || undefined,
      };
    }),
  };
}

function mapRegulation(raw: Raw): LogicRegulation {
  return {
    id: str(raw.id),
    name: str(raw.name),
    scope: str(raw.scope),
    folder: str(raw.folder),
    status: str(raw.status, 'draft') as LogicRegulationStatus,
    published: raw.published === true,
    rulesetHash: str(raw.ruleset_hash),
    ruleCount: typeof raw.rule_count === 'number' ? (raw.rule_count as number) : null,
    fileName: str(raw.file_name),
    fileSize: num(raw.file_size),
    hasContent: raw.has_content === true,
    qualityScore: typeof raw.quality_score === 'number' ? (raw.quality_score as number) : null,
    contentHash: str(raw.content_hash),
    extractStatus: str(raw.extract_status),
    extractError: str(raw.extract_error),
    source: pickSource(raw.rule_source_manifest),
    updatedAt: (raw.updated_at as string | null) ?? null,
  };
}

/** 来源清单里第一条带 kind 的条目就是「这条规制哪来的」 */
function pickSource(manifest: unknown): LogicRegulationSource | null {
  if (!Array.isArray(manifest)) return null;
  const entry = (manifest as Raw[]).find((item) => item && typeof item === 'object' && item.kind);
  if (!entry) return null;
  return {
    kind: str(entry.kind),
    documentId: (entry.document_id as string | undefined) ?? undefined,
    documentName: (entry.document_name as string | undefined) ?? undefined,
    name: (entry.name as string | undefined) ?? undefined,
    promptVersion: (entry.prompt_version as string | undefined) ?? undefined,
  };
}

/** 能力返回 `[]` 时旧网关会兜成 `{}`，这里统一收敛成数组。 */
function asArray<T = Raw>(data: unknown): T[] {
  return Array.isArray(data) ? (data as T[]) : [];
}

/** 规则引擎自己的文件表里的一行（材料） */
export interface LogicKnowledgeDocument {
  id: string;
  knowledgeBaseId: string;
  folderId: string;
  fileName: string;
  fileSize: number;
  mimeType: string;
  status: string;
  parseError: string;
  createdAt?: string | null;
}

export async function listLogicDocuments(
  knowledgeBaseId: string,
  folderId?: string,
): Promise<LogicKnowledgeDocument[]> {
  const data = await postData<Raw[]>(BASE + '/list_logic_documents', {
    knowledge_base_id: knowledgeBaseId,
    folder_id: folderId || '',
  });
  return asArray(data).map((item) => ({
    id: str(item.id),
    knowledgeBaseId: str(item.knowledge_base_id),
    folderId: str(item.folder_id),
    fileName: str(item.file_name),
    fileSize: num(item.file_size),
    mimeType: str(item.mime_type),
    status: str(item.status),
    parseError: str(item.parse_error),
    createdAt: (item.created_at as string) ?? null,
  }));
}

export async function deleteLogicDocument(documentId: string): Promise<void> {
  await postData<Raw>(BASE + '/delete_logic_document', { doc_id: documentId });
}

export async function listLogicBatches(knowledgeBaseId: string): Promise<LogicBatch[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_batches`, { knowledge_base_id: knowledgeBaseId });
  return asArray(data).map(mapBatch);
}

/** 重命名批次（只改显示名） */
export async function renameLogicBatch(batchId: string, name: string): Promise<LogicBatch> {
  const data = await postData<Raw>(`${BASE}/rename_logic_batch`, { batch_id: batchId, name });
  return mapBatch(data);
}

/** 删除批次（有在跑的 job 会被后端拒绝；历史运行/快照账本保留） */
export async function deleteLogicBatch(batchId: string): Promise<{ deleted: boolean }> {
  const data = await postData<Raw>(`${BASE}/delete_logic_batch`, { batch_id: batchId });
  return { deleted: data?.deleted === true };
}

/** 强制刷新事实：重新入队一次审查（新快照下重新抽取事实） */
export async function refreshLogicBatchFacts(batchId: string): Promise<{
  batchId: string;
  job: LogicReviewJob | null;
}> {
  const data = await postData<Raw>(`${BASE}/refresh_logic_batch_facts`, { batch_id: batchId });
  return {
    batchId: str(data?.batch_id, batchId),
    job: data?.job ? mapJob(data.job as Raw) : null,
  };
}

const ZERO_COUNTS: LogicMaterialCounts = {
  total: 0, pending: 0, reviewing: 0, manual_review: 0, completed: 0, failed: 0,
};

const mapCounts = (raw: unknown): LogicMaterialCounts => {
  const data = (raw ?? {}) as Raw;
  return {
    total: num(data.total),
    pending: num(data.pending),
    reviewing: num(data.reviewing),
    manual_review: num(data.manual_review),
    completed: num(data.completed),
    failed: num(data.failed),
  };
};

/** 批次 + 每批材料计数 + 全库合计（顶部统计条与批次卡片用） */
export async function getLogicMaterialsSummary(
  knowledgeBaseId: string,
): Promise<LogicMaterialsSummary> {
  const data = await postData<Raw>(`${BASE}/get_logic_materials_summary`, {
    knowledge_base_id: knowledgeBaseId,
  });
  return {
    batches: asArray<Raw>(data.batches).map((item) => ({
      ...mapBatch(item),
      counts: mapCounts(item.counts),
    })),
    totals: data.totals ? mapCounts(data.totals) : { ...ZERO_COUNTS },
  };
}

/** 该 KB 可用的审查 scope（一个批次只属于一个 scope） */
export async function listLogicSourceScopes(
  knowledgeBaseId: string,
): Promise<{ scopes: string[]; selectableDomains: string[]; defaultScope: string }> {
  const data = await postData<Raw>(`${BASE}/list_logic_source_scopes`, {
    knowledge_base_id: knowledgeBaseId,
  });
  return {
    scopes: asArray<string>(data?.scopes),
    // 还没绑领域时可挑的候选：本租户里已有已发布规制的 scope（后端过滤掉平台里积压的测试包）
    selectableDomains: asArray<string>(data?.selectable_domains),
    defaultScope: str(data?.default_scope) || '',
  };
}

export async function createLogicBatch(
  knowledgeBaseId: string,
  folderId: string,
  name: string,
  scope: string,
): Promise<LogicBatch> {
  const data = await postData<Raw>(`${BASE}/create_logic_batch`, {
    knowledge_base_id: knowledgeBaseId,
    folder_id: folderId,
    name,
    scope,
  });
  return mapBatch(data);
}

export async function runLogicBatch(batchId: string): Promise<LogicReviewJob> {
  const data = await postData<Raw>(`${BASE}/run_logic_batch`, { batch_id: batchId });
  return mapJob(data);
}

export async function listLogicReviewJobs(batchId: string): Promise<LogicReviewJob[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_review_jobs`, { batch_id: batchId });
  return asArray(data).map(mapJob);
}

export async function getLogicBatchReport(batchId: string): Promise<LogicReviewReport | null> {
  const data = await postData<{ report?: Raw | null }>(`${BASE}/get_logic_batch_report`, { batch_id: batchId });
  const report = data?.report;
  if (!report) return null;
  const summary = (report.summary as Raw) ?? {};
  const documents = Array.isArray(summary.documents) ? (summary.documents as Raw[]) : [];
  return {
    id: str(report.id),
    batchId: str(report.batch_id),
    jobId: str(report.job_id),
    snapshotId: str(report.snapshot_id),
    overall: str(report.overall, 'empty'),
    documents: documents.map(mapDocument),
    stats: (summary.stats as Record<string, unknown>) ?? {},
    createdAt: (report.created_at as string | null) ?? null,
  };
}

export interface LogicReviewRunRow {
  id: string;
  batchId: string;
  jobId: string;
  snapshotId: string;
  status: string;
  overall: string;
  createdAt: string | null;
}

/** 批次的审查运行历史（新 → 旧）：审核次数选择 / 回看历史用 */
export async function listLogicReviewRuns(batchId: string): Promise<LogicReviewRunRow[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_review_runs`, { batch_id: batchId });
  return asArray<Raw>(data).map((raw) => ({
    id: str(raw.id),
    batchId: str(raw.batch_id),
    jobId: str(raw.job_id),
    snapshotId: str(raw.snapshot_id),
    status: str(raw.status),
    overall: str(raw.overall),
    createdAt: (raw.created_at as string | null) ?? null,
  }));
}

/** 某一次运行的报告（改判已叠加）：审核结果页回看历史审核次数用 */
export async function getLogicRunReport(runId: string): Promise<LogicReviewReport | null> {
  const data = await postData<Raw>(`${BASE}/get_logic_run_report`, { run_id: runId });
  const run = (data?.run as Raw) ?? null;
  if (!run) return null;
  const report = (data?.report as Raw) ?? {};
  const documents = Array.isArray(report.documents) ? (report.documents as Raw[]) : [];
  return {
    id: str(run.id),
    batchId: str(run.batch_id),
    jobId: str(run.job_id),
    snapshotId: str(run.snapshot_id),
    overall: str(run.overall, 'empty'),
    documents: documents.map(mapDocument),
    stats: (report.stats as Record<string, unknown>) ?? {},
    createdAt: (run.created_at as string | null) ?? null,
  };
}

/** 文档正文（解析产物）：审核结果页的原文预览 + 引文高亮 */
export interface LogicDocumentFile {
  documentId: string;
  fileName: string;
  mimeType: string;
  /** 图片原文的 data URL（非图片为空串） */
  dataUrl: string;
}

/** 原文图片（内联 data URL）：审核结果页左栏展示图片用 */
export async function getLogicDocumentFile(docId: string): Promise<LogicDocumentFile> {
  const data = await postData<Raw>(`${BASE}/get_logic_document_file`, { doc_id: docId });
  return {
    documentId: str(data?.document_id),
    fileName: str(data?.file_name),
    mimeType: str(data?.mime_type),
    dataUrl: str(data?.data_url),
  };
}

export interface LogicDocumentSpan {
  spanId?: string;
  spanType?: string;
  pageIdx?: number;
  /** [x0, y0, x1, y1]，0–1000 千分坐标（top-left） */
  bbox: number[];
  origin?: string;
  ordinal?: number;
  textStart?: number;
  textEnd?: number;
  /** span 原文（image/table 类没有 text_start/text_end，用 text 做引文匹配） */
  text?: string;
}

export interface LogicDocumentChunkSpans {
  chunkIndex: number;
  content: string;
  spans: LogicDocumentSpan[];
}

/** 原文坐标（bbox）：用来在图片原文上把结论引文的位置框出来 */
export async function getLogicDocumentSpans(docId: string): Promise<LogicDocumentChunkSpans[]> {
  const data = await postData<Raw>(`${BASE}/get_logic_document_spans`, { doc_id: docId });
  return asArray<Raw>(data?.chunks).map((chunk) => ({
    chunkIndex: num(chunk.chunk_index),
    content: str(chunk.content),
    spans: asArray<Raw>(chunk.spans)
      .map((sp) => ({
        spanId: str(sp.span_id),
        spanType: str(sp.span_type),
        pageIdx: typeof sp.page_idx === 'number' ? (sp.page_idx as number) : undefined,
        bbox: Array.isArray(sp.bbox) ? (sp.bbox as unknown[]).map((v) => Number(v)).filter((v) => Number.isFinite(v)) : [],
        origin: str(sp.origin),
        ordinal: typeof sp.ordinal === 'number' ? (sp.ordinal as number) : undefined,
        textStart: typeof sp.text_start === 'number' ? (sp.text_start as number) : undefined,
        textEnd: typeof sp.text_end === 'number' ? (sp.text_end as number) : undefined,
        text: str(sp.text) || undefined,
      }))
      .filter((sp) => sp.bbox.length === 4),
  }));
}

export async function getLogicDocumentText(docId: string): Promise<string> {
  const data = await postData<Raw>(`${BASE}/get_logic_document_text`, { doc_id: docId });
  return str(data?.text);
}

export interface LogicSnapshotDetail {
  id: string;
  manifestSha256: string;
  /** manifest.semantic_context：指纹多为字符串，但 counts 是对象 */
  semantic: Record<string, unknown>;
  domainPackage: { packageId?: string | null; packageVersion?: number | null; contentHash?: string | null };
  ruleset: { rulesetId?: string | null; rulesetHash?: string | null };
  reviewProfileFingerprint: string;
  inputs: { documentId?: string; fileName?: string; inputBackend?: string; contentSha256?: string }[];
}

export async function getLogicSnapshot(snapshotId: string): Promise<LogicSnapshotDetail> {
  const data = await postData<{ snapshot?: Raw; manifest?: Raw; inputs?: Raw[] }>(`${BASE}/get_logic_snapshot`, {
    snapshot_id: snapshotId,
  });
  const snapshot = (data?.snapshot as Raw) ?? {};
  const manifest = (data?.manifest as Raw) ?? {};
  const semantic = (manifest.semantic_context as Record<string, string>) ?? {};
  const domainPackage = (manifest.domain_package as Record<string, unknown>) ?? {};
  const ruleset = (manifest.ruleset as Record<string, unknown>) ?? {};
  return {
    id: str(snapshot.id),
    manifestSha256: str(snapshot.manifest_sha256),
    semantic,
    domainPackage: {
      packageId: (domainPackage.package_id as string | null) ?? null,
      packageVersion: (domainPackage.package_version as number | null) ?? null,
      contentHash: (domainPackage.content_hash as string | null) ?? null,
    },
    ruleset: {
      rulesetId: (ruleset.ruleset_id as string | null) ?? null,
      rulesetHash: (ruleset.ruleset_hash as string | null) ?? null,
    },
    reviewProfileFingerprint: str(manifest.review_profile_fingerprint),
    inputs: asArray<Raw>(data?.inputs).map((raw) => ({
      documentId: (raw.document_id as string | undefined) ?? undefined,
      fileName: (raw.file_name as string | undefined) ?? undefined,
      inputBackend: (raw.input_backend as string | undefined) ?? undefined,
      contentSha256: (raw.content_sha256 as string | undefined) ?? undefined,
    })),
  };
}

export interface LogicAssertion {
  id: string;
  name: string;
  scope: string;
  sampleText: string;
  expected: { overall?: string; decisions?: Record<string, string> };
  /** 最近一次复算结果（后端持久化，刷新后仍在） */
  lastRun?: {
    passed?: boolean;
    diffs?: { kind: string; ruleId?: string; expected?: string | null; actual?: string | null }[];
    actualOverall?: string | null;
    ranAt?: string;
  };
  lastRunAt?: string | null;
  createdAt?: string | null;
}

export interface LogicAssertionDiff {
  kind: string;
  ruleId?: string;
  expected?: string | null;
  actual?: string | null;
}

export interface LogicAssertionRunItem {
  assertionId: string;
  name: string;
  passed: boolean;
  diffs: LogicAssertionDiff[];
  actualOverall?: string | null;
}

export interface LogicAssertionRun {
  total: number;
  passed: number;
  failed: number;
  results: LogicAssertionRunItem[];
}

export async function listLogicAssertions(knowledgeBaseId: string): Promise<LogicAssertion[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_assertions`, { knowledge_base_id: knowledgeBaseId });
  return asArray(data).map((raw) => ({
    id: str(raw.id),
    name: str(raw.name),
    scope: str(raw.scope),
    sampleText: str(raw.sample_text),
    expected: (raw.expected as LogicAssertion['expected']) ?? {},
    createdAt: (raw.created_at as string | null) ?? null,
  }));
}

export async function createLogicAssertion(
  knowledgeBaseId: string,
  params: { name: string; sampleText: string; expected?: LogicAssertion['expected'] },
): Promise<LogicAssertion> {
  const data = await postData<Raw>(`${BASE}/create_logic_assertion`, {
    knowledge_base_id: knowledgeBaseId,
    name: params.name,
    sample_text: params.sampleText,
    expected: params.expected,
  });
  return {
    id: str(data.id),
    name: str(data.name),
    scope: str(data.scope),
    sampleText: str(data.sample_text),
    expected: (data.expected as LogicAssertion['expected']) ?? {},
    createdAt: (data.created_at as string | null) ?? null,
  };
}

export async function runLogicAssertions(knowledgeBaseId: string): Promise<LogicAssertionRun> {
  const data = await postData<Raw>(`${BASE}/run_logic_assertions`, { knowledge_base_id: knowledgeBaseId });
  const results = asArray<Raw>(data?.results).map((raw) => ({
    assertionId: str(raw.assertion_id),
    name: str(raw.name),
    passed: raw.passed === true,
    diffs: asArray<Raw>(raw.diffs).map((diff) => ({
      kind: str(diff.kind),
      ruleId: (diff.rule_id as string | undefined) ?? undefined,
      expected: (diff.expected as string | null) ?? null,
      actual: (diff.actual as string | null) ?? null,
    })),
    actualOverall: ((raw.actual as Raw)?.overall as string | null) ?? null,
  }));
  return {
    total: num(data?.total),
    passed: num(data?.passed),
    failed: num(data?.failed),
    results,
  };
}

/** 单条断言详情（样本文本 + 基线 overall 与逐规则 verdict） */
export async function getLogicAssertion(assertionId: string): Promise<LogicAssertion> {
  const data = await postData<Raw>(`${BASE}/get_logic_assertion`, { assertion_id: assertionId });
  const raw = data ?? {};
  return {
    id: str(raw.id),
    name: str(raw.name),
    scope: str(raw.scope),
    sampleText: str(raw.sample_text),
    expected: (raw.expected as LogicAssertion['expected']) ?? {},
    lastRun: (raw.last_run as LogicAssertion['lastRun']) ?? {},
    lastRunAt: (raw.last_run_at as string | null) ?? null,
    createdAt: (raw.created_at as string | null) ?? null,
  };
}

export async function deleteLogicAssertion(assertionId: string): Promise<{ deleted: boolean }> {
  const data = await postData<Raw>(`${BASE}/delete_logic_assertion`, { assertion_id: assertionId });
  return { deleted: data?.deleted === true };
}

export interface LogicDecisionEvent {
  id: string;
  targetType: string;
  targetKey: string;
  decision: string;
  reason: string;
  decidedBy: string;
  createdAt?: string | null;
}

function mapDecision(raw: Raw): LogicDecisionEvent {
  return {
    id: str(raw.id),
    targetType: str(raw.target_type),
    targetKey: str(raw.target_key),
    decision: str(raw.decision),
    reason: str(raw.reason),
    decidedBy: str(raw.decided_by),
    createdAt: (raw.created_at as string | null) ?? null,
  };
}

export async function recordLogicDecision(
  runId: string,
  params: { targetType: "document" | "rule" | "fact" | "document_rule"; targetKey: string; decision: string; reason?: string },
): Promise<LogicDecisionEvent> {
  const data = await postData<Raw>(`${BASE}/record_logic_decision`, {
    run_id: runId,
    target_type: params.targetType,
    target_key: params.targetKey,
    decision: params.decision,
    reason: params.reason,
  });
  return mapDecision(data);
}

export async function listLogicDecisions(runId: string): Promise<LogicDecisionEvent[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_decisions`, { run_id: runId });
  return asArray(data).map(mapDecision);
}

export interface LogicReplayResult {
  replayed: boolean;
  replayRunId?: string | null;
  match: boolean;
  documents: number;
  issues: { code?: string; documentId?: string; message?: string }[];
  diffs: { kind: string; documentId?: string; ruleId?: string; original?: unknown; replayed?: unknown }[];
}

export async function replayLogicReviewRun(runId: string): Promise<LogicReplayResult> {
  const data = await postData<Raw>(`${BASE}/replay_logic_review_run`, { run_id: runId });
  return {
    replayed: data?.replayed === true,
    replayRunId: (data?.replay_run_id as string | null) ?? null,
    match: data?.match === true,
    documents: num(data?.documents),
    issues: asArray<Raw>(data?.issues).map((raw) => ({
      code: (raw.code as string | undefined) ?? undefined,
      documentId: (raw.document_id as string | undefined) ?? undefined,
      message: (raw.message as string | undefined) ?? undefined,
    })),
    diffs: asArray<Raw>(data?.diffs).map((raw) => ({
      kind: str(raw.kind),
      documentId: (raw.document_id as string | undefined) ?? undefined,
      ruleId: (raw.rule_id as string | undefined) ?? undefined,
      original: raw.original,
      replayed: raw.replayed,
    })),
  };
}

export interface LogicCatalogDiff {
  oldHash: string;
  newHash: string;
  added: { path: string; valueType?: string }[];
  removed: { path: string; valueType?: string }[];
  typeChanged: { path: string; oldType: string; newType: string }[];
  counts: Record<string, number>;
  sample?: { old?: { qualified?: string[]; unqualified?: string[] }; new?: { qualified?: string[]; unqualified?: string[] } };
}

export async function listLogicDomainPackageVersions(scope: string): Promise<LogicDomainPackage[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_domain_package_versions`, { scope });
  return asArray(data).map((raw) => ({
    id: str(raw.id),
    scope: str(raw.scope),
    name: str(raw.name) || str(raw.scope),
    packageVersion: num(raw.package_version, 1),
    contentHash: str(raw.content_hash),
  }));
}

export async function compareLogicDomainPackages(params: {
  packageIdOld: string;
  packageIdNew: string;
  sampleText?: string;
}): Promise<LogicCatalogDiff> {
  const data = await postData<Raw>(`${BASE}/compare_logic_domain_packages`, {
    package_id_old: params.packageIdOld,
    package_id_new: params.packageIdNew,
    sample_text: params.sampleText,
  });
  const sample = (data?.sample as Raw) ?? undefined;
  return {
    oldHash: str(data?.old_hash),
    newHash: str(data?.new_hash),
    added: asArray<Raw>(data?.added).map((raw) => ({
      path: str(raw.path),
      valueType: (raw.value_type as string | undefined) ?? undefined,
    })),
    removed: asArray<Raw>(data?.removed).map((raw) => ({
      path: str(raw.path),
      valueType: (raw.value_type as string | undefined) ?? undefined,
    })),
    typeChanged: asArray<Raw>(data?.type_changed).map((raw) => ({
      path: str(raw.path),
      oldType: str(raw.old_type),
      newType: str(raw.new_type),
    })),
    counts: (data?.counts as Record<string, number>) ?? {},
    sample: sample
      ? {
          old: {
            qualified: asArray<string>((sample.old as Raw)?.qualified),
            unqualified: asArray<string>((sample.old as Raw)?.unqualified),
          },
          new: {
            qualified: asArray<string>((sample.new as Raw)?.qualified),
            unqualified: asArray<string>((sample.new as Raw)?.unqualified),
          },
        }
      : undefined,
  };
}

export interface LogicGraphCompare {
  graphTotal: number;
  observedTotal: number;
  matched: { canonicalName?: string; matchedBy?: string | null }[];
  graphOnly: { canonicalName?: string; path?: string }[];
  observedOnly: string[];
  counts: Record<string, number>;
}

export async function compareLogicGraphProjection(runId: string): Promise<LogicGraphCompare> {
  const data = await postData<Raw>(`${BASE}/compare_logic_graph_projection`, { run_id: runId });
  return {
    graphTotal: num(data?.graph_total),
    observedTotal: num(data?.observed_total),
    matched: asArray<Raw>(data?.matched).map((raw) => ({
      canonicalName: (raw.canonical_name as string | undefined) ?? undefined,
      matchedBy: (raw.matched_by as string | null) ?? null,
    })),
    graphOnly: asArray<Raw>(data?.graph_only).map((raw) => ({
      canonicalName: (raw.canonical_name as string | undefined) ?? undefined,
      path: (raw.path as string | undefined) ?? undefined,
    })),
    observedOnly: asArray<string>(data?.observed_only),
    counts: (data?.counts as Record<string, number>) ?? {},
  };
}

export async function deleteLogicRegulation(regulationId: string): Promise<{ deleted: boolean }> {
  const data = await postData<Raw>(`${BASE}/delete_logic_regulation`, { regulation_id: regulationId });
  return { deleted: data?.deleted === true };
}

/** 读文件为 base64（浏览器 FileReader，避免手写分块）。 */
async function readBase64(file: File): Promise<string> {
  const buffer = await file.arrayBuffer();
  const bytes = new Uint8Array(buffer);
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

/**
 * 文件优先：上传一份规则说明文件，系统自己解析并抽成规则集，落成 draft 规制。
 * 文本文件由 logic_engine 自己解码；PDF/DOCX/图片借知识库已配置的解析器。
 */
export interface LogicRegulationPreview {
  /** 预览结果令牌：确认保存时用它落库，避免重跑解析与抽取 */
  previewToken: string;
  ruleCount: number;
  qualityScore: number;
  fileName: string;
  fileSize: number;
  contentHash: string;
  stats: Record<string, unknown>;
  issues: { code?: string; message?: string; ruleId?: string }[];
}

export async function uploadLogicRegulation(params: {
  knowledgeBaseId: string;
  scope: string;
  file: File;
  name?: string;
  /** false = 只出预览（导入向导第二步），不落库 */
  persist?: boolean;
}): Promise<{ regulation: LogicRegulation; stats: Record<string, unknown>; preview: LogicRegulationPreview | null }> {
  // 上传 = 解析（PDF/图片走 MinerU，1-3 分钟）+ 抽取（逐块调 LLM），
  // 用全局 30s 超时必然被前端自己打断（实测报「网络异常」而后端成功）。
  const data = await postData<Raw>(
    `${BASE}/upload_logic_regulation`,
    {
      knowledge_base_id: params.knowledgeBaseId,
      scope: params.scope,
      file_name: params.file.name,
      content_base64: await readBase64(params.file),
      name: params.name,
      persist: params.persist ?? true,
    },
    { timeout: 600_000 },
  );
  const preview = data?.preview === true
    ? {
        previewToken: str(data.preview_token),
        ruleCount: num(data.rule_count),
        qualityScore: num(data.quality_score),
        fileName: str(data.file_name),
        fileSize: num(data.file_size),
        contentHash: str(data.content_hash),
        stats: (data.stats as Record<string, unknown>) ?? {},
        issues: asArray<Raw>(data.issues).map((item) => ({
          code: (item.code as string | undefined) ?? undefined,
          message: (item.message as string | undefined) ?? undefined,
          ruleId: (item.rule_id as string | undefined) ?? undefined,
        })),
      }
    : null;
  return { regulation: mapRegulation(data), stats: (data.stats as Record<string, unknown>) ?? {}, preview };
}

/** 一键补样例：为缺样例的自动规则合成并验证 pass / 非通过样例 */
export async function fillLogicRuleSamples(regulationId: string): Promise<{ filled: string[]; skipped: { ruleId: string; reason: string }[] }> {
  const data = await postData<Raw>(`${BASE}/fill_logic_rule_samples`, { regulation_id: regulationId });
  return {
    filled: asArray<string>(data?.filled),
    skipped: asArray<Raw>(data?.skipped).map((item) => ({
      ruleId: str(item.rule_id),
      reason: str(item.reason),
    })),
  };
}

export interface LogicPreviewJob {
  previewToken: string;
  status: string;
  stage: string;
  attempts: number;
  error: string;
  ruleCount: number;
  qualityScore: number | null;
  issues: { code?: string; message?: string; ruleId?: string }[];
  stats: Record<string, unknown>;
  fileName: string;
  fileSize: number;
  contentHash: string;
}

function mapPreviewJob(raw: Raw | undefined): LogicPreviewJob {
  const data = raw ?? {};
  const meta = (data.file_meta as Raw | undefined) ?? {};
  return {
    previewToken: str(data.preview_token),
    status: str(data.status),
    stage: str(data.stage),
    attempts: num(data.attempts),
    error: str(data.error),
    ruleCount: num(data.rule_count),
    qualityScore: typeof data.quality_score === 'number' ? (data.quality_score as number) : null,
    issues: asArray<Raw>(data.issues).map((item) => ({
      code: (item.code as string | undefined) ?? undefined,
      message: (item.message as string | undefined) ?? undefined,
      ruleId: (item.rule_id as string | undefined) ?? undefined,
    })),
    stats: (data.stats as Record<string, unknown>) ?? {},
    fileName: str(meta.file_name),
    fileSize: num(meta.file_size),
    contentHash: str(meta.content_hash),
  };
}

/** 向导第 1 步：上传并立刻返回 token，解析与抽取在后台跑 */
export async function startRegulationPreview(params: {
  knowledgeBaseId: string;
  scope: string;
  file: File;
  name?: string;
}): Promise<{ previewToken: string; status: string }> {
  const data = await postData<Raw>(
    `${BASE}/start_logic_regulation_preview`,
    {
      knowledge_base_id: params.knowledgeBaseId,
      scope: params.scope,
      file_name: params.file.name,
      content_base64: await readBase64(params.file),
      name: params.name,
    },
    { timeout: 120_000 },
  );
  return { previewToken: str(data?.preview_token), status: str(data?.status) };
}

/** 向导第 2 步：轮询进度（parsing / extracting / succeeded / failed） */
export async function getRegulationPreview(
  knowledgeBaseId: string,
  previewToken: string,
): Promise<LogicPreviewJob> {
  const data = await postData<Raw>(`${BASE}/get_logic_regulation_preview`, {
    knowledge_base_id: knowledgeBaseId,
    preview_token: previewToken,
  });
  return mapPreviewJob(data);
}

/** 失败可重试：有已解析正文时只重跑抽取 */
export async function retryRegulationPreview(knowledgeBaseId: string, previewToken: string): Promise<void> {
  await postData<Raw>(`${BASE}/retry_logic_regulation_preview`, {
    knowledge_base_id: knowledgeBaseId,
    preview_token: previewToken,
  });
}

/** 用向导预览结果落库（不重跑解析与抽取） */
export async function persistRegulationPreview(
  knowledgeBaseId: string,
  previewToken: string,
  name?: string,
): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/persist_logic_regulation_preview`, {
    knowledge_base_id: knowledgeBaseId,
    preview_token: previewToken,
    name,
  });
  return mapRegulation(data);
}

/** 回退为草稿：已发布的规制要改，必须先回退（发布是生效状态） */
export async function revertLogicRegulationToDraft(regulationId: string): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/revert_logic_regulation_to_draft`, { regulation_id: regulationId });
  return mapRegulation(data);
}

/** 清理未被 check 引用的 evidence（只减不增，仅草稿） */
export async function cleanLogicRuleEvidence(regulationId: string): Promise<{ removed: { ruleId: string; path: string }[] }> {
  const data = await postData<Raw>(`${BASE}/clean_logic_rule_evidence`, { regulation_id: regulationId });
  return {
    removed: asArray<Raw>(data?.removed).map((item) => ({
      ruleId: str(item.rule_id),
      path: str(item.path),
    })),
  };
}

export interface LogicRegulationContent {
  fileName: string;
  fileSize: number;
  mimeType: string;
  contentHash: string;
  hasContent: boolean;
  charCount: number;
  truncated: boolean;
  text: string;
}

/** 查看内容：文件元信息 + 已存的解析正文 */
export async function getLogicRegulationContent(regulationId: string): Promise<LogicRegulationContent> {
  const data = await postData<Raw>(`${BASE}/get_logic_regulation_content`, { regulation_id: regulationId });
  return {
    fileName: str(data?.file_name),
    fileSize: num(data?.file_size),
    mimeType: str(data?.mime_type),
    contentHash: str(data?.content_hash),
    hasContent: data?.has_content === true,
    charCount: num(data?.char_count),
    truncated: data?.truncated === true,
    text: str(data?.text),
  };
}

/** 重新抽取：用已存正文重跑，只允许草稿 */
export async function reExtractLogicRegulation(regulationId: string): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/re_extract_logic_regulation`, { regulation_id: regulationId });
  return mapRegulation(data);
}

/** 规制文件上传：走知识库文档接口（解析由 MinerU 负责），返回文档 id。 */
export async function uploadRegulationFile(
  knowledgeBaseId: string,
  file: File,
  folderId = "regulation-files",
): Promise<{ documentId: string; fileName: string }> {
  const form = new FormData();
  form.append("knowledge_base_id", knowledgeBaseId);
  form.append("folder_id", folderId);
  form.append("file", file);
  form.append("mime_type", file.type || "application/octet-stream");
  const raw = await getData<Raw>(request.post("/documents/upload", form));
  return { documentId: str(raw.id ?? raw.document_id), fileName: str(raw.file_name ?? file.name) };
}

/** 轮询文档解析状态：ready 才能抽取（PDF/图片要等 MinerU）。 */
export async function waitForDocumentReady(
  knowledgeBaseId: string,
  documentId: string,
  options: { intervalMs?: number; timeoutMs?: number } = {},
): Promise<string> {
  const interval = options.intervalMs ?? 3000;
  const deadline = Date.now() + (options.timeoutMs ?? 180_000);
  while (Date.now() < deadline) {
    const raw = await getData<Raw>(
      request.get(`/knowledge-base/documents/${documentId}`, { params: { knowledge_base_id: knowledgeBaseId } }),
    );
    const status = str(raw.status);
    if (status === "ready") return status;
    if (status === "failed" || status === "parse_failed") {
      throw new Error(str(raw.error_message) || "文档解析失败");
    }
    await new Promise((resolve) => setTimeout(resolve, interval));
  }
  throw new Error("解析超时（超过 3 分钟）");
}

export interface LogicFlatRule {
  regulationId: string;
  regulationName: string;
  regulationStatus: string;
  published: boolean;
  ruleId: string;
  title: string;
  action: string;
  missingFact: string;
  predicate: string;
  evidence: string[];
  samples: number;
  minimumConfidence: number;
  enabled: boolean;
  /** 这个 scope 的 binding 指向的规制 release（未传 scope 时为空） */
  regulationReleaseId: string;
  extractionAssessment: { source: string; confidence: number | null; extractorVersion: string };
  metadata: LogicRuleMetadata;
  /** 元数据与规则本体推出的基线标签对不上时（R9 规则页的 drift 列） */
  metadataDrift: LogicRuleDrift | null;
}

export interface LogicRuleDrift {
  driftFields: string[];
  baselineRuleKinds: string[];
  storedRuleKinds: string[];
  suppressedRuleKinds: string[];
  addedRuleKinds: string[];
}

function mapRuleDrift(raw: unknown): LogicRuleDrift | null {
  if (!raw || typeof raw !== 'object') return null;
  const data = raw as Raw;
  return {
    driftFields: asArray<string>(data.drift_fields),
    baselineRuleKinds: asArray<string>(data.baseline_rule_kinds),
    storedRuleKinds: asArray<string>(data.stored_rule_kinds),
    suppressedRuleKinds: asArray<string>(data.suppressed_rule_kinds),
    addedRuleKinds: asArray<string>(data.added_rule_kinds),
  };
}

/** 全库规则平铺：审规则的人要一个清单，而不是逐个规制点进去。 */
export async function listLogicRules(
  knowledgeBaseId: string,
  options: { action?: string; publishedOnly?: boolean; scope?: string } = {},
): Promise<LogicFlatRule[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_rules`, {
    knowledge_base_id: knowledgeBaseId,
    action: options.action,
    published_only: options.publishedOnly ?? false,
    scope: options.scope || undefined,
  });
  return asArray(data).map((raw) => ({
    regulationId: str(raw.regulation_id),
    regulationName: str(raw.regulation_name),
    regulationStatus: str(raw.regulation_status),
    published: raw.published === true,
    ruleId: str(raw.rule_id),
    title: str(raw.title),
    action: str(raw.action),
    missingFact: str(raw.missing_fact),
    minimumConfidence:
      typeof raw.minimum_confidence === 'number' ? raw.minimum_confidence : 0,
    enabled: raw.enabled !== false,
    regulationReleaseId: str(raw.regulation_release_id),
    extractionAssessment: {
      source: str((raw.extraction_assessment as Raw | undefined)?.source),
      confidence: typeof (raw.extraction_assessment as Raw | undefined)?.confidence === 'number'
        ? ((raw.extraction_assessment as Raw).confidence as number)
        : null,
      extractorVersion: str((raw.extraction_assessment as Raw | undefined)?.extractor_version),
    },
    metadata: mapRuleMetadata(raw.metadata),
    metadataDrift: mapRuleDrift(raw.metadata_drift),
    predicate: str(raw.predicate),
    evidence: asArray<string>(raw.evidence),
    samples: num(raw.samples),
  }));
}

export interface LogicRuleConflictCandidate {
  regulationId: string;
  regulationName: string;
  action: string;
  predicate: string;
  fingerprint: string;
}

export interface LogicRuleConflict {
  ruleId: string;
  title: string;
  candidates: LogicRuleConflictCandidate[];
  selectedRegulationId: string;
  resolved: boolean;
  staleReason: string;
}

/** 生效来源汇总：某份规制最终贡献了多少条规则（回答「真正用的是哪份」） */
export interface LogicRuleSourceSummary {
  regulationId: string;
  ruleCount: number;
}

export interface LogicKbRuleset {
  regulationCount: number;
  ruleCount: number;
  conflicts: LogicRuleConflict[];
  unresolved: string[];
  /** 「最终真正生效的是哪份」——裁决列表格只是过程，这里才是结果 */
  sourceSummary: LogicRuleSourceSummary[];
}

/** KB 级生效规则集摘要：多份规制合并后的规则数 + 冲突清单（裁决工作台用） */
export async function getLogicKbRuleset(
  knowledgeBaseId: string,
  scope = '',
): Promise<LogicKbRuleset> {
  const data = await postData<Raw>(`${BASE}/get_logic_kb_ruleset`, {
    knowledge_base_id: knowledgeBaseId,
    scope: scope || undefined,
  });
  return {
    regulationCount: num(data?.regulation_count),
    ruleCount: num(data?.rule_count),
    unresolved: asArray<string>(data?.unresolved),
    sourceSummary: asArray<Raw>(data?.source_summary).map((raw) => ({
      regulationId: str(raw.regulation_id),
      ruleCount: num(raw.rule_count),
    })),
    conflicts: asArray<Raw>(data?.conflicts).map((raw) => ({
      ruleId: str(raw.rule_id),
      title: str(raw.title),
      selectedRegulationId: str(raw.selected_regulation_id),
      resolved: raw.resolved === true,
      staleReason: str(raw.stale_reason),
      candidates: asArray<Raw>(raw.candidates).map((candidate) => ({
        regulationId: str(candidate.regulation_id),
        regulationName: str(candidate.regulation_name),
        action: str(candidate.action),
        predicate: str(candidate.predicate),
        fingerprint: str(candidate.fingerprint),
      })),
    })),
  };
}

/** 人工裁决：指定某条规则以哪份规制为准（后端绑定候选 hash，来源变了自动失效） */
export async function setLogicRuleSelection(
  knowledgeBaseId: string,
  ruleId: string,
  regulationId: string,
  scope = '',
): Promise<void> {
  await postData<Raw>(`${BASE}/set_logic_rule_selection`, {
    knowledge_base_id: knowledgeBaseId,
    rule_id: ruleId,
    regulation_id: regulationId,
    scope: scope || undefined,
  });
}

export interface LogicDomainBinding {
  bound: boolean;
  scope: string;
  /** 领域显示名称（来自绑定的审查方案） */
  name?: string;
  packageId: string;
  packageVersion: number | null;
  packageEnabled: boolean;
  /** 关联的本体模板（创建期选定，只读展示） */
  templateDomainId: string;
  catalogHash: string;
}

/** 本库当前绑定的领域包——界面用它显示「已绑定 X vN」，而不是让下拉自己猜 */
export async function getLogicDomainBinding(knowledgeBaseId: string): Promise<LogicDomainBinding> {
  const data = await postData<Raw>(`${BASE}/get_logic_domain_binding`, {
    knowledge_base_id: knowledgeBaseId,
  });
  return {
    bound: data?.bound === true,
    scope: str(data?.scope),
    name: str(data?.name),
    packageId: str(data?.package_id),
    packageVersion: typeof data?.package_version === 'number' ? (data.package_version as number) : null,
    packageEnabled: data?.package_enabled === true,
    templateDomainId: str(data?.template_domain_id),
    catalogHash: str(data?.catalog_hash),
  };
}

export interface LogicKbConstants {
  scope: string;
  constants: Record<string, unknown>;
}

/** KB 自己的审查常量：绑定审查方案时复制的一份，归 KB 所有（不再跟方案版本走） */
export async function getLogicKbConstants(knowledgeBaseId: string): Promise<LogicKbConstants> {
  const data = await postData<Raw>(`${BASE}/get_logic_kb_constants`, {
    knowledge_base_id: knowledgeBaseId,
  });
  return {
    scope: str(data?.scope),
    constants: (data?.constants as Raw) ?? {},
  };
}

/** 保存 KB 自己的审查常量：只影响之后新捕获的快照/新批次 */
export async function saveLogicKbConstants(
  knowledgeBaseId: string,
  constants: Record<string, unknown>,
): Promise<LogicKbConstants> {
  const data = await postData<Raw>(`${BASE}/save_logic_kb_constants`, {
    knowledge_base_id: knowledgeBaseId,
    constants,
  });
  return {
    scope: str(data?.scope),
    constants: (data?.constants as Raw) ?? {},
  };
}

export async function listLogicDomainPackages(): Promise<LogicDomainPackage[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_domain_packages`, {});
  return asArray(data).map((raw) => ({
    id: str(raw.id),
    scope: str(raw.scope),
    name: str(raw.name) || str(raw.scope),
    packageVersion: num(raw.package_version, 1),
    contentHash: str(raw.content_hash),
  }));
}

export async function importLogicDomainPackage(yamlText: string): Promise<LogicDomainPackage> {
  const data = await postData<Raw>(`${BASE}/import_logic_domain_package`, { yaml_text: yamlText });
  return {
    id: str(data.id),
    scope: str(data.scope),
    name: str(data.name) || str(data.scope),
    packageVersion: num(data.package_version, 1),
    contentHash: str(data.content_hash),
  };
}

/**
 * 绑定审查领域包。
 *
 * 领域（scope）一个库只有一个；同一个领域内可以换包版本 —— 那才是"改绑"的常态：
 * scope 不变、规则集/批次/分类都留着，变的是事实目录与快照指纹。
 */
export async function bindLogicDomainPackage(
  knowledgeBaseId: string,
  scope: string,
  packageId?: string,
): Promise<{ scope: string }> {
  const data = await postData<Raw>(`${BASE}/bind_logic_domain_package`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
    ...(packageId ? { package_id: packageId } : {}),
  });
  return { scope: str(data.scope, scope) };
}

/** 改规制分组（自由文本；'' = 未分组，同名即同一组） */
export async function setLogicRegulationFolder(
  regulationId: string,
  folder: string,
): Promise<void> {
  await postData<Raw>(`${BASE}/set_logic_regulation_folder`, {
    regulation_id: regulationId,
    folder,
  });
}

export async function listLogicRegulations(knowledgeBaseId: string): Promise<LogicRegulation[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_regulations`, {
    knowledge_base_id: knowledgeBaseId,
  });
  return asArray(data).map(mapRegulation);
}

export async function importLogicRegulation(
  knowledgeBaseId: string,
  name: string,
  scope: string,
  yamlText: string,
): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/import_logic_regulation`, {
    knowledge_base_id: knowledgeBaseId,
    name,
    scope,
    yaml_text: yamlText,
  });
  return mapRegulation(data);
}

export async function submitLogicRegulationReview(regulationId: string): Promise<{
  submitted: boolean;
  issues: { code: string; ruleId?: string; message: string }[];
}> {
  const data = await postData<Raw>(`${BASE}/submit_logic_regulation_review`, { regulation_id: regulationId });
  const issues = Array.isArray(data.issues) ? (data.issues as Raw[]) : [];
  return {
    submitted: data.submitted === true,
    issues: issues.map((item) => ({
      code: str(item.code),
      ruleId: (item.rule_id as string | undefined) ?? undefined,
      message: str(item.message),
    })),
  };
}

export async function publishLogicRegulation(regulationId: string): Promise<{
  published: boolean;
  issues: { code: string; ruleId?: string; message: string }[];
}> {
  const data = await postData<Raw>(`${BASE}/publish_logic_regulation`, { regulation_id: regulationId });
  const issues = Array.isArray(data.issues) ? (data.issues as Raw[]) : [];
  return {
    published: data.published === true,
    issues: issues.map((item) => ({
      code: str(item.code),
      ruleId: (item.rule_id as string | undefined) ?? undefined,
      message: str(item.message),
    })),
  };
}

/** 门禁 dry-run：只判断能不能发，不改状态（「我不知道有啥门禁」的出口） */
export async function checkLogicRegulationPublishable(regulationId: string): Promise<{
  publishable: boolean;
  ruleCount: number;
  status: string;
  issues: { code: string; ruleId?: string; message: string }[];
}> {
  const data = await postData<Raw>(`${BASE}/check_logic_regulation_publishable`, {
    regulation_id: regulationId,
  });
  const issues = Array.isArray(data.issues) ? (data.issues as Raw[]) : [];
  return {
    publishable: data.publishable === true,
    ruleCount: num(data.rule_count),
    status: str(data.status),
    issues: issues.map((item) => ({
      code: str(item.code),
      ruleId: (item.rule_id as string | undefined) ?? undefined,
      message: str(item.message),
    })),
  };
}

export async function extractLogicRegulationDraft(params: {
  knowledgeBaseId: string;
  scope: string;
  sourceText?: string;
  /** 给了 documentId 时正文取自 KB 的解析结果（上传规则文件走这条） */
  documentId?: string;
  name?: string;
  persist?: boolean;
}): Promise<LogicExtractionResult> {
  const data = await postData<Raw>(`${BASE}/extract_logic_regulation_draft`, {
    knowledge_base_id: params.knowledgeBaseId,
    scope: params.scope,
    source_text: params.sourceText ?? "",
    document_id: params.documentId,
    name: params.name,
    persist: params.persist ?? true,
  });
  const issues = Array.isArray(data.issues) ? (data.issues as Raw[]) : [];
  const gateIssues = Array.isArray(data.gate_issues) ? (data.gate_issues as Raw[]) : [];
  return {
    rulesetHash: str(data.ruleset_hash),
    regulationId: (data.regulation_id as string | null) ?? null,
    stats: (data.stats as Record<string, unknown>) ?? {},
    issues: issues.map((item) => ({
      code: str(item.code),
      message: str(item.message),
      ruleId: (item.rule_id as string | undefined) ?? undefined,
      index: typeof item.index === 'number' ? item.index : undefined,
    })),
    gateIssues: gateIssues.map((item) => ({
      code: str(item.code),
      ruleId: (item.rule_id as string | undefined) ?? undefined,
      message: str(item.message),
    })),
  };
}

/** 规则治理元数据（只读展示/筛选用，不参与求值） */
export interface LogicRuleApplicability {
  inheritRegulation: boolean;
  documentCategoryCodes: string[];
}

export interface LogicRuleMetadata {
  ruleKinds: string[];
  ruleKindOverrides: { kind: string; reason: string; by?: string; at?: string }[];
  reviewFlags: string[];
  extractionSource: string;
  extractionConfidence: number | null;
  extractorVersion: string;
  note: string;
  /** 规则级适用范围（缺省 = 继承规制级） */
  applicability?: LogicRuleApplicability;
}

function mapCheck(raw: unknown): LogicCheckPayload {
  const data = (raw ?? {}) as Raw;
  return {
    predicate: str(data.predicate),
    args: asArray<Raw>(data.args).map((item) => ({ ...item })),
    params: (data.params as Record<string, unknown>) ?? {},
    checks: asArray<Raw>(data.checks).map((item) => mapCheck(item)),
  };
}

function mapRuleMetadata(raw: unknown): LogicRuleMetadata {
  const data = (raw ?? {}) as Raw;
  const assessment = (data.extraction_assessment as Raw | undefined) ?? {};
  const confidence = assessment.confidence;
  return {
    ruleKinds: asArray<string>(data.rule_kinds),
    ruleKindOverrides: asArray<Raw>(data.rule_kind_overrides).map((item) => ({
      kind: str(item.kind),
      reason: str(item.reason),
      by: str(item.by),
      at: str(item.at),
    })),
    reviewFlags: asArray<string>(data.review_flags),
    extractionSource: str(assessment.source),
    extractionConfidence:
      typeof confidence === 'number' && Number.isFinite(confidence) ? confidence : null,
    extractorVersion: str(assessment.extractor_version),
    note: str(data.note),
    applicability: data.applicability && typeof data.applicability === 'object'
      ? {
          inheritRegulation: (data.applicability as Raw).inherit_regulation !== false,
          documentCategoryCodes: asArray<string>((data.applicability as Raw).document_category_codes),
        }
      : undefined,
  };
}

/** 人工调整技术标签（只改元数据，不动规则内容；仅草稿可改） */
export async function updateLogicRuleMetadata(
  regulationId: string,
  ruleId: string,
  patch: {
    ruleKinds?: string[];
    ruleKindOverrides?: { kind: string; reason: string }[];
    note?: string;
  },
): Promise<{ updated: boolean; issues: { code: string; message: string }[] }> {
  const data = await postData<Raw>(`${BASE}/update_logic_rule_metadata`, {
    regulation_id: regulationId,
    rule_id: ruleId,
    rule_kinds: patch.ruleKinds,
    rule_kind_overrides: patch.ruleKindOverrides,
    note: patch.note,
  });
  const issues = asArray<Raw>(data?.issues);
  return {
    updated: data?.updated === true,
    issues: issues.map((item) => ({ code: str(item.code), message: str(item.message) })),
  };
}

export interface LogicRuleDetail {
  id: string;
  title: string;
  action: string;
  missingFact: string;
  /** 抽取时命中的条款原文（{quote, locator}）；手工 YAML 导入的规制没有这一段 */
  ruleSource: { quote?: string; locator?: string; source?: string };
  /** 规则引用的证据事实路径（check 实际引用过的） */
  evidence: string[];
  /** 完整检查条件：谓词 + args(fact/literal/ref) + params + 子检查 */
  check: {
    predicate: string;
    args: Record<string, unknown>[];
    params: Record<string, unknown>;
    checks: LogicCheckPayload[];
  };
  /** 附加条件（when）：全部满足才求值 */
  when: Record<string, unknown>[];

  /** 运行时最低事实置信度；0 表示不设门槛 */
  minimumConfidence: number;
  enabled: boolean;
  predicate: string;
  samples: { expected?: string }[];
  metadata: LogicRuleMetadata;
}

export interface LogicCheckPayload {
  predicate: string;
  args: Record<string, unknown>[];
  params: Record<string, unknown>;
  checks: LogicCheckPayload[];
}

export interface LogicRegulationDetail {
  regulation: LogicRegulation;
  rules: LogicRuleDetail[];
}

export async function getLogicRegulation(regulationId: string): Promise<LogicRegulationDetail> {
  const data = await postData<{ regulation?: Raw; rules?: Raw[] }>(`${BASE}/get_logic_regulation`, {
    regulation_id: regulationId,
  });
  const regulationRaw = (data?.regulation as Raw) ?? {};
  const rules = asArray<Raw>(data?.rules).map((raw) => ({
    id: str(raw.id),
    title: str(raw.title),
    action: str(raw.action, 'manual_review'),
    missingFact: str(raw.missing_fact),
    minimumConfidence:
      typeof raw.minimum_confidence === 'number' ? raw.minimum_confidence : 0,
    enabled: raw.enabled !== false,
    metadata: mapRuleMetadata(raw.metadata),
    predicate: str(raw.predicate),
    ruleSource: {
      quote: str((raw.rule_source as Raw | undefined)?.quote),
      locator: str((raw.rule_source as Raw | undefined)?.locator),
      source: str((raw.rule_source as Raw | undefined)?.source),
    },
    evidence: asArray<unknown>(raw.evidence).map((item) => str(item)),
    check: mapCheck(raw.check),
    when: asArray<Raw>(raw.when).map((item) => ({ ...item })),
    samples: Array.isArray(raw.samples) ? (raw.samples as { expected?: string }[]) : [],
  }));
  return { regulation: mapRegulation(regulationRaw), rules };
}

export interface LogicRuleSampleSuggestion {
  ruleId: string;
  title: string;
  action: string;
  predicate: string;
  missing: string[];
  reason: string;
  /** 规则 check 实际引用的事实路径（抽屉用它预填可编辑行） */
  checkFacts: string[];
  suggestionFacts: { path: string; value: unknown; valueType: string }[];
  suggestionVerdict: string | null;
  verified: boolean;
}

export interface LogicRuleSamplePending {
  pending: LogicRuleSampleSuggestion[];
  autoFillable: number;
}

/** 列出缺样例的规则：缺哪种期望 + 原因 + 预填建议值（未验证，供手工改） */
export async function suggestLogicRuleSamples(regulationId: string): Promise<LogicRuleSamplePending> {
  const data = await postData<Raw>(`${BASE}/suggest_logic_rule_samples`, { regulation_id: regulationId });
  return {
    autoFillable: num(data?.auto_fillable),
    pending: asArray<Raw>(data?.pending).map((raw) => ({
      ruleId: str(raw.rule_id),
      title: str(raw.title),
      action: str(raw.action),
      predicate: str(raw.predicate),
      missing: asArray<string>(raw.missing),
      reason: str(raw.reason),
      checkFacts: asArray<string>(raw.check_facts ?? raw.checkFacts),
      suggestionFacts: asArray<Raw>(raw.suggestion_facts ?? raw.suggestionFacts).map((fact) => ({
        path: str(fact.path),
        value: fact.value,
        valueType: str(fact.value_type ?? fact.valueType),
      })),
      suggestionVerdict:
        (raw.suggestion_verdict ?? raw.suggestionVerdict ?? null) as string | null,
      verified: raw.verified === true,
    })),
  };
}

/** 草稿规则局部编辑：只允许改 action / missing_fact / enabled（改完后端重算 hash） */
export async function updateLogicRuleSettings(
  regulationId: string,
  ruleId: string,
  patch: {
    action?: string;
    missingFact?: string;
    enabled?: boolean;
    minimumConfidence?: number;
  },
): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/update_logic_rule_settings`, {
    regulation_id: regulationId,
    rule_id: ruleId,
    action: patch.action,
    missing_fact: patch.missingFact,
    enabled: patch.enabled,
    minimum_confidence: patch.minimumConfidence,
  });
  return mapRegulation(data);
}

/** 删除一条规则（草稿）：规则集至少保留一条，删完后端重算 hash 与规则元数据 */
export async function deleteLogicRule(regulationId: string, ruleId: string): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/delete_logic_rule`, {
    regulation_id: regulationId,
    rule_id: ruleId,
  });
  return mapRegulation(data);
}

/** 草稿规制新增规则：rule 是原始规则 payload（id/title/action/missing_fact/check/evidence…） */
export async function createLogicRule(
  regulationId: string,
  rule: Record<string, unknown>,
): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/create_logic_rule`, {
    regulation_id: regulationId,
    rule,
  });
  return mapRegulation(data);
}

export async function setLogicRuleSamples(
  regulationId: string,
  ruleId: string,
  samples: { expected: string; facts?: { path: string; value: unknown }[] }[],
): Promise<LogicRegulation> {
  const data = await postData<Raw>(`${BASE}/set_logic_rule_samples`, {
    regulation_id: regulationId,
    rule_id: ruleId,
    samples,
  });
  return mapRegulation(data);
}

// ── 文档当前态 / 计划预览 / 规则集（R9）──────────────────────────────────────

export type LogicPlanState = 'fresh' | 'stale' | 'never_reviewed';

/** plan_stale 的四个原因（后端 stale_reasons_of 产出，前端只做展示与排序） */
export type LogicPlanStaleReason =
  | 'classification'
  | 'resolved_release'
  | 'applicability'
  | 'version';

export interface LogicPlanPointers {
  resolvedRulesetReleaseId: string;
  resolvedRulesetHash: string;
  applicabilityRevisionId: string;
  applicabilityRevisionHash: string;
}

export interface LogicDocumentClassification {
  status: string;
  categoryCodes: string[];
}

export interface LogicDocumentRunRef {
  runId: string;
  kind: string;
  status: string;
  overall: string;
  /** 这次运行的规则结论计数（通过/不通过/待复核/不适用）：材料列表「异常 N 项」用它 */
  counts?: Record<string, number>;
  /** 这次运行的事实抽取口径：底盘确定性档 + 缺口补抽计数 */
  reader: string;
  readers: LogicReaderBreakdown;
  createdAt: string | null;
}

/** 两段式抽取的取证口径（确定性档抽到的 vs 模型为缺口补出的） */
export interface LogicReaderBreakdown {
  deterministic?: string;
  llmDocuments?: number;
  llmAddedObservations?: number;
  gapPathsAsked?: number;
  llmDocumentBudget?: number;
  llmBudgetExhausted?: boolean;
}

export interface LogicDocumentPlanRow {
  documentId: string;
  fileName: string;
  versionNo: number | null;
  folderId: string;
  classification: LogicDocumentClassification;
  planId: string | null;
  planStatus: string | null;
  planCreatedAt: string | null;
  documentVersionNo: number | null;
  resolvedRulesetReleaseId: string | null;
  resolvedRulesetHash: string | null;
  applicabilityRevisionId: string | null;
  lastRun: LogicDocumentRunRef | null;
  planState: LogicPlanState;
  planStale: boolean;
  staleReasons: LogicPlanStaleReason[];
}

export interface LogicDocumentPlanStates {
  scope: string;
  folderId: string;
  documentCount: number;
  counts: Record<string, number>;
  current: LogicPlanPointers;
  documents: LogicDocumentPlanRow[];
}

export interface LogicPlanEntry {
  ruleId: string;
  title: string;
  status: string;
  reason: string;
  requiredCategoryCodes?: string[];
  matchedCategoryCodes?: string[];
  documentCategoryCodes?: string[];
}

export interface LogicPlanEvidence {
  factPath: string;
  quote: string;
  value: string;
  eligibility: string;
  eligibilityReason: string;
}

export interface LogicPlanDecision {
  ruleId: string;
  decision: string;
  reason: string;
  usedFacts: string[];
  evidence: LogicPlanEvidence[];
  /** 人工改判：机器原判（autoDecision）+ 谁/何时/为什么改的 */
  autoDecision?: string;
  manualOverride?: { decidedBy?: string; reason?: string; decidedAt?: string } | null;
}

export interface LogicDocumentFrozenState {
  planId: string | null;
  snapshotId: string | null;
  planStatus: string | null;
  planHash: string | null;
  documentVersionNo: number | null;
  resolvedRulesetReleaseId: string | null;
  resolvedRulesetHash: string | null;
  applicabilityRevisionId: string | null;
  applicabilityRevisionHash: string | null;
  classification: LogicDocumentClassification | null;
}

export interface LogicDocumentPlanDetail {
  scope: string;
  document: { documentId: string; fileName: string; versionNo: number | null; folderId: string };
  current: LogicPlanPointers & { versionNo: number | null; classification: LogicDocumentClassification };
  frozen: LogicDocumentFrozenState | null;
  entries: LogicPlanEntry[];
  lastRun: LogicDocumentRunRef | null;
  decisions: LogicPlanDecision[];
  planState: LogicPlanState;
  planStale: boolean;
  staleReasons: LogicPlanStaleReason[];
}

export interface LogicOntologyEnrichment {
  id: string;
  documentInputId: string;
  documentId: string;
  mode: string;
  status: string;
  reasonerEngine: string;
  reasonerVersion: string;
  entities: Raw[];
  explanations: Raw[];
  conflicts: Raw[];
  errorCode: string;
  errorMessage: string;
}

export interface LogicOntologyEnrichmentConfig {
  mode: 'off' | 'shadow' | 'assist';
  minConfidence: number;
  enabledConflictCodes: string[];
  mappings: Raw;
}

export interface LogicResolvedRelease {
  id: string;
  scope: string;
  status: string;
  rulesetHash: string;
  ruleCount: number;
  ruleMetadataHash: string;
  sourceManifest: Raw[];
  governanceManifest: Raw;
  /** 解析清单：改名记录 / 冲突 / 未裁决 / 被拒来源（历史版本的口径证据） */
  resolutionManifest: Raw;
  publishedAt: string | null;
  /** 这一版实际生效的规则（历史版本也要能逐条看） */
  rules: {
    id: string;
    title: string;
    action: string;
    missingFact: string;
    predicate: string;
    evidence: string[];
  }[];
}

export interface LogicMetadataDriftRule {
  driftFields: string[];
  baselineRuleKinds: string[];
  storedRuleKinds: string[];
  suppressedRuleKinds: string[];
  addedRuleKinds: string[];
}

export interface LogicMetadataDrift {
  driftRuleCount: number;
  driftFields: string[];
  regulations: { regulationId: string; regulationName: string; rules: Record<string, LogicMetadataDriftRule> }[];
}

export interface LogicCurrentRulesetState {
  scope: string;
  resolvedRelease: LogicResolvedRelease | null;
  applicabilityRevision: {
    id: string;
    status: string;
    applicabilityRevisionHash: string;
    resolvedRulesetReleaseId: string;
    publishedAt: string | null;
    /** 每规则当前生效的适用范围（权威口径；元数据里那份只是编辑记录） */
    ruleApplicability: Record<string, LogicRuleApplicability & { mode?: string }>;
  } | null;
  ruleMetadataDrift: LogicMetadataDrift;
  /** 这个 scope 上每份规制冻的是哪个 release */
  sourceReleases: LogicSourceRelease[];
  conflicts: {
    conflicts: Raw[];
    unresolved: Raw[];
    rejected: Raw[];
    ignored: Raw[];
    humanSelected: number;
  };
  releaseHistory: LogicReleaseHistoryRow[];
}

export interface LogicSourceRelease {
  regulationId: string;
  ruleMetadataHash: string;
  applicabilityHash: string;
}

export interface LogicReleaseHistoryRow {
  id: string;
  status: string;
  rulesetHash: string;
  ruleCount: number;
  publishedAt: string | null;
  createdAt: string | null;
}

export interface LogicPlanPreviewDocument {
  documentId: string;
  fileName: string;
  documentVersionNo: number;
  planStatus: string;
  planHash: string;
  entries: LogicPlanEntry[];
  counts: Record<string, number>;
}

export interface LogicPlanPreview {
  scope: string;
  includeGeneral: boolean;
  classificationAssumedAll: boolean;
  assumedCategoryCodes: string[];
  unknownCategoryCodes: string[];
  resolvedRulesetReleaseId: string;
  applicabilityRevisionId: string;
  applicabilityRevisionPersisted: boolean;
  documentCount: number;
  documents: LogicPlanPreviewDocument[];
  counts: Record<string, number>;
  persisted: boolean;
}

function mapStaleReasons(raw: unknown): LogicPlanStaleReason[] {
  return asArray<string>(raw).filter((item): item is LogicPlanStaleReason => (
    item === 'classification' || item === 'resolved_release'
    || item === 'applicability' || item === 'version'
  ));
}

function mapClassification(raw: unknown): LogicDocumentClassification {
  const data = (raw ?? {}) as Raw;
  return { status: str(data.status), categoryCodes: asArray<string>(data.category_codes) };
}

function mapPointers(raw: unknown): LogicPlanPointers {
  const data = (raw ?? {}) as Raw;
  return {
    resolvedRulesetReleaseId: str(data.resolved_ruleset_release_id),
    resolvedRulesetHash: str(data.resolved_ruleset_hash),
    applicabilityRevisionId: str(data.applicability_revision_id),
    applicabilityRevisionHash: str(data.applicability_revision_hash),
  };
}

function mapRunRef(raw: unknown): LogicDocumentRunRef | null {
  if (!raw || typeof raw !== 'object') return null;
  const data = raw as Raw;
  const readers = (data.readers as Raw) ?? {};
  return {
    runId: str(data.run_id),
    kind: str(data.kind, 'review'),
    status: str(data.status),
    overall: str(data.overall),
    counts: (data.counts as Record<string, number> | undefined) ?? {},
    reader: str(data.reader),
    readers: {
      deterministic: str(readers.deterministic),
      llmDocuments: num(readers.llm_documents),
      llmAddedObservations: num(readers.llm_added_observations),
      gapPathsAsked: num(readers.gap_paths_asked),
      llmDocumentBudget: num(readers.llm_document_budget),
      llmBudgetExhausted: readers.llm_budget_exhausted === true,
    },
    createdAt: (data.created_at as string | null) ?? null,
  };
}

function mapPlanEntry(raw: Raw): LogicPlanEntry {
  return {
    ruleId: str(raw.rule_id),
    title: str(raw.title),
    status: str(raw.status),
    reason: str(raw.reason),
    requiredCategoryCodes: asArray<string>(raw.required_category_codes),
    matchedCategoryCodes: asArray<string>(raw.matched_category_codes),
    documentCategoryCodes: asArray<string>(raw.document_category_codes),
  };
}

/** 文件页清单：该 KB 全部文档 + 当前态（含从未审查的）。 */
export async function listLogicDocumentPlanStates(
  knowledgeBaseId: string,
  options: { scope: string; folderId?: string },
): Promise<LogicDocumentPlanStates> {
  const data = await postData<Raw>(`${BASE}/list_logic_document_plan_states`, {
    knowledge_base_id: knowledgeBaseId,
    scope: options.scope,
    folder_id: options.folderId ?? '',
  });
  const documents = asArray<Raw>(data?.documents).map((raw) => ({
    documentId: str(raw.document_id),
    fileName: str(raw.file_name),
    versionNo: typeof raw.version_no === 'number' ? raw.version_no : null,
    folderId: str(raw.folder_id),
    classification: mapClassification(raw.classification),
    planId: (raw.plan_id as string | null) ?? null,
    planStatus: (raw.plan_status as string | null) ?? null,
    planCreatedAt: (raw.plan_created_at as string | null) ?? null,
    documentVersionNo: typeof raw.document_version_no === 'number' ? raw.document_version_no : null,
    resolvedRulesetReleaseId: (raw.resolved_ruleset_release_id as string | null) ?? null,
    resolvedRulesetHash: (raw.resolved_ruleset_hash as string | null) ?? null,
    applicabilityRevisionId: (raw.applicability_revision_id as string | null) ?? null,
    lastRun: mapRunRef(raw.last_run),
    planState: str(raw.plan_state, 'never_reviewed') as LogicPlanState,
    planStale: raw.plan_stale === true,
    staleReasons: mapStaleReasons(raw.stale_reasons),
  }));
  return {
    scope: str(data?.scope, options.scope),
    folderId: str(data?.folder_id),
    documentCount: num(data?.document_count, documents.length),
    counts: (data?.counts as Record<string, number>) ?? {},
    current: mapPointers(data?.current),
    documents,
  };
}

/** 文件详情：当前 vs 冻结 + 计划 entries + 最近一次审查的决策与证据。 */
export async function getLogicDocumentPlanState(
  knowledgeBaseId: string,
  options: { scope: string; documentId: string },
): Promise<LogicDocumentPlanDetail> {
  const data = await postData<Raw>(`${BASE}/get_logic_document_plan_state`, {
    knowledge_base_id: knowledgeBaseId,
    scope: options.scope,
    document_id: options.documentId,
  });
  const document = (data?.document ?? {}) as Raw;
  const current = (data?.current ?? {}) as Raw;
  const frozen = data?.frozen && typeof data.frozen === 'object' ? (data.frozen as Raw) : null;
  return {
    scope: str(data?.scope, options.scope),
    document: {
      documentId: str(document.document_id, options.documentId),
      fileName: str(document.file_name),
      versionNo: typeof document.version_no === 'number' ? document.version_no : null,
      folderId: str(document.folder_id),
    },
    current: {
      ...mapPointers(current),
      versionNo: typeof current.version_no === 'number' ? current.version_no : null,
      classification: mapClassification(current.classification),
    },
    frozen: frozen
      ? {
          planId: (frozen.plan_id as string | null) ?? null,
          snapshotId: (frozen.snapshot_id as string | null) ?? null,
          planStatus: (frozen.plan_status as string | null) ?? null,
          planHash: (frozen.plan_hash as string | null) ?? null,
          documentVersionNo: typeof frozen.document_version_no === 'number' ? frozen.document_version_no : null,
          resolvedRulesetReleaseId: (frozen.resolved_ruleset_release_id as string | null) ?? null,
          resolvedRulesetHash: (frozen.resolved_ruleset_hash as string | null) ?? null,
          applicabilityRevisionId: (frozen.applicability_revision_id as string | null) ?? null,
          applicabilityRevisionHash: (frozen.applicability_revision_hash as string | null) ?? null,
          classification: frozen.classification ? mapClassification(frozen.classification) : null,
        }
      : null,
    entries: asArray<Raw>(data?.entries).map(mapPlanEntry),
    lastRun: mapRunRef(data?.last_run),
    decisions: asArray<Raw>(data?.decisions).map((raw) => {
      const override = raw.manual_override && typeof raw.manual_override === 'object'
        ? (raw.manual_override as Raw)
        : null;
      return {
        ruleId: str(raw.rule_id),
        decision: str(raw.decision),
        reason: str(raw.reason),
        usedFacts: asArray<string>(raw.used_facts),
        evidence: asArray<Raw>(raw.evidence).map((ev) => ({
          factPath: str(ev.fact_path),
          quote: str(ev.quote),
          value: str(ev.value),
          eligibility: str(ev.eligibility),
          eligibilityReason: str(ev.eligibility_reason),
        })),
        autoDecision: str(raw.auto_decision) || undefined,
        manualOverride: override
          ? {
              decidedBy: str(override.decided_by),
              reason: str(override.reason),
              decidedAt: str(override.decided_at),
            }
          : null,
      };
    }),
    planState: str(data?.plan_state, 'never_reviewed') as LogicPlanState,
    planStale: data?.plan_stale === true,
    staleReasons: mapStaleReasons(data?.stale_reasons),
  };
}

export async function listLogicOntologyEnrichments(snapshotId: string): Promise<LogicOntologyEnrichment[]> {
  const data = await postData<Raw[]>(`${BASE}/list_logic_ontology_enrichments`, {
    snapshot_id: snapshotId,
  });
  return asArray<Raw>(data).map((raw) => {
    const result = (raw.result as Raw) ?? {};
    return {
      id: str(raw.id),
      documentInputId: str(raw.document_input_id),
      documentId: str(raw.document_id),
      mode: str(raw.mode),
      status: str(raw.status),
      reasonerEngine: str(raw.reasoner_engine),
      reasonerVersion: str(raw.reasoner_version),
      entities: asArray<Raw>(result.entities),
      explanations: asArray<Raw>(result.explanations),
      conflicts: asArray<Raw>(raw.conflicts),
      errorCode: str(raw.error_code),
      errorMessage: str(raw.error_message),
    };
  });
}

export async function getLogicOntologyEnrichmentConfig(
  knowledgeBaseId: string,
  scope: string,
): Promise<LogicOntologyEnrichmentConfig> {
  const data = await postData<Raw>(`${BASE}/get_logic_ontology_enrichment_config`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
  });
  return {
    mode: str(data.mode, 'off') as LogicOntologyEnrichmentConfig['mode'],
    minConfidence: num(data.min_confidence, 0.8),
    enabledConflictCodes: asArray<string>(data.enabled_conflict_codes),
    mappings: (data.mappings as Raw) ?? {},
  };
}

export async function setLogicOntologyEnrichmentConfig(
  knowledgeBaseId: string,
  scope: string,
  config: LogicOntologyEnrichmentConfig,
): Promise<LogicOntologyEnrichmentConfig> {
  const data = await postData<Raw>(`${BASE}/set_logic_ontology_enrichment_config`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
    mode: config.mode,
    min_confidence: config.minConfidence,
    enabled_conflict_codes: config.enabledConflictCodes,
    mappings: config.mappings,
  });
  return {
    mode: str(data.mode, 'off') as LogicOntologyEnrichmentConfig['mode'],
    minConfidence: num(data.min_confidence, 0.8),
    enabledConflictCodes: asArray<string>(data.enabled_conflict_codes),
    mappings: (data.mappings as Raw) ?? {},
  };
}

/** 历史 resolved release：superseded 的也读得出来（历史计划引用的就是它）。 */
export async function getLogicResolvedRulesetRelease(releaseId: string): Promise<LogicResolvedRelease> {
  const data = await postData<Raw>(`${BASE}/get_logic_resolved_ruleset_release`, { release_id: releaseId });
  return {
    id: str(data.id),
    scope: str(data.scope),
    status: str(data.status),
    rulesetHash: str(data.ruleset_hash),
    ruleCount: num(data.rule_count),
    ruleMetadataHash: str(data.rule_metadata_hash),
    sourceManifest: asArray<Raw>(data.source_manifest),
    governanceManifest: (data.governance_manifest as Raw) ?? {},
    resolutionManifest: (data.resolution_manifest as Raw) ?? {},
    publishedAt: (data.published_at as string | null) ?? null,
    // 历史版本的**内容**：以前只回摘要，界面上只能看到"36 条"，看不到这 36 条是什么
    rules: asArray<Raw>((data.ruleset_payload as Raw | undefined)?.rules).map((raw) => ({
      id: str(raw.id),
      title: str(raw.title),
      action: str(raw.action, 'manual_review'),
      missingFact: str(raw.missing_fact),
      predicate: str((raw.check as Raw | undefined)?.predicate),
      evidence: asArray<unknown>(raw.evidence).map((item) => str(item)),
    })),
  };
}

export interface LogicResolvedReleaseRule {
  id: string;
  title: string;
  action: string;
  missingFact: string;
  predicate: string;
  evidence: string[];
}

/** 当前规则集状态：published resolved release + active 适用范围版本 + 元数据漂移。 */
export async function getLogicCurrentRulesetState(
  knowledgeBaseId: string,
  scope: string,
): Promise<LogicCurrentRulesetState> {
  const data = await postData<Raw>(`${BASE}/get_logic_current_ruleset_state`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
  });
  const release = data?.resolved_ruleset_release && typeof data.resolved_ruleset_release === 'object'
    ? (data.resolved_ruleset_release as Raw)
    : null;
  const revision = data?.applicability_revision && typeof data.applicability_revision === 'object'
    ? (data.applicability_revision as Raw)
    : null;
  const drift = (data?.rule_metadata_drift ?? {}) as Raw;
  return {
    scope: str(data?.scope, scope),
    resolvedRelease: release
      ? {
          id: str(release.id),
          scope: str(release.scope),
          status: str(release.status),
          rulesetHash: str(release.ruleset_hash),
          ruleCount: num(release.rule_count),
          ruleMetadataHash: str(release.rule_metadata_hash),
          sourceManifest: asArray<Raw>(release.source_manifest),
          governanceManifest: (release.governance_manifest as Raw) ?? {},
          resolutionManifest: (release.resolution_manifest as Raw) ?? {},
          publishedAt: (release.published_at as string | null) ?? null,
          // 当前态接口不返回 payload（只用摘要），历史内容走 getLogicResolvedRulesetRelease
          rules: [],
        }
      : null,
    applicabilityRevision: revision
      ? {
          id: str(revision.id),
          status: str(revision.status),
          applicabilityRevisionHash: str(revision.applicability_revision_hash),
          resolvedRulesetReleaseId: str(revision.resolved_ruleset_release_id),
          publishedAt: (revision.published_at as string | null) ?? null,
          ruleApplicability: Object.fromEntries(
            Object.entries(((revision.applicability_snapshot as Raw | undefined)?.rules ?? {}) as Raw)
              .map(([ruleId, detail]) => {
                const entry = (detail ?? {}) as Raw;
                return [ruleId, {
                  inheritRegulation: entry.inherit_regulation !== false,
                  documentCategoryCodes: asArray<string>(entry.document_category_codes),
                  mode: str(entry.mode) || undefined,
                }];
              }),
          ),
        }
      : null,
    ruleMetadataDrift: {
      driftRuleCount: num(drift.drift_rule_count),
      driftFields: asArray<string>(drift.drift_fields),
      regulations: asArray<Raw>(drift.regulations).map((raw) => {
        const rules = (raw.rules ?? {}) as Raw;
        const mapped: Record<string, LogicMetadataDriftRule> = {};
        for (const [ruleId, detail] of Object.entries(rules)) {
          const entry = (detail ?? {}) as Raw;
          mapped[ruleId] = {
            driftFields: asArray<string>(entry.drift_fields),
            baselineRuleKinds: asArray<string>(entry.baseline_rule_kinds),
            storedRuleKinds: asArray<string>(entry.stored_rule_kinds),
            suppressedRuleKinds: asArray<string>(entry.suppressed_rule_kinds),
            addedRuleKinds: asArray<string>(entry.added_rule_kinds),
          };
        }
        return {
          regulationId: str(raw.regulation_id),
          regulationName: str(raw.regulation_name),
          rules: mapped,
        };
      }),
    },
    sourceReleases: asArray<Raw>(data?.source_releases).map((raw) => ({
      regulationId: str(raw.regulation_id),
      ruleMetadataHash: str(raw.rule_metadata_hash),
      applicabilityHash: str(raw.regulation_applicability_hash),
    })),
    conflicts: {
      conflicts: asArray<Raw>((data?.conflicts as Raw | undefined)?.conflicts),
      unresolved: asArray<Raw>((data?.conflicts as Raw | undefined)?.unresolved),
      rejected: asArray<Raw>((data?.conflicts as Raw | undefined)?.rejected),
      ignored: asArray<Raw>((data?.conflicts as Raw | undefined)?.ignored),
      humanSelected: num((data?.conflicts as Raw | undefined)?.human_selected),
    },
    releaseHistory: asArray<Raw>(data?.release_history).map((raw) => ({
      id: str(raw.id),
      status: str(raw.status),
      rulesetHash: str(raw.ruleset_hash),
      ruleCount: num(raw.rule_count),
      publishedAt: (raw.published_at as string | null) ?? null,
      createdAt: (raw.created_at as string | null) ?? null,
    })),
  };
}

/** 计划预览：给定分类上下文算出计划，不落库。 */
export async function previewLogicDocumentRulePlan(
  knowledgeBaseId: string,
  options: {
    scope: string;
    documentIds?: string[];
    categoryCodes?: string[];
    includeGeneral?: boolean;
  },
): Promise<LogicPlanPreview> {
  const data = await postData<Raw>(`${BASE}/preview_logic_document_rule_plan`, {
    knowledge_base_id: knowledgeBaseId,
    scope: options.scope,
    document_ids: options.documentIds,
    category_codes: options.categoryCodes,
    include_general: options.includeGeneral ?? true,
  });
  return {
    scope: str(data?.scope, options.scope),
    includeGeneral: data?.include_general !== false,
    classificationAssumedAll: data?.classification_assumed_all === true,
    assumedCategoryCodes: asArray<string>(data?.assumed_category_codes),
    unknownCategoryCodes: asArray<string>(data?.unknown_category_codes),
    resolvedRulesetReleaseId: str(data?.resolved_ruleset_release_id),
    applicabilityRevisionId: str(data?.applicability_revision_id),
    applicabilityRevisionPersisted: data?.applicability_revision_persisted === true,
    documentCount: num(data?.document_count),
    documents: asArray<Raw>(data?.documents).map((raw) => ({
      documentId: str(raw.document_id),
      fileName: str(raw.file_name),
      documentVersionNo: num(raw.document_version_no),
      planStatus: str(raw.plan_status),
      planHash: str(raw.plan_hash),
      entries: asArray<Raw>(raw.entries).map(mapPlanEntry),
      counts: (raw.counts as Record<string, number>) ?? {},
    })),
    counts: (data?.counts as Record<string, number>) ?? {},
    persisted: data?.persisted === true,
  };
}

// ── 来源准备态 / 解析版本发布与回滚（R10）──────────────────────────────────

export interface LogicRuleSourceRelease {
  releaseId: string;
  releaseVersion: number;
  rulesetHash: string;
  ruleCount: number;
  supersededBy: string | null;
  releasedAt: string | null;
}

export interface LogicRuleSource {
  regulationId: string;
  bindingReleaseId: string;
  enabled: boolean;
  activatedAt: string | null;
  availableReleases: LogicRuleSourceRelease[];
}

export interface LogicRuleSources {
  scope: string;
  currentReleaseId: string;
  sources: LogicRuleSource[];
}

export interface LogicReleaseUpdatePreview {
  scope: string;
  status: string;
  message?: string;
  currentReleaseId: string;
  currentRulesetHash: string;
  nextRulesetHash: string;
  unchanged: boolean;
  ruleCountCurrent: number;
  ruleCountNext: number;
  onlyInCurrent: string[];
  onlyInNext: string[];
  sourceCount: number;
  conflicts: Raw[];
  unresolved: Raw[];
}

export interface LogicReleaseApplyResult {
  release: { id: string; ruleset_hash: string; rollback_of_id?: string | null } & Raw;
  reused: boolean;
  applied: boolean;
  rollbackOfId?: string;
  applicabilityRevision: { id: string | null; hash: string | null; reused: boolean | null } | null;
}

function mapSourceRelease(raw: Raw): LogicRuleSourceRelease {
  return {
    releaseId: str(raw.release_id),
    releaseVersion: num(raw.release_version, 1),
    rulesetHash: str(raw.ruleset_hash),
    ruleCount: num(raw.rule_count),
    supersededBy: (raw.superseded_by as string | null) ?? null,
    releasedAt: (raw.released_at as string | null) ?? null,
  };
}

/** 来源准备态：每个 binding 当前指向哪个 release、还能切到哪些历史版本。 */
export async function listLogicRuleSources(
  knowledgeBaseId: string,
  scope: string,
): Promise<LogicRuleSources> {
  const data = await postData<Raw>(`${BASE}/list_logic_rule_sources`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
  });
  return {
    scope: str(data?.scope, scope),
    currentReleaseId: str(data?.current_release_id),
    sources: asArray<Raw>(data?.sources).map((raw) => ({
      regulationId: str(raw.regulation_id),
      bindingReleaseId: str(raw.binding_release_id),
      enabled: raw.enabled !== false,
      activatedAt: (raw.activated_at as string | null) ?? null,
      availableReleases: asArray<Raw>(raw.available_releases).map(mapSourceRelease),
    })),
  };
}

/** 发布会变成什么：纯计算，不写库。 */
export async function previewLogicResolvedReleaseUpdate(
  knowledgeBaseId: string,
  scope: string,
): Promise<LogicReleaseUpdatePreview> {
  const data = await postData<Raw>(`${BASE}/preview_logic_resolved_release_update`, {
    knowledge_base_id: knowledgeBaseId,
    scope,
  });
  return {
    scope: str(data?.scope, scope),
    status: str(data?.status),
    message: str(data?.message) || undefined,
    currentReleaseId: str(data?.current_release_id),
    currentRulesetHash: str(data?.current_ruleset_hash),
    nextRulesetHash: str(data?.next_ruleset_hash),
    unchanged: data?.unchanged === true,
    ruleCountCurrent: num(data?.rule_count_current),
    ruleCountNext: num(data?.rule_count_next),
    onlyInCurrent: asArray<string>(data?.only_in_current),
    onlyInNext: asArray<string>(data?.only_in_next),
    sourceCount: num(data?.source_count),
    conflicts: asArray<Raw>(data?.conflicts),
    unresolved: asArray<Raw>(data?.unresolved),
  };
}

function mapApplyResult(data: Raw): LogicReleaseApplyResult {
  const release = (data?.release ?? {}) as Raw;
  const revision = data?.applicability_revision;
  return {
    release: {
      ...release,
      id: str(release.id),
      ruleset_hash: str(release.ruleset_hash),
      rollback_of_id: (release.rollback_of_id as string | null) ?? null,
    },
    reused: data?.reused === true,
    applied: data?.applied === true,
    rollbackOfId: str(data?.rollback_of_id) || undefined,
    applicabilityRevision: revision && typeof revision === 'object'
      ? {
          id: (revision as Raw).id as string | null,
          hash: (revision as Raw).hash as string | null,
          reused: (revision as Raw).reused as boolean | null,
        }
      : null,
  };
}

export async function setLogicRuleSourceEnabled(
  knowledgeBaseId: string,
  params: { scope: string; regulationId: string; enabled: boolean },
): Promise<{ applied: boolean }> {
  const data = await postData<Raw>(`${BASE}/set_logic_rule_source_enabled`, {
    knowledge_base_id: knowledgeBaseId,
    scope: params.scope,
    regulation_id: params.regulationId,
    enabled: params.enabled,
  });
  return { applied: data?.applied === true };
}

export async function switchLogicRuleSourceRelease(
  knowledgeBaseId: string,
  params: { scope: string; regulationId: string; releaseId: string },
): Promise<{ applied: boolean }> {
  const data = await postData<Raw>(`${BASE}/switch_logic_rule_source_release`, {
    knowledge_base_id: knowledgeBaseId,
    scope: params.scope,
    regulation_id: params.regulationId,
    release_id: params.releaseId,
  });
  return { applied: data?.applied === true };
}

/** 发布解析版本：release 与 applicability revision 在同一个事务里切。 */
export async function publishLogicResolvedRelease(
  knowledgeBaseId: string,
  params: { scope: string; expectedReleaseId: string },
): Promise<LogicReleaseApplyResult> {
  const data = await postData<Raw>(`${BASE}/publish_logic_resolved_release`, {
    knowledge_base_id: knowledgeBaseId,
    scope: params.scope,
    expected_release_id: params.expectedReleaseId,
  });
  return mapApplyResult(data);
}

/** 回滚到历史解析版本：新增一条 release，不复活旧行。 */
export async function rollbackLogicResolvedRelease(
  knowledgeBaseId: string,
  params: { scope: string; targetReleaseId: string; expectedReleaseId: string },
): Promise<LogicReleaseApplyResult> {
  const data = await postData<Raw>(`${BASE}/rollback_logic_resolved_release`, {
    knowledge_base_id: knowledgeBaseId,
    scope: params.scope,
    target_release_id: params.targetReleaseId,
    expected_release_id: params.expectedReleaseId,
  });
  return mapApplyResult(data);
}
