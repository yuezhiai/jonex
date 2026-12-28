/**
 * 推理规则与本体公理 API。
 *
 * - 后端：`/api/v1/knowledge-base/ontology/axioms/*`、`.../reasoning-rules/*`。
 * - 公理 / 规则启停统一为两态 `active / inactive`；`enabled` 只作为旧入参兼容保留；
 *   `status` 不参与内容修订，故启停走独立的 status 接口。
 * - 规则 AST 为权威，`structured_rule` 与 `dsl/text` 由服务端互相转换。
 */
import { request, getData, postData, putData, deleteData } from './request';

export type RuleStatus = 'active' | 'inactive';
export type RuleMode = 'structured' | 'dsl';
export type ValidationResult = 'pass' | 'warning' | 'error';
export type RuleSeverity = 'Violation' | 'Warning' | 'Info';

export interface RuleAtom {
  kind: 'rel' | 'type';
  s: string;
  o?: string;
  p?: string;
  cls?: string;
}

export interface RuleIssue {
  code: string;
  severity: RuleSeverity;
  target?: { kind?: string; id?: string; field?: string };
  params?: Record<string, unknown>;
}

// ── 结构化规则（前端表单与后端 structured_rule 共用）─────────────

export interface StructuredPremise {
  kind: 'relation' | 'type';
  subject: string;
  relation?: string;
  object?: string;
  type?: string;
}

export type StructuredConclusion = StructuredPremise;

export interface StructuredRule {
  premises: StructuredPremise[];
  conclusion: StructuredConclusion;
}

// ── 推理规则 ──────────────────────────────────────────────────

export interface ReasoningRule {
  rule_key: string;
  knowledge_base_id?: string;
  name: string;
  rule_mode?: RuleMode;
  structured_rule?: StructuredRule | null;
  dsl?: string;
  text: string;
  premises: RuleAtom[];
  conclusion: RuleAtom;
  status: RuleStatus;
  /** 由 issues 派生：含 Violation→error，否则含 Warning→warning，否则 pass */
  validation_result?: ValidationResult;
  origin: 'studio' | 'platform' | 'imported';
  module?: string | null;
  content_revision: number;
  description?: string | null;
  updated_by?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  issues?: RuleIssue[];
}

export interface RuleSavePayload {
  rule_key?: string;
  name: string;
  /** 兼容旧调用方；按 rule_mode 决定是否被忽略 */
  text?: string;
  dsl?: string;
  rule_mode?: RuleMode;
  structured_rule?: StructuredRule | null;
  status?: RuleStatus;
  /** 兼容旧入参，已并入 status；新代码应传 status */
  enabled?: boolean;
  force?: boolean;
  description?: string;
  expected_content_revision?: number;
}

export interface RuleListParams {
  keyword?: string;
  status?: RuleStatus;
  validation_result?: ValidationResult;
  rule_mode?: RuleMode;
  page?: number;
  page_size?: number;
}

export interface RuleListResult {
  items: ReasoningRule[];
  total: number;
  page?: number;
  page_size?: number;
}

export interface ValidatedRuleDraft {
  rule_key?: string;
  rule_mode?: RuleMode;
  structured_rule?: StructuredRule | null;
  dsl?: string;
  text?: string;
  premises?: RuleAtom[];
  conclusion?: RuleAtom;
  status?: RuleStatus;
  issues?: RuleIssue[];
  [key: string]: unknown;
}

export interface RuleValidateResult {
  contract_version: number;
  rules: ValidatedRuleDraft[];
  issues: RuleIssue[];
  has_violation: boolean;
  warnings: string[];
}

export interface RuleConflictItem {
  rule_key: string;
  name: string;
  validation_result: ValidationResult;
  issues: RuleIssue[];
}

export interface RuleConflictsResult {
  contract_version: number;
  summary: { error: number; warning: number; pass: number; total: number };
  items: RuleConflictItem[];
}

export interface PreviewDerived {
  rule_key?: string;
  s?: string;
  p?: string;
  o?: string;
  s_type?: string;
  o_type?: string;
  already_asserted?: boolean;
  premise?: {
    edges?: { s?: string; p?: string; o?: string; docs?: string[] }[];
    doc_ids?: string[];
  };
}

export interface PreviewResult {
  contract_version: number;
  results: {
    rule_key?: string;
    /** done=已执行；unresolved=未决（超时 / 图不可用 / 异常） */
    status?: string;
    derived?: PreviewDerived[];
    count?: number;
    reason?: string;
    layer?: number;
  }[];
  skipped?: { rule_key?: string; reason?: string; issues?: RuleIssue[] }[];
  issues?: RuleIssue[];
}

export interface RuleImportResult {
  dry_run: boolean;
  contract_version: number;
  summary: Record<string, number>;
  plan?: { rule_key: string; action: string }[];
  plan_hash?: string;
  issues?: RuleIssue[];
  warnings?: string[];
}

// ── 本体公理 ──────────────────────────────────────────────────

export type AxiomStatus = 'active' | 'inactive';

export type AxiomKind =
  | 'subClassOf'
  | 'subPropertyOf'
  | 'equivalentClass'
  | 'disjointWith'
  | 'transitive'
  | 'symmetric'
  | 'functional'
  | 'inverseFunctional'
  | 'reflexive'
  | 'irreflexive'
  | 'asymmetric'
  | 'propertyChain'
  | 'datatypeFacet';

export interface AxiomRef {
  kind: 'entity' | 'relation' | 'attribute';
  ref: string;
  owner?: string;
}

export interface AxiomFacet {
  kind: string;
  value: string | number;
}

export interface OntologyAxiom {
  axiom_key: string;
  kind: AxiomKind | string;
  subject: AxiomRef;
  object?: AxiomRef | null;
  chain?: AxiomRef[];
  facets?: AxiomFacet[];
  /** OWL Manchester 单行表达式，服务端现算 */
  expression?: string;
  description?: string | null;
  status: AxiomStatus;
  source?: string;
  origin?: string;
  module?: string | null;
  content_revision?: number;
  updated_at?: string | null;
  issues?: RuleIssue[];
}

export interface AxiomSavePayload {
  kind: AxiomKind | string;
  subject: AxiomRef;
  object?: AxiomRef | null;
  chain?: AxiomRef[];
  facets?: AxiomFacet[];
  description?: string | null;
  status?: AxiomStatus;
  force?: boolean;
  expected_content_revision?: number;
}

export interface AxiomListParams {
  kind?: string;
  status?: AxiomStatus;
  keyword?: string;
  page?: number;
  page_size?: number;
}

export interface AxiomListResult {
  items: OntologyAxiom[];
  total: number;
  /** 该 KB 全部未删除公理按 kind 计数（不受筛选影响） */
  kind_counts?: Record<string, number>;
  page?: number;
  page_size?: number;
}

export interface AxiomValidateItem {
  axiom_key?: string;
  kind?: AxiomKind | string;
  subject?: AxiomRef;
  object?: AxiomRef | null;
  chain?: AxiomRef[];
  facets?: AxiomFacet[];
  expression?: string;
  description?: string | null;
  status?: AxiomStatus;
  issues?: RuleIssue[];
}

export interface AxiomValidateResult {
  contract_version: number;
  axioms: AxiomValidateItem[];
  issues: RuleIssue[];
  has_violation: boolean;
  warnings: string[];
}

export interface AxiomViewChange {
  key: string;
  added: string[];
  removed: string[];
}

export interface AxiomRuleImpact {
  rule_key: string;
  name?: string;
  status?: AxiomStatus;
  new_issues: RuleIssue[];
  resolved_issues: RuleIssue[];
}

export interface AxiomImpact {
  entities: AxiomViewChange[];
  relations: AxiomViewChange[];
  attributes: AxiomViewChange[];
  characteristics: AxiomViewChange[];
  summary: {
    entities: number;
    relations: number;
    attributes: number;
    characteristics: number;
  };
}

export interface AxiomStatusPreview {
  axiom_key: string;
  from_status: AxiomStatus;
  to_status: AxiomStatus;
  unchanged?: boolean;
  axiom: OntologyAxiom;
  impact: AxiomImpact;
  affected_rules: AxiomRuleImpact[];
  new_axiom_issues?: RuleIssue[];
  has_violation: boolean;
  notes: string[];
}

export interface AxiomStatusSetResult {
  axiom: OntologyAxiom;
  applied: boolean;
  status: AxiomStatus;
  has_violation: boolean;
  impact?: AxiomImpact;
  affected_rules?: AxiomRuleImpact[];
  new_axiom_issues?: RuleIssue[];
  notes?: string[];
}

const AXIOM_BASE = '/knowledge-base/ontology/axioms';
const RULE_BASE = '/knowledge-base/ontology/reasoning-rules';

// ── 公理 API ──────────────────────────────────────────────────

export async function listOntologyAxioms(
  kbId: string,
  params: AxiomListParams = {},
): Promise<AxiomListResult> {
  return getData<AxiomListResult>(
    request.get(AXIOM_BASE, {
      params: { knowledge_base_id: kbId, ...params },
    }),
  );
}

export async function validateOntologyAxioms(
  kbId: string,
  axioms: AxiomSavePayload[],
): Promise<AxiomValidateResult> {
  return postData<AxiomValidateResult>(AXIOM_BASE + '/validate', {
    knowledge_base_id: kbId,
    axioms,
  });
}

export async function createOntologyAxiom(
  kbId: string,
  payload: AxiomSavePayload,
): Promise<OntologyAxiom> {
  return postData<OntologyAxiom>(AXIOM_BASE, {
    knowledge_base_id: kbId,
    ...payload,
  });
}

export async function updateOntologyAxiom(
  kbId: string,
  axiomKey: string,
  payload: AxiomSavePayload,
): Promise<OntologyAxiom> {
  return putData<OntologyAxiom>(
    `${AXIOM_BASE}/${encodeURIComponent(axiomKey)}`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export async function deleteOntologyAxiom(
  kbId: string,
  axiomKey: string,
  options: { force?: boolean } = {},
): Promise<{ deleted: boolean }> {
  return deleteData<{ deleted: boolean }>(
    `${AXIOM_BASE}/${encodeURIComponent(axiomKey)}`,
    undefined,
    { params: { knowledge_base_id: kbId, force: options.force ?? false } },
  );
}

export async function previewOntologyAxiomStatus(
  kbId: string,
  axiomKey: string,
  status: AxiomStatus,
): Promise<AxiomStatusPreview> {
  return postData<AxiomStatusPreview>(
    `${AXIOM_BASE}/${encodeURIComponent(axiomKey)}/status/preview`,
    { knowledge_base_id: kbId, status },
  );
}

export async function setOntologyAxiomStatus(
  kbId: string,
  axiomKey: string,
  status: AxiomStatus,
  options: { force?: boolean; expectedStatus?: AxiomStatus } = {},
): Promise<AxiomStatusSetResult> {
  return putData<AxiomStatusSetResult>(
    `${AXIOM_BASE}/${encodeURIComponent(axiomKey)}/status`,
    {
      knowledge_base_id: kbId,
      status,
      force: options.force ?? false,
      ...(options.expectedStatus ? { expected_status: options.expectedStatus } : {}),
    },
  );
}

// ── 推理规则 API ──────────────────────────────────────────────

export async function listReasoningRules(
  kbId: string,
  params: RuleListParams = {},
): Promise<RuleListResult> {
  return getData<RuleListResult>(
    request.get(RULE_BASE, {
      params: { knowledge_base_id: kbId, ...params },
    }),
  );
}

export async function getReasoningRule(
  kbId: string,
  ruleKey: string,
): Promise<ReasoningRule> {
  return getData<ReasoningRule>(
    request.get(`${RULE_BASE}/${encodeURIComponent(ruleKey)}`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export async function validateReasoningRules(
  kbId: string,
  rules: RuleSavePayload[],
): Promise<RuleValidateResult> {
  // postData/putData/deleteData 已由 createRequest 解包，不能再套 getData。
  return postData<RuleValidateResult>(
    RULE_BASE + '/validate', { knowledge_base_id: kbId, rules },
  );
}

export async function createReasoningRule(
  kbId: string,
  payload: RuleSavePayload,
): Promise<ReasoningRule> {
  return postData<ReasoningRule>(
    RULE_BASE, { knowledge_base_id: kbId, ...payload },
  );
}

export async function updateReasoningRule(
  kbId: string,
  ruleKey: string,
  payload: RuleSavePayload,
): Promise<ReasoningRule> {
  return putData<ReasoningRule>(
    `${RULE_BASE}/${encodeURIComponent(ruleKey)}`, {
      knowledge_base_id: kbId,
      ...payload,
    },
  );
}

export async function deleteReasoningRule(
  kbId: string,
  ruleKey: string,
): Promise<{ deleted: boolean }> {
  return deleteData<{ deleted: boolean }>(
    `${RULE_BASE}/${encodeURIComponent(ruleKey)}`, undefined, {
      params: { knowledge_base_id: kbId },
    },
  );
}

export async function setReasoningRuleStatus(
  kbId: string,
  ruleKey: string,
  status: RuleStatus,
  options: { force?: boolean } = {},
): Promise<ReasoningRule> {
  return putData<ReasoningRule>(
    `${RULE_BASE}/${encodeURIComponent(ruleKey)}/status`, {
      knowledge_base_id: kbId,
      status,
      force: options.force ?? false,
    },
  );
}

export async function getReasoningRuleConflicts(
  kbId: string,
): Promise<RuleConflictsResult> {
  return getData<RuleConflictsResult>(
    request.get(RULE_BASE + '/conflicts', {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export async function previewReasoning(
  kbId: string,
  options: {
    ruleKeys?: string[];
    rule?: RuleSavePayload;
    ruleMode?: RuleMode;
    structuredRule?: StructuredRule | null;
    dsl?: string;
    anchorEntity?: string;
    limit?: number;
  } = {},
): Promise<PreviewResult> {
  return postData<PreviewResult>(RULE_BASE + '/preview', {
    knowledge_base_id: kbId,
    rule_keys: options.ruleKeys,
    rule: options.rule,
    rule_mode: options.ruleMode,
    structured_rule: options.structuredRule,
    dsl: options.dsl,
    anchor_entity: options.anchorEntity,
    limit: options.limit ?? 50,
  });
}

export async function exportReasoningRules(
  kbId: string,
): Promise<{ filename: string; yaml_text: string; count: number }> {
  return getData<{ filename: string; yaml_text: string; count: number }>(
    request.get(RULE_BASE + '/export', {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export async function importReasoningRules(
  kbId: string,
  yamlText: string,
  options: {
    dryRun?: boolean;
    mode?: 'merge' | 'replace';
    removedRuleKeys?: string[];
    planHash?: string;
    overrideEnabled?: boolean;
  } = {},
): Promise<RuleImportResult> {
  return postData<RuleImportResult>(
    RULE_BASE + '/import', {
      knowledge_base_id: kbId,
      yaml_text: yamlText,
      dry_run: options.dryRun ?? true,
      mode: options.mode ?? 'merge',
      removed_rule_keys: options.removedRuleKeys,
      plan_hash: options.planHash,
      override_enabled: options.overrideEnabled ?? false,
    },
  );
}
