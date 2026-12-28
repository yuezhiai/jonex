import React from 'react';
import type { TFunction } from 'i18next';
import { Modal, message } from 'antd';
import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
import type {
  AxiomFacet, AxiomKind, AxiomRef, AxiomSavePayload, AxiomStatus,
  AxiomStatusPreview, AxiomViewChange, OntologyAxiom, RuleIssue,
} from '@/api/reasoningRules';

export interface DictAttribute {
  code: string;
  name?: string;
  data_type?: string;
}

export interface DictObject {
  code: string;
  name?: string;
  category?: string;
  attributes?: DictAttribute[];
}

export interface DictRelation {
  code: string;
  name?: string;
  source_codes?: string[];
  target_codes?: string[];
  inverse_code?: string | null;
  enabled?: boolean;
}

export interface KindMeta {
  kind: AxiomKind;
  /** 左侧导航副标题里的英文/OWL 标识 */
  code: string;
  target:
    | 'entity-entity'
    | 'subProperty'
    | 'relation-only'
    | 'relation-chain'
    | 'attribute-facet';
}

export const KINDS: KindMeta[] = [
  { kind: 'subClassOf', code: 'subClassOf', target: 'entity-entity' },
  { kind: 'disjointWith', code: 'disjointWith', target: 'entity-entity' },
  { kind: 'equivalentClass', code: 'equivalentClass', target: 'entity-entity' },
  { kind: 'subPropertyOf', code: 'subPropertyOf', target: 'subProperty' },
  { kind: 'transitive', code: 'transitive', target: 'relation-only' },
  { kind: 'symmetric', code: 'symmetric', target: 'relation-only' },
  { kind: 'functional', code: 'functional', target: 'relation-only' },
  { kind: 'inverseFunctional', code: 'inverseFunctional', target: 'relation-only' },
  { kind: 'reflexive', code: 'reflexive', target: 'relation-only' },
  { kind: 'irreflexive', code: 'irreflexive', target: 'relation-only' },
  { kind: 'asymmetric', code: 'asymmetric', target: 'relation-only' },
  { kind: 'propertyChain', code: 'propertyChain', target: 'relation-chain' },
  { kind: 'datatypeFacet', code: 'datatypeFacet', target: 'attribute-facet' },
];

export const KIND_META: Record<string, KindMeta> = KINDS.reduce<Record<string, KindMeta>>(
  (acc, item) => { acc[item.kind] = item; return acc; },
  {},
);

export const FACET_KINDS = ['pattern', 'minLength', 'maxLength', 'minInclusive', 'maxInclusive', 'totalDigits', 'fractionDigits'];
export const FACET_KIND_SET = new Set(FACET_KINDS);
export const NUMERIC_FACETS = new Set(['minLength', 'maxLength', 'totalDigits', 'fractionDigits', 'minInclusive', 'maxInclusive']);

export const AXIOM_TAB_KEY = 'domainKnowledge.axioms.tab';

// 后端影响面 notes 为内部枚举，仅映射为可读文案，未知代号直接过滤。
export const AXIOM_NOTE_KEYS: Record<string, string> = {
  display_only: 'domainKnowledge.axioms.noteDisplayOnly',
  conflict_only: 'domainKnowledge.axioms.noteConflictOnly',
  no_impact: 'domainKnowledge.axioms.noteNoImpact',
};

export function kindLabel(kind: string, t: TFunction): string {
  return KIND_META[kind] ? t(`${AXIOM_TAB_KEY}.kind.${kind}`) : kind;
}

export function facetLabel(kind: string, t: TFunction): string {
  return FACET_KIND_SET.has(kind) ? t(`${AXIOM_TAB_KEY}.facet.${kind}`) : kind;
}

export const SEVERITY_COLOR: Record<string, string> = {
  Violation: 'red',
  Warning: 'gold',
  Info: 'blue',
};

// ── 数据归一化 ────────────────────────────────────────────────

export function pickItems(res: any): any[] {
  if (Array.isArray(res)) return res;
  if (Array.isArray(res?.items)) return res.items;
  return [];
}

/** 从左侧树响应中展平对象节点（多父节点会重复出现，后续按 code 去重合并） */
export function collectTreeObjects(res: any): any[] {
  const groups = Array.isArray(res?.groups) ? res.groups : Array.isArray(res) ? res : [];
  const out: any[] = [];
  groups.forEach((group: any) => {
    if (group?.kind === 'business_tree') {
      const walk = (nodes: any[]) => {
        (nodes || []).forEach((node) => {
          out.push(node);
          walk(node.children || []);
        });
      };
      walk(group.nodes || []);
    } else if (group?.kind === 'builtin_object' && group.object) {
      out.push(group.object);
    }
  });
  return out;
}

export function mergeObjects(treeNodes: any[], listItems: any[]): DictObject[] {
  const map = new Map<string, DictObject>();
  const merge = (raw: any) => {
    if (!raw?.code) return;
    const exist = map.get(raw.code);
    const attrs = Array.isArray(raw.attributes) ? raw.attributes : exist?.attributes;
    const category = raw.category || exist?.category;
    const builtinName = category === 'skill' ? 'Skill' : category === 'action' ? 'Action' : null;
    map.set(raw.code, {
      code: raw.code,
      name: builtinName || raw.name || exist?.name || raw.code,
      category,
      attributes: attrs,
    });
  };
  treeNodes.forEach(merge);
  listItems.forEach(merge);
  return Array.from(map.values());
}

export function optionLabel(name: string | undefined, code: string, t: TFunction): string {
  if (!name || name === code) return code;
  return t(`${AXIOM_TAB_KEY}.optionLabel`, { name, code });
}

// ── 公理句式 / Manchester 表达式 ─────────────────────────────

export function facetText(facet: { kind: string; value: string | number }, t: TFunction): string {
  return t(`${AXIOM_TAB_KEY}.facetText`, {
    label: facetLabel(facet.kind, t),
    value: facet.value,
  });
}

export function xsdTypeOf(dataType?: string): string {
  if (dataType === 'number') return 'xsd:decimal';
  if (dataType === 'date') return 'xsd:date';
  if (dataType === 'boolean') return 'xsd:boolean';
  return 'xsd:string';
}

/** 合并字典后创建名称解析器，供表格与弹窗共享 */
export function createNameResolver(
  objects: DictObject[],
  relations: DictRelation[],
  attrsByOwner: Record<string, DictAttribute[]>,
) {
  const objMap = new Map(objects.map((item) => [item.code, item]));
  const relMap = new Map(relations.map((item) => [item.code, item]));

  const objectName = (code: string) => objMap.get(code)?.name || code;
  const relationName = (code: string) => relMap.get(code)?.name || code;
  const attributeName = (owner: string, attr: string) => {
    const list = attrsByOwner[owner] || objMap.get(owner)?.attributes || [];
    const found = list.find((item) => item.code === attr);
    return found?.name || attr;
  };
  const attributeDataType = (owner: string, attr: string) => {
    const list = attrsByOwner[owner] || objMap.get(owner)?.attributes || [];
    return list.find((item) => item.code === attr)?.data_type;
  };

  const refLabel = (ref?: AxiomRef | null): string => {
    if (!ref) return '—';
    if (ref.kind === 'entity') return objectName(ref.ref);
    if (ref.kind === 'relation') return relationName(ref.ref);
    const owner = ref.owner || '';
    return `${objectName(owner)}.${attributeName(owner, ref.ref)}`;
  };

  return { objectName, relationName, attributeName, attributeDataType, refLabel };
}

export type NameResolver = ReturnType<typeof createNameResolver>;

/** 表格公理句式：由同一批 kind/subject/object/chain/facets + 名称映射渲染 */
export function axiomSentence(
  axiom: Pick<OntologyAxiom, 'kind' | 'subject' | 'object' | 'chain' | 'facets'>,
  names: NameResolver,
  t: TFunction,
): string {
  const s = names.refLabel(axiom.subject);
  const o = names.refLabel(axiom.object);
  const key = `${AXIOM_TAB_KEY}.sentence.${axiom.kind}`;
  switch (axiom.kind) {
    case 'subClassOf':
    case 'subPropertyOf':
    case 'equivalentClass':
    case 'disjointWith':
      return t(key, { s, o });
    case 'transitive':
    case 'symmetric':
    case 'functional':
    case 'inverseFunctional':
    case 'reflexive':
    case 'irreflexive':
    case 'asymmetric':
      return t(key, { s });
    case 'propertyChain': {
      const chain = (axiom.chain || []).map((item) => names.refLabel(item));
      return t(key, { s, chain: chain.join(' → ') || '—' });
    }
    case 'datatypeFacet': {
      const facets = (axiom.facets || []).map((item) => facetText(item, t));
      const separator = t(`${AXIOM_TAB_KEY}.listSeparator`);
      return t(key, { s, facets: facets.join(separator) || '—' });
    }
    default:
      return axiom.kind;
  }
}

export function quoteIfNeeded(code: string): string {
  if (!code) return code;
  if (/[\s()',]|^o$/.test(code)) {
    return `'${code.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}'`;
  }
  return code;
}

/** 本地兜底 Manchester 表达式：validate 接口不可用或未返回 expression 时展示 */
export function localManchester(payload: AxiomSavePayload, names: NameResolver): string {
  const s = payload.subject;
  const o = payload.object;
  const entity = (ref?: AxiomRef | null) => quoteIfNeeded(ref?.ref || '');
  const relation = (ref?: AxiomRef | null) => quoteIfNeeded(ref?.ref || '');
  const dataProp = (ref?: AxiomRef | null) => `'${ref?.owner || ''}.${ref?.ref || ''}'`;
  switch (payload.kind) {
    case 'subClassOf':
      return `Class: ${entity(s)} SubClassOf: ${entity(o)}`;
    case 'equivalentClass':
      return `Class: ${entity(s)} EquivalentTo: ${entity(o)}`;
    case 'disjointWith':
      return `Class: ${entity(s)} DisjointWith: ${entity(o)}`;
    case 'subPropertyOf':
      if (s?.kind === 'attribute') {
        return `DataProperty: ${dataProp(s)} SubPropertyOf: ${dataProp(o)}`;
      }
      return `ObjectProperty: ${relation(s)} SubPropertyOf: ${relation(o)}`;
    case 'transitive':
    case 'symmetric':
    case 'functional':
    case 'inverseFunctional':
    case 'reflexive':
    case 'irreflexive':
    case 'asymmetric': {
      const characteristic: Record<string, string> = {
        transitive: 'Transitive',
        symmetric: 'Symmetric',
        functional: 'Functional',
        inverseFunctional: 'InverseFunctional',
        reflexive: 'Reflexive',
        irreflexive: 'Irreflexive',
        asymmetric: 'Asymmetric',
      };
      return `ObjectProperty: ${relation(s)} Characteristics: ${characteristic[payload.kind]}`;
    }
    case 'propertyChain': {
      const chain = (payload.chain || []).map((item) => quoteIfNeeded(item.ref)).join(' o ');
      return `ObjectProperty: ${relation(s)} SubPropertyOf: ${chain}`;
    }
    case 'datatypeFacet': {
      const xsd = xsdTypeOf(names.attributeDataType(s.owner || '', s.ref));
      const facets = (payload.facets || []).map((f) => `${f.kind} ${f.value}`).join(', ');
      return `DataProperty: ${dataProp(s)} Range: ${xsd}[${facets}]`;
    }
    default:
      return '';
  }
}

// ── 表单状态 ─────────────────────────────────────────────────

export interface FormFacet {
  kind: string;
  value: string;
}

export interface AxiomFormState {
  kind: AxiomKind;
  /** subPropertyOf 时区分关系 / 属性 */
  scope: 'relation' | 'attribute';
  subjectEntity: string;
  objectEntity: string;
  subjectRelation: string;
  objectRelation: string;
  subjectOwner: string;
  subjectAttr: string;
  objectOwner: string;
  objectAttr: string;
  chain: string[];
  facets: FormFacet[];
  description: string;
  status: AxiomStatus;
}

export function emptyForm(kind: AxiomKind): AxiomFormState {
  return {
    kind,
    scope: 'relation',
    subjectEntity: '',
    objectEntity: '',
    subjectRelation: '',
    objectRelation: '',
    subjectOwner: '',
    subjectAttr: '',
    objectOwner: '',
    objectAttr: '',
    chain: kind === 'propertyChain' ? [''] : [],
    facets: kind === 'datatypeFacet' ? [{ kind: 'minInclusive', value: '' }] : [],
    description: '',
    status: 'active',
  };
}

export function formFromAxiom(axiom: OntologyAxiom): AxiomFormState {
  const kind = (KIND_META[axiom.kind]?.kind || 'subClassOf') as AxiomKind;
  const base = emptyForm(kind);
  base.description = axiom.description || '';
  base.status = axiom.status === 'inactive' ? 'inactive' : 'active';
  const s = axiom.subject;
  const o = axiom.object;
  const meta = KIND_META[kind];
  if (meta.target === 'entity-entity') {
    base.subjectEntity = s?.ref || '';
    base.objectEntity = o?.ref || '';
  } else if (meta.target === 'subProperty') {
    if (s?.kind === 'attribute') {
      base.scope = 'attribute';
      base.subjectOwner = s.owner || '';
      base.subjectAttr = s.ref || '';
      base.objectOwner = o?.owner || '';
      base.objectAttr = o?.ref || '';
    } else {
      base.scope = 'relation';
      base.subjectRelation = s?.ref || '';
      base.objectRelation = o?.ref || '';
    }
  } else if (meta.target === 'relation-only') {
    base.subjectRelation = s?.ref || '';
  } else if (meta.target === 'relation-chain') {
    base.subjectRelation = s?.ref || '';
    base.chain = (axiom.chain || []).map((item) => item.ref);
  } else if (meta.target === 'attribute-facet') {
    base.subjectOwner = s?.owner || '';
    base.subjectAttr = s?.ref || '';
    base.facets = (axiom.facets || []).map((item) => ({
      kind: item.kind,
      value: String(item.value ?? ''),
    }));
    if (base.facets.length === 0) base.facets = [{ kind: 'minInclusive', value: '' }];
  }
  return base;
}

export function facetValueToPayload(facet: FormFacet): AxiomFacet {
  const raw = facet.value.trim();
  if (NUMERIC_FACETS.has(facet.kind) && raw !== '' && !Number.isNaN(Number(raw))) {
    return { kind: facet.kind, value: Number(raw) };
  }
  return { kind: facet.kind, value: raw };
}

/** 表单 → 请求载荷；缺必填项时返回 error 文案 */
export function buildAxiomPayload(
  form: AxiomFormState,
  t: TFunction,
): { payload?: AxiomSavePayload; error?: string } {
  const meta = KIND_META[form.kind];
  const common = {
    kind: form.kind,
    description: form.description.trim(),
    status: form.status,
  };
  switch (meta.target) {
    case 'entity-entity': {
      if (!form.subjectEntity || !form.objectEntity) return { error: t(`${AXIOM_TAB_KEY}.error.selectBothEntities`) };
      return {
        payload: {
          ...common,
          subject: { kind: 'entity', ref: form.subjectEntity },
          object: { kind: 'entity', ref: form.objectEntity },
          chain: [],
          facets: [],
        },
      };
    }
    case 'subProperty': {
      if (form.scope === 'relation') {
        if (!form.subjectRelation || !form.objectRelation) return { error: t(`${AXIOM_TAB_KEY}.error.selectBothRelations`) };
        return {
          payload: {
            ...common,
            subject: { kind: 'relation', ref: form.subjectRelation },
            object: { kind: 'relation', ref: form.objectRelation },
            chain: [],
            facets: [],
          },
        };
      }
      if (!form.subjectOwner || !form.subjectAttr || !form.objectOwner || !form.objectAttr) {
        return { error: t(`${AXIOM_TAB_KEY}.error.selectBothAttributes`) };
      }
      return {
        payload: {
          ...common,
          subject: { kind: 'attribute', ref: form.subjectAttr, owner: form.subjectOwner },
          object: { kind: 'attribute', ref: form.objectAttr, owner: form.objectOwner },
          chain: [],
          facets: [],
        },
      };
    }
    case 'relation-only': {
      if (!form.subjectRelation) return { error: t(`${AXIOM_TAB_KEY}.error.selectRelation`) };
      return {
        payload: {
          ...common,
          subject: { kind: 'relation', ref: form.subjectRelation },
          object: null,
          chain: [],
          facets: [],
        },
      };
    }
    case 'relation-chain': {
      if (!form.subjectRelation) return { error: t(`${AXIOM_TAB_KEY}.error.selectSubjectRelation`) };
      if (form.chain.length < 2) return { error: t(`${AXIOM_TAB_KEY}.error.chainMinTwo`) };
      if (form.chain.some((ref) => !ref)) return { error: t(`${AXIOM_TAB_KEY}.error.chainIncomplete`) };
      return {
        payload: {
          ...common,
          subject: { kind: 'relation', ref: form.subjectRelation },
          object: null,
          chain: form.chain.map((ref) => ({ kind: 'relation' as const, ref })),
          facets: [],
        },
      };
    }
    case 'attribute-facet': {
      if (!form.subjectOwner || !form.subjectAttr) return { error: t(`${AXIOM_TAB_KEY}.error.selectOwnerAttribute`) };
      const facets = form.facets.filter((f) => f.value.trim() !== '');
      if (facets.length === 0) return { error: t(`${AXIOM_TAB_KEY}.error.atLeastOneFacet`) };
      return {
        payload: {
          ...common,
          subject: { kind: 'attribute', ref: form.subjectAttr, owner: form.subjectOwner },
          object: null,
          chain: [],
          facets: facets.map(facetValueToPayload),
        },
      };
    }
    default:
      return { error: t(`${AXIOM_TAB_KEY}.error.unknownKind`) };
  }
}

export function isImpactConflictError(err: any): boolean {
  const code = err?.bizCode ?? err?.code;
  if (code !== 1003) return false;
  const details = (err as ApiError)?.errorDetails || {};
  return Boolean(
    details.affected_rules
    || details.impact
    || details.new_axiom_issues
    || details.has_violation,
  );
}

export function showAxiomIssuesError(title: string, err: any, t: TFunction) {
  const issues = ((err as ApiError)?.errorDetails?.issues || []) as RuleIssue[];
  if (issues.length > 0) {
    Modal.error({
      title,
      width: 560,
      content: (
        <ul style={{ margin: 0, paddingLeft: 18 }}>
          {issues.map((issue, index) => (
            <li key={`${issue.code}-${index}`}>
              <code>{issue.code}</code>（{issue.severity}）
              {issue.target?.field ? ` @ ${issue.target.field}` : ''}
              {issue.params?.reason ? ` — ${String(issue.params.reason)}` : ''}
            </li>
          ))}
        </ul>
      ),
    });
    return;
  }
  message.error(getErrorMessage(err, t(`${AXIOM_TAB_KEY}.error.saveFailed`)));
}

// ── 组件 ─────────────────────────────────────────────────────
