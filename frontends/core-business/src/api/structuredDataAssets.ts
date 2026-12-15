/**
 * 结构化数据资产（阶段一）：文件表格 → semantic 发布。
 *
 * 后端：`/api/v1/knowledge-base/structured-data-assets/*`。
 * 流程固定为「转换预览 → 人工确认 → 发布」：
 * - 预览只读原文件，返回 spec / 样例 / 质量告警，不写任何表；
 * - 发布必须带 `confirmed=true`，并用 `expected_spec_hash` 做乐观锁
 *   （源文件或转换规则变化时后端回 `source_changed`）；
 * - 发布前会在 shadow 表上跑已验证查询的确定性回归，失败保持旧 active；
 * - 回滚通过 active / `__prev` 原子重命名完成。
 */
import { request, getData, postData } from './request';

export interface DataAssetColumnSpec {
  name: string;
  /** 原表列序号（忽略列后仍指向正确源列） */
  source_index?: number;
  source_name: string;
  type: 'numeric' | 'text';
  unit: string;
  /** dimension / metric / ignore（转换编辑器写入） */
  role?: string;
  nullable: boolean;
}

/** 转换编辑器的一列（后端 `transform_columns` 返回建议值）。 */
export interface DataAssetTransformColumn {
  index: number;
  source_name: string;
  header_parts: string[];
  suggested_unit: string;
  suggested_type: 'numeric' | 'text';
  ratio_hint: boolean;
}

export interface DataAssetTransformMeta {
  applied: string[];
  original_fidelity: string;
  original_reasons: string[];
  source_header_levels: number;
  header_rows?: number;
  preface_rows?: number;
  /** 被跳过的标题/图例行文本 + 人工补充的表说明 */
  notes?: string;
  description?: string;
  dropped_summary_rows: number;
  ragged_rows_normalized: number;
  columns: DataAssetTransformColumn[];
  unit_hint_required?: number[];
  /** 本次预览实际应用的转置参数；未转置时后端返回空对象。 */
  transpose?: DataAssetTransform['transpose'];
}

/** 转换覆盖参数：预览与发布必须使用同一份。 */
export interface DataAssetTransform {
  header_rows?: number;
  /** 跳过表格区域顶部的标题/图例/说明行（再识别表头） */
  preface_rows?: number;
  /** 表级说明（数据覆盖范围、图例含义、口径等），随 spec 落库 */
  description?: string;
  exclude_summary_rows?: boolean;
  trim_top?: number;
  trim_bottom?: number;
  /** 横向表转置（指标在行、实体在列）。由预览的 `transpose_suggestion` 一键带入。 */
  transpose?: {
    index_column?: number;
    start_column?: number;
    end_column?: number;
    skip_rows?: number;
    column_names_row?: number;
    entity_name?: string;
    column_names?: string[] | Record<string, string>;
  };
  columns?: Array<{
    index: number;
    name?: string;
    unit?: string;
    type?: 'numeric' | 'text';
    role?: 'dimension' | 'metric' | 'ignore';
  }>;
}

export interface DataAssetQualityIssue {
  code: string;
  column?: string;
  message?: string;
}

export interface DataAssetSpec {
  spec_version: number;
  asset_type: string;
  asset_id: string;
  source: {
    doc_id: string;
    file_name: string;
    sheet: string;
    sheet_index?: number;
    table_index: number;
    origin?: Record<string, unknown>;
    source_hash: string;
    table_sig: string;
    fidelity: string;
  };
  table: {
    schema: string;
    name: string;
    row_count: number;
    column_count: number;
  };
  columns: DataAssetColumnSpec[];
  primary_key: string[];
  quality: {
    warnings: DataAssetQualityIssue[];
    blocking_errors: DataAssetQualityIssue[];
  };
}

export interface DataAssetPreviewResult {
  ok: boolean;
  asset_type: string;
  asset_id: string;
  spec: DataAssetSpec;
  spec_hash: string;
  preview: {
    columns: DataAssetColumnSpec[];
    sample_rows: unknown[][];
    row_count: number;
    warnings: DataAssetQualityIssue[];
    blocking_errors: DataAssetQualityIssue[];
  };
  source: DataAssetSpec['source'];
  /** 本次预览是否应用了转换（二级表头/汇总行/行列归一）。 */
  transform_required?: boolean;
  transform_meta?: DataAssetTransformMeta;
  transform_columns?: DataAssetTransformColumn[];
  /** 横向表识别建议：suggested=true 时前端提示是否转置。 */
  transpose_suggestion?: {
    suggested?: boolean;
    index_column?: number;
    start_column?: number;
    end_column?: number;
    column_names_row?: number;
    skip_rows?: number;
    column_names?: string[];
    entity_name?: string;
    entity_columns?: number;
  };
}

export interface RegressionFailure {
  id: string;
  name: string;
  sql?: string;
  reason: string;
  diffs?: string[];
  expected?: Record<string, unknown>;
  actual?: Record<string, unknown>;
}

export interface RegressionResult {
  checked: number;
  passed: number;
  failed: RegressionFailure[];
  skipped: { id: string; name: string; reason: string }[];
}

export interface SemanticPublication {
  id: string;
  tenant_id: string;
  space_id: string;
  knowledge_base_id: string;
  asset_type: string;
  asset_id: string;
  ingestion_run_id: string;
  semantic_schema: string;
  table_name: string;
  /** 可读展示名（文件名 / Sheet；物理表名仍是 t_...）。 */
  display_name?: string;
  active_version: number;
  source_hash: string;
  build_spec_hash: string;
  row_count: number;
  column_count: number;
  status: string;
  data_source_id?: string;
  source_kind?: string;
  source_batch_id?: string;
  source_schema?: string;
  source_table?: string;
  source_observed_at?: string;
  published_at: string;
  /** 表说明（数据范围/图例/口径），来自入库批次 profile */
  description?: string;
  /** 上一版的转换参数（打开「编辑转换」时用于还原） */
  transform?: DataAssetTransform;
  /** 来源文件/Sheet/表序号（后端按入库批次 manifest 回填） */
  source?: {
    document_id: string;
    file_name: string;
    sheet: string;
    sheet_index?: number;
    table_index: number;
  };
  created_at?: string | null;
  updated_at?: string | null;
}

/** 自动发布跳过/失败留下的待处理记录（GET 列表的 pending）。 */
export interface PendingDataAsset {
  id: string;
  asset_id: string;
  document_id: string;
  status: 'pending_review' | 'failed' | string;
  stage: string;
  error_message: string;
  description?: string;
  reasons?: string[];
  publish_in_progress?: boolean;
  task_id?: string;
  profile?: {
    fidelity?: string;
    reasons?: string[];
    row_count?: number;
    column_count?: number;
  };
  source?: {
    document_id: string;
    file_name: string;
    sheet: string;
    sheet_index?: number;
    table_index: number;
  };
  updated_at?: string | null;
}

export interface DataAssetPublishResult {
  ok: boolean;
  reused?: boolean;
  async?: boolean;
  task_id?: string;
  status?: string;
  row_count?: number;
  catalog_ready?: boolean;
  rolled_back?: boolean;
  regression?: RegressionResult;
  publication?: SemanticPublication;
  spec_hash?: string;
  reason_code?: string;
  stage?: string;
  reason?: string;
  details?: { regression?: RegressionResult } | null;
  blocking_errors?: DataAssetQualityIssue[];
  expected_spec_hash?: string;
  actual_spec_hash?: string;
}

export interface DataAssetRollbackResult {
  ok: boolean;
  rolled_back?: boolean;
  catalog_ready?: boolean;
  publication?: SemanticPublication;
  reason_code?: string;
  reason?: string;
}

export async function listStructuredDataAssets(
  kbId: string,
): Promise<{ items: SemanticPublication[]; pending: PendingDataAsset[] }> {
  const res = await getData<{
    items: SemanticPublication[];
    pending?: PendingDataAsset[];
  }>(
    request.get('/knowledge-base/structured-data-assets', {
      params: { knowledge_base_id: kbId },
    }),
  );
  return { items: res?.items ?? [], pending: res?.pending ?? [] };
}

/** 扫描已就绪表格文件，补建自动发布/待处理记录（存量文档补偿）。 */
export async function scanStructuredDataAssets(kbId: string): Promise<{
  checked: number;
  results: Array<Record<string, unknown>>;
}> {
  return postData<{ checked: number; results: Array<Record<string, unknown>> }>(
    '/knowledge-base/structured-data-assets/scan',
    { knowledge_base_id: kbId },
  );
}

export interface TableRegionSheet {
  sheet_index: number;
  sheet_name: string;
  tables: Array<{
    table_index: number;
    row_count: number;
    column_count: number;
    fidelity: string;
    reasons: string[];
  }>;
}

export async function listDocumentTableRegions(
  kbId: string,
  documentId: string,
): Promise<{ document_id: string; file_name: string; sheets: TableRegionSheet[] }> {
  return postData('/knowledge-base/structured-data-assets/table-regions', {
    knowledge_base_id: kbId,
    document_id: documentId,
  });
}

export async function previewStructuredDataAsset(
  kbId: string,
  documentId: string,
  tableIndex: number,
  transform?: DataAssetTransform,
  sheetIndex = 0,
): Promise<DataAssetPreviewResult> {
  return postData<DataAssetPreviewResult>(
    '/knowledge-base/structured-data-assets/preview',
    {
      knowledge_base_id: kbId,
      document_id: documentId,
      sheet_index: sheetIndex,
      table_index: tableIndex,
      ...(transform ? { transform } : {}),
    },
  );
}

export async function publishStructuredDataAsset(
  payload: {
    knowledge_base_id: string;
    document_id: string;
    sheet_index?: number;
    table_index: number;
    expected_spec_hash: string;
    transform?: DataAssetTransform;
  },
): Promise<DataAssetPublishResult> {
  return postData<DataAssetPublishResult>(
    '/knowledge-base/structured-data-assets/publish',
    { ...payload, confirmed: true },
  );
}

export async function rollbackStructuredDataAsset(
  kbId: string,
  assetId: string,
): Promise<DataAssetRollbackResult> {
  return postData<DataAssetRollbackResult>(
    '/knowledge-base/structured-data-assets/rollback',
    { knowledge_base_id: kbId, asset_id: assetId },
  );
}
