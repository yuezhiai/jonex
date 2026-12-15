import { request, getData } from './request';
import type {
  AccessMethodItem,
  ConnectionItem,
  CreateDataSourcePayload,
  DataSourceInstance,
  SyncResult,
  TestResult,
} from '@/types/dataSource';
import type { ManualDocItem } from '@/types/domainKnowledge';
import { formatLocalDateTime } from '@/utils/dateTime';

interface BackendDataSource {
  id: string;
  tenant_id: string;
  knowledge_base_id: string;
  connection_id?: string | null;
  access_method_id?: string | null;
  access_type: string;
  source_origin?: string;
  name: string;
  config_json: Record<string, any>;
  sync_mode: string;
  status: string;
  last_sync_at?: string | null;
  last_sync_status?: string | null;
  last_sync_message?: string | null;
  document_count: number;
  has_schema?: boolean;
  virtual_active?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
  ingest_key?: string;
  ingest_url?: string;
}

function mapDataSource(b: BackendDataSource): DataSourceInstance {
  return {
    id: b.id,
    knowledgeBaseId: b.knowledge_base_id,
    connectionId: b.connection_id || undefined,
    accessMethodId: b.access_method_id || undefined,
    accessType: b.access_type as DataSourceInstance['accessType'],
    name: b.name,
    sourceOrigin: (b.source_origin as DataSourceInstance['sourceOrigin']) || 'user_added',
    configJson: b.config_json || {},
    syncMode: (b.sync_mode as DataSourceInstance['syncMode']) || 'manual',
    status: (b.status as DataSourceInstance['status']) || 'active',
    lastSyncAt: b.last_sync_at,
    lastSyncStatus: b.last_sync_status,
    lastSyncMessage: b.last_sync_message,
    documentCount: b.document_count || 0,
    hasSchema: b.has_schema === true,
    virtualActive: b.virtual_active === true,
    createdAt: b.created_at,
    updatedAt: b.updated_at,
    ingestKey: b.ingest_key,
    ingestUrl: b.ingest_url,
  };
}

// ── 接入目录（定义页数据，驱动"添加数据源"可选项）──
export async function listAccessMethods(): Promise<AccessMethodItem[]> {
  const res = await getData<{ items: any[] }>(
    request.get('/ecosystem/data-access-methods', { params: { offset: 0, limit: 100 } }),
  );
  return (res.items || [])
    .filter((i) => i.status === 'active')
    .map((i) => ({
      id: i.id,
      name: i.name,
      accessType: i.access_type,
      description: i.description,
      status: i.status,
    }));
}

// ── 数据源实例 CRUD ──
export async function listDataSources(kbId: string): Promise<DataSourceInstance[]> {
  const res = await getData<{ items: BackendDataSource[]; total: number }>(
    request.get('/knowledge-base/data-sources', { params: { knowledge_base_id: kbId } }),
  );
  return (res.items || []).map(mapDataSource);
}

export async function getDataSource(dsId: string): Promise<DataSourceInstance> {
  return mapDataSource(await getData<BackendDataSource>(request.get(`/knowledge-base/data-sources/${dsId}`)));
}

export async function createDataSource(payload: CreateDataSourcePayload): Promise<DataSourceInstance> {
  return mapDataSource(await getData<BackendDataSource>(request.post('/knowledge-base/data-sources', payload)));
}

export async function updateDataSource(
  dsId: string,
  payload: Partial<CreateDataSourcePayload> & { status?: string },
): Promise<DataSourceInstance> {
  return mapDataSource(
    await getData<BackendDataSource>(request.patch(`/knowledge-base/data-sources/${dsId}`, payload)),
  );
}

export async function deleteDataSource(dsId: string): Promise<void> {
  await getData(request.delete(`/knowledge-base/data-sources/${dsId}`));
}

export async function testDataSource(dsId: string): Promise<TestResult> {
  return getData<TestResult>(request.post(`/knowledge-base/data-sources/${dsId}/test`));
}

export async function syncDataSource(dsId: string): Promise<SyncResult> {
  return getData<SyncResult>(request.post(`/knowledge-base/data-sources/${dsId}/sync`));
}

export async function resetIngestKey(dsId: string): Promise<DataSourceInstance> {
  return mapDataSource(
    await getData<BackendDataSource>(request.post(`/knowledge-base/data-sources/${dsId}/reset-ingest-key`)),
  );
}

export interface LineageImportResult {
  imported: number
  skipped: number
  errors: string[]
  /** 全量错误计数（`errors` 只回前 20 条，计数不截断） */
  error_count: number
  total: number
}

export async function importLineageFile(dsId: string, file: File): Promise<LineageImportResult> {
  const form = new FormData()
  form.append('file', file)
  return getData<LineageImportResult>(
    request.post(`/knowledge-base/data-sources/${dsId}/lineage-import`, form),
  )
}

// ── 平台级连接池：知识库这边只**读**（选一个来引用），增删改在 platform-management ──
export async function listConnections(spaceId: string): Promise<ConnectionItem[]> {
  const res = await getData<{ items: ConnectionItem[] }>(
    request.get('/knowledge-base/data-source-connections', {
      params: { space_id: spaceId },
    }),
  );
  return res.items || [];
}

/**
 * 由该数据源的库表结构生成**这个知识库自己那份** schema（别的库不受影响）。
 *
 * 生成失败（`SCHEMA_GEN_BACKEND=remote` 时 `ONTO_INTEL_BASE` 不可达也走这里）
 * 后端会抛 400 并把原因写在 message 里，
 * 调用方照原样 `message.error(err.message)` 展示即可。
 */
export async function generateDataSourceSchema(
  dsId: string,
  options: { preserveManual?: boolean } = {},
): Promise<{
  schema_version?: number;
  stats?: Record<string, unknown>;
  warnings?: string[];
  preserve_manual?: boolean;
  merge?: {
    entities_kept: number;
    entities_added: number;
    entities_removed: number;
    attributes_kept: number;
    attributes_added: number;
    attributes_removed: number;
    relations_kept: number;
    relations_added: number;
    relations_removed: number;
  } | null;
}> {
  return getData(request.post(`/knowledge-base/data-sources/${dsId}/generate-schema`, {
    ...(options.preserveManual === undefined
      ? {}
      : { preserve_manual: options.preserveManual }),
  }));
}

// ── 阶段二 A：外部 PostgreSQL 虚拟语义发布 ──
export interface VirtualPublicationColumn {
  name: string;
  type?: string;
  nullable?: boolean;
  comment?: string | null;
  is_pk?: boolean;
}

export interface VirtualPublicationTable {
  name: string;
  schema?: string;
  comment?: string | null;
  primary_key?: string[];
  foreign_keys?: Array<{
    column: string;
    ref_table: string;
    ref_column: string;
  }>;
  columns: VirtualPublicationColumn[];
}

export interface VirtualPublicationJoin {
  left_table: string;
  left_column: string;
  right_table: string;
  right_column: string;
}

export interface VirtualPublicationLimits {
  statement_timeout_ms: number;
  max_rows: number;
  max_concurrency: number;
  max_tables: number;
  max_joins: number;
}

export interface VirtualPublicationExclusions {
  tables: string[];
  columns: Record<string, string[]>;
}

export interface VirtualPublicationDiff {
  has_previous: boolean;
  added_tables: string[];
  removed_tables: string[];
  added_columns: Array<{ table: string; column: string; type: string }>;
  removed_columns: Array<{ table: string; column: string }>;
  type_changed_columns: Array<{
    table: string;
    column: string;
    from: string;
    to: string;
  }>;
  has_changes: boolean;
}

export interface VirtualPublicationPreview {
  data_source_id: string;
  knowledge_base_id: string;
  engine: string;
  database: string;
  schema_name: string;
  reader_role: string;
  readonly_ready: boolean;
  tables: VirtualPublicationTable[];
  suggested_joins: VirtualPublicationJoin[];
  default_limits: VirtualPublicationLimits;
  semantic_mode?: string;
  /** 上一版黑名单：新表默认纳入，人只维护例外。 */
  contract_exclusions?: VirtualPublicationExclusions;
  previous_publication?: {
    id: string;
    version: number;
    status: 'active' | 'archived';
    published_at?: string | null;
    table_allowlist: string[];
    column_contract: Record<string, Array<Record<string, unknown>>>;
  } | null;
  source_changed?: boolean;
  source_catalog_hash?: string | null;
  /** 上一版契约 vs 当前契约的差异；没有上一版时为空。 */
  diff?: VirtualPublicationDiff | null;
}

export interface VirtualPublicationColumnSuggestion {
  table: string;
  column: string;
  display_name: string;
  unit: string;
  precision: string;
  dimension: string;
  confidence: 'high' | 'medium' | 'low';
}

export interface VirtualPublication {
  id: string;
  knowledge_base_id: string;
  data_source_id: string;
  schema_name: string;
  table_allowlist: string[];
  column_contract: Record<string, Array<Record<string, unknown>>>;
  join_allowlist: VirtualPublicationJoin[];
  reader_role: string;
  limits: VirtualPublicationLimits;
  status: 'active' | 'archived';
  version: number;
  contract_meta?: {
    exclusions?: VirtualPublicationExclusions;
    catalog?: Record<string, unknown>;
  };
  source_catalog_hash?: string | null;
  published_by?: string | null;
  published_at?: string | null;
  last_tested_at?: string | null;
  reason_code?: string | null;
  reason?: string | null;
}

export async function previewVirtualPublication(
  dsId: string,
  payload: { knowledge_base_id: string; schema_name: string },
): Promise<VirtualPublicationPreview> {
  return getData(
    request.post(
      `/knowledge-base/data-sources/${dsId}/virtual-publications/preview`,
      payload,
    ),
  );
}

export async function inferVirtualPublicationColumns(
  dsId: string,
  payload: {
    knowledge_base_id: string;
    schema_name: string;
    tables: string[];
  },
): Promise<{
  columns: VirtualPublicationColumnSuggestion[];
  warnings: string[];
}> {
  return getData(
    request.post(
      `/knowledge-base/data-sources/${dsId}/virtual-publications/infer-columns`,
      payload,
      { timeout: 180000 },
    ),
  );
}

export async function publishVirtualPublication(
  dsId: string,
  payload: {
    knowledge_base_id: string;
    schema_name: string;
    /** 黑名单：只传要排除的表/列；不传 = 整 schema 全量发布。 */
    contract_exclusions?: VirtualPublicationExclusions;
    /** 旧白名单（兼容旧客户端；新前端不再发送）。 */
    table_allowlist?: string[];
    column_contract?: Record<string, Array<Record<string, unknown>>>;
    join_allowlist?: VirtualPublicationJoin[];
    limits?: Partial<VirtualPublicationLimits>;
  },
): Promise<VirtualPublication> {
  return getData(
    request.post(`/knowledge-base/data-sources/${dsId}/virtual-publications`, payload),
  );
}

export async function listVirtualPublications(
  dsId: string,
  kbId: string,
): Promise<VirtualPublication[]> {
  const res = await getData<{ items: VirtualPublication[] }>(
    request.get(`/knowledge-base/data-sources/${dsId}/virtual-publications`, {
      params: { knowledge_base_id: kbId },
    }),
  );
  return res.items || [];
}

export async function archiveVirtualPublication(
  publicationId: string,
  kbId: string,
): Promise<VirtualPublication> {
  return getData(
    request.post(`/knowledge-base/virtual-publications/${publicationId}/archive`, {
      knowledge_base_id: kbId,
    }),
  );
}

// ── 阶段二 B：外部 PostgreSQL 受管入湖 ──
export interface ManagedIngestionColumn {
  name: string;
  type: string;
  comment?: string | null;
  is_pk?: boolean;
}

export interface ManagedIngestionPreview {
  data_source_id: string;
  knowledge_base_id: string;
  engine: string;
  source_schema: string;
  source_table: string;
  source_columns: ManagedIngestionColumn[];
  source_primary_key: string[];
  primary_key_mode: 'source' | 'manual' | '_row_id';
  target_schema: string;
  target_table: string;
  asset_id: string;
  source_catalog_hash: string;
  reader_role: string;
}

export interface ManagedIngestionBatch {
  id: string;
  knowledge_base_id: string;
  data_source_id: string;
  asset_id: string;
  source_schema: string;
  source_table: string;
  status: string;
  stage: string;
  mode: string;
  source_snapshot_hash: string;
  build_spec_hash: string;
  row_count: number;
  column_count: number;
  source_observed_at: string;
  task_center_task_id: string;
  execution_id: string;
  error_message: string;
  started_at: string;
  finished_at: string;
  raw_manifest: Record<string, unknown>;
}

export async function previewManagedPublication(
  dsId: string,
  payload: {
    knowledge_base_id: string;
    schema_name: string;
    table_name: string;
    columns?: string[];
    primary_key?: string[];
  },
): Promise<ManagedIngestionPreview> {
  return getData(
    request.post(
      `/knowledge-base/data-sources/${dsId}/managed-publications/preview`,
      payload,
    ),
  );
}

export async function createManagedPublication(
  dsId: string,
  payload: {
    knowledge_base_id: string;
    schema_name: string;
    table_name: string;
    columns: string[];
    primary_key?: string[];
    column_contract?: Record<string, Record<string, unknown>>;
  },
): Promise<{ batch_id: string; task_id: string; asset_id: string }> {
  return getData(
    request.post(`/knowledge-base/data-sources/${dsId}/managed-publications`, payload),
  );
}

export async function refreshManagedPublication(
  publicationId: string,
  kbId: string,
): Promise<{ batch_id: string; task_id: string; asset_id: string }> {
  return getData(
    request.post(`/knowledge-base/managed-publications/${publicationId}/refresh`, {
      knowledge_base_id: kbId,
    }),
  );
}

export async function listManagedIngestionBatches(
  kbId: string,
  dataSourceId = '',
): Promise<ManagedIngestionBatch[]> {
  const res = await getData<{ items: ManagedIngestionBatch[] }>(
    request.get('/knowledge-base/managed-ingestion-batches', {
      params: { knowledge_base_id: kbId, data_source_id: dataSourceId },
    }),
  );
  return res.items || [];
}

/** 读该数据源的库表结构（生成前看表数；受管入湖用它填表名下拉）。 */
export async function readDataSourceCatalog(
  dsId: string,
  schemaName?: string,
): Promise<{
  engine: string;
  database: string;
  stats: { tables: number; columns: number; columns_with_comment: number };
  tables?: Array<{
    name: string;
    schema?: string;
    comment?: string | null;
    columns?: Array<{ name: string; type: string }>;
  }>;
}> {
  return getData(request.get(`/knowledge-base/data-sources/${dsId}/catalog`, {
    params: schemaName?.trim() ? { schema_name: schemaName.trim() } : undefined,
  }));
}

// ── 数据源同步/接收文档（后端 /documents 暂不按 ds 过滤，前端按 metadata 过滤）──
// 返回与手动上传页一致的 ManualDocItem，便于复用状态链渲染 / 查看 / 删除。
export async function listDataSourceDocuments(
  kbId: string,
  dsId: string,
  t?: (key: string) => string,
): Promise<ManualDocItem[]> {
  const res = await getData<{ items: any[] }>(
    request.get('/knowledge-base/documents', { params: { knowledge_base_id: kbId, page: 1, page_size: 100 } }),
  );
  const _t = t || ((key: string) => key);
  const fmtSize = (b?: number) =>
    typeof b === 'number' ? (b >= 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.round(b / 1024)} KB`) : '-';
  const statusText = (s: string) =>
    s === 'ready'
      ? `${_t('common.statusImported')}·${_t('common.statusParsing')}·${_t('common.statusCompiling')}`
      : s === 'parsing'
        ? `${_t('common.statusImported')}·${_t('common.statusParsing')}`
        : s === 'pending'
          ? _t('common.statusImported')
          : s;
  return (res.items || [])
    .filter((d) => (d.metadata || {}).data_source_id === dsId)
    .map((d) => {
      const meta = d.metadata || {};
      return {
        id: d.id,
        name: d.file_name,
        type: ((d.file_name || '').split('.').pop() || '').toUpperCase(),
        size: fmtSize(d.file_size),
        uploader: (meta.uploader as string) || 'system',
        uploadTime: formatLocalDateTime(d.created_at),
        status: statusText(d.status),
        docStatus: d.status,
        ontologyStatus: d.ontology_status,
        errorMessage: d.error_message,
        // 失败原因代号 + 参数：三个数据源页共用这张映射，缺了它们「存代号、按语言渲染」
        // 在这些页面就失效（只能显示后端冻住的那句话，不随 UI 语言走）。
        errorCode: d.error_code,
        errorParams: d.error_params,
        ontologyError: d.ontology_error,
        knowledgeBaseId: kbId,
        dataSourceType: d.data_source_type,
        // 数据源同步列表不展示相似提示；后端即便带出也按「无提示」处理。
        similarityHint: null,
      };
    });
}
