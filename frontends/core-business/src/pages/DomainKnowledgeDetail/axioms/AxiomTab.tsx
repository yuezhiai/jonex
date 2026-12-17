import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, Button, Checkbox, Empty, Input, Modal, Popconfirm, Select, Space, Spin,
  Switch, Table, Tag, Tooltip, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  DeleteOutlined, EditOutlined, PlusOutlined, ReloadOutlined, WarningOutlined,
} from '@ant-design/icons';
import {
  createOntologyAxiom, deleteOntologyAxiom, listOntologyAxioms,
  previewOntologyAxiomStatus, setOntologyAxiomStatus, updateOntologyAxiom,
  validateOntologyAxioms,
} from '@/api/reasoningRules';
import type {
  AxiomFacet, AxiomKind, AxiomRef, AxiomSavePayload, AxiomStatus,
  AxiomStatusPreview, AxiomViewChange, OntologyAxiom, RuleIssue,
} from '@/api/reasoningRules';
import {
  getDefinitionTree, listOntologyAttributes, listOntologyObjects,
  listOntologyRelationDefs,
} from '@/api/ontologyDefinitions';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

interface DictAttribute {
  code: string;
  name?: string;
  data_type?: string;
}

interface DictObject {
  code: string;
  name?: string;
  category?: string;
  attributes?: DictAttribute[];
}

interface DictRelation {
  code: string;
  name?: string;
  source_codes?: string[];
  target_codes?: string[];
  inverse_code?: string | null;
  enabled?: boolean;
}

interface KindMeta {
  kind: AxiomKind;
  label: string;
  /** 左侧导航副标题里的英文/OWL 标识 */
  code: string;
  target:
    | 'entity-entity'
    | 'subProperty'
    | 'relation-only'
    | 'relation-chain'
    | 'attribute-facet';
}

const KINDS: KindMeta[] = [
  { kind: 'subClassOf', label: '子类', code: 'subClassOf', target: 'entity-entity' },
  { kind: 'subPropertyOf', label: '子属性', code: 'subPropertyOf', target: 'subProperty' },
  { kind: 'equivalentClass', label: '等价类', code: 'EquivalentClasses', target: 'entity-entity' },
  { kind: 'disjointWith', label: '互斥类', code: 'DisjointWith', target: 'entity-entity' },
  { kind: 'transitive', label: '传递性', code: 'Transitive', target: 'relation-only' },
  { kind: 'symmetric', label: '对称性', code: 'Symmetric', target: 'relation-only' },
  { kind: 'functional', label: '单值性', code: 'Functional', target: 'relation-only' },
  {
    kind: 'inverseFunctional',
    label: '逆单值性',
    code: 'InverseFunctional',
    target: 'relation-only',
  },
  { kind: 'reflexive', label: '自反性', code: 'Reflexive', target: 'relation-only' },
  { kind: 'irreflexive', label: '非自反性', code: 'Irreflexive', target: 'relation-only' },
  { kind: 'asymmetric', label: '非对称性', code: 'Asymmetric', target: 'relation-only' },
  { kind: 'propertyChain', label: '属性链', code: 'ObjectPropertyChain', target: 'relation-chain' },
  {
    kind: 'datatypeFacet',
    label: '数据取值限制',
    code: 'DatatypeRestriction',
    target: 'attribute-facet',
  },
];

const KIND_META: Record<string, KindMeta> = KINDS.reduce<Record<string, KindMeta>>(
  (acc, item) => { acc[item.kind] = item; return acc; },
  {},
);

const FACET_OPTIONS: { value: string; label: string }[] = [
  { value: 'pattern', label: '正则模式 pattern' },
  { value: 'minLength', label: '最小长度 minLength' },
  { value: 'maxLength', label: '最大长度 maxLength' },
  { value: 'totalDigits', label: '最大总位数 totalDigits' },
  { value: 'fractionDigits', label: '最大小数位 fractionDigits' },
  { value: 'minInclusive', label: '最小值（含）minInclusive' },
  { value: 'maxInclusive', label: '最大值（含）maxInclusive' },
];

const FACET_LABEL: Record<string, string> = FACET_OPTIONS.reduce<Record<string, string>>(
  (acc, item) => { acc[item.value] = item.label; return acc; },
  {},
);

const NUMERIC_FACETS = new Set(['minLength', 'maxLength', 'totalDigits', 'fractionDigits', 'minInclusive', 'maxInclusive']);

const SEVERITY_COLOR: Record<string, string> = {
  Violation: 'red',
  Warning: 'gold',
  Info: 'blue',
};

// ── 数据归一化 ────────────────────────────────────────────────

function pickItems(res: any): any[] {
  if (Array.isArray(res)) return res;
  if (Array.isArray(res?.items)) return res.items;
  return [];
}

/** 从左侧树响应中展平对象节点（多父节点会重复出现，后续按 code 去重合并） */
function collectTreeObjects(res: any): any[] {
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

function mergeObjects(treeNodes: any[], listItems: any[]): DictObject[] {
  const map = new Map<string, DictObject>();
  const merge = (raw: any) => {
    if (!raw?.code) return;
    const exist = map.get(raw.code);
    const attrs = Array.isArray(raw.attributes) ? raw.attributes : exist?.attributes;
    map.set(raw.code, {
      code: raw.code,
      name: raw.name || exist?.name || raw.code,
      category: raw.category || exist?.category,
      attributes: attrs,
    });
  };
  treeNodes.forEach(merge);
  listItems.forEach(merge);
  return Array.from(map.values());
}

function optionLabel(name: string | undefined, code: string): string {
  if (!name || name === code) return code;
  return `${name}（${code}）`;
}

// ── 中文句式 / Manchester 表达式 ─────────────────────────────

function facetText(facet: { kind: string; value: string | number }): string {
  const label = FACET_LABEL[facet.kind] || facet.kind;
  return `${label} ${facet.value}`;
}

function xsdTypeOf(dataType?: string): string {
  if (dataType === 'number') return 'xsd:decimal';
  if (dataType === 'date') return 'xsd:date';
  if (dataType === 'boolean') return 'xsd:boolean';
  return 'xsd:string';
}

/** 合并字典后创建名称解析器，供表格与弹窗共享 */
function createNameResolver(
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

type NameResolver = ReturnType<typeof createNameResolver>;

/** 表格中文句式：由同一批 kind/subject/object/chain/facets + 名称映射渲染 */
function chineseSentence(axiom: Pick<OntologyAxiom, 'kind' | 'subject' | 'object' | 'chain' | 'facets'>, names: NameResolver): string {
  const s = names.refLabel(axiom.subject);
  const o = names.refLabel(axiom.object);
  switch (axiom.kind) {
    case 'subClassOf':
      return `${s} 是 ${o} 的子类`;
    case 'subPropertyOf':
      return `${s} 是 ${o} 的子属性`;
    case 'equivalentClass':
      return `${s} 与 ${o} 等价`;
    case 'disjointWith':
      return `${s} 与 ${o} 互斥`;
    case 'transitive':
      return `${s} 具有传递性`;
    case 'symmetric':
      return `${s} 具有对称性`;
    case 'functional':
      return `${s} 具有单值性`;
    case 'inverseFunctional':
      return `${s} 具有逆单值性`;
    case 'reflexive':
      return `${s} 具有自反性`;
    case 'irreflexive':
      return `${s} 具有非自反性`;
    case 'asymmetric':
      return `${s} 具有非对称性`;
    case 'propertyChain': {
      const chain = (axiom.chain || []).map((item) => names.refLabel(item));
      return `${s} 由关系链 ${chain.join(' → ') || '—'} 推导`;
    }
    case 'datatypeFacet': {
      const facets = (axiom.facets || []).map(facetText);
      return `${s} 的取值范围：${facets.join('，') || '—'}`;
    }
    default:
      return axiom.kind;
  }
}

function quoteIfNeeded(code: string): string {
  if (!code) return code;
  if (/[\s()',]|^o$/.test(code)) {
    return `'${code.replace(/\\/g, '\\\\').replace(/'/g, "\\'")}'`;
  }
  return code;
}

/** 本地兜底 Manchester 表达式：validate 接口不可用或未返回 expression 时展示 */
function localManchester(payload: AxiomSavePayload, names: NameResolver): string {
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

interface FormFacet {
  kind: string;
  value: string;
}

interface AxiomFormState {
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

function emptyForm(kind: AxiomKind): AxiomFormState {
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
    chain: [],
    facets: kind === 'datatypeFacet' ? [{ kind: 'minInclusive', value: '' }] : [],
    description: '',
    status: 'active',
  };
}

function formFromAxiom(axiom: OntologyAxiom): AxiomFormState {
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

function facetValueToPayload(facet: FormFacet): AxiomFacet {
  const raw = facet.value.trim();
  if (NUMERIC_FACETS.has(facet.kind) && raw !== '' && !Number.isNaN(Number(raw))) {
    return { kind: facet.kind, value: Number(raw) };
  }
  return { kind: facet.kind, value: raw };
}

/** 表单 → 请求载荷；缺必填项时返回 error 文案 */
function buildAxiomPayload(form: AxiomFormState): { payload?: AxiomSavePayload; error?: string } {
  const meta = KIND_META[form.kind];
  const common = {
    kind: form.kind,
    description: form.description.trim(),
    status: form.status,
  };
  switch (meta.target) {
    case 'entity-entity': {
      if (!form.subjectEntity || !form.objectEntity) return { error: '请选择两侧的对象类' };
      return {
        payload: {
          ...common,
          subject: { kind: 'entity', ref: form.subjectEntity },
          object: { kind: 'entity', ref: form.objectEntity },
        },
      };
    }
    case 'subProperty': {
      if (form.scope === 'relation') {
        if (!form.subjectRelation || !form.objectRelation) return { error: '请选择子关系与父关系' };
        return {
          payload: {
            ...common,
            subject: { kind: 'relation', ref: form.subjectRelation },
            object: { kind: 'relation', ref: form.objectRelation },
          },
        };
      }
      if (!form.subjectOwner || !form.subjectAttr || !form.objectOwner || !form.objectAttr) {
        return { error: '请选择两侧的属性（需带所属对象）' };
      }
      return {
        payload: {
          ...common,
          subject: { kind: 'attribute', ref: form.subjectAttr, owner: form.subjectOwner },
          object: { kind: 'attribute', ref: form.objectAttr, owner: form.objectOwner },
        },
      };
    }
    case 'relation-only': {
      if (!form.subjectRelation) return { error: '请选择关系' };
      return {
        payload: {
          ...common,
          subject: { kind: 'relation', ref: form.subjectRelation },
        },
      };
    }
    case 'relation-chain': {
      if (!form.subjectRelation) return { error: '请选择推出的目标关系' };
      if (form.chain.length < 2) return { error: '属性链至少需要选择 2 个关系' };
      return {
        payload: {
          ...common,
          subject: { kind: 'relation', ref: form.subjectRelation },
          chain: form.chain.map((ref) => ({ kind: 'relation' as const, ref })),
        },
      };
    }
    case 'attribute-facet': {
      if (!form.subjectOwner || !form.subjectAttr) return { error: '请选择所属对象与属性' };
      const facets = form.facets.filter((f) => f.value.trim() !== '');
      if (facets.length === 0) return { error: '请至少填写一条取值限制' };
      return {
        payload: {
          ...common,
          subject: { kind: 'attribute', ref: form.subjectAttr, owner: form.subjectOwner },
          facets: facets.map(facetValueToPayload),
        },
      };
    }
    default:
      return { error: '未知公理类型' };
  }
}

function isForceError(err: any): boolean {
  return err?.bizCode === 1003 || err?.code === 1003;
}

// ── 组件 ─────────────────────────────────────────────────────

const AxiomTab: React.FC<Props> = ({ kbId, canWrite = false }) => {
  // 列表状态
  const [items, setItems] = useState<OntologyAxiom[]>([]);
  const [total, setTotal] = useState(0);
  const [kindCounts, setKindCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [kindFilter, setKindFilter] = useState<string>('all');
  const [statusFilter, setStatusFilter] = useState<'all' | AxiomStatus>('all');
  const [keywordInput, setKeywordInput] = useState('');
  const [keyword, setKeyword] = useState('');
  const [page, setPage] = useState(1);
  const PAGE_SIZE = 10;

  // 字典状态（对象 / 关系 / 属性，供下拉与名称映射）
  const [dictObjects, setDictObjects] = useState<DictObject[]>([]);
  const [dictRelations, setDictRelations] = useState<DictRelation[]>([]);
  const [attrsCache, setAttrsCache] = useState<Record<string, DictAttribute[]>>({});
  const [dictError, setDictError] = useState<string | null>(null);
  const [dictLoading, setDictLoading] = useState(false);
  const fetchingOwners = useRef<Set<string>>(new Set());

  // 状态切换
  const [togglingKey, setTogglingKey] = useState<string | null>(null);
  const [pending, setPending] = useState<{
    axiom: OntologyAxiom;
    target: AxiomStatus;
    data: AxiomStatusPreview;
  } | null>(null);
  const [force, setForce] = useState(false);
  const [applying, setApplying] = useState(false);

  // 新建 / 编辑弹窗
  const [modalOpen, setModalOpen] = useState(false);
  const [editing, setEditing] = useState<OntologyAxiom | null>(null);
  const [form, setForm] = useState<AxiomFormState>(() => emptyForm('subClassOf'));
  const [saving, setSaving] = useState(false);
  const [previewExpression, setPreviewExpression] = useState('');
  const [previewIssues, setPreviewIssues] = useState<RuleIssue[]>([]);
  const [validating, setValidating] = useState(false);
  const validateTimer = useRef<ReturnType<typeof setTimeout>>();

  // 搜索防抖
  useEffect(() => {
    const timer = setTimeout(() => {
      setKeyword(keywordInput.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [keywordInput]);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listOntologyAxioms(kbId, {
        kind: kindFilter === 'all' ? undefined : kindFilter,
        status: statusFilter === 'all' ? undefined : statusFilter,
        keyword: keyword || undefined,
        page,
        page_size: PAGE_SIZE,
      });
      setItems(res.items || []);
      setTotal(res.total ?? (res.items || []).length);
      setKindCounts(res.kind_counts || {});
    } catch (err: any) {
      setLoadError(err?.message || '加载公理列表失败');
    } finally {
      setLoading(false);
    }
  }, [kbId, kindFilter, statusFilter, keyword, page]);

  useEffect(() => {
    load();
  }, [load]);

  const loadDictionaries = useCallback(async () => {
    setDictLoading(true);
    setDictError(null);
    try {
      const [objectsRes, treeRes, relationsRes] = await Promise.allSettled([
        Promise.resolve().then(() => listOntologyObjects(kbId)),
        Promise.resolve().then(() => getDefinitionTree(kbId)),
        Promise.resolve().then(() => listOntologyRelationDefs(kbId)),
      ]);
      const listItems = objectsRes.status === 'fulfilled' ? pickItems(objectsRes.value) : [];
      const treeNodes = treeRes.status === 'fulfilled' ? collectTreeObjects(treeRes.value) : [];
      const relations = relationsRes.status === 'fulfilled'
        ? pickItems(relationsRes.value) as DictRelation[]
        : [];
      const merged = mergeObjects(treeNodes, listItems);
      setDictObjects(merged);
      setDictRelations(relations.filter((item) => item?.code));
      const failed = [objectsRes, treeRes, relationsRes].filter((r) => r.status === 'rejected');
      if (failed.length === 3) {
        const first = failed[0] as PromiseRejectedResult;
        setDictError(first.reason?.message || '加载对象 / 关系字典失败');
      }
    } catch (err: any) {
      setDictError(err?.message || '加载对象 / 关系字典失败');
    } finally {
      setDictLoading(false);
    }
  }, [kbId]);

  useEffect(() => {
    loadDictionaries();
  }, [loadDictionaries]);

  // 合并内嵌属性与明细接口缓存，供属性下拉与名称映射使用
  const attrsByOwner = useMemo<Record<string, DictAttribute[]>>(() => {
    const map: Record<string, DictAttribute[]> = {};
    dictObjects.forEach((obj) => {
      if (obj.attributes && obj.attributes.length > 0) map[obj.code] = obj.attributes;
    });
    Object.entries(attrsCache).forEach(([code, list]) => {
      if (list.length > 0 || !map[code]) map[code] = list;
    });
    return map;
  }, [dictObjects, attrsCache]);

  const ensureOwnerAttributes = useCallback(async (ownerCode: string) => {
    if (!ownerCode) return;
    if (attrsByOwner[ownerCode] || fetchingOwners.current.has(ownerCode)) return;
    fetchingOwners.current.add(ownerCode);
    try {
      const res = await listOntologyAttributes(kbId, ownerCode);
      setAttrsCache((prev) => ({ ...prev, [ownerCode]: pickItems(res) as DictAttribute[] }));
    } catch {
      // 属性明细拉取失败不阻断编辑；下拉为空时仍可手动保存并在校验里暴露问题
      setAttrsCache((prev) => ({ ...prev, [ownerCode]: [] }));
    } finally {
      fetchingOwners.current.delete(ownerCode);
    }
  }, [attrsByOwner, kbId]);

  useEffect(() => {
    if (!modalOpen) return;
    [form.subjectOwner, form.objectOwner].forEach((owner) => {
      if (owner && !attrsByOwner[owner]) ensureOwnerAttributes(owner);
    });
  }, [modalOpen, form.subjectOwner, form.objectOwner, attrsByOwner, ensureOwnerAttributes]);

  const names = useMemo(
    () => createNameResolver(dictObjects, dictRelations, attrsByOwner),
    [dictObjects, dictRelations, attrsByOwner],
  );

  // ── 状态切换 ──────────────────────────────────────────────
  const handleToggle = async (record: OntologyAxiom, next: boolean) => {
    const target: AxiomStatus = next ? 'active' : 'inactive';
    setTogglingKey(record.axiom_key);
    try {
      if (target === 'active') {
        const data = await previewOntologyAxiomStatus(kbId, record.axiom_key, target);
        if (data.unchanged) {
          message.info('公理状态未变化');
          return;
        }
        setForce(false);
        setPending({ axiom: record, target, data });
      } else {
        await setOntologyAxiomStatus(kbId, record.axiom_key, target);
        message.success('已停用公理');
        await load();
      }
    } catch (err: any) {
      message.error(err?.message || '切换公理状态失败');
    } finally {
      setTogglingKey(null);
    }
  };

  const applyPending = async (forceFlag: boolean) => {
    if (!pending) return;
    setApplying(true);
    try {
      await setOntologyAxiomStatus(kbId, pending.axiom.axiom_key, pending.target, { force: forceFlag });
      message.success(forceFlag ? '已强制启用公理' : '公理状态已更新');
      setPending(null);
      await load();
    } catch (err: any) {
      if (!forceFlag && isForceError(err)) {
        Modal.confirm({
          title: '启用公理会触发规则校验失败',
          content: err?.message || '受影响规则存在冲突，是否强制启用？',
          okText: '强制启用',
          cancelText: '取消',
          onOk: () => applyPending(true),
        });
      } else {
        message.error(err?.message || '应用公理状态失败');
      }
    } finally {
      setApplying(false);
    }
  };

  // ── 新建 / 编辑 ───────────────────────────────────────────
  const openCreate = () => {
    setEditing(null);
    const initialKind = KIND_META[kindFilter]?.kind || 'subClassOf';
    setForm(emptyForm(initialKind));
    setPreviewExpression('');
    setPreviewIssues([]);
    setModalOpen(true);
  };

  const openEdit = (record: OntologyAxiom) => {
    setEditing(record);
    setForm(formFromAxiom(record));
    setPreviewExpression(record.expression || '');
    setPreviewIssues(record.issues || []);
    setModalOpen(true);
  };

  const patchForm = (patch: Partial<AxiomFormState>) => {
    setForm((prev) => ({ ...prev, ...patch }));
    // 表单变化后旧的服务端表达式与校验结果立即失效，等待防抖后的新结果
    setPreviewExpression('');
    setPreviewIssues([]);
  };

  const changeKind = (kind: AxiomKind) => {
    setForm((prev) => ({
      ...emptyForm(kind),
      description: prev.description,
      status: prev.status,
    }));
    setPreviewExpression('');
    setPreviewIssues([]);
  };

  // 未保存表单实时校验 + 表达式预览（防抖）
  useEffect(() => {
    if (!modalOpen) return undefined;
    if (validateTimer.current) clearTimeout(validateTimer.current);
    const { payload } = buildAxiomPayload(form);
    if (!payload) {
      setPreviewExpression('');
      setPreviewIssues([]);
      return undefined;
    }
    validateTimer.current = setTimeout(async () => {
      setValidating(true);
      try {
        const res = await validateOntologyAxioms(kbId, [payload]);
        const first = res.axioms?.[0];
        setPreviewExpression(first?.expression || localManchester(payload, names));
        const issues = [
          ...(first?.issues || []),
          ...(res.issues || []),
        ];
        setPreviewIssues(issues);
      } catch (err: any) {
        setPreviewExpression(localManchester(payload, names));
        const issues = err?.errorDetails?.issues;
        setPreviewIssues(Array.isArray(issues) ? issues : []);
      } finally {
        setValidating(false);
      }
    }, 400);
    return () => {
      if (validateTimer.current) clearTimeout(validateTimer.current);
    };
  }, [modalOpen, form, kbId, names]);

  const save = async (forceFlag = false) => {
    const { payload, error } = buildAxiomPayload(form);
    if (error || !payload) {
      message.error(error || '请补全公理信息');
      return;
    }
    setSaving(true);
    try {
      const body: AxiomSavePayload = {
        ...payload,
        force: forceFlag,
        ...(editing?.content_revision != null ? { expected_content_revision: editing.content_revision } : {}),
      };
      if (editing) {
        await updateOntologyAxiom(kbId, editing.axiom_key, body);
      } else {
        await createOntologyAxiom(kbId, body);
      }
      message.success(editing ? '公理已更新' : '公理已创建');
      setModalOpen(false);
      await load();
    } catch (err: any) {
      if (!forceFlag && isForceError(err)) {
        Modal.confirm({
          title: '公理变更会影响规则校验',
          content: err?.message || '保存后将导致规则校验失败，是否强制保存？',
          okText: '强制保存',
          cancelText: '取消',
          onOk: () => save(true),
        });
      } else {
        message.error(err?.message || '保存公理失败');
      }
    } finally {
      setSaving(false);
    }
  };

  const remove = async (record: OntologyAxiom) => {
    try {
      await deleteOntologyAxiom(kbId, record.axiom_key);
      message.success('公理已删除');
      await load();
    } catch (err: any) {
      message.error(err?.message || '删除公理失败');
    }
  };

  // ── 下拉选项 ──────────────────────────────────────────────
  const entityOptions = useMemo(
    () => dictObjects.map((obj) => ({ value: obj.code, label: optionLabel(obj.name, obj.code) })),
    [dictObjects],
  );
  const relationOptions = useMemo(
    () => dictRelations.map((rel) => ({ value: rel.code, label: optionLabel(rel.name, rel.code) })),
    [dictRelations],
  );
  const ownerOptions = entityOptions;
  const attrOptionsOf = (owner: string) => (
    (attrsByOwner[owner] || []).map((attr) => ({
      value: attr.code,
      label: optionLabel(attr.name, attr.code),
    }))
  );

  // ── 表格 ──────────────────────────────────────────────────
  const renderIssues = (issues: RuleIssue[] = []) => (
    <Space size={[4, 4]} wrap>
      {issues.map((issue, index) => (
        <Tooltip key={`${issue.code}-${index}`} title={issue.code}>
          <Tag color={SEVERITY_COLOR[issue.severity] || 'default'} style={{ marginInlineEnd: 0 }}>
            <WarningOutlined /> {issue.code}
          </Tag>
        </Tooltip>
      ))}
    </Space>
  );

  const columns: ColumnsType<OntologyAxiom> = [
    {
      title: '公理类型',
      dataIndex: 'kind',
      width: 170,
      render: (value: string) => {
        const meta = KIND_META[value];
        return (
          <Space orientation="vertical" size={0}>
            <span style={{ fontWeight: 500 }}>{meta?.label || value}</span>
            <span style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>
              {meta?.code || value}
            </span>
          </Space>
        );
      },
    },
    {
      title: '公理表达式',
      dataIndex: 'expression',
      render: (_: unknown, record) => {
        const sentence = chineseSentence(record, names);
        const manchester = record.expression || localManchester(toPayloadFromRecord(record), names);
        const issues = record.issues || [];
        return (
          <Space orientation="vertical" size={2}>
            <Tooltip title={<code>{manchester}</code>}>
              <span>{sentence}</span>
            </Tooltip>
            {issues.length > 0 && renderIssues(issues)}
          </Space>
        );
      },
    },
    {
      title: '说明',
      dataIndex: 'description',
      ellipsis: true,
      width: 200,
      render: (value: string | null | undefined) => value || '—',
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 90,
      render: (value: AxiomStatus, record) => (
        <Switch
          size="small"
          checked={value === 'active'}
          loading={togglingKey === record.axiom_key}
          disabled={!canWrite}
          onChange={(next) => handleToggle(record, next)}
        />
      ),
    },
    {
      title: '操作',
      width: 150,
      render: (_: unknown, record) => (
        <Space size={4}>
          <Button
            type="link"
            size="small"
            icon={<EditOutlined />}
            disabled={!canWrite}
            onClick={() => openEdit(record)}
          >
            编辑
          </Button>
          <Popconfirm
            title="确认删除该公理？"
            description="删除后不可恢复，且不再参与推理与规则校验。"
            okText="删除"
            cancelText="取消"
            disabled={!canWrite}
            onConfirm={() => remove(record)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled={!canWrite}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const allCount = kindCounts.all ?? (kindFilter === 'all' && statusFilter === 'all' && !keyword
    ? total
    : undefined);

  const renderChanges = (title: string, changes: AxiomViewChange[]) => {
    if (!changes.length) return null;
    return (
      <div style={{ marginTop: 12 }}>
        <div style={{ fontWeight: 600, marginBottom: 4 }}>{title}</div>
        {changes.map((change) => (
          <div key={change.key} style={{ fontSize: 12, marginBottom: 4 }}>
            <code>{change.key}</code>
            {change.added.length > 0 && (
              <Tag color="green" style={{ marginLeft: 8 }}>+ {change.added.join(', ')}</Tag>
            )}
            {change.removed.length > 0 && (
              <Tag color="red" style={{ marginLeft: 8 }}>- {change.removed.join(', ')}</Tag>
            )}
          </div>
        ))}
      </div>
    );
  };

  const currentKindMeta = KIND_META[form.kind] || KINDS[0];
  const draftPayload = buildAxiomPayload(form).payload;
  const fallbackExpression = draftPayload ? localManchester(draftPayload, names) : '';
  const shownExpression = previewExpression || fallbackExpression;

  return (
    <div className="ontology-def-layout">
      {/* 左侧公理类型导航 */}
      <div className="ontology-def-side">
        <div className="ontology-def-nav-list">
          <button
            type="button"
            className={`ontology-def-nav-item${kindFilter === 'all' ? ' is-active' : ''}`}
            onClick={() => { setKindFilter('all'); setPage(1); }}
          >
            <span>
              <div className="ontology-def-nav-title">全部公理</div>
              <div className="ontology-def-nav-code">AllAxioms</div>
            </span>
            {allCount != null && <Tag className="ontology-def-nav-count">{allCount}</Tag>}
          </button>
          {KINDS.map((meta) => {
            const active = kindFilter === meta.kind;
            const count = kindCounts[meta.kind];
            return (
              <button
                key={meta.kind}
                type="button"
                className={`ontology-def-nav-item${active ? ' is-active' : ''}`}
                onClick={() => { setKindFilter(meta.kind); setPage(1); }}
              >
                <span style={{ minWidth: 0 }}>
                  <div className="ontology-def-nav-title">{meta.label}</div>
                  <div className="ontology-def-nav-code">{meta.code}</div>
                </span>
                {count != null && <Tag className="ontology-def-nav-count">{count}</Tag>}
              </button>
            );
          })}
        </div>
      </div>

      {/* 右侧列表区 */}
      <div className="ontology-def-main">

        <div className="ontology-def-toolbar">
          <Input
            allowClear
            value={keywordInput}
            onChange={(event) => setKeywordInput(event.target.value)}
            placeholder="搜索公理表达式 / 关联资源 / 说明"
            style={{ width: 260 }}
          />
          <Select
            value={statusFilter}
            onChange={(value) => { setStatusFilter(value); setPage(1); }}
            style={{ width: 140 }}
            options={[
              { value: 'all', label: '全部状态' },
              { value: 'active', label: '已启用' },
              { value: 'inactive', label: '已停用' },
            ]}
          />
          <div className="ontology-def-toolbar-spacer" />
          <Button icon={<ReloadOutlined />} loading={loading} onClick={load}>
            刷新
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!canWrite}
            onClick={openCreate}
          >
            新增公理
          </Button>
        </div>

        {loadError ? (
          <Alert
            type="error"
            showIcon
            title={loadError}
            action={<Button size="small" onClick={load}>重试</Button>}
          />
        ) : loading ? (
          <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>
        ) : items.length === 0 ? (
          <Empty description="暂无公理" />
        ) : (
          <Table
            rowKey="axiom_key"
            size="small"
            dataSource={items}
            columns={columns}
            pagination={{
              current: page,
              pageSize: PAGE_SIZE,
              total,
              showSizeChanger: false,
              showTotal: (count) => `共 ${count} 条公理 · ${PAGE_SIZE} 条 / 页`,
              onChange: (nextPage) => setPage(nextPage),
            }}
          />
        )}
      </div>

      {/* 新建 / 编辑弹窗 */}
      <Modal
        title={editing ? '编辑公理' : '新增公理'}
        open={modalOpen}
        width={720}
        destroyOnHidden
        onCancel={() => setModalOpen(false)}
        footer={(
          <Space>
            <Button onClick={() => setModalOpen(false)}>取消</Button>
            <Button type="primary" loading={saving} disabled={!canWrite} onClick={() => save(false)}>
              保存
            </Button>
          </Space>
        )}
      >
        <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <div>
            <div style={{ marginBottom: 4 }}>公理类型</div>
            <Select
              value={form.kind}
              style={{ width: '100%' }}
              onChange={changeKind}
              options={KINDS.map((meta) => ({
                value: meta.kind,
                label: `${meta.label}（${meta.kind}）`,
              }))}
            />
          </div>

          {currentKindMeta.target === 'entity-entity' && (
            <Space wrap size="middle">
              <div>
                <div style={{ marginBottom: 4 }}>
                  {form.kind === 'subClassOf' ? '子类' : '类 A'}
                </div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: 260 }}
                  value={form.subjectEntity || undefined}
                  placeholder="选择对象类"
                  options={entityOptions}
                  onChange={(value) => patchForm({ subjectEntity: value })}
                />
              </div>
              <div>
                <div style={{ marginBottom: 4 }}>
                  {form.kind === 'subClassOf' ? '父类' : '类 B'}
                </div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: 260 }}
                  value={form.objectEntity || undefined}
                  placeholder="选择对象类"
                  options={entityOptions}
                  onChange={(value) => patchForm({ objectEntity: value })}
                />
              </div>
            </Space>
          )}

          {currentKindMeta.target === 'subProperty' && (
            <>
              <div>
                <div style={{ marginBottom: 4 }}>子属性类型</div>
                <Select
                  style={{ width: 200 }}
                  value={form.scope}
                  onChange={(value: 'relation' | 'attribute') => patchForm({ scope: value })}
                  options={[
                    { value: 'relation', label: '关系子属性' },
                    { value: 'attribute', label: '属性子属性' },
                  ]}
                />
              </div>
              {form.scope === 'relation' ? (
                <Space wrap size="middle">
                  <div>
                    <div style={{ marginBottom: 4 }}>子关系</div>
                    <Select
                      showSearch
                      optionFilterProp="label"
                      style={{ width: 260 }}
                      value={form.subjectRelation || undefined}
                      placeholder="选择关系"
                      options={relationOptions}
                      onChange={(value) => patchForm({ subjectRelation: value })}
                    />
                  </div>
                  <div>
                    <div style={{ marginBottom: 4 }}>父关系</div>
                    <Select
                      showSearch
                      optionFilterProp="label"
                      style={{ width: 260 }}
                      value={form.objectRelation || undefined}
                      placeholder="选择关系"
                      options={relationOptions}
                      onChange={(value) => patchForm({ objectRelation: value })}
                    />
                  </div>
                </Space>
              ) : (
                <Space wrap size="middle" align="start">
                  <div>
                    <div style={{ marginBottom: 4 }}>子属性（所属对象 / 属性）</div>
                    <Space>
                      <Select
                        showSearch
                        optionFilterProp="label"
                        style={{ width: 150 }}
                        value={form.subjectOwner || undefined}
                        placeholder="所属对象"
                        options={ownerOptions}
                        onChange={(value) => patchForm({ subjectOwner: value, subjectAttr: '' })}
                      />
                      <Select
                        showSearch
                        optionFilterProp="label"
                        style={{ width: 150 }}
                        value={form.subjectAttr || undefined}
                        placeholder="属性"
                        options={attrOptionsOf(form.subjectOwner)}
                        onChange={(value) => patchForm({ subjectAttr: value })}
                      />
                    </Space>
                  </div>
                  <div>
                    <div style={{ marginBottom: 4 }}>父属性（所属对象 / 属性）</div>
                    <Space>
                      <Select
                        showSearch
                        optionFilterProp="label"
                        style={{ width: 150 }}
                        value={form.objectOwner || undefined}
                        placeholder="所属对象"
                        options={ownerOptions}
                        onChange={(value) => patchForm({ objectOwner: value, objectAttr: '' })}
                      />
                      <Select
                        showSearch
                        optionFilterProp="label"
                        style={{ width: 150 }}
                        value={form.objectAttr || undefined}
                        placeholder="属性"
                        options={attrOptionsOf(form.objectOwner)}
                        onChange={(value) => patchForm({ objectAttr: value })}
                      />
                    </Space>
                  </div>
                </Space>
              )}
            </>
          )}

          {currentKindMeta.target === 'relation-only' && (
            <div>
              <div style={{ marginBottom: 4 }}>关系</div>
              <Select
                showSearch
                optionFilterProp="label"
                style={{ width: 320 }}
                value={form.subjectRelation || undefined}
                placeholder="选择关系"
                options={relationOptions}
                onChange={(value) => patchForm({ subjectRelation: value })}
              />
            </div>
          )}

          {currentKindMeta.target === 'relation-chain' && (
            <Space orientation="vertical" size="small" style={{ width: '100%' }}>
              <div>
                <div style={{ marginBottom: 4 }}>推出的目标关系</div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: 320 }}
                  value={form.subjectRelation || undefined}
                  placeholder="选择关系"
                  options={relationOptions}
                  onChange={(value) => patchForm({ subjectRelation: value })}
                />
              </div>
              <div>
                <div style={{ marginBottom: 4 }}>关系链（至少 2 个，按选择顺序）</div>
                <Select
                  mode="multiple"
                  showSearch
                  optionFilterProp="label"
                  style={{ width: '100%' }}
                  value={form.chain}
                  placeholder="依次选择关系"
                  options={relationOptions}
                  onChange={(values: string[]) => patchForm({ chain: values })}
                />
              </div>
            </Space>
          )}

          {currentKindMeta.target === 'attribute-facet' && (
            <>
              <Space wrap size="middle">
                <div>
                  <div style={{ marginBottom: 4 }}>所属对象</div>
                  <Select
                    showSearch
                    optionFilterProp="label"
                    style={{ width: 200 }}
                    value={form.subjectOwner || undefined}
                    placeholder="选择对象"
                    options={ownerOptions}
                    onChange={(value) => patchForm({ subjectOwner: value, subjectAttr: '' })}
                  />
                </div>
                <div>
                  <div style={{ marginBottom: 4 }}>属性</div>
                  <Select
                    showSearch
                    optionFilterProp="label"
                    style={{ width: 200 }}
                    value={form.subjectAttr || undefined}
                    placeholder="选择属性"
                    options={attrOptionsOf(form.subjectOwner)}
                    onChange={(value) => patchForm({ subjectAttr: value })}
                  />
                </div>
              </Space>
              <div>
                <div style={{ marginBottom: 4 }}>取值限制</div>
                <Space orientation="vertical" size="small" style={{ width: '100%' }}>
                  {form.facets.map((facet, index) => (
                    <Space key={index}>
                      <Select
                        style={{ width: 240 }}
                        value={facet.kind}
                        options={FACET_OPTIONS}
                        onChange={(value) => {
                          const next = form.facets.map((item, i) => (
                            i === index ? { ...item, kind: value } : item
                          ));
                          patchForm({ facets: next });
                        }}
                      />
                      <Input
                        style={{ width: 180 }}
                        value={facet.value}
                        placeholder={NUMERIC_FACETS.has(facet.kind) ? '请输入数值' : '请输入取值'}
                        onChange={(event) => {
                          const next = form.facets.map((item, i) => (
                            i === index ? { ...item, value: event.target.value } : item
                          ));
                          patchForm({ facets: next });
                        }}
                      />
                      <Button
                        danger
                        icon={<DeleteOutlined />}
                        disabled={form.facets.length <= 1}
                        onClick={() => {
                          patchForm({ facets: form.facets.filter((_, i) => i !== index) });
                        }}
                      />
                    </Space>
                  ))}
                  <Button
                    type="dashed"
                    size="small"
                    icon={<PlusOutlined />}
                    onClick={() => patchForm({
                      facets: [...form.facets, { kind: 'minInclusive', value: '' }],
                    })}
                  >
                    添加限制
                  </Button>
                </Space>
              </div>
            </>
          )}

          <div>
            <div style={{ marginBottom: 4 }}>说明</div>
            <Input.TextArea
              rows={2}
              maxLength={500}
              value={form.description}
              onChange={(event) => patchForm({ description: event.target.value })}
              placeholder="选填，描述该公理的业务含义"
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>状态</div>
            <Switch
              checked={form.status === 'active'}
              checkedChildren="启用"
              unCheckedChildren="停用"
              onChange={(checked) => patchForm({ status: checked ? 'active' : 'inactive' })}
            />
          </div>

          <div>
            <div style={{ marginBottom: 4 }}>
              表达式预览 {validating && <Spin size="small" style={{ marginLeft: 8 }} />}
            </div>
            <div style={{
              padding: '8px 12px',
              background: 'var(--yx-bg-subtle, #f5f7fa)',
              borderRadius: 6,
              fontFamily: 'monospace',
              fontSize: 12,
              wordBreak: 'break-all',
              color: shownExpression ? 'inherit' : 'var(--yx-text-muted)',
            }}>
              {shownExpression || '补全目标字段后自动生成 Manchester 表达式'}
            </div>
            <div style={{ color: 'var(--yx-text-muted)', fontSize: 12, marginTop: 4 }}>
              中文展示：{draftPayload ? chineseSentence({ ...draftPayload, kind: form.kind }, names) : '—'}
            </div>
            {dictError && (
              <Alert
                type="warning"
                showIcon
                style={{ marginTop: 8 }}
                title="对象 / 关系字典加载失败，下拉可能为空"
                action={<Button size="small" onClick={loadDictionaries} loading={dictLoading}>重试</Button>}
              />
            )}
            {previewIssues.length > 0 && (
              <Alert
                type={previewIssues.some((issue) => issue.severity === 'Violation') ? 'error' : 'warning'}
                showIcon
                style={{ marginTop: 8 }}
                title="校验提示"
                description={(
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {previewIssues.map((issue, index) => (
                      <li key={`${issue.code}-${index}`}>
                        <code>{issue.code}</code>（{issue.severity}）
                        {issue.params?.reason ? `：${String(issue.params.reason)}` : ''}
                      </li>
                    ))}
                  </ul>
                )}
              />
            )}
          </div>
        </Space>
      </Modal>

      {/* 启用影响确认弹窗 */}
      <Modal
        title={pending?.target === 'active' ? '启用公理确认' : '停用公理确认'}
        open={!!pending}
        width={760}
        destroyOnHidden
        onCancel={() => setPending(null)}
        footer={(
          <Space>
            <Button onClick={() => setPending(null)}>取消</Button>
            <Button
              type="primary"
              loading={applying}
              disabled={!!pending?.data.has_violation && !force}
              onClick={() => applyPending(force)}
            >
              确认
            </Button>
          </Space>
        )}
      >
        {pending ? (
          <div>
            <Alert
              type="info"
              showIcon
              title="状态切换影响面"
              description={(
                <div>
                  <div>
                    <code>{pending.axiom.kind}</code> · {chineseSentence(pending.axiom, names)}
                  </div>
                  <div style={{ marginTop: 4 }}>
                    实体 {pending.data.impact.summary.entities} · 关系 {pending.data.impact.summary.relations}
                    {' · '}属性 {pending.data.impact.summary.attributes}
                    {' · '}特征 {pending.data.impact.summary.characteristics}
                    {' · '}受影响规则 {pending.data.affected_rules.length}
                  </div>
                </div>
              )}
            />
            {(pending.data.notes || []).map((note) => (
              <Alert
                key={note}
                type="warning"
                showIcon
                style={{ marginTop: 8 }}
                title={note}
              />
            ))}
            {(pending.data.new_axiom_issues || []).length > 0 && (
              <div style={{ marginTop: 12 }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>公理校验问题</div>
                {renderIssues(pending.data.new_axiom_issues || [])}
              </div>
            )}
            {renderChanges('实体影响', pending.data.impact.entities)}
            {renderChanges('关系影响', pending.data.impact.relations)}
            {renderChanges('属性影响', pending.data.impact.attributes)}
            {renderChanges('特征影响', pending.data.impact.characteristics)}
            {pending.data.affected_rules.length > 0 ? (
              <div style={{ marginTop: 12 }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>受影响规则</div>
                <Table
                  rowKey="rule_key"
                  size="small"
                  pagination={false}
                  dataSource={pending.data.affected_rules}
                  columns={[
                    {
                      title: '规则',
                      dataIndex: 'name',
                      render: (value: string, row) => (
                        <div>
                          <div>{value || row.rule_key}</div>
                          <div style={{ fontSize: 11, color: 'var(--yx-text-muted)' }}>
                            {row.rule_key}
                          </div>
                        </div>
                      ),
                    },
                    {
                      title: '新增问题',
                      render: (_: unknown, row) => renderIssues(row.new_issues),
                    },
                    {
                      title: '已解决',
                      render: (_: unknown, row) => renderIssues(row.resolved_issues),
                    },
                  ]}
                />
              </div>
            ) : (
              <div style={{ marginTop: 12, color: 'var(--yx-text-muted)', fontSize: 12 }}>
                无受影响规则
              </div>
            )}
            {pending.data.has_violation && (
              <Alert
                type="error"
                showIcon
                style={{ marginTop: 12 }}
                title="启用后会导致规则校验失败，需确认强制启用"
                description={(
                  <Checkbox checked={force} onChange={(event) => setForce(event.target.checked)}>
                    我已知晓影响，强制启用
                  </Checkbox>
                )}
              />
            )}
          </div>
        ) : null}
      </Modal>
    </div>
  );
};

/** 表格行缺少 expression 时，由公理项反推一份载荷用于本地 Manchester 兜底 */
function toPayloadFromRecord(record: OntologyAxiom): AxiomSavePayload {
  return {
    kind: record.kind,
    subject: record.subject,
    object: record.object,
    chain: record.chain,
    facets: record.facets,
  };
}

export default AxiomTab;
