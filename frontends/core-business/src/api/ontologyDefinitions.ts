/**
 * 本体编译配置定义（对象 / 关系 / 约束）接口。
 *
 * 后端：`/api/v1/knowledge-base/ontology/definitions/*`（见 docs/ontology/ontology-compile-config-and-reasoning-refactor-plan.md）。
 * 与旧 `domainKnowledge.ts` 的整份 compiled schema 读写完全独立，字段统一 snake_case。
 */
import { request, getData, postData, putData, deleteData } from './request';

const BASE = '/knowledge-base/ontology/definitions';

// ─── 枚举 ──────────────────────────────────────────────────────

export type ObjectCategory = 'entity' | 'skill' | 'action';
export type AttributeDataType = 'string' | 'text' | 'number' | 'date' | 'enum' | 'boolean';
export type RelationCardinality =
  | 'one_to_one'
  | 'one_to_many'
  | 'many_to_one'
  | 'many_to_many'
  | 'custom';
export type ConstraintTargetType = 'object' | 'attribute' | 'relation';
export type ConstraintType =
  | 'mutually_exclusive'
  | 'value_range'
  | 'unique'
  | 'required'
  | 'custom'
  | 'cardinality'
  | 'relation_validity'
  | 'enum';
export type DefinitionStatus = 'active' | 'inactive';
export type RelationObjectRole = 'all' | 'source' | 'target';

// ─── 左侧定义树 ────────────────────────────────────────────────

export interface DefinitionTreeNode {
  id?: string;
  code: string;
  name: string;
  description?: string | null;
  aliases?: string[];
  attribute_count?: number;
  is_builtin?: boolean;
  children?: DefinitionTreeNode[];
}

export interface DefinitionBuiltinObject {
  id?: string;
  code: string;
  name: string;
  category?: ObjectCategory;
  is_builtin?: boolean;
  attribute_count?: number;
}

export interface DefinitionBusinessGroup {
  key: string;
  label: string;
  kind: 'business_tree';
  nodes: DefinitionTreeNode[];
}

export interface DefinitionBuiltinGroup {
  key: string;
  label: string;
  kind: 'builtin_object';
  object: DefinitionBuiltinObject;
}

export type DefinitionTreeGroup = DefinitionBusinessGroup | DefinitionBuiltinGroup;

export interface DefinitionTreeResponse {
  groups: DefinitionTreeGroup[];
}

// ─── 属性 ──────────────────────────────────────────────────────

export interface OntologyAttributeDefinition {
  id: string;
  code: string;
  name: string;
  description?: string | null;
  data_type: AttributeDataType;
  required?: boolean;
  parent_attributes?: string[];
  enum_values?: string[];
  sort_order?: number;
  is_primary_key?: boolean;
  is_builtin?: boolean;
  /** 详情聚合中：自身属性 source='self'，继承属性 source='inherited' + readonly=true */
  source?: 'self' | 'inherited';
  inherited_from?: string | null;
  readonly?: boolean;
  source_attribute_ref?: string | null;
}

export interface OntologyAttributeSavePayload {
  code?: string;
  name: string;
  description?: string;
  data_type: AttributeDataType;
  required?: boolean;
  parent_attributes?: string[];
  enum_values?: string[];
  sort_order?: number;
}

// ─── 对象 ──────────────────────────────────────────────────────

export interface OntologyObjectDefinition {
  id: string;
  code: string;
  name: string;
  description?: string | null;
  category?: ObjectCategory;
  is_builtin?: boolean;
  aliases?: string[];
  requirement?: string | null;
  attribute_count?: number;
  attributes?: OntologyAttributeDefinition[];
  created_at?: string | null;
  updated_at?: string | null;
}

export interface ObjectAttributeSummary {
  own: number;
  inherited: number;
  total: number;
}

export interface ObjectConstraintSummary {
  own: number;
  inherited: number;
  total: number;
}

/** 对象详情 / 关系详情里展示的公理项（含父字段派生展示项）。 */
export interface DefinitionAxiomRef {
  kind: 'entity' | 'relation' | 'attribute' | string;
  ref: string;
  owner?: string | null;
}

export interface DefinitionAxiomFacet {
  kind: string;
  value: string | number;
}

export interface DefinitionAxiom {
  axiom_key?: string | null;
  kind: string;
  subject?: DefinitionAxiomRef | null;
  object?: DefinitionAxiomRef | null;
  chain?: DefinitionAxiomRef[] | null;
  facets?: DefinitionAxiomFacet[] | null;
  expression?: string | null;
  description?: string | null;
  status?: string;
  derived?: boolean;
  source?: string | null;
  readonly?: boolean;
  issues?: { code?: string; severity?: string }[];
}

export interface OntologyObjectDetail {
  object: OntologyObjectDefinition;
  inherited_attributes?: OntologyAttributeDefinition[];
  attribute_summary?: ObjectAttributeSummary;
  relations?: OntologyRelationDefinition[];
  axioms?: DefinitionAxiom[];
  constraints?: OntologyConstraintDefinition[];
  constraint_summary?: ObjectConstraintSummary;
  hidden_axioms_count?: number;
  attribute_conflicts?: {
    code?: string;
    sources?: { object_code?: string; data_type?: string }[];
    reason?: string;
  }[];
}

export interface OntologyObjectSavePayload {
  code?: string;
  name: string;
  description?: string;
  aliases?: string[];
  requirement?: string;
  attributes?: OntologyAttributeSavePayload[];
}

export interface OntologyObjectListParams {
  keyword?: string;
  page?: number;
  page_size?: number;
}

// ─── 关系 ──────────────────────────────────────────────────────

export interface OntologyRelationDefinition {
  id: string;
  code: string;
  name: string;
  description?: string | null;
  source_codes: string[];
  target_codes: string[];
  cardinality: RelationCardinality | string;
  inverse_code?: string | null;
  enabled: boolean;
  related_axiom_count?: number;
  related_constraint_count?: number;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface OntologyRelationDetail extends OntologyRelationDefinition {
  axioms?: DefinitionAxiom[];
  constraints?: OntologyConstraintDefinition[];
}

export interface OntologyRelationSavePayload {
  code?: string;
  name: string;
  description?: string;
  source_codes: string[];
  target_codes: string[];
  cardinality: RelationCardinality;
  inverse_code?: string | null;
  enabled?: boolean;
}

export interface OntologyRelationListParams {
  keyword?: string;
  object_code?: string;
  object_role?: RelationObjectRole;
  enabled?: boolean;
  page?: number;
  page_size?: number;
}

export interface SetRelationEnabledResponse extends OntologyRelationDefinition {
  warnings?: { code?: string; constraint_names?: string[] }[];
}

// ─── 约束 ──────────────────────────────────────────────────────

export interface OntologyConstraintDefinition {
  id: string;
  name: string;
  target_type: ConstraintTargetType | 'entity' | string;
  targets: string[];
  constraint_type: ConstraintType | string;
  expression?: string | null;
  suggestion?: string | null;
  status?: DefinitionStatus;
  source?: 'self' | 'inherited';
  inherited_from?: string | null;
  readonly?: boolean;
  created_at?: string | null;
  updated_at?: string | null;
}

export interface OntologyConstraintSavePayload {
  name: string;
  target_type: ConstraintTargetType;
  targets: string[];
  constraint_type: ConstraintType;
  expression?: string;
  suggestion?: string;
  status?: DefinitionStatus;
}

export interface OntologyConstraintListParams {
  keyword?: string;
  target_type?: ConstraintTargetType;
  target?: string;
  constraint_type?: ConstraintType;
  page?: number;
  page_size?: number;
}

// ─── 删除影响面 ────────────────────────────────────────────────

export interface DeleteImpactTarget {
  resource_type?: string;
  code?: string;
  name?: string;
  [key: string]: unknown;
}

export interface DeleteImpactAttribute {
  id?: string;
  code?: string;
  name?: string;
}

export interface DeleteImpactRelation {
  id?: string;
  code?: string;
  name?: string;
  reason?: string;
}

export interface DeleteImpactConstraint {
  id?: string;
  name?: string;
  targets?: string[];
  reason?: string;
}

export interface DeleteImpactAxiom {
  axiom_key?: string;
  kind?: string;
  expression?: string;
  reason?: string;
}

export interface DeleteImpactRule {
  rule_key?: string;
  name?: string;
  reason?: string;
}

export interface DeleteImpactParentReference {
  object_code?: string;
  parent_code?: string;
  code?: string;
  parent_attributes?: string[];
  [key: string]: unknown;
}

export interface DeleteImpactRelationEndpoint {
  id?: string;
  code?: string;
  field?: string;
  removed_code?: string;
}

export interface DeleteImpactInverseReference {
  id?: string;
  code?: string;
  inverse_code?: string;
}

export interface DeleteImpactResponse {
  target?: DeleteImpactTarget;
  to_delete?: {
    attributes?: DeleteImpactAttribute[];
    relations?: DeleteImpactRelation[];
    constraints?: DeleteImpactConstraint[];
    axioms?: DeleteImpactAxiom[];
    rules?: DeleteImpactRule[];
  };
  to_update?: {
    parent_references?: DeleteImpactParentReference[];
    relation_endpoints?: DeleteImpactRelationEndpoint[];
    inverse_references?: DeleteImpactInverseReference[];
  };
  summary?: Record<string, number>;
}

export interface DeleteResponse {
  deleted: boolean;
  target?: DeleteImpactTarget;
  summary?: Record<string, number>;
}

// ─── 通用列表响应 ──────────────────────────────────────────────

export interface DefinitionListResponse<T> {
  items: T[];
  total?: number;
  page?: number;
  page_size?: number;
}

// ─── 对象 / 属性接口 ───────────────────────────────────────────

export function getDefinitionTree(kbId: string, keyword?: string): Promise<DefinitionTreeResponse> {
  return getData<DefinitionTreeResponse>(
    request.get(`${BASE}/tree`, {
      params: { knowledge_base_id: kbId, ...(keyword ? { keyword } : {}) },
    }),
  );
}

export function listOntologyObjects(
  kbId: string,
  params: OntologyObjectListParams = {},
): Promise<DefinitionListResponse<OntologyObjectDefinition>> {
  const query: Record<string, unknown> = { knowledge_base_id: kbId };
  if (params.keyword) query.keyword = params.keyword;
  if (params.page != null) query.page = params.page;
  if (params.page_size != null) query.page_size = params.page_size;
  return getData<DefinitionListResponse<OntologyObjectDefinition>>(
    request.get(`${BASE}/objects`, { params: query }),
  );
}

export function getOntologyObjectDetail(
  kbId: string,
  objectCode: string,
): Promise<OntologyObjectDetail> {
  return getData<OntologyObjectDetail>(
    request.get(`${BASE}/objects/${encodeURIComponent(objectCode)}`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export function createOntologyObject(
  kbId: string,
  payload: OntologyObjectSavePayload,
): Promise<OntologyObjectDefinition> {
  return postData<OntologyObjectDefinition>(`${BASE}/objects`, {
    knowledge_base_id: kbId,
    ...payload,
  });
}

export function updateOntologyObject(
  kbId: string,
  objectCode: string,
  payload: OntologyObjectSavePayload,
): Promise<OntologyObjectDefinition> {
  return putData<OntologyObjectDefinition>(
    `${BASE}/objects/${encodeURIComponent(objectCode)}`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export function deleteOntologyObject(kbId: string, objectCode: string): Promise<DeleteResponse> {
  return deleteData<DeleteResponse>(
    `${BASE}/objects/${encodeURIComponent(objectCode)}`,
    undefined,
    { params: { knowledge_base_id: kbId } },
  );
}

export function listOntologyAttributes(
  kbId: string,
  objectCode: string,
): Promise<DefinitionListResponse<OntologyAttributeDefinition>> {
  return getData<DefinitionListResponse<OntologyAttributeDefinition>>(
    request.get(`${BASE}/objects/${encodeURIComponent(objectCode)}/attributes`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export function createOntologyAttribute(
  kbId: string,
  objectCode: string,
  payload: OntologyAttributeSavePayload,
): Promise<OntologyAttributeDefinition> {
  return postData<OntologyAttributeDefinition>(
    `${BASE}/objects/${encodeURIComponent(objectCode)}/attributes`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export function updateOntologyAttribute(
  kbId: string,
  objectCode: string,
  attributeCode: string,
  payload: OntologyAttributeSavePayload,
): Promise<OntologyAttributeDefinition> {
  return putData<OntologyAttributeDefinition>(
    `${BASE}/objects/${encodeURIComponent(objectCode)}/attributes/${encodeURIComponent(attributeCode)}`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export function deleteOntologyAttribute(
  kbId: string,
  objectCode: string,
  attributeCode: string,
): Promise<DeleteResponse> {
  return deleteData<DeleteResponse>(
    `${BASE}/objects/${encodeURIComponent(objectCode)}/attributes/${encodeURIComponent(attributeCode)}`,
    undefined,
    { params: { knowledge_base_id: kbId } },
  );
}

// ─── 关系接口 ──────────────────────────────────────────────────

export function listOntologyRelationDefs(
  kbId: string,
  params: OntologyRelationListParams = {},
): Promise<DefinitionListResponse<OntologyRelationDefinition>> {
  const query: Record<string, unknown> = { knowledge_base_id: kbId };
  if (params.keyword) query.keyword = params.keyword;
  if (params.object_code) query.object_code = params.object_code;
  if (params.object_role) query.object_role = params.object_role;
  if (params.enabled !== undefined) query.enabled = params.enabled;
  if (params.page != null) query.page = params.page;
  if (params.page_size != null) query.page_size = params.page_size;
  return getData<DefinitionListResponse<OntologyRelationDefinition>>(
    request.get(`${BASE}/relations`, { params: query }),
  );
}

export function getOntologyRelationDef(
  kbId: string,
  relationCode: string,
): Promise<OntologyRelationDetail> {
  return getData<OntologyRelationDetail>(
    request.get(`${BASE}/relations/${encodeURIComponent(relationCode)}`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export function createOntologyRelationDef(
  kbId: string,
  payload: OntologyRelationSavePayload,
): Promise<OntologyRelationDefinition> {
  return postData<OntologyRelationDefinition>(`${BASE}/relations`, {
    knowledge_base_id: kbId,
    ...payload,
  });
}

export function updateOntologyRelationDef(
  kbId: string,
  relationCode: string,
  payload: OntologyRelationSavePayload,
): Promise<OntologyRelationDefinition> {
  return putData<OntologyRelationDefinition>(
    `${BASE}/relations/${encodeURIComponent(relationCode)}`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export function deleteOntologyRelationDef(
  kbId: string,
  relationCode: string,
): Promise<DeleteResponse> {
  return deleteData<DeleteResponse>(
    `${BASE}/relations/${encodeURIComponent(relationCode)}`,
    undefined,
    { params: { knowledge_base_id: kbId } },
  );
}

export function setOntologyRelationEnabled(
  kbId: string,
  relationCode: string,
  enabled: boolean,
): Promise<SetRelationEnabledResponse> {
  return putData<SetRelationEnabledResponse>(
    `${BASE}/relations/${encodeURIComponent(relationCode)}/enabled`,
    { knowledge_base_id: kbId, enabled },
  );
}

// ─── 约束接口 ──────────────────────────────────────────────────

export function listOntologyConstraintDefs(
  kbId: string,
  params: OntologyConstraintListParams = {},
): Promise<DefinitionListResponse<OntologyConstraintDefinition>> {
  const query: Record<string, unknown> = { knowledge_base_id: kbId };
  if (params.keyword) query.keyword = params.keyword;
  if (params.target_type) query.target_type = params.target_type;
  if (params.target) query.target = params.target;
  if (params.constraint_type) query.constraint_type = params.constraint_type;
  if (params.page != null) query.page = params.page;
  if (params.page_size != null) query.page_size = params.page_size;
  return getData<DefinitionListResponse<OntologyConstraintDefinition>>(
    request.get(`${BASE}/constraints`, { params: query }),
  );
}

export function getOntologyConstraintDef(
  kbId: string,
  constraintId: string,
): Promise<OntologyConstraintDefinition> {
  return getData<OntologyConstraintDefinition>(
    request.get(`${BASE}/constraints/${encodeURIComponent(constraintId)}`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export function createOntologyConstraintDef(
  kbId: string,
  payload: OntologyConstraintSavePayload,
): Promise<OntologyConstraintDefinition> {
  return postData<OntologyConstraintDefinition>(`${BASE}/constraints`, {
    knowledge_base_id: kbId,
    ...payload,
  });
}

export function updateOntologyConstraintDef(
  kbId: string,
  constraintId: string,
  payload: Partial<OntologyConstraintSavePayload>,
): Promise<OntologyConstraintDefinition> {
  return putData<OntologyConstraintDefinition>(
    `${BASE}/constraints/${encodeURIComponent(constraintId)}`,
    { knowledge_base_id: kbId, ...payload },
  );
}

export function deleteOntologyConstraintDef(
  kbId: string,
  constraintId: string,
): Promise<{ deleted: boolean }> {
  return deleteData<{ deleted: boolean }>(
    `${BASE}/constraints/${encodeURIComponent(constraintId)}`,
    undefined,
    { params: { knowledge_base_id: kbId } },
  );
}

// ─── 删除影响面接口 ────────────────────────────────────────────

export function getObjectDeleteImpact(
  kbId: string,
  objectCode: string,
): Promise<DeleteImpactResponse> {
  return getData<DeleteImpactResponse>(
    request.get(`${BASE}/objects/${encodeURIComponent(objectCode)}/delete-impact`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}

export function getAttributeDeleteImpact(
  kbId: string,
  objectCode: string,
  attributeCode: string,
): Promise<DeleteImpactResponse> {
  return getData<DeleteImpactResponse>(
    request.get(
      `${BASE}/objects/${encodeURIComponent(objectCode)}/attributes/${encodeURIComponent(attributeCode)}/delete-impact`,
      { params: { knowledge_base_id: kbId } },
    ),
  );
}

export function getRelationDeleteImpact(
  kbId: string,
  relationCode: string,
): Promise<DeleteImpactResponse> {
  return getData<DeleteImpactResponse>(
    request.get(`${BASE}/relations/${encodeURIComponent(relationCode)}/delete-impact`, {
      params: { knowledge_base_id: kbId },
    }),
  );
}
