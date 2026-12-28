export type DomainKnowledgeStatus = 'synced' | 'syncing' | 'failed' | 'disabled';

export type DomainKnowledgeSourceType = 'api' | 'api_push' | 'storage' | 'file';

export interface DomainKnowledgeSpace {
  id: string;
  name: string;
  /**
   * 空间下是否存在启用的领域服务（与后端检索可用性判定同源）。
   * **仅 `scope=search` 时后端返回**；不带 scope 的调用拿不到该字段 ——
   * undefined 表示「后端未提供」，调用方不得据此判定为「无启用服务」。
   */
  has_enabled_service?: boolean;
}

export interface DomainKnowledgeItem {
  id: string;
  name: string;
  spaceId: string;
  spaceName: string;
  dataSourceTypes: DomainKnowledgeSourceType[];
  documentCount: number;
  status: DomainKnowledgeStatus;
  updatedAt: string;
  ownerName?: string;
  description?: string;
  /**
   * [jonex] 知识库类型。创建时选定后不可变。
   * 列表标签与编辑弹窗的只读展示依赖它；后端缺省/未知时按 lightrag 处理。
   */
  kbType?: KnowledgeBaseType; /** 授权共享标识：仅真正靠 KB 授权才看到的 KB 为 true */
  grant_shared?: boolean;
  /** 该 KB 的权限管理权 */
  can_manage_permissions?: boolean;
  /** KB 写权限（额外含授权 editor）——列表页编辑/操作按钮依据 */
  can_write?: boolean;
  /** 结构化开关（创建时选定）：关闭时隐藏 schema / 血缘 / ETL / 治理等页签；
      「数据源」页签不受它控制，恒展示（接数据是基础知识库能力） */
  structuredEnabled?: boolean;
  /** 解析完成后自动发布 verified 简单单表（缺省 true）。 */
  autoPublishVerifiedTables?: boolean;
  /** KB 级相似检测开关（缺省 false）。 */
  similarityCheckEnabled: boolean;
  /** KB 级相似阈值（0.5~0.999）；null = 继承全局默认。 */
  similarityCheckThreshold: number | null;
  /** 抽象 Schema 自动增量开关。 */
  abstractAutoIncremental?: boolean;
}

export interface DomainKnowledgeListParams {
  keyword?: string;
  spaceId?: string;
  status?: DomainKnowledgeStatus;
  sourceType?: DomainKnowledgeSourceType;
  page: number;
  pageSize: number;
  sortField?: 'updatedAt' | 'documentCount' | 'name';
  sortOrder?: 'ascend' | 'descend';
  /**
   * [jonex] 可见口径：`manage`（默认，管理面）= 我管的空间 ∪ 授权 KB；
   * `search`（检索面）= 可见空间 ∪ 授权 KB。
   * 两者差别只在**空间 member** —— 检索面要传 `search`，否则拿不到 KB。
   * 不传时后端按 `manage` 处理，管理面行为不受影响。
   */
  scope?: 'manage' | 'search';
}

export interface PaginationResult<T> {
  list: T[];
  pagination: {
    page: number;
    pageSize: number;
    total: number;
  };
}

/**
 * 知识库资源身份取值（两级）。
 *
 * [jonex] 权限重构 B3（D1）：原为 `'viewer' | 'editor' | 'kb_manager'` 三级。
 * 两级模型下 **写权限与人员管理权限都只属于 kb_manager，member 只读** ——
 * 没有「能写但不能管人」这一档（原 editor 的位置）。
 *
 * 必须与后端 kb_permission_service.KB_MANAGER / KB_MEMBER 一致：
 * 后端白名单会拒绝旧取值（400），前后端不同步会让 KB 权限页保存失败。
 * 方案 docs/permissions/PERMISSIONS_REDESIGN.md §3.3
 */
export type DomainKnowledgePermissionRole = 'kb_manager' | 'member';

export interface DomainKnowledgePermissionMember {
  userId: string;
  name: string;
  dept: string;
  avatarText: string;
  avatarColor: string;
  role: DomainKnowledgePermissionRole;
}

export interface DomainKnowledgePermissionPayload {
  members: Array<{
    userId: string;
    role: DomainKnowledgePermissionRole;
  }>;
}

export function getStatusTextMap(t: (key: string) => string): Record<DomainKnowledgeStatus, string> {
  return {
    synced: t('domainKnowledge.kbStatus.synced'),
    syncing: t('domainKnowledge.kbStatus.syncing'),
    failed: t('domainKnowledge.kbStatus.failed'),
    disabled: t('domainKnowledge.kbStatus.disabled'),
  };
}

export const statusColorMap: Record<DomainKnowledgeStatus, string> = {
  synced: 'success',
  syncing: 'processing',
  failed: 'error',
  disabled: 'default',
};

/** 知识库类型。lightrag=标准检索型（向量+图谱）；openkb/jonex_wiki=Wiki 编译型（LLM 编译） */
export type KnowledgeBaseType = 'lightrag' | 'openkb' | 'jonex_wiki' | 'jonex_logic';

// ─── Detail Page Types ──────────────────────────────────

export interface DomainKnowledgeDetail {
  id: string;
  name: string;
  spaceId: string;
  spaceName: string;
  documentCount: number;
  entityCount: number;
  relationCount: number;
  compileVersionCount: number;
  status: DomainKnowledgeStatus;
  updatedAt: string;
  /** Neo4j 不可用时为 true，实体/关系数被降级为 0（非真实为 0） */
  ontologyDegraded?: boolean;
  /**
   * 处理管线。llm-wiki 型（openkb/jonex_wiki）的知识库不跑本体抽取，「编译结果」Tab 需换成只读 Wiki 视图。
   * 后端缺省/未知时按 lightrag 处理。
   */
  kbType?: KnowledgeBaseType; /** 该 KB 的权限管理权（空间 owner/manager 或租户管理员）——权限 tab 只读态依据 */
  can_manage_permissions: boolean;
  /** KB 写权限（额外含授权 editor）——详情页各 tab 写操作按钮依据 */
  can_write: boolean;
  /** 结构化开关：false 时详情页隐藏 schema / 血缘 / ETL / 治理等页签并回退 activeTab
      （「数据源」页签恒展示，不参与隐藏） */
  structuredEnabled: boolean;
  /** 解析完成后自动发布 verified 简单单表（缺省 true）。 */
  wikiGenerationPending?: boolean;
  autoPublishVerifiedTables?: boolean;
  /** KB 级相似检测开关（缺省 false）。 */
  similarityCheckEnabled: boolean;
  /** KB 级相似阈值（0.5~0.999）；null = 继承全局默认。 */
  similarityCheckThreshold: number | null;
  /** 动态本体（技能 / 动作抽取）库级开关；缺省 false。只对本体型（lightrag）库有意义。 */
  proceduralExtract?: boolean;
  /** 动态本体进程级总闸是否打开；关着时库级开关能存但不生效。 */
  proceduralExtractAvailable?: boolean;
  /** 写图前调用抽取期工具（TBox 里的 catalog: 声明）库级开关；缺省 false。 */
  extractToolCalls?: boolean;
  /** 抽取期工具进程级总闸是否打开；关着时库级开关能存但不生效。 */
  extractToolCallsAvailable?: boolean;
  /** 抽象 Schema 自动增量：源 Schema 变化后自动更新概念候选并直接 active（只增不删）。 */
  abstractAutoIncremental?: boolean;
}

/** 文档列表相似提示（后端 similarity_hint，解析完成后写入）。 */
export interface SimilarityHint {
  targetDocumentId: string;
  targetFileName: string;
  similarity: number;
}

/** 基于解析内容的相似建议（待用户 dismiss / merge）。 */
export interface SimilaritySuggestion {
  id: string;
  targetDocumentId: string;
  targetFileName: string;
  similarity: number;
  method: string;
  canMerge: boolean;
  blockReason: string | null;
  /** 源文档自身不可合并的原因（如仍在解析/编译中）；独立于 blockReason。 */
  sourceBlockReason: string | null;
}

export interface DataSourceConfig {
  id: string;
  name: string;
  /** 来源：系统自动创建（上传默认源 / 语义发布）或用户手动接入 */
  sourceOrigin?: 'system_upload' | 'semantic_publish' | 'user_added';
  type: string;
  accessType: string;
  configJson: Record<string, any>;
  /** 是否已有编译 Schema（有则不再显示「生成 Schema」）。 */
  hasSchema?: boolean;
  /** 是否存在 active 虚拟语义发布。 */
  virtualActive?: boolean;
  docs: number;
  status: string;
  desc: string;
  iconType: 'api' | 'upload' | 'storage' | 'database';
  iconBg: string;
  iconColor: string;
  path: string;
  knowledgeBaseId: string;
}

export interface ParserFileConfig {
  type: string;
  iconType: 'pdf' | 'word' | 'excel' | 'ppt' | 'image' | 'audio' | 'video';
  iconColor: string;
  parser: string;
  status: string;
  knowledgeBaseId: string;
}

export interface OntologyTemplate {
  id: string;
  type: string;
  attrs: string;
  relations: string;
  version: string;
  status: string;
  knowledgeBaseId: string;
}

export type ValidationSeverity = '高' | '中' | '低';

export interface ValidationRule {
  id: string;
  name: string;
  entity: string;
  condition: string;
  severity: ValidationSeverity;
  status: string;
  knowledgeBaseId: string;
}

export const severityColorMap: Record<ValidationSeverity, string> = {
  高: 'error',
  中: 'warning',
  低: 'processing',
};

/** severity → translation key 映射（供 t() 使用） */
export const severityLabelKey: Record<ValidationSeverity, string> = {
  高: 'validation.severity.high',
  中: 'validation.severity.medium',
  低: 'validation.severity.low',
};

export interface PromptTemplate {
  id: string;
  name: string;
  stage: string;
  model: string;
  author: string;
  date: string;
  status: string;
  knowledgeBaseId: string;
}

export interface CompileEntity {
  id: string;
  name: string;
  type: string;
  attrs: number;
  relations: number;
  createdAt: string;
  knowledgeBaseId: string;
}

export interface EntityListParams {
  keyword?: string;
  entityType?: string;
  page: number;
  pageSize: number;
  knowledgeBaseId: string;
}

export interface EntityDistribution {
  label: string;
  pct: number;
  count: number;
  color: string;
}

export interface RelationDistribution {
  label: string;
  pct: number;
  count: number;
  color: string;
}

export interface LogicRule {
  id: string;
  name: string;
  type: string;
  condition: string;
  conclusion: string;
  confidence: string;
  status: string;
  knowledgeBaseId: string;
}

export interface RuleTextSegment {
  text: string;
  bold?: boolean;
  color?: string;
}

export interface ActionRule {
  id: string;
  name: string;
  status: string;
  triggerIconType: string;
  triggerIconBg: string;
  triggerIconColor: string;
  triggerLabel: string;
  triggerText: RuleTextSegment[];
  actionIconType: string;
  actionIconBg: string;
  actionIconColor: string;
  actionLabel: string;
  actionText: RuleTextSegment[];
  knowledgeBaseId: string;
}

export interface DomainKnowledgeResultStats {
  entityCount: number;
  relationCount: number;
  compileVersionCount: number;
  sourceFileCount: number;
}

// ─── 领域知识结果 V2 — 真实后端 API 类型 ──────────────────

/** Kb 维度统计（ontology/statistics） */
export interface OntologyStatistics {
  knowledge_base_id: string;
  knowledge_base_name: string;
  /** 知识库最后更新时间（ISO 字符串，来自 PG knowledge_info.updated_at），无则为 null */
  last_update_time?: string | null;
  source_file_count: number;
  ontology_instance_count: number;
  ontology_relation_count: number;
  /** Neo4j 不可用时为 true，本体计数降级为 0（PG 侧统计仍有效） */
  ontology_degraded?: boolean;
}

/** 实体类型聚合（ontology/entity-types item） */
export interface OntologyInstanceSummary {
  name: string;
  type: string;
  display_name: string;
  description: string;
  status: string;
  build_status: string;
  instance_count: number;
  attributes: Array<{ name: string; display_name: string; type: string; description?: string }>;
}

/** 关系类型聚合（ontology/relation-types item） */
export interface RelationInstanceSummary {
  name: string;
  display_name: string;
  description: string;
  source: string;
  target: string;
  source_display_name: string;
  target_display_name: string;
  cardinality: string;
  status: string;
  build_status: string;
  instance_count: number;
}

/** 实体类型列表响应（ontology/entity-types） */
export interface OntologyEntityTypesResponse {
  items: OntologyInstanceSummary[];
  total: number;
  /** Neo4j 不可用时为 true：仍返回 compiled schema 类型，但 instance_count 降级为 0 */
  degraded?: boolean;
  /** 降级原因（后端固定文案，不含原始错误信息） */
  degraded_reason?: string;
}

/** 关系类型列表响应（ontology/relation-types） */
export interface OntologyRelationTypesResponse {
  items: RelationInstanceSummary[];
  total: number;
  /** Neo4j 不可用时为 true：仍返回 compiled schema 类型，但 instance_count 降级为 0 */
  degraded?: boolean;
  /** 降级原因（后端固定文案，不含原始错误信息） */
  degraded_reason?: string;
}

/** 本体实例行（Neo4j 实体） */
export interface OntologyInstanceRow {
  name: string;
  type: string;
  aliases: string[];
  attributes: Record<string, unknown> | null;
  description: string;
  confidence: number | null;
  doc_ids: string[];
}

/** 本体实例列表查询参数 */
export interface OntologyInstanceListParams {
  kbId: string;
  entityType?: string;
  keyword?: string;
  page?: number;
  pageSize?: number;
  docId?: string;
}

/** 关系实例行（Neo4j ONT_REL 关系） */
export interface RelationInstanceRow {
  source: string;
  source_type: string;
  relation_type: string;
  target: string;
  target_type: string;
  attributes: Record<string, unknown> | null;
  confidence: number | null;
}

/** 关系实例列表查询参数 */
export interface RelationInstanceListParams {
  kbId: string;
  relationType?: string;
  sourceName?: string;
  targetName?: string;
  sourceType?: string;
  targetType?: string;
  keyword?: string;
  page: number;
  pageSize: number;
  docId?: string;
}

// ═══════════════════════════════════════════════════════════
// ─── 本体实例/关系 CRUD 类型 ───
// ═══════════════════════════════════════════════════════════

/** 本体实例更新字段：名称/别名/描述/属性 */
export interface OntologyInstanceUpdates {
  name?: string;
  aliases?: string[];
  description?: string;
  attributes?: Record<string, unknown>;
}

/** 更新本体实例请求体（PUT /ontology/instances/{entity_type}/{canonical_name}） */
export interface UpdateOntologyInstanceRequest {
  updates: OntologyInstanceUpdates;
}

/** 更新本体实例响应 */
export interface UpdateOntologyInstanceResponse {
  updated: boolean;
  /** 本次更新是否因目标键已存在而合并到同名实体（仅改类型时可能为 true） */
  merged?: boolean;
}

/** 删除本体实例响应 */
export interface DeleteOntologyInstanceResponse {
  deleted: boolean;
}

/** 创建本体实例请求体 */
export interface CreateOntologyInstanceRequest {
  knowledge_base_id: string;
  entity_type: string;
  name: string;
  aliases?: string[];
  description?: string;
  attributes?: Record<string, unknown>;
  /** 来源文档 ID：文档结果页创建时传（实例归属该文档）；KB 级资产页不传 */
  document_id?: string;
}

/** 创建本体实例响应（返回已创建的实例行） */
export type CreateOntologyInstanceResponse = OntologyInstanceRow;

// ─── 本体关系 CRUD ───

/** 本体关系更新字段：关系类型/属性 */
export interface OntologyRelationUpdates {
  relation_type?: string;
  attributes?: Record<string, unknown>;
}

/** 更新本体关系请求体 */
export interface UpdateOntologyRelationRequest {
  knowledge_base_id: string;
  source_entity_type: string;
  source_canonical_name: string;
  relation_type: string;
  target_entity_type: string;
  target_canonical_name: string;
  updates: OntologyRelationUpdates;
}

/** 更新本体关系响应 */
export interface UpdateOntologyRelationResponse {
  updated: boolean;
}

/** 删除本体关系请求体 */
export interface DeleteOntologyRelationRequest {
  knowledge_base_id: string;
  source_entity_type: string;
  source_canonical_name: string;
  relation_type: string;
  target_entity_type: string;
  target_canonical_name: string;
}

/** 删除本体关系响应 */
export interface DeleteOntologyRelationResponse {
  deleted: boolean;
}

/** 创建本体关系请求体 */
export interface CreateOntologyRelationRequest {
  knowledge_base_id: string;
  source_entity_type: string;
  source_canonical_name: string;
  relation_type: string;
  target_entity_type: string;
  target_canonical_name: string;
  attributes?: Record<string, unknown>;
}

/** 创建本体关系响应 */
export type CreateOntologyRelationResponse = RelationInstanceRow;

/** 图谱节点（来自 Neo4j OntologyEntity，id 为 type:name 复合键） */
export interface OntologyGraphNode {
  id: string;
  name: string;
  type: string;
  aliases: string[];
  attributes: Record<string, unknown> | null;
  description: string;
  confidence: number | null;
  doc_ids: string[];
}

/** 图谱边（来自 Neo4j ONT_REL，源/目标为 canonical_name，需配合 source_type/target_type 构造复合 ID） */
export interface OntologyGraphEdge {
  source: string;
  source_type: string;
  target: string;
  target_type: string;
  label: string;
  confidence: number | null;
}

/** 完整图谱数据 */
export interface OntologyGraphData {
  nodes: OntologyGraphNode[];
  edges: OntologyGraphEdge[];
  /** 全量节点总数（受类型筛选约束，无视 limit） */
  total_nodes: number;
  /** 全量关系总数（受类型筛选约束） */
  total_relations: number;
  /** 全量分类型计数 {entity_type: count}，用于侧栏筛选与总数提示 */
  type_counts: Record<string, number>;
  /** 本次实际返回的节点数 */
  returned_nodes: number;
  /** 本次实际返回的边数 */
  returned_edges: number;
  /** 是否因 limit 被截断 */
  truncated: boolean;
  /** 本次请求的节点上限 */
  limit: number;
  /** Neo4j 不可用时为 true（返回空图） */
  degraded?: boolean;
  /** 降级原因说明 */
  degraded_reason?: string;
}

/** 图谱请求参数 */
export interface OntologyGraphParams {
  limit?: number;
  /** 仅返回这些实体类型的节点 */
  entityTypes?: string[];
  /** 按来源文档过滤节点，只保留 doc_ids 含该文档的实体 */
  documentId?: string;
}

/** 邻域展开返回数据（仅 nodes + edges 增量） */
export interface OntologyNeighborData {
  nodes: OntologyGraphNode[];
  edges: OntologyGraphEdge[];
  /** Neo4j 不可用时为 true（返回空增量） */
  degraded?: boolean;
  /** 降级原因说明 */
  degraded_reason?: string;
}

/** 文件夹项 */
export interface FolderItem {
  id: string;
  name: string;
  knowledge_base_id: string;
  is_preset: boolean;
  sort_order: number;
  /** 该目录下的文档数（is_deleted=0），来自 GET /folders 每项 document_count。 */
  document_count?: number;
  created_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

/** 文件夹列表响应 */
export interface FolderListResponse {
  items: FolderItem[];
  total: number;
}

export interface GraphSummary {
  entityTypeCount: number;
  relationTotalCount: number;
  relationTypeCount: number;
  avgDegree: number;
}

export interface DocumentChunk {
  /** LightRAG chunk 主键（chunk-<md5>），用于选中/列表 key */
  chunk_id: string;
  /** chunk 完整文本内容（原 content_summary 已废弃，请用 content） */
  content: string;
  /** chunk 内容长度（接口字符数；缺失时由正文推导） */
  content_length: number;
  /** chunk token 数 */
  tokens: number | null;
  /** chunk 在原文档中的顺序索引 */
  chunk_order_index: number | null;
  /** LightRAG 内部文档 id（doc-<md5>） */
  full_doc_id: string | null;
  /** file_source 原始字符串（含 tstart=/tend= 时间锚点） */
  file_path: string;
  /** 原始文档展示名（Wiki 编译输入片段）。 */
  file_name?: string;
  /** 视频/音频时间轴起点（秒），来自 file_source tstart= 锚点 */
  time_start: number | null;
  /** 视频/音频时间轴终点（秒），来自 file_source tend= 锚点 */
  time_end: number | null;
  /** 文档页码 */
  page_no: number | null;
  /** 字符位置（起） */
  char_start: number | null;
  /** 字符位置（止） */
  char_end: number | null;
  /** file_source 中的 chunk 索引 */
  chunk_index: number | null;
  /** 创建时间（unix 秒） */
  create_time: number | null;
  /** 更新时间（unix 秒） */
  update_time: number | null;

  // ── 以下为兼容旧字段，新代码不再使用 ──
  /** @deprecated 请用 chunk_id */
  id?: string;
  /** @deprecated 请用 content */
  content_summary?: string;
}

// ─── Parse Quality Types（数据治理 · 解析质量门禁）────────

export type QualityVerdict = 'ok' | 'bad';

/** 列表页批量摘要（不签 md URL）。 */
export interface DocumentQualitySummary {
  document_id: string;
  /** 是否走 jxa 链；false ⇒ 该文档没有解析质量观测。 */
  supported: boolean;
  /** null = 已跑但未产出报告 / 未评估。 */
  verdict: QualityVerdict | null;
  /** 档位为 bad 时的判据名（如 page_yield_zero）。 */
  reasons: string[];
}

/** 详情页单文档报告：`report` 是引擎 `QualityReport.to_dict()` 的整份。 */
export interface DocumentQualityReport {
  supported: boolean;
  document_id: string;
  task_id: string | null;
  status: string | null;
  report: Record<string, unknown> | null;
  /** parse.md 证据的短时预签名 URL（键漂移 / 无 md 时为 null）。 */
  md_url: string | null;
}

// ─── Manual Datasource Types ────────────────────────────

export interface ManualDocItem {
  id: string;
  updatedAt?: string;
  name: string;
  type: string;
  size: string;
  uploader: string;
  uploadTime: string;
  /** 兼容旧展示字符串；新展示改用 docStatus/ontologyStatus 派生 phase（见 utils/docPhase）。 */
  status: string;
  /** 后端原始 status：pending/parsing/ready/failed/deleting/deleted。 */
  docStatus?: string;
  /** 后端原始 ontology_status：pending/extracting/ready/failed。 */
  ontologyStatus?: string;
  /** 解析失败原因（兜底文案；有 `errorCode` 时前端按语言渲染代号）。 */
  errorMessage?: string;
  /** 失败原因代号（后端 `error_code`，如超时）—— 前端按当前语言渲染。 */
  errorCode?: string;
  /** 失败原因参数（`error_code` 的占位符值）。 */
  errorParams?: Record<string, unknown>;
  /** 编译失败原因。 */
  ontologyError?: string;
  /** [jonex] LLM-Wiki 编译状态：NULL/compiling/compiled/stale/failed（顶层字段 llm_wiki_compile_status）。 */
  llmWikiCompileStatus?: string;
  /** [jonex] LLM-Wiki 编译失败原因（顶层字段 llm_wiki_compile_error）。 */
  llmWikiCompileError?: string;
  /** Parsed or unparsed input retained from a confirmed Wiki replacement. */
  stagedWikiReplacement?: boolean;
  /** [jonex] 文档粘性入库后端（后端 extra_metadata.ingest_backend；缺省=老文档按 rag）。
      详情页用它决定是否显示独立的「质量报告」Tab（仅 jonex_anything 有质量观测）。 */
  ingestBackend?: string;
  /** [jonex] 管线类型 lightrag/openkb/jonex_wiki（后端 extra_metadata.kb_type，upload/reparse 时写入）。
      详情页用它随 doc 详情同一次请求到达，消除独立 KB 详情请求慢/失败的竞态窗口
      （「编译结果 tab 首次显示空本体、刷新后才切 Wiki」问题的根因）。 */
  kbType?: KnowledgeBaseType;
  knowledgeBaseId: string;
  /** 文档当前所在目录 id；null/缺省 = 未分类（用于单选迁移禁选当前目录）。 */
  folder_id?: string | null;
  dataSourceType?: string;
  tags?: string[];
  /** 后端原始 mime_type（如 application/pdf, video/mp4）。 */
  mimeType?: string;
  /** 派生的媒体类型：video | document。 */
  mediaType?: 'video' | 'document';
  /** 解析质量：该文档是否走 jxa 链（false/缺省 = 不显示质量档位）。 */
  qualitySupported?: boolean;
  /** 解析质量档位；null = 已跑但未产出报告 / 未评估。 */
  qualityVerdict?: QualityVerdict | null;
  /** 档位为 bad 时的判据名（用于 tooltip）。 */
  qualityReasons?: string[];
  /** 解析完成后命中的相似提示（列表接口带出；详情接口（get_document）当前不返回，恒为 null）。 */
  similarityHint: SimilarityHint | null;
}

export interface ManualDocListParams {
  knowledgeBaseId: string;
  page: number;
  pageSize: number;
  keyword?: string;
  status?: string;
  ontology_status?: string;
  /** 线性状态多选筛选（DocPhase[]，作为后端 phase 多值参数）。 */
  phase?: string[];
  folder_id?: string;
}

/**
 * 文档处理状态统计（GET /knowledge-base/documents/stats）。
 * 互斥四桶：processing + completed + compileFailed + parseFailed = total。
 */
export interface DocumentStatsResult {
  total: number;
  /** 处理中：待解析/解析中/待编译/编译中。 */
  processing: number;
  /** 已完成：status=ready AND ontology=ready。 */
  completed: number;
  /** 编译失败：status=ready AND ontology=failed（仍可搜索）。 */
  compileFailed: number;
  /** 解析失败：status=failed（不可用）。 */
  parseFailed: number;
}

// ─── Backend parse-result types (snake_case) ──────────────

export interface BackendParseResultSummary {
  knowledge_base_id: string;
  tenant_id: string;
  source: string;
  scope_mode: string;
  scope_warning?: string;
  status: string;
  documents_count: number;
  processed_documents_count: number;
  failed_documents_count: number;
  chunks_count: number;
  entities_count: number;
  relationships_count: number;
  compile_versions_count: number;
  last_updated_at: string | null;
  storage_files: Record<string, boolean>;
}

export interface BackendEntityItem {
  id: string;
  name: string;
  type: string;
  description: string;
  source_id: string;
  file_path: string;
  created_at: number | null;
  relations_count: number;
}

export interface BackendGraphSummary {
  nodes_count: number;
  edges_count: number;
  entity_type_count: number;
  relation_type_count: number;
  avg_degree: number;
  entity_type_distribution: { label: string; count: number; pct: number }[];
  relation_distribution: { label: string; count: number; pct: number }[];
}

export interface BackendPaginatedResult<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  scope_mode?: string;
  scope_warning?: string;
}

export type CompiledAttrType = 'string' | 'text' | 'number' | 'date' | 'enum' | 'boolean';
export type CompiledRelationCardinality = 'one_to_one' | 'one_to_many' | 'many_to_one' | 'many_to_many' | 'custom';
export type SchemaMode = 'template_seeded' | 'manual_edited';
export type SchemaSyncStatus = 'synced' | 'outdated';

export interface CompiledSchemaAttribute {
  name: string;
  display_name: string;
  description?: string;
  type: CompiledAttrType;
  required: boolean;
  is_primary_key?: boolean;
  source_attribute_id?: string | null;
}

/** [jonex] P1：TBox 构建技能声明（refine 先于 constrain；skill 带 builtin:/catalog: 前缀） */
export interface ExtractionSkillRef {
  skill: string;
  description?: string;
  /** catalog: 声明专用：工具入参 ← $entity.name / $entity.type / $attr.<属性> / 字面量 */
  inputs?: Record<string, string | number | boolean>;
  /** catalog: refine 专用：属性 ← 工具输出路径（$.data.x） */
  writes?: Record<string, string>;
  /** catalog: constrain 专用：命中即剔除实体 */
  reject_when?: { path: string; equals: string | number | boolean | null };
  /** refine: keep | drop_attr；constrain: keep | reject */
  on_error?: string;
}

export interface ExtractionSkillsConfig {
  refine?: ExtractionSkillRef[];
  constrain?: ExtractionSkillRef[];
}

export interface CompiledSchemaEntityType {
  name: string;
  display_name: string;
  description?: string;
  requirement?: string;
  status?: 'active' | 'inactive';
  aliases: string[];
  source_object_id?: string | null;
  attributes: CompiledSchemaAttribute[];
  /** [jonex] P1：一期只读展示，不做编辑器 */
  extraction_skills?: ExtractionSkillsConfig | null;
}

export interface CompiledSchemaRelationType {
  name: string;
  display_name: string;
  description?: string;
  status?: 'active' | 'inactive';
  aliases: string[];
  source: string;
  target: string;
  source_relation_id?: string | null;
  cardinality: CompiledRelationCardinality;
  /** [jonex] P1：逆关系名（纯声明）；端点多态类型（空数组 = 回落单值） */
  inverse_of?: string | null;
  source_types?: string[];
  target_types?: string[];
  /** [jonex] P0-2：join 键。画布与关系编辑弹窗都**不建模**它们，保存时必须原样保留。 */
  source_column?: string | null;
  target_column?: string | null;
  origin?: string | null;
}

export interface CompiledSchema {
  id?: number;
  tenant_id?: string;
  knowledge_base_id?: string;
  template_domain_id?: string | null;
  template_scenario_id?: string | null;
  source_type?: string;
  source_version: number;
  source_hash?: string | null;
  schema_version: number;
  entity_types: CompiledSchemaEntityType[];
  relation_types: CompiledSchemaRelationType[];
  constraints: Record<string, unknown>[];
  disambiguation: Record<string, unknown>;
  prompt_schema: Record<string, unknown>;
  status: string;
  schema_mode: SchemaMode;
  sync_status: SchemaSyncStatus;
  edited_at?: string | null;
  edited_by?: string | null;
  compiled_at?: string | null;
}

export interface OntologyBinding {
  id: number;
  tenant_id: string;
  knowledge_base_id: string;
  template_domain_id?: string | null;
  template_scenario_id?: string | null;
  source_type: string;
  status: string;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface OntologyTemplateSummary {
  domain_id?: string | null;
  domain_name?: string | null;
  scenario_id?: string | null;
  scenario_name?: string | null;
  source_version?: number | null;
  source_hash?: string | null;
}

export interface OntologyEditorState {
  knowledge_base_id: string;
  binding?: OntologyBinding | null;
  compiled_schema?: CompiledSchema | null;
  current_template?: OntologyTemplateSummary | null;
}

// ─── 编译引擎设置：本体对象/关系/编译步骤/引擎设置 ───────────────

export type OntologyDefStatus = 'active' | 'inactive';

export function getOntologyStatusTextMap(t: (key: string) => string): Record<OntologyDefStatus, string> {
  return {
    active: t('status.active'),
    inactive: t('status.inactive'),
  };
}

/** OntologyDefStatus → translation key */
export const ontologyStatusLabelKey: Record<OntologyDefStatus, string> = {
  active: 'status.active',
  inactive: 'status.inactive',
};

export type OntologyAttrType = '字符串' | '数值' | '日期' | '枚举' | '文本' | '布尔';

export interface OntologyAttribute {
  id: string;
  name: string;
  description?: string;
  type: OntologyAttrType;
  isPrimaryKey: boolean;
  /** 编译 schema 里的属性键（实体 attributes 用的就是它）；只读，新建属性时为空 */
  compiledName?: string;
}

export interface OntologyObjectDef {
  id: string;
  knowledgeBaseId: string;
  name: string;
  description: string;
  attributes: OntologyAttribute[];
  requirement: string;
  status: OntologyDefStatus;
  /** 编译 schema 里的类型名（图里实体的 entity_type）；只读，新建对象时为空 */
  compiledName?: string;
  /**
   * 抽取技能声明（builtin: 与 catalog: 两类）。保存时：undefined = 保留原值；
   * 给了值 = 整份替换（弹窗负责把 builtin: 原样带回来）。
   */
  extractionSkills?: ExtractionSkillsConfig | null;
}

export type OntologyRelationType = '一对一' | '一对多' | '多对一' | '多对多' | '自定义';

export interface OntologyRelationDef {
  id: string;
  knowledgeBaseId: string;
  sourceObject: string;
  name: string;
  targetObject: string;
  description: string;
  relationType: OntologyRelationType;
  status: OntologyDefStatus;
  /** [jonex] P1：compiled schema 新字段的编辑往返载体（display name 口径，保存时反查 code） */
  inverseOf?: string;
  sourceTypes?: string[];
  targetTypes?: string[];
}

export type CompileScope = 'single' | 'whole';
export type CompileTrigger = 'upload' | 'update';

export function getCompileScopeTextMap(t: (key: string) => string): Record<CompileScope, string> {
  return {
    single: t('compile.scope.single'),
    whole: t('compile.scope.whole'),
  };
}

/** CompileScope → translation key */
export const compileScopeLabelKey: Record<CompileScope, string> = {
  single: 'compile.scope.single',
  whole: 'compile.scope.whole',
};

export function getCompileTriggerTextMap(t: (key: string) => string): Record<CompileTrigger, string> {
  return {
    upload: t('compile.trigger.upload'),
    update: t('compile.trigger.update'),
  };
}

/** CompileTrigger → translation key */
export const compileTriggerLabelKey: Record<CompileTrigger, string> = {
  upload: 'compile.trigger.upload',
  update: 'compile.trigger.update',
};

export interface CompileStep {
  id: string;
  knowledgeBaseId: string;
  order: number;
  name: string;
  prompt: string;
  skill: string;
  scope: CompileScope;
  trigger: CompileTrigger;
  template: string;
}

export interface EngineSetting {
  knowledgeBaseId: string;
  semanticModel: string;
}

export type SaveOntologyObjectPayload = Omit<OntologyObjectDef, 'id' | 'knowledgeBaseId'>;
export type SaveOntologyRelationPayload = Omit<OntologyRelationDef, 'id' | 'knowledgeBaseId'>;
export type SaveCompileStepPayload = Omit<CompileStep, 'id' | 'knowledgeBaseId'>;

// ─── 本体约束定义 ───────────────────────────────────────────────

export type ConstraintTargetType = 'entity' | 'attribute' | 'relation';

export function getConstraintTargetTypeTextMap(t: (key: string) => string): Record<ConstraintTargetType, string> {
  return {
    entity: t('compile.constraintTargetType.entity'),
    attribute: t('compile.constraintTargetType.attribute'),
    relation: t('compile.constraintTargetType.relation'),
  };
}

/** ConstraintTargetType → translation key */
export const constraintTargetTypeLabelKey: Record<ConstraintTargetType, string> = {
  entity: 'compile.constraintTargetType.entity',
  attribute: 'compile.constraintTargetType.attribute',
  relation: 'compile.constraintTargetType.relation',
};

/** compiled_schema.constraints 中的持久化结构（snake_case，与后端一致）。 */
export interface CompiledSchemaConstraint {
  name: string;
  target_type: ConstraintTargetType;
  target_code: string;
  target_label?: string | null;
  constraint_type: string;
  expression?: string;
  suggestion?: string;
}

/** 前端 UI 约束模型（camelCase）。name 即唯一键。 */
export interface OntologyConstraint {
  id: string;
  name: string;
  targetType: ConstraintTargetType;
  targetCode: string;
  targetLabel?: string;
  constraintType: string;
  expression?: string;
  suggestion?: string;
}

export type SaveOntologyConstraintPayload = Omit<OntologyConstraint, 'id'>;

// ─── 同义词组（KB 级） ─────────────────────────────────────────

export interface SynonymGroup {
  id: string;
  knowledgeBaseId: string;
  terms: string[];
  canonical?: string | null;
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface SynonymListResult {
  items: SynonymGroup[];
  total: number;
  page: number;
  pageSize: number;
}

export interface SynonymImportResult {
  created: number;
  skipped: number;
  failed: { index: number; reason: string }[];
}

/** 本体实例 → 平台可执行工具的绑定 */
export type ToolBindingEntityType = 'Skill' | 'Action';

/** 工具来源：platform = 平台工具目录（租户已启用）/ kb = 本库工具 */
export type ToolSource = 'platform' | 'kb';

export interface ToolBinding {
  id: string;
  knowledgeBaseId: string;
  entityType: ToolBindingEntityType;
  canonicalName: string;
  toolSource: ToolSource;
  toolName: string;
  /** 不可变身份（阶段 D 起绑定只认这两个字段） */
  toolProvider?: string | null;
  toolId?: string | null;
  referenceId?: string | null;
  /** 工具显示名；工具不可用时为 null */
  toolLabel: string | null;
  paramMapping: Record<string, unknown>;
  enabled: boolean;
  /** 允许知识库问答自动调用（另需总闸开启、判定 allow、工具声明只读） */
  qaCallable: boolean;
  /** 是否参与执行：只有 Action 绑定参与；存量 Skill 绑定是历史数据 */
  executable: boolean;
  /** 工具在本租户是否可用（已发布且已启用） */
  toolAvailable: boolean;
  /** 绑定的工具是否声明了只读 */
  toolReadOnly: boolean;
  /** 绑定目标在本体中是否存在；本体不可用时为 null（未知） */
  targetExists: boolean | null;
  /** 必填参数由调用方提供（未映射的同名透传，或显式 $input） */
  callerSupplied: string[];
  createdAt?: string | null;
  updatedAt?: string | null;
}

export interface ToolBindingListResult {
  items: ToolBinding[];
  total: number;
  page: number;
  pageSize: number;
}

export interface BindableTool {
  /** 不可变身份（阶段 D 起绑定写作用它） */
  id?: string;
  /** business_domain | knowledge_base */
  provider?: string;
  source: ToolSource;
  toolName: string;
  name: string;
  description: string;
  inputSchema: Record<string, any>;
  outputSchema: Record<string, any>;
  /** 工具是否声明了只读 */
  readOnly: boolean;
}

export interface MappingPreviewAttribute {
  name: string;
  hasValue: boolean;
}

export interface MappingPreview {
  status: 'ok' | 'action_not_found' | 'ontology_unavailable' | 'tool_unavailable' | 'invalid_mapping';
  statusMessage: string | null;
  action: { name: string; found: boolean; attributes: MappingPreviewAttribute[] };
  tool: {
    source: ToolSource;
    toolName: string;
    name: string | null;
    readOnly: boolean;
    available: boolean;
    inputSchema: Record<string, any>;
  };
  mapping: Record<string, unknown>;
  parameters: {
    resolved: Record<string, unknown>;
    inputRefs: Record<string, string>;
    unresolvedAttrs: string[];
  };
  required: string[];
  callerSupplied: string[];
  emptyAttr: string[];
  unknownKeys: string[];
  inputSchemaDeclared: boolean;
  warnings: string[];
  errors: string[];
}

export type BindingMappingProvenance = 'rule' | 'ai' | 'user';

export interface BindingMappingSuggestion {
  param: string;
  value: unknown;
  provenance: 'rule' | 'ai';
  confidence: number;
  reason: string;
}

export interface BindingMappingOption {
  label: string;
  value: string;
  recommended: boolean;
}

export interface BindingMappingQuestion {
  id: string;
  question: string;
  options: BindingMappingOption[];
  allowFreeText: boolean;
}

export interface BindingMappingProposal {
  assistSessionId: string;
  status:
    | 'ready'
    | 'needs_input'
    | 'invalid'
    | 'disabled'
    | 'tool_unavailable'
    | 'ontology_unavailable'
    | 'action_not_found'
    | 'failed';
  round: number;
  contextHash: string | null;
  mappings: BindingMappingSuggestion[];
  questions: BindingMappingQuestion[];
  warnings: string[];
  error: string | null;
}

/** 本库工具运行时的列表摘要 */
export interface KbToolRuntimeBrief {
  type: 'echo' | 'api';
  method?: string;
  url?: string;
  authType?: string;
}

/** 知识库工具（KB 级工具目录）：本库登记的可执行 API 工具 */
export interface KbTool {
  id: string;
  knowledgeBaseId: string;
  toolName: string;
  name: string;
  description: string;
  inputSchema: Record<string, any>;
  outputSchema: Record<string, any>;
  /** 完整运行时配置（编辑用）；null = 没有可调入口 */
  runtime: Record<string, any> | null;
  runtimeBrief: KbToolRuntimeBrief | null;
  /** 已保存鉴权凭据（凭据本身任何接口都不回传） */
  hasSecret: boolean;
  enabled: boolean;
  /** 只读声明（登记人显式勾选）；只有只读工具才可能被知识库问答自动调用 */
  readOnly: boolean;
  /** 统一工具注册表：类型（http / echo / model / vision / ocr） */
  kind?: string;
  /** 非密钥能力配置（model 配置 / vision_profile / model_ref） */
  capability?: Record<string, any>;
  /** 最近一次连通性测试 */
  lastTestStatus?: string;
  lastTestErrorCode?: string;
  lastTestAt?: string | null;
  /** 统一工具视图（设计 §7.2）：五个独立运行状态 + 测试态（untested/current/stale/failed） */
  runState?: { runner_available: boolean; configured: boolean; reachable: boolean; enabled: boolean; resolved_for_kb: boolean | null };
  testState?: string;
  lastTestConfigShapeHash?: string;
  createdAt?: string | null;
  updatedAt?: string | null;
}

/** 工具试运行结果 */
export interface KbToolRunResult {
  status: 'executed' | 'failed' | 'no_runtime' | 'invalid_input' | 'tool_unavailable';
  ok: boolean;
  httpStatus?: number | null;
  output?: unknown;
  outputTruncated?: boolean;
  error?: string | null;
  /** 失败细节（如 exec_error 的 message：KeyError: 'a'） */
  message?: string | null;
  stdout?: string;
  missingInputs?: string[];
  durationMs?: number;
}

export interface YamlImportCounts {
  entities: number;
  attributes: number;
  relations: number;
  constraints: number;
}

export interface YamlImportSummary {
  entity_types_count?: number;
  attributes_count?: number;
  relation_types_count?: number;
  constraints_count?: number;
  constraints_mode?: string;
  axioms_count?: number;
  schema_version?: number;
  domain?: string;
  profile?: string;
}

export interface YamlImportIssue {
  code?: string;
  severity?: string;
  params?: Record<string, unknown>;
  target?: { kind?: string; id?: string; field?: string };
}

export interface YamlImportAxiomsResult {
  issues?: YamlImportIssue[];
  affected_rules?: unknown[];
  summary?: Record<string, number>;
}

export interface YamlImportResult {
  dry_run?: boolean;
  summary?: YamlImportSummary;
  warnings?: string[];
  counts?: YamlImportCounts;
  errors?: string[];
  axioms?: YamlImportAxiomsResult;
  schema_version?: number;
  status?: string;
  lossless?: boolean;
  excluded_items?: string[];
  preserved_extensions?: string[];
  blocking_unsupported_sections?: string[];
  identity_mappings?: Array<{ kind?: string; name?: string | null; old_id?: string | null; new_id?: string }>;
}

export interface CompiledSchemaExportResult {
  filename: string;
  yaml_text: string | null;
  warnings?: string[];
  lossless?: boolean;
  excluded_items?: string[];
  preserved_extensions?: string[];
  blocking_unsupported_sections?: string[];
  identity_mappings?: Array<{ kind?: string; name?: string | null; old_id?: string | null; new_id?: string }>;
  profile?: string;
  format_version?: number;
  identity_migration_required?: boolean;
  missing_identity?: unknown[];
  schema_fingerprint?: string;
}

export interface IdentityMigrationResult {
  dry_run: boolean;
  schema_version: number;
  identity_mappings: Array<{ kind?: string; name?: string | null; old_id?: string | null; new_id?: string }>;
  requires_migration: boolean;
}

// ── OpenKB Wiki 只读视图（parse-results/* 数据源）──

/** Wiki 实体/概念行（GET parse-results/entities） */
export interface WikiEntityRow {
  id: string;
  name: string;
  /** OpenKB 自由生成的类型，如 Work / Organization；非本体 schema 的 entity_type */
  type: string;
  description: string;
  /** 该实体在 wikilinks 图中的度数 */
  relationsCount: number;
}

/** Wiki 关系行（GET parse-results/relationships） */
export interface WikiRelationshipRow {
  id: string;
  source: string;
  target: string;
  description: string;
}

/** Wiki 图谱数据（GET parse-results/graph） */
export interface WikiGraphData {
  nodes: { id: string; name: string; type: string; description: string }[];
  edges: { id: string; source: string; target: string }[];
}

// ── [jonex] Wiki 阅读模式（编译结果页）──

/** Wiki 页面内容（GET parse-results/wiki-page） */
export interface WikiSourceImage {
  asset_id: string;
  document_id: string;
  bundle_sha: string;
  source_name: string;
  caption?: string;
  label?: string;
  preview_url?: string;
  display_url?: string;
  original_url?: string;
  width?: number;
  height?: number;
  placement?: 'inline' | 'gallery';
  association_method?: string;
  source_locator?: { page_number?: number; source_position?: number; kind?: string; [key: string]: unknown };
  context_evidence?: {
    path: string; text: string; start_char: number; end_char: number; page_number?: number | null;
  }[];
  usage?: 'illustration' | 'visual_evidence';
  visual_read_id?: string;
}

export interface WikiArticleSourceLink {
  document_id: string;
  label: string;
  page_number?: number;
  time_start?: number;
  time_end?: number;
  spans?: { page_idx: number; bbox: number[]; origin?: string }[];
  context_segments?: { text: string; highlight: boolean }[];
}

export interface WikiPageContent {
  sourceLinks?: Record<string, WikiArticleSourceLink>;
  /** canonical 引擎路径（jonex_wiki 阅读界面用它做页面身份） */
  path: string;
  section: 'summaries' | 'concepts' | 'entities';
  name: string;
  title: string;
  type: string;
  description: string;
  sources: string[];
  content: string;
  // ── [jonex] 阅读侧扩展字段（jonex_wiki 适配器返回；openkb 不返回，故全可选）──
  enginePath?: string;
  stem?: string;
  category?: string;
  aliases?: string[];
  tags?: string[];
  whyVisit?: string;
  limitations?: string[];
  /** 页间链接的 canonical 目标路径（渲染「相关页面」并做有效性校验） */
  links?: string[];
  related?: string[];
  /** 页间链接明细（kind + why_visit）：图谱边标签与悬停说明用 */
  linkMeta?: WikiLinkMeta[];
  /** 表格页列名（列式视图·时间轴矩阵的表头来源之一） */
  fields?: string[];
  /** 引擎 scope（表格页含 sheet / 行列范围：矩阵用它把表头对齐到日期） */
  scope?: Record<string, unknown>;
  /** 与当前发布版本绑定的表格阅读数据；旧发布物可不提供。 */
  tableData?: WikiTableData;
  articleTables?: { page: string; label: string; document_id?: string }[];
  protectedDocuments?: string[];
  /** 页面级 References：该页证据指向的源文档 */
  references?: WikiPageReference[];
  images?: WikiSourceImage[];
  imagesTotal?: number;
  bundleSha?: string;
  imageError?: string;
}

/** 页间链接明细（引擎 frontmatter links 的 kind / why_visit） */
export interface WikiLinkMeta {
  path: string;
  /** navigation / evidence / …（引擎给的链接类型） */
  kind: string;
  whyVisit: string;
}

/** Wiki 页面树条目（后端已结构化，含显示名——不是裸 stem） */
export interface WikiPageItem {
  stem: string;
  title: string;
  type: string;
  description: string;
}

/** Wiki 页面树（GET parse-results/wiki-contents；字段已 camelCase 映射） */
export interface WikiContents {
  summaries: WikiPageItem[];
  concepts: WikiPageItem[];
  entities: WikiPageItem[];
  documentId: string;
}

/**
 * LLM-Wiki 全库页面计数：WikiContents 三个数组的长度。
 *
 * 两个页头（知识库详情页、知识库设置页）的「Wiki 主题 / Wiki 概念」标签、
 * 以及编译资产面板的 tab 计数，用的都是这一份——各自去数一遍会数出两个时刻的快照。
 */
export interface WikiStats {
  /** summaries/ 的页数（摘要页，不入图谱） */
  summaries: number;
  /** concepts/ 的页数 → 页头「Wiki 概念」 */
  concepts: number;
  /** entities/ 的页数 → 页头「Wiki 主题」 */
  entities: number;
}

// ── [jonex] Wiki 阅读界面（jonex_wiki：目录 → 文章 → 溯源 References）──
//
// 与旧「Wiki 页面」只读投影的区别：页面身份改用**引擎 canonical 路径**
// （canteen/lunch-dishes.md），目录由 LLM 起草/调整（后端 wiki_outlines），
// References 直接指向源文档（claims.jsonl 的 document_id）。

/** 阅读侧页面条目（后端 pages[] 每项） */
export interface WikiArticleReading {
  title: string;
  subject?: string;
  heading?: string;
  topics?: { key: string; title: string }[];
  source?: string;
}

export interface WikiReaderPage {
  reading?: WikiArticleReading;
  /** canonical 引擎路径：页面身份（目录 / 链接 / 阅读都用它） */
  path: string;
  title: string;
  /** source=来源摘要 table=表格数据 concept=概念页 */
  type: string;
  /** 首个路径段（阅读分类提示） */
  category: string;
  description: string;
  aliases: string[];
  tags: string[];
  whyVisit: string;
  /** 页面级 References 的源文档数 */
  referenceCount: number;
  /** 表格页列名（列式视图用；非表格页为空数组） */
  fields?: string[];
  /** 引擎 scope（表格页含 sheet / 行列范围） */
  scope?: Record<string, unknown>;
}

/** 目录条目 = 一个引擎页面 */
export interface WikiOutlineEntry {
  path: string;
  title: string;
  role: string;
  category: string;
  note: string;
  order: number;
}

/** 目录节点（主题/小节；unclassified = 未归类兜底分组） */
export interface WikiOutlineNode {
  id: string;
  kind: 'topic' | 'section' | 'unclassified';
  title: string;
  description: string;
  order: number;
  entries: WikiOutlineEntry[];
  children: WikiOutlineNode[];
}

/** LLM 起草/调整后的阅读目录 */
export interface WikiOutline {
  version: number;
  overview: string;
  topics: WikiOutlineNode[];
  pageCount: number;
  coveredCount: number;
}

/** 目录视图（GET /knowledge-base/wiki/outline） */
export interface WikiCompileUsage {
  understanding_input: number;
  understanding_unknown_requests: number;
  writing_input: number;
  batch_input_limit: number;
  batch_final_input_limit: number;
  batches: { name: string; input: number; estimated_input: number; final_input: number; estimated_final_input: number }[];
  recovered: { batch: string; mode: string; reason: string }[];
}

export interface WikiOutlineView {
  compileUsage?: WikiCompileUsage;
  knowledgeBaseId: string;
  bundleSha?: string | null;
  previousRevision?: string | null;
  pageCount: number;
  pages: WikiReaderPage[];
  /** 未生成过目录时为 null（前端引导「生成目录」） */
  outline: WikiOutline | null;
  outlineVersion: number;
  source: string | null;
  model: string | null;
  instruction: string | null;
  generatedAt: string | null;
  /** 生成目录时的页面清单指纹；与当前不一致即 stale */
  catalogFingerprint: string;
  /** 编译产物已变化 → 目录可能过期 */
  stale: boolean;
  /** 主题地图的边（后端由目录 + 页面分类/标签派生；无目录时为空） */
  topicEdges?: WikiTopicEdge[];
}

/** 主题地图的边：两个主题共享分类/标签 → 连一条边 */
export interface WikiTopicEdge {
  source: string;
  target: string;
  weight: number;
  reasons: string[];
}

/** 「链入本页」条目（反向链接） */
export interface WikiBacklink {
  path: string;
  title: string;
  /** link=frontmatter 页间链接 mention=正文提及 link+mention=两者都有 */
  kind: string;
}

export interface WikiBacklinkResult {
  path: string;
  total: number;
  mentionCount: number;
  items: WikiBacklink[];
}

/** claim 级溯源明细（列式视图·溯源审计） */
export interface WikiClaim {
  claimId: string;
  pagePath: string;
  pageTitle: string;
  text: string;
  excerpt: string;
  chunkId: string;
  startChar: number | null;
  endChar: number | null;
  supportStatus: string;
  documents: { documentId: string; fileName: string; mimeType: string }[];
}

export interface WikiClaimResult {
  total: number;
  items: WikiClaim[];
}

/** 页面级 References 条目（溯源到源文档） */
export interface WikiPageReference {
  documentId: string;
  /** 平台库里的源文档名（引擎只有 document_id） */
  fileName: string;
  mimeType: string;
  originalUrl?: string;
  excerpts: string[];
  claimCount: number;
  startChar: number | null;
  endChar: number | null;
}

// ── [jonex] LLM-Wiki Schema 编译设置（方案 llmwiki-schema-settings-execution-plan §4）──

export interface LlmWikiConceptTypeItem {
  code: string; // 小写 ASCII（[a-z0-9 _-]）
  name: string;
  description?: string;
}

export interface LlmWikiEntityTypeItem {
  code: string; // 小写 ASCII（[a-z0-9 _-]），前端必须校验
  name: string;
  description?: string;
  examples?: string[];
}

/** active LLM-Wiki Schema（后端 get_schema 返回） */
export interface WikiCompositionPlan {
  field: string;
  secondary: 'none' | 'topic' | 'workflow' | 'field' | 'source';
  secondary_field: string;
  object_field: string;
  cross_source: boolean;
  layout: 'auto' | 'encyclopedia' | 'comparison' | 'faq' | 'custom';
  sections: string[];
  multiple: boolean;
  rules: Record<string, { include: string[]; exclude: string[] }>;
  pins: Record<string, string[]>;
}

export interface WikiCompositionItem {
  path: string;
  title: string;
  source: string;
  subject: string;
  excerpt: string;
  truncated: boolean;
  headings: string[];
  manual: string[];
  routes: {primary: string; secondary: string; reason: string}[];
}

export interface WikiCompositionPreview {
  composition: WikiContentComposition;
  mode: 'parsed' | 'published';
  total: number;
  offset: number;
  page_size: number;
  revision?: string | null;
  trial?: { path: string; partial: boolean; sections: { heading: string; text: string; quote: string }[] } | null;
  items: WikiCompositionItem[];
}

export interface WikiContentComposition {
  directory: 'auto' | 'topic' | 'workflow' | 'custom' | 'source' | 'field';
  articles: 'auto' | 'item' | 'topic' | 'source' | 'object';
  plan?: WikiCompositionPlan;
  columns: string[];
  reader: string;
}

export interface LlmWikiSchema {
  id: number;
  knowledge_base_id: string;
  schema_version: number;
  status: 'active' | 'archived';
  sync_status: 'synced' | 'apply_failed';
  schema_name: string;
  language: string;
  model?: string | null;
  entity_types: LlmWikiEntityTypeItem[];
  concept_types: LlmWikiConceptTypeItem[];
  /** 用户自定义追加块（多行 markdown，渲染时原样拼到 AGENTS.md 末尾） */
  agents_md_extra: string;
  agents_md: string;
  composition?: WikiContentComposition | null;
  compile_task_id?: string | null;
  edited_by?: string;
  edited_at?: string;
  applied_at?: string;
  created_at?: string;
  updated_at?: string;
  /** 保存响应附带：本次 schema 变更影响的过期文档数 */
  affected_documents?: number;
}

export interface SaveLlmWikiSchemaPayload {
  knowledge_base_id: string;
  expected_schema_version: number;
  schema_name?: string;
  language?: string;
  model?: string | null;
  entity_types: LlmWikiEntityTypeItem[];
  concept_types: LlmWikiConceptTypeItem[];
  /** 用户自定义追加块（多行 markdown，渲染时原样拼到 AGENTS.md 末尾） */
  agents_md_extra: string;
  composition?: WikiContentComposition;
  generate?: boolean;
}

export interface ImportLlmWikiSchemaPayload {
  knowledge_base_id: string;
  expected_schema_version: number;
  yaml_text: string;
  dry_run?: boolean;
}

export interface RecompileOutdatedResult {
  matched: number;
  submitted: number;
  skipped: number;
  failed: number;
  schema_version: number;
}

// ─── KB 级 compiled schema 生命周期（读时新鲜度 / 重编译预览）────────

/** 新鲜度判定（读时计算，不落列、不自动重编译）。 */
export type CompiledSchemaFreshness =
  | 'missing'
  | 'seeded'
  | 'outdated'
  | 'manual_edited'
  | 'abstract_projection';

/** `GET /ontology/compiled-schema/status` 的响应。 */
export interface CompiledSchemaStatus {
  /**
   * 存储行的完整快照；无存储行时为 null。
   *
   * 放宽为 Partial：YAML 兜底 / 抽象投影等只读视图不保证 CompiledSchema 的
   * 全部字段（例如 source_type、schema_version），按完整类型声明会让消费方
   * 误以为字段一定存在。
   */
  schema: Partial<CompiledSchema> | null;
  freshness: CompiledSchemaFreshness;
  source_type?: string | null;
  source_version?: number | null;
  source_hash?: string | null;
  schema_version?: number | null;
  compiled_at?: string | null;
  edited_at?: string | null;
  edited_by?: string | null;
  expected_source_hash?: string | null;
  template_domain_id?: string | null;
  template_scenario_id?: string | null;
  stale_doc_types: string[];
  alignment_impact: {
    active_alignments: number;
    stale_doc_types: number;
    projected_maps_to: number;
  };
}

/** `POST /ontology/compiled-schema/recompile/preview` 的响应（只读 diff）。 */
export interface RecompilePreview {
  changed: boolean;
  source_changed: boolean;
  manual_edited: boolean;
  added_entity_types: string[];
  removed_entity_types: string[];
  renamed_entity_types: { from: string; to: string }[];
  affected_alignments: number;
  stale_after: string[];
  affected_maps_to: number;
}

/** `POST /ontology/compiled-schema/recompile` 的响应。 */
export interface RecompileResult {
  schema_saved: boolean;
  schema_version: number;
  unchanged: boolean;
  documents_matched: number;
  documents_queued: number;
  apply_error?: string;
}

/** 「更新模型」草稿摘要（`POST /knowledge-base/documents/{id}/model-update`）。 */
export interface ModelUpdateDraftSummary {
  entity_types_count: number;
  relation_types_count: number;
  constraints_count: number;
  schema_version: number;
  domain: string;
}

export interface ModelUpdateDiffBreakdown {
  entities: string[];
  attributes: string[];
  relations: string[];
  constraints: string[];
}

export interface ModelUpdateDiff {
  added: ModelUpdateDiffBreakdown;
  removed: ModelUpdateDiffBreakdown;
  modified: { kind: string; name: string; changes: string[]; key?: string }[];
  counts: { added: number; removed: number; modified: number };
}

export interface ModelUpdateDraft {
  yaml_text: string;
  summary: ModelUpdateDraftSummary | null;
  warnings: string[];
  errors: string[];
  diff?: ModelUpdateDiff;
  requires_confirmation?: boolean;
}

export type ModelUpdateStatus = 'running' | 'ready' | 'invalid' | 'failed' | 'applied';

export interface ModelUpdateJob {
  job_id: string;
  status: ModelUpdateStatus;
  stage: string;
  document_id: string;
  stats: { entities: number; relations: number; constraints: number } | null;
  issues: unknown[];
  draft: ModelUpdateDraft | null;
  warnings: string[];
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface ModelUpdateApplyResult {
  job_id: string;
  status: 'applied';
  schema_version: number | null;
  summary: ModelUpdateDraftSummary | null;
  warnings: string[];
}

/** Table angles share one saved grid and retain each dimension's source cell. */
export interface WikiTableField {
  key: string; label: string; value: string; coordinate: string;
  raw_coordinate: string; inherited: boolean;
}
export interface WikiTableRecord {
  id: string; row: number; value: string; coordinate: string;
  date: { value: string; raw_value: string; coordinate: string;
    status: 'candidate' | 'formatted_date'; evidence: string[] } | null;
  dimensions: WikiTableField[]; measures: WikiTableField[];
}
export interface WikiTableModel {
  table_id: string; sheet_id: string; title: string; structure_status: string;
  bounds: { row_start: number; row_end: number; column_start: number; column_end: number };
  rows: { row: number; cells: { column: number; coordinate: string; value: string;
    raw_value: string | null; read_only?: boolean; formula?: string | null; cached_value?: string | null;
    number_format?: string | null;
    anchor?: string | null; hidden: boolean; empty_kind?: string | null }[] }[];
  records: WikiTableRecord[];
  dimensions: { key: string; label: string; values: string[] }[];
  has_dates: boolean; date_inferred: boolean; complete: boolean; shown_row_end: number;
  context?: string[];
  nearby_note_evidence?: { text: string; page_number: number; bbox?: number[] | null }[];
}
export interface WikiTableData {
  schema_version: number; revision: string; document_id: string; source_id: string;
  selected_table_id: string; complete: boolean;
  sheets: { sheet_id: string; name: string; visibility: string;
    tables: WikiTableModel[]; truncated?: boolean }[];

}


/** 知识库引用平台/租户工具（kb_tool_refs）：引用后才能绑定/抽取/审查补抽使用。 */
export interface KbToolRef {
  id: string;
  knowledgeBaseId: string;
  toolProvider: string;
  toolId: string;
  paramsOverride: Record<string, unknown>;
  enabled: boolean;
  createdAt?: string | null;
  updatedAt?: string | null;
}
