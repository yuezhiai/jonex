import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, Button, Divider, Drawer, Empty, Input, Modal, Popconfirm, Segmented,
  Select, Space, Spin, Switch, Table, Tag, Tooltip, Upload, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  CloseOutlined, DeleteOutlined, EditOutlined, ExportOutlined, ImportOutlined,
  PlayCircleOutlined, PlusOutlined, ReloadOutlined, WarningOutlined,
} from '@ant-design/icons';
import {
  createReasoningRule, deleteReasoningRule, exportReasoningRules,
  getReasoningRuleConflicts, importReasoningRules, listReasoningRules,
  previewReasoning, setReasoningRuleStatus, updateReasoningRule,
  validateReasoningRules,
} from '@/api/reasoningRules';
import type {
  PreviewDerived, PreviewResult, ReasoningRule, RuleConflictItem, RuleConflictsResult,
  RuleImportResult, RuleIssue, RuleMode, RuleSavePayload, RuleStatus, RuleValidateResult,
  StructuredConclusion, StructuredPremise, StructuredRule, ValidationResult,
} from '@/api/reasoningRules';
import {
  getDefinitionTree, listOntologyObjects, listOntologyRelationDefs,
} from '@/api/ontologyDefinitions';
import './reasoningRules.scss';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

interface DictObject {
  code: string;
  name?: string;
}

interface DictRelation {
  code: string;
  name?: string;
  source_codes?: string[];
  target_codes?: string[];
  inverse_code?: string | null;
}

const TYPE_PREDICATE_VALUE = '__type_judgement__';

const ORIGIN_LABEL: Record<string, string> = {
  platform: '平台',
  studio: 'Studio',
  imported: '导入',
};

const ORIGIN_COLOR: Record<string, string> = {
  platform: 'blue',
  studio: 'purple',
  imported: 'default',
};

const VALIDATION_META: Record<ValidationResult, { label: string; color: string }> = {
  pass: { label: '通过', color: 'green' },
  warning: { label: '警告', color: 'orange' },
  error: { label: '失败', color: 'red' },
};

function pickItems(res: any): any[] {
  if (Array.isArray(res)) return res;
  if (Array.isArray(res?.items)) return res.items;
  return [];
}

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
    map.set(raw.code, {
      code: raw.code,
      name: raw.name || map.get(raw.code)?.name || raw.code,
    });
  };
  treeNodes.forEach(merge);
  listItems.forEach(merge);
  return Array.from(map.values());
}

function downloadText(filename: string, text: string) {
  const blob = new Blob([text], { type: 'text/yaml;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

function isForceError(err: any): boolean {
  return err?.bizCode === 1003 || err?.code === 1003;
}

/** 后端变量可能带 `?`；单字母统一展示成 A/B/C/D，多字母保留原样 */
function cleanVar(value?: string): string {
  const raw = (value || '').replace(/^\?/, '');
  return raw.length === 1 ? raw.toUpperCase() : raw;
}

function toApiVar(value?: string): string {
  const raw = (value || '').trim();
  if (!raw) return '';
  return raw.startsWith('?') ? raw : `?${raw}`;
}

function deriveValidationResult(rule: Pick<ReasoningRule, 'validation_result' | 'issues'>): ValidationResult {
  if (rule.validation_result) return rule.validation_result;
  const issues = rule.issues || [];
  if (issues.some((issue) => issue.severity === 'Violation')) return 'error';
  if (issues.some((issue) => issue.severity === 'Warning')) return 'warning';
  return 'pass';
}

function collectIssues(...groups: (RuleIssue[] | undefined)[]): RuleIssue[] {
  const seen = new Set<string>();
  const out: RuleIssue[] = [];
  groups.forEach((group) => {
    (group || []).forEach((issue) => {
      const key = `${issue.code}|${issue.severity}|${issue.target?.field || ''}|${issue.target?.id || ''}`;
      if (seen.has(key)) return;
      seen.add(key);
      out.push(issue);
    });
  });
  return out;
}

function atomFromApi(atom: any): StructuredPremise {
  if (atom?.kind === 'relation' || atom?.kind === 'rel') {
    return {
      kind: 'relation',
      subject: cleanVar(atom.subject ?? atom.s),
      relation: atom.relation ?? atom.p ?? '',
      object: cleanVar(atom.object ?? atom.o),
    };
  }
  return {
    kind: 'type',
    subject: cleanVar(atom?.subject ?? atom?.s),
    type: atom?.type ?? atom?.cls ?? '',
  };
}

/** 规范化规则为结构化形态：优先 structured_rule，历史行由 AST 派生 */
function normalizeStructured(rule: ReasoningRule): { premises: StructuredPremise[]; conclusion: StructuredConclusion } | null {
  const sr = rule.structured_rule;
  if (sr && Array.isArray(sr.premises) && sr.premises.length > 0 && sr.conclusion) {
    return {
      premises: sr.premises.map(atomFromApi),
      conclusion: atomFromApi(sr.conclusion),
    };
  }
  if (Array.isArray(rule.premises) && rule.premises.length > 0 && rule.conclusion) {
    return {
      premises: rule.premises.map(atomFromApi),
      conclusion: atomFromApi(rule.conclusion),
    };
  }
  return null;
}

function structuredToApi(premises: StructuredPremise[], conclusion: StructuredConclusion): StructuredRule {
  const mapAtom = (atom: StructuredPremise): StructuredPremise => (
    atom.kind === 'relation'
      ? {
        kind: 'relation',
        subject: toApiVar(atom.subject),
        relation: atom.relation || '',
        object: toApiVar(atom.object),
      }
      : {
        kind: 'type',
        subject: toApiVar(atom.subject),
        type: atom.type || '',
      }
  );
  return {
    premises: premises.map(mapAtom),
    conclusion: mapAtom(conclusion),
  };
}

function statementToDsl(atom: StructuredPremise): string {
  if (atom.kind === 'relation') {
    return `${toApiVar(atom.subject)} ${atom.relation || ''} ${toApiVar(atom.object)}`.trim();
  }
  return `${toApiVar(atom.subject)} 是 ${atom.type || ''}`.trim();
}

function structuredToDsl(premises: StructuredPremise[], conclusion: StructuredConclusion): string {
  const premiseText = premises.map(statementToDsl).filter(Boolean).join(' AND ');
  const conclusionText = statementToDsl(conclusion);
  if (!premiseText && !conclusionText) return '';
  return `IF ${premiseText} THEN ${conclusionText}`.trim();
}

function defaultPremises(): StructuredPremise[] {
  return [{ kind: 'relation', subject: '', relation: '', object: '' }];
}

function defaultConclusion(): StructuredConclusion {
  return { kind: 'relation', subject: '', relation: '', object: '' };
}

interface DslToken {
  kind: 'VAR' | 'NAME' | 'KW' | 'EOF';
  value: string;
}

/** 将 DSL v1 文本直接解析为结构化配置（不依赖校验接口） */
function parseDslToStructured(text: string): {
  premises: StructuredPremise[];
  conclusion: StructuredConclusion;
} | null {
  const tokens: DslToken[] = [];
  let i = 0;
  while (i < text.length) {
    const ch = text[i];
    if (/\s/.test(ch)) {
      i += 1;
      continue;
    }
    if (ch === '?') {
      i += 1;
      const match = /^[A-Za-z_][A-Za-z0-9_]*/.exec(text.slice(i));
      if (!match) return null;
      tokens.push({ kind: 'VAR', value: match[0] });
      i += match[0].length;
      continue;
    }
    if (ch === '"') {
      i += 1;
      let value = '';
      let closed = false;
      while (i < text.length) {
        if (text[i] === '\\' && i + 1 < text.length) {
          value += text[i + 1];
          i += 2;
          continue;
        }
        if (text[i] === '"') {
          i += 1;
          closed = true;
          break;
        }
        value += text[i];
        i += 1;
      }
      if (!closed) return null;
      tokens.push({ kind: 'NAME', value });
      continue;
    }
    let start = i;
    while (i < text.length && !/\s/.test(text[i]) && text[i] !== '?' && text[i] !== '"') i += 1;
    if (i === start) return null;
    const word = text.slice(start, i);
    if (word === 'IF' || word === 'AND' || word === 'THEN') {
      tokens.push({ kind: 'KW', value: word });
    } else {
      tokens.push({ kind: 'NAME', value: word });
    }
  }
  tokens.push({ kind: 'EOF', value: '' });
  let pos = 0;
  const peek = () => tokens[pos];
  const take = () => tokens[pos++];
  const isKw = (value: string) => peek().kind === 'KW' && peek().value === value;
  const isTypeIs = () => peek().kind === 'NAME' && peek().value === '是';
  const takeVar = () => {
    const token = peek();
    if (token.kind !== 'VAR' && token.kind !== 'NAME') return null;
    take();
    return cleanVar(token.value);
  };
  const takeName = () => {
    const token = peek();
    if (token.kind !== 'NAME') return null;
    take();
    return token.value;
  };
  const parseAtom = (): StructuredPremise | null => {
    const subject = takeVar();
    if (!subject) return null;
    if (isTypeIs()) {
      take();
      const cls = takeName();
      if (!cls) return null;
      return { kind: 'type', subject, type: cls };
    }
    const relation = takeName();
    if (!relation) return null;
    const object = takeVar();
    if (!object) return null;
    return { kind: 'relation', subject, relation, object };
  };
  if (!isKw('IF')) return null;
  take();
  const premises: StructuredPremise[] = [];
  const first = parseAtom();
  if (!first) return null;
  premises.push(first);
  while (isKw('AND')) {
    take();
    const atom = parseAtom();
    if (!atom || premises.length >= 4) return null;
    premises.push(atom);
  }
  if (!isKw('THEN')) return null;
  take();
  const conclusion = parseAtom();
  if (!conclusion || peek().kind !== 'EOF') return null;
  return { premises, conclusion };
}

const ReasoningRulesTab: React.FC<Props> = ({ kbId, canWrite = false }) => {
  // 列表状态
  const [items, setItems] = useState<ReasoningRule[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [keywordInput, setKeywordInput] = useState('');
  const [keyword, setKeyword] = useState('');
  const [statusFilter, setStatusFilter] = useState<'all' | RuleStatus>('all');
  const [validationFilter, setValidationFilter] = useState<'all' | ValidationResult>('all');
  const [page, setPage] = useState(1);
  const PAGE_SIZE = 10;
  const [expandedKeys, setExpandedKeys] = useState<Set<string>>(new Set());
  const [togglingKey, setTogglingKey] = useState<string | null>(null);

  // 字典（对象 / 关系名称与下拉）
  const [dictObjects, setDictObjects] = useState<DictObject[]>([]);
  const [dictRelations, setDictRelations] = useState<DictRelation[]>([]);
  const [dictError, setDictError] = useState<string | null>(null);
  const [dictLoading, setDictLoading] = useState(false);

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
      setDictObjects(mergeObjects(treeNodes, listItems));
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

  const objectNameMap = useMemo(
    () => new Map(dictObjects.map((item) => [item.code, item.name || item.code])),
    [dictObjects],
  );
  const relationNameMap = useMemo(
    () => new Map(dictRelations.map((item) => [item.code, item.name || item.code])),
    [dictRelations],
  );

  const objectLabel = useCallback((code?: string) => {
    if (!code) return '—';
    const name = objectNameMap.get(code);
    return name && name !== code ? `${name}（${code}）` : code;
  }, [objectNameMap]);
  const relationLabel = useCallback((code?: string) => {
    if (!code) return '—';
    const name = relationNameMap.get(code);
    return name && name !== code ? `${name}（${code}）` : code;
  }, [relationNameMap]);

  const statementSentence = useCallback((atom: StructuredPremise): string => {
    if (atom.kind === 'relation') {
      return `${atom.subject || '?'} ${relationLabel(atom.relation)} ${atom.object || '?'}`;
    }
    return `${atom.subject || '?'} 是 ${objectLabel(atom.type)}`;
  }, [objectLabel, relationLabel]);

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
      const res = await listReasoningRules(kbId, {
        keyword: keyword || undefined,
        status: statusFilter === 'all' ? undefined : statusFilter,
        validation_result: validationFilter === 'all' ? undefined : validationFilter,
        page,
        page_size: PAGE_SIZE,
      });
      setItems(res.items || []);
      setTotal(res.total ?? (res.items || []).length);
    } catch (err: any) {
      setLoadError(err?.message || '加载推理规则失败');
    } finally {
      setLoading(false);
    }
  }, [kbId, keyword, statusFilter, validationFilter, page]);

  useEffect(() => {
    load();
  }, [load]);

  const toggleExpand = (ruleKey: string) => {
    setExpandedKeys((prev) => {
      const next = new Set(prev);
      if (next.has(ruleKey)) next.delete(ruleKey);
      else next.add(ruleKey);
      return next;
    });
  };

  // ── 启停 ────────────────────────────────────────────────
  const applyStatus = async (rule: ReasoningRule, status: RuleStatus, forceFlag: boolean) => {
    setTogglingKey(rule.rule_key);
    try {
      await setReasoningRuleStatus(kbId, rule.rule_key, status, { force: forceFlag });
      message.success(status === 'active'
        ? (forceFlag ? '已强制启用规则' : '规则已启用')
        : '规则已停用');
      await load();
    } catch (err: any) {
      if (status === 'active' && !forceFlag && isForceError(err)) {
        const issues = (err?.errorDetails?.issues || []) as RuleIssue[];
        const desc = issues.length > 0
          ? issues.map((issue) => `${issue.code}（${issue.severity}）`).join('、')
          : (err?.message || '存在规则冲突');
        Modal.confirm({
          title: '启用规则会触发校验失败',
          content: `存在以下问题：${desc}。是否确认强制启用？`,
          okText: '强制启用',
          cancelText: '取消',
          onOk: () => applyStatus(rule, status, true),
        });
      } else {
        message.error(err?.message || '切换规则状态失败');
      }
    } finally {
      setTogglingKey(null);
    }
  };

  const handleToggle = (rule: ReasoningRule, next: boolean) => {
    applyStatus(rule, next ? 'active' : 'inactive', false);
  };

  const remove = async (rule: ReasoningRule) => {
    try {
      await deleteReasoningRule(kbId, rule.rule_key);
      message.success('规则已删除');
      await load();
    } catch (err: any) {
      message.error(err?.message || '删除规则失败');
    }
  };

  // ── 新建 / 编辑 ─────────────────────────────────────────
  const [editorOpen, setEditorOpen] = useState(false);
  const [editing, setEditing] = useState<ReasoningRule | null>(null);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [status, setStatus] = useState<RuleStatus>('active');
  const [ruleMode, setRuleMode] = useState<RuleMode>('structured');
  const [premises, setPremises] = useState<StructuredPremise[]>(defaultPremises);
  const [conclusion, setConclusion] = useState<StructuredConclusion>(defaultConclusion);
  const [dslText, setDslText] = useState('');
  const [editorIssues, setEditorIssues] = useState<RuleIssue[]>([]);
  const [validating, setValidating] = useState(false);
  const [converting, setConverting] = useState(false);
  const [saving, setSaving] = useState(false);
  const validateTimer = useRef<ReturnType<typeof setTimeout>>();
  // 结构化 → DSL 自动生成文本的快照：未改动 DSL 时切回结构化直接还原草稿
  const lastStructuredDslRef = useRef<string | null>(null);

  const resetEditorState = (rule?: ReasoningRule) => {
    lastStructuredDslRef.current = null;
    if (!rule) {
      setName('');
      setDescription('');
      setStatus('active');
      setRuleMode('structured');
      setPremises(defaultPremises());
      setConclusion(defaultConclusion());
      setDslText('');
      setEditorIssues([]);
      return;
    }
    setName(rule.name || '');
    setDescription(rule.description || '');
    setStatus(rule.status === 'inactive' ? 'inactive' : 'active');
    const normalized = normalizeStructured(rule);
    const mode: RuleMode = rule.rule_mode === 'dsl' ? 'dsl' : (normalized ? 'structured' : 'dsl');
    setRuleMode(mode);
    setPremises(normalized?.premises || defaultPremises());
    setConclusion(normalized?.conclusion || defaultConclusion());
    setDslText(rule.dsl || rule.text || structuredToDsl(
      normalized?.premises || defaultPremises(),
      normalized?.conclusion || defaultConclusion(),
    ));
    setEditorIssues(rule.issues || []);
  };

  const openCreate = () => {
    setEditing(null);
    resetEditorState();
    setEditorOpen(true);
  };

  const openEdit = (rule: ReasoningRule) => {
    setEditing(rule);
    resetEditorState(rule);
    setEditorOpen(true);
  };

  const patchPremise = (index: number, patch: Partial<StructuredPremise>) => {
    setPremises((prev) => prev.map((item, i) => ({
      ...item,
      ...(i === index ? patch : {}),
    })));
  };

  const changePremiseKind = (index: number, kind: 'relation' | 'type') => {
    setPremises((prev) => prev.map((item, i) => {
      if (i !== index) return item;
      if (kind === 'relation') {
        return { kind: 'relation', subject: item.subject || '', relation: '', object: '' };
      }
      return { kind: 'type', subject: item.subject || '', type: '' };
    }));
  };

  const selectPremisePredicate = (index: number, atom: StructuredPremise, value: string) => {
    if (value === TYPE_PREDICATE_VALUE) {
      if (atom.kind !== 'type') changePremiseKind(index, 'type');
      return;
    }
    if (atom.kind !== 'relation') {
      setPremises((prev) => prev.map((item, i) => (
        i === index
          ? { kind: 'relation', subject: item.subject || '', relation: value, object: '' }
          : item
      )));
      return;
    }
    patchPremise(index, { relation: value });
  };

  const addPremise = () => {
    setPremises((prev) => {
      if (prev.length >= 4) return prev;
      return [...prev, { kind: 'relation', subject: '', relation: '', object: '' }];
    });
  };

  const removePremise = (index: number) => {
    setPremises((prev) => (prev.length <= 1 ? prev : prev.filter((_, i) => i !== index)));
  };

  const patchConclusion = (patch: Partial<StructuredConclusion>) => {
    setConclusion((prev) => ({ ...prev, ...patch } as StructuredConclusion));
  };

  const changeConclusionKind = (kind: 'relation' | 'type') => {
    setConclusion((prev) => (kind === 'relation'
      ? { kind: 'relation', subject: prev.subject || '', relation: '', object: prev.kind === 'relation' ? prev.object : '' }
      : { kind: 'type', subject: prev.subject || '', type: prev.kind === 'type' ? prev.type : '' }));
  };

  const selectConclusionPredicate = (value: string) => {
    if (value === TYPE_PREDICATE_VALUE) {
      if (conclusion.kind !== 'type') changeConclusionKind('type');
      return;
    }
    if (conclusion.kind !== 'relation') {
      setConclusion({
        kind: 'relation',
        subject: conclusion.subject || '',
        relation: value,
        object: '',
      });
      return;
    }
    patchConclusion({ relation: value });
  };

  const entityOptions = useMemo(
    () => dictObjects.map((obj) => ({
      value: obj.code,
      label: obj.name && obj.name !== obj.code ? `${obj.name}（${obj.code}）` : obj.code,
    })),
    [dictObjects],
  );

  const entityOptionMap = useMemo(
    () => new Map(entityOptions.map((item) => [item.value, item])),
    [entityOptions],
  );

  const objectOption = useCallback((code: string) => (
    entityOptionMap.get(code) || { value: code, label: code }
  ), [entityOptionMap]);

  const conclusionVariableOptions = useMemo(() => {
    const codes: string[] = [];
    const push = (code?: string) => {
      if (code && !codes.includes(code)) codes.push(code);
    };
    premises.forEach((atom) => {
      push(atom.subject);
      if (atom.kind === 'relation') push(atom.object);
    });
    push(conclusion.subject);
    if (conclusion.kind === 'relation') push(conclusion.object);
    return codes.map((code) => objectOption(code));
  }, [premises, conclusion, objectOption]);

  const relationOptionsFor = useCallback((subjectObject?: string, objectObject?: string) => {
    const base = dictRelations.map((rel) => ({
      value: rel.code,
      label: rel.name && rel.name !== rel.code ? `${rel.name}（${rel.code}）` : rel.code,
    }));
    if (!subjectObject && !objectObject) return base;
    return dictRelations.filter((rel) => {
      if (subjectObject) {
        const sources = rel.source_codes || [];
        if (sources.length > 0 && !sources.includes(subjectObject)) return false;
      }
      if (objectObject) {
        const targets = rel.target_codes || [];
        if (targets.length > 0 && !targets.includes(objectObject)) return false;
      }
      return true;
    }).map((rel) => ({
      value: rel.code,
      label: rel.name && rel.name !== rel.code ? `${rel.name}（${rel.code}）` : rel.code,
    }));
  }, [dictRelations]);

  const predicateOptions = useCallback((
    subjectObject?: string, objectObject?: string,
  ) => {
    const relations = relationOptionsFor(subjectObject, objectObject);
    const groups: Array<{ label: string; options: Array<{ value: string; label: string }> }> = [
      {
        label: '类型判断（是）',
        options: [{ value: TYPE_PREDICATE_VALUE, label: '是' }],
      },
    ];
    if (relations.length > 0) {
      groups.push({ label: '本体关系', options: relations });
    }
    return groups;
  }, [relationOptionsFor]);

  const buildStructuredPayload = (): { payload?: RuleSavePayload; error?: string } => {
    if (!name.trim()) return { error: '请填写规则名称' };
    if (premises.length === 0) return { error: '请至少添加一条前提' };
    if (premises.length > 4) return { error: '前提最多 4 条' };
    for (let index = 0; index < premises.length; index += 1) {
      const atom = premises[index];
      if (!atom.subject) return { error: `第 ${index + 1} 条前提缺少源对象` };
      if (atom.kind === 'relation') {
        if (!atom.relation || !atom.object) return { error: `第 ${index + 1} 条关系条件缺少关系或目标对象` };
      } else if (!atom.type) {
        return { error: `第 ${index + 1} 条类型判断缺少本体对象` };
      }
    }
    if (!conclusion.subject) return { error: '结论缺少引用对象' };
    if (conclusion.kind === 'relation') {
      if (!conclusion.relation || !conclusion.object) return { error: '结论关系条件缺少关系或引用对象' };
    } else if (!conclusion.type) {
      return { error: '结论缺少本体对象' };
    }
    return {
      payload: {
        name: name.trim(),
        description: description.trim(),
        rule_mode: 'structured',
        structured_rule: structuredToApi(premises, conclusion),
        status,
      },
    };
  };

  const buildDslPayload = (): { payload?: RuleSavePayload; error?: string } => {
    if (!name.trim()) return { error: '请填写规则名称' };
    if (!dslText.trim()) return { error: '请填写 DSL 规则表达式' };
    return {
      payload: {
        name: name.trim(),
        description: description.trim(),
        rule_mode: 'dsl',
        dsl: dslText,
        status,
      },
    };
  };

  const buildEditorPayload = (): { payload?: RuleSavePayload; error?: string } => (
    ruleMode === 'structured' ? buildStructuredPayload() : buildDslPayload()
  );

  // 实时校验（防抖）
  useEffect(() => {
    if (!editorOpen) return undefined;
    if (validateTimer.current) clearTimeout(validateTimer.current);
    const { payload } = buildEditorPayload();
    if (!payload) {
      setEditorIssues([]);
      return undefined;
    }
    validateTimer.current = setTimeout(async () => {
      setValidating(true);
      try {
        const res = await validateReasoningRules(kbId, [{
          ...payload,
          rule_key: editing?.rule_key || 'draft',
        }]);
        const draft = res.rules?.[0];
        setEditorIssues(collectIssues(draft?.issues, res.issues));
      } catch (err: any) {
        const issues = err?.errorDetails?.issues;
        if (Array.isArray(issues)) setEditorIssues(issues);
      } finally {
        setValidating(false);
      }
    }, 400);
    return () => {
      if (validateTimer.current) clearTimeout(validateTimer.current);
    };
  }, [editorOpen, editing?.rule_key, name, description, status, ruleMode, premises, conclusion, dslText, kbId]);

  /** 结构化 ↔ DSL 切换：未改动的自动 DSL 直接还原结构化草稿；手动 DSL 解析/校验通过才填入 */
  const switchMode = async (next: RuleMode) => {
    if (next === ruleMode || converting) return;
    setConverting(true);
    try {
      if (next === 'dsl') {
        const { payload } = buildStructuredPayload();
        let nextDsl = structuredToDsl(premises, conclusion);
        if (payload) {
          try {
            const res = await validateReasoningRules(kbId, [{ ...payload, rule_key: editing?.rule_key || 'draft' }]);
            const draft = res.rules?.[0];
            if (draft?.dsl || draft?.text) nextDsl = draft.dsl || draft.text || nextDsl;
            setEditorIssues(collectIssues(draft?.issues, res.issues));
          } catch (err: any) {
            const issues = err?.errorDetails?.issues;
            if (Array.isArray(issues)) setEditorIssues(issues);
          }
        }
        lastStructuredDslRef.current = nextDsl;
        setDslText(nextDsl);
        setRuleMode('dsl');
        return;
      }
      // DSL → 结构化
      const trimmed = dslText.trim();
      const generated = lastStructuredDslRef.current;
      if (generated !== null && trimmed === generated.trim()) {
        // 从结构化切过来且未修改 DSL：直接还原原结构化草稿（允许部分字段未填）
        lastStructuredDslRef.current = null;
        setRuleMode('structured');
        return;
      }
      if (!trimmed) {
        if (generated === null) {
          setPremises(defaultPremises());
          setConclusion(defaultConclusion());
        }
        lastStructuredDslRef.current = null;
        setRuleMode('structured');
        return;
      }
      const parsed = parseDslToStructured(trimmed);
      if (parsed) {
        lastStructuredDslRef.current = null;
        setPremises(parsed.premises);
        setConclusion(parsed.conclusion);
        setRuleMode('structured');
        return;
      }
      // 本地无法识别时才回落后端解析（例如特殊转义等边界写法）
      try {
        const res = await validateReasoningRules(kbId, [{
          rule_key: editing?.rule_key || 'draft',
          name: name.trim() || 'draft',
          rule_mode: 'dsl',
          dsl: dslText,
          status,
          description: description.trim(),
        }]);
        const draft = res.rules?.[0];
        const structured = draft?.structured_rule;
        if (structured && Array.isArray(structured.premises) && structured.premises.length > 0 && structured.conclusion) {
          const normalized = normalizeStructured({
            rule_key: draft.rule_key || 'draft',
            text: draft.text || dslText,
            premises: draft.premises || [],
            conclusion: draft.conclusion || { kind: 'type', s: '', cls: '' },
            structured_rule: structured,
            rule_mode: draft.rule_mode || 'structured',
            name: name.trim() || 'draft',
            status,
            origin: 'platform',
            content_revision: editing?.content_revision || 0,
          });
          if (normalized) {
            lastStructuredDslRef.current = null;
            setPremises(normalized.premises);
            setConclusion(normalized.conclusion);
            setEditorIssues(collectIssues(draft.issues, res.issues));
            setRuleMode('structured');
            return;
          }
        }
        setEditorIssues(collectIssues(draft?.issues, res.issues));
        message.warning('DSL 表达式无法转换为结构化配置，请检查表达式');
      } catch (err: any) {
        const issues = err?.errorDetails?.issues;
        if (Array.isArray(issues)) setEditorIssues(issues);
        message.warning(err?.message || 'DSL 表达式格式无法识别，请检查 IF / AND / THEN 语法');
      }
    } finally {
      setConverting(false);
    }
  };

  const save = async (forceFlag = false) => {
    const { payload, error } = buildEditorPayload();
    if (error || !payload) {
      message.error(error || '请补全规则信息');
      return;
    }
    setSaving(true);
    try {
      const body: RuleSavePayload = {
        ...payload,
        force: forceFlag,
        ...(editing?.content_revision != null ? { expected_content_revision: editing.content_revision } : {}),
      };
      if (editing) {
        await updateReasoningRule(kbId, editing.rule_key, body);
      } else {
        await createReasoningRule(kbId, body);
      }
      message.success(editing ? '规则已更新' : '规则已创建');
      setEditorOpen(false);
      await load();
    } catch (err: any) {
      if (payload.status === 'active' && !forceFlag && isForceError(err)) {
        const issues = (err?.errorDetails?.issues || []) as RuleIssue[];
        const desc = issues.length > 0
          ? issues.map((issue) => `${issue.code}（${issue.severity}）`).join('、')
          : (err?.message || '存在规则冲突');
        Modal.confirm({
          title: '保存启用状态的规则将触发校验失败',
          content: `存在以下问题：${desc}。是否确认强制保存？`,
          okText: '强制保存',
          cancelText: '取消',
          onOk: () => save(true),
        });
      } else {
        message.error(err?.message || '保存规则失败');
      }
    } finally {
      setSaving(false);
    }
  };

  // ── 试跑 ────────────────────────────────────────────────
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [previewData, setPreviewData] = useState<PreviewResult | null>(null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [previewActions, setPreviewActions] = useState<PreviewResult['results']>([]);

  const openPreview = async (loader: () => Promise<PreviewResult>) => {
    setPreviewLoading(true);
    setPreviewError(null);
    setPreviewData(null);
    setPreviewActions([]);
    try {
      const res = await loader();
      setPreviewData(res);
      setPreviewActions(res.results || []);
      setPreviewOpen(true);
    } catch (err: any) {
      setPreviewError(err?.message || '规则试跑失败');
      setPreviewOpen(true);
    } finally {
      setPreviewLoading(false);
    }
  };

  const runPreviewSaved = (rule: ReasoningRule) => {
    // 后端按 rule_keys 试跑只执行 active 规则；停用规则改用单条规则载荷，便于编辑前验证
    if (rule.status === 'active') {
      return openPreview(() => previewReasoning(kbId, { ruleKeys: [rule.rule_key] }));
    }
    const structured = normalizeStructured(rule);
    const useDsl = rule.rule_mode === 'dsl' || !structured;
    const payload: RuleSavePayload = useDsl
      ? { name: rule.name, rule_mode: 'dsl', dsl: rule.dsl || rule.text || '', status: rule.status }
      : {
        name: rule.name,
        rule_mode: 'structured',
        structured_rule: structuredToApi(structured!.premises, structured!.conclusion),
        status: rule.status,
      };
    if (useDsl ? !payload.dsl : !payload.structured_rule) {
      return openPreview(() => previewReasoning(kbId, { ruleKeys: [rule.rule_key] }));
    }
    return openPreview(() => previewReasoning(kbId, {
      ruleMode: payload.rule_mode,
      structuredRule: payload.structured_rule || null,
      dsl: payload.dsl,
      rule: payload,
    }));
  };

  const runPreviewEditor = () => {
    const { payload, error } = buildEditorPayload();
    if (error || !payload) {
      message.error(error || '请补全规则信息');
      return;
    }
    return openPreview(() => previewReasoning(kbId, {
      ...(payload.rule_mode === 'structured'
        ? { ruleMode: 'structured' as RuleMode, structuredRule: payload.structured_rule || null }
        : { ruleMode: 'dsl' as RuleMode, dsl: payload.dsl || '' }),
      rule: payload,
    }));
  };

  const previewRows = useMemo<PreviewDerived[]>(() => (
    previewActions.flatMap((result) => (
      (result.derived || []).map((item) => ({
        ...item,
        rule_key: item.rule_key || result.rule_key,
      }))
    ))
  ), [previewActions]);

  const previewOutcome = (result: PreviewResult['results'][number]) => {
    const derived = result.derived || [];
    const fresh = derived.filter((item) => !item.already_asserted).length;
    const asserted = derived.filter((item) => item.already_asserted).length;
    if (result.status && result.status !== 'done') {
      const reason = result.reason || '';
      const unfinished = /timeout|deadline|neo4j_unavailable|unavailable/i.test(reason) || result.status === 'unresolved';
      return {
        label: unfinished ? '推理未完成' : '执行失败',
        color: unfinished ? 'orange' : 'red',
        count: 0,
        fresh,
        asserted,
        reason: reason || (unfinished ? '执行超时或推理图不可用' : '执行异常'),
      };
    }
    if (derived.length === 0) {
      return { label: '无匹配', color: 'default', count: 0, fresh: 0, asserted: 0, reason: result.reason || '未匹配到可推导事实' };
    }
    if (fresh > 0 && asserted > 0) {
      return { label: `新推导 ${fresh} · 已有事实 ${asserted}`, color: 'green', count: derived.length, fresh, asserted, reason: '—' };
    }
    if (fresh > 0) {
      return { label: `新推导 ${fresh} 条`, color: 'green', count: derived.length, fresh, asserted, reason: '—' };
    }
    return { label: `已有事实 ${asserted} 条`, color: 'blue', count: derived.length, fresh, asserted, reason: '—' };
  };

  // ── 冲突报告 ────────────────────────────────────────────
  const [conflictsOpen, setConflictsOpen] = useState(false);
  const [conflictsLoading, setConflictsLoading] = useState(false);
  const [conflictsError, setConflictsError] = useState<string | null>(null);
  const [conflictsData, setConflictsData] = useState<RuleConflictsResult | null>(null);

  const loadConflicts = useCallback(async () => {
    setConflictsLoading(true);
    setConflictsError(null);
    try {
      const res = await getReasoningRuleConflicts(kbId);
      setConflictsData(res);
    } catch (err: any) {
      const msg = err?.message || '加载冲突报告失败';
      setConflictsError(msg);
      message.error(msg);
    } finally {
      setConflictsLoading(false);
    }
  }, [kbId]);

  const openConflicts = () => {
    setConflictsOpen(true);
    loadConflicts();
  };

  const issueSummary = (issues: RuleIssue[]) => (
    <Space size={[4, 4]} wrap>
      {issues.map((issue, index) => (
        <Tooltip
          key={`${issue.code}-${index}`}
          title={`${issue.severity}${issue.target?.field ? ` @ ${issue.target.field}` : ''}${issue.params?.reason ? ` · ${String(issue.params.reason)}` : ''}`}
        >
          <Tag color={issue.severity === 'Violation' ? 'red' : issue.severity === 'Warning' ? 'orange' : 'default'}>
            {issue.code}
          </Tag>
        </Tooltip>
      ))}
    </Space>
  );

  // ── 导入导出 ────────────────────────────────────────────
  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState('');
  const [importMode, setImportMode] = useState<'merge' | 'replace'>('merge');
  const [importResult, setImportResult] = useState<RuleImportResult | null>(null);
  const [importing, setImporting] = useState(false);

  const dryRunImport = async () => {
    if (!importText.trim()) {
      message.error('请粘贴或上传 YAML 内容');
      return;
    }
    setImporting(true);
    try {
      const res = await importReasoningRules(kbId, importText, {
        dryRun: true, mode: importMode,
      });
      setImportResult(res);
    } catch (err: any) {
      message.error(err?.message || '导入预检失败');
    } finally {
      setImporting(false);
    }
  };

  const confirmImport = async () => {
    if (!importResult?.plan_hash) {
      message.error('请先执行预检');
      return;
    }
    setImporting(true);
    try {
      await importReasoningRules(kbId, importText, {
        dryRun: false, mode: importMode, planHash: importResult.plan_hash,
      });
      message.success('规则导入成功');
      setImportOpen(false);
      setImportText('');
      setImportResult(null);
      await load();
    } catch (err: any) {
      message.error(err?.message || '导入失败');
    } finally {
      setImporting(false);
    }
  };

  const exportRules = async () => {
    try {
      const res = await exportReasoningRules(kbId);
      downloadText(res.filename || `${kbId}_reasoning_rules.yaml`, res.yaml_text || '');
    } catch (err: any) {
      message.error(err?.message || '导出失败');
    }
  };

  // ── 表格列 ──────────────────────────────────────────────
  const renderExpression = (rule: ReasoningRule) => {
    const structured = normalizeStructured(rule);
    if (!structured) {
      const fallback = rule.dsl || rule.text || '—';
      return <span style={{ fontFamily: 'monospace', fontSize: 12 }}>{fallback}</span>;
    }
    const expanded = expandedKeys.has(rule.rule_key);
    const conclusionSentence = statementSentence(structured.conclusion);
    return (
      <div style={{ fontSize: 12 }}>
        <div style={{ fontWeight: 500 }}>
          IF {structured.premises.length} 条前提
        </div>
        <div>THEN {conclusionSentence}</div>
        {expanded && (
          <div style={{
            marginTop: 6,
            padding: '6px 8px',
            background: 'var(--yx-bg-subtle, #f5f7fa)',
            borderRadius: 6,
          }}>
            {structured.premises.map((atom, index) => (
              <div key={index}>IF {index + 1}. {statementSentence(atom)}</div>
            ))}
            <div>THEN {conclusionSentence}</div>
          </div>
        )}
        <Button
          type="link"
          size="small"
          style={{ paddingInline: 0, height: 20 }}
          onClick={() => toggleExpand(rule.rule_key)}
        >
          {expanded ? '收起' : '展开'}
        </Button>
      </div>
    );
  };

  const columns: ColumnsType<ReasoningRule> = [
    {
      title: '规则名称',
      dataIndex: 'name',
      width: 190,
      render: (value: string, record) => (
        <Space orientation="vertical" size={0}>
          <span style={{ fontWeight: 500 }}>{value}</span>
          <Tooltip title={record.rule_key}>
            <span style={{ color: 'var(--yx-text-muted)', fontSize: 12 }}>{record.rule_key}</span>
          </Tooltip>
        </Space>
      ),
    },
    {
      title: '规则表达式',
      dataIndex: 'dsl',
      render: (_: unknown, record) => renderExpression(record),
    },
    {
      title: '校验结果',
      width: 110,
      render: (_: unknown, record) => {
        const result = deriveValidationResult(record);
        const meta = VALIDATION_META[result];
        const issues = record.issues || [];
        const tag = <Tag color={meta.color}>{meta.label}</Tag>;
        if (issues.length === 0) return tag;
        return (
          <Tooltip title={(
            <div>
              {issues.map((issue, index) => (
                <div key={`${issue.code}-${index}`}>
                  {issue.code}（{issue.severity}）
                  {issue.params?.reason ? `：${String(issue.params.reason)}` : ''}
                </div>
              ))}
            </div>
          )}>
            {tag}
          </Tooltip>
        );
      },
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 90,
      render: (value: RuleStatus, record) => (
        <Switch
          size="small"
          checked={value === 'active'}
          loading={togglingKey === record.rule_key}
          disabled={!canWrite}
          onChange={(next) => handleToggle(record, next)}
        />
      ),
    },
    {
      title: '来源',
      dataIndex: 'origin',
      width: 100,
      render: (value: string) => (
        <Tag color={ORIGIN_COLOR[value] || 'default'}>
          {ORIGIN_LABEL[value] || value || '—'}
        </Tag>
      ),
    },
    {
      title: '操作',
      width: 190,
      render: (_: unknown, record) => (
        <Space size={2}>
          <Button
            type="link"
            size="small"
            icon={<PlayCircleOutlined />}
            loading={previewLoading}
            onClick={() => runPreviewSaved(record)}
          >
            试跑
          </Button>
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
            title="确认删除该规则？"
            description="删除后该规则不再参与推理。"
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

  // ── 编辑表单行渲染 ──────────────────────────────────────
  const renderRelationPremise = (
    atom: StructuredPremise,
    index: number,
  ) => {
    const predicateValue = atom.kind === 'type'
      ? TYPE_PREDICATE_VALUE
      : (atom.relation || undefined);
    return (
      <div key={`premise-${index}`} className="rule-predicate-row">
        <span className={`rule-predicate-label ${index === 0 ? 'is-if' : 'is-and'}`}>
          {index === 0 ? 'IF' : 'AND'}
        </span>
        <Select
          style={{ flex: 1, minWidth: 0 }}
          value={atom.subject || undefined}
          placeholder="源对象"
          options={entityOptions}
          onChange={(value) => patchPremise(index, { subject: value })}
        />
        <Select
          showSearch
          optionFilterProp="label"
          style={{ flex: 1.2, minWidth: 0 }}
          value={predicateValue}
          placeholder="关系 / 类型判断"
          options={predicateOptions(
            atom.subject,
            atom.kind === 'relation' ? atom.object : undefined,
          )}
          onChange={(value) => selectPremisePredicate(index, atom, value)}
        />
        {atom.kind === 'relation' ? (
          <Select
            style={{ flex: 1, minWidth: 0 }}
            value={atom.object || undefined}
            placeholder="目标对象"
            options={entityOptions}
            onChange={(value) => patchPremise(index, { object: value })}
          />
        ) : (
          <Select
            showSearch
            optionFilterProp="label"
            style={{ flex: 1, minWidth: 0 }}
            value={atom.type || undefined}
            placeholder="目标对象"
            options={entityOptions}
            onChange={(value) => patchPremise(index, { type: value })}
          />
        )}
        <Button
          className="rule-predicate-remove"
          type="text"
          icon={<CloseOutlined />}
          disabled={premises.length <= 1}
          onClick={() => removePremise(index)}
        />
      </div>
    );
  };

  const renderConclusion = () => {
    const predicateValue = conclusion.kind === 'type'
      ? TYPE_PREDICATE_VALUE
      : (conclusion.relation || undefined);
    return (
      <div className="rule-predicate-row is-conclusion">
        <span className="rule-predicate-label is-then">THEN</span>
        <Select
          style={{ flex: 1, minWidth: 0 }}
          value={conclusion.subject || undefined}
          placeholder="引用已有对象"
          options={conclusionVariableOptions}
          onChange={(value) => patchConclusion({ subject: value })}
        />
        <Select
          showSearch
          optionFilterProp="label"
          style={{ flex: 1.2, minWidth: 0 }}
          value={predicateValue}
          placeholder="关系 / 类型判断"
          options={predicateOptions(
            conclusion.subject,
            conclusion.kind === 'relation' ? conclusion.object : undefined,
          )}
          onChange={selectConclusionPredicate}
        />
        {conclusion.kind === 'relation' ? (
          <Select
            style={{ flex: 1, minWidth: 0 }}
            value={conclusion.object || undefined}
            placeholder="引用已有对象"
            options={conclusionVariableOptions}
            onChange={(value) => patchConclusion({ object: value })}
          />
        ) : (
          <Select
            showSearch
            optionFilterProp="label"
            style={{ flex: 1, minWidth: 0 }}
            value={conclusion.type || undefined}
            placeholder="目标对象"
            options={entityOptions}
            onChange={(value) => patchConclusion({ type: value })}
          />
        )}
      </div>
    );
  };

  // ── 冲突报告渲染 ────────────────────────────────────────
  const renderConflictItem = (item: RuleConflictItem) => {
    const meta = VALIDATION_META[item.validation_result] || VALIDATION_META.warning;
    return (
      <div
        key={item.rule_key}
        style={{
          border: '1px solid var(--yx-border-light, #f0f0f0)',
          borderRadius: 8,
          padding: 12,
          marginBottom: 10,
        }}
      >
        <Space style={{ marginBottom: 6 }} wrap>
          <span style={{ fontWeight: 600 }}>{item.name || item.rule_key}</span>
          <span style={{ color: 'var(--yx-text-muted)', fontSize: 12 }}>{item.rule_key}</span>
          <Tag color={meta.color}>{meta.label}</Tag>
        </Space>
        <div>{issueSummary(item.issues || [])}</div>
        {(item.issues || []).length > 0 && (
          <ul style={{ margin: '8px 0 0', paddingLeft: 18, fontSize: 12 }}>
            {(item.issues || []).map((issue, index) => (
              <li key={`${issue.code}-${index}`}>
                <code>{issue.code}</code>（{issue.severity}）
                {issue.target?.field ? ` @ ${issue.target.field}` : ''}
                {issue.target?.id ? ` · ${issue.target.id}` : ''}
                {issue.params?.reason ? ` — ${String(issue.params.reason)}` : ''}
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  };

  return (
    <div>
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          gap: 12,
          flexWrap: 'wrap',
          marginBottom: 12,
        }}
      >
        <Space wrap>
          <Input
            allowClear
            value={keywordInput}
            onChange={(event) => setKeywordInput(event.target.value)}
            placeholder="搜索规则名称"
            style={{ width: 200 }}
          />
          <Select
            value={statusFilter}
            onChange={(value) => { setStatusFilter(value); setPage(1); }}
            style={{ width: 130 }}
            options={[
              { value: 'all', label: '全部状态' },
              { value: 'active', label: '已启用' },
              { value: 'inactive', label: '已停用' },
            ]}
          />
          <Select
            value={validationFilter}
            onChange={(value) => { setValidationFilter(value); setPage(1); }}
            style={{ width: 150 }}
            options={[
              { value: 'all', label: '全部校验结果' },
              { value: 'pass', label: '通过' },
              { value: 'warning', label: '警告' },
              { value: 'error', label: '失败' },
            ]}
          />
          <Button icon={<ReloadOutlined />} loading={loading} onClick={load}>
            刷新
          </Button>
        </Space>
        <Space wrap>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!canWrite}
            onClick={openCreate}
          >
            新增规则
          </Button>
          <Button icon={<ImportOutlined />} disabled={!canWrite} onClick={() => setImportOpen(true)}>
            导入
          </Button>
          <Button icon={<ExportOutlined />} onClick={exportRules}>
            导出
          </Button>
          <Button icon={<WarningOutlined />} onClick={openConflicts}>
            冲突报告
          </Button>
        </Space>
      </div>

      {dictError && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title="对象 / 关系字典加载失败，规则表达式可能只显示编码"
          action={<Button size="small" loading={dictLoading} onClick={loadDictionaries}>重试</Button>}
        />
      )}

      {loadError ? (
        <Alert
          type="error"
          showIcon
          title={loadError}
          action={<Button size="small" onClick={load}>重试</Button>}
        />
      ) : loading ? (
        <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>
      ) : (
        <Table
          rowKey="rule_key"
          size="small"
          columns={columns}
          dataSource={items}
          locale={{
            emptyText: <Empty description="暂无推理规则" />,
          }}
          pagination={total > 0 ? {
            current: page,
            pageSize: PAGE_SIZE,
            total,
            showSizeChanger: false,
            onChange: (nextPage) => setPage(nextPage),
          } : false}
        />
      )}
      {!loadError && !loading && total > 0 && (
        <div style={{ marginTop: 8, color: 'var(--yx-text-muted)', fontSize: 12 }}>
          共 {total} 条规则
        </div>
      )}

      {/* 新建 / 编辑抽屉 */}
      <Drawer
        title={editing ? '编辑推理规则' : '新增推理规则'}
        size="large"
        open={editorOpen}
        onClose={() => setEditorOpen(false)}
        destroyOnHidden
        extra={(
          <Space>
            <Button loading={previewLoading} onClick={runPreviewEditor}>试跑</Button>
            <Button onClick={() => setEditorOpen(false)}>取消</Button>
            <Button type="primary" loading={saving} disabled={!canWrite} onClick={() => save(false)}>
              保存
            </Button>
          </Space>
        )}
      >
        <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <div>
            <div style={{ marginBottom: 4 }}>规则名称 <span style={{ color: '#ff4d4f' }}>*</span></div>
            <Input
              value={name}
              maxLength={128}
              placeholder="例如：隶属传递"
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>说明</div>
            <Input.TextArea
              rows={2}
              maxLength={500}
              value={description}
              placeholder="选填，描述规则业务含义"
              onChange={(event) => setDescription(event.target.value)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>状态</div>
            <Switch
              checked={status === 'active'}
              checkedChildren="启用"
              unCheckedChildren="停用"
              onChange={(checked) => setStatus(checked ? 'active' : 'inactive')}
            />
          </div>
          <div className="rule-editor-section">
            <div className="rule-editor-label">规则</div>
            <div className="rule-editor-card">
              <div className="rule-editor-toolbar">
                <Segmented
                  value={ruleMode}
                  disabled={converting}
                  onChange={(value) => switchMode(value as RuleMode)}
                  options={[
                    { value: 'structured', label: '结构化配置' },
                    { value: 'dsl', label: 'DSL 表达式' },
                  ]}
                />
              </div>

              <div className="rule-editor-body">
                {ruleMode === 'structured' ? (
                  <>
                    <div className="rule-section-head">
                      <span className="rule-section-title">条件</span>
                      <span className="rule-section-hint">全部满足时推导</span>
                    </div>
                    <div className="rule-premise-list">
                      {premises.map((atom, index) => renderRelationPremise(atom, index))}
                    </div>
                    <div className="rule-add-wrap">
                      <Button
                        className="rule-add-premise"
                        icon={<PlusOutlined />}
                        disabled={premises.length >= 4}
                        onClick={addPremise}
                      >
                        添加前提
                      </Button>
                    </div>
                    <div className="rule-limit-hint">
                      最多 4 条前提、4 个本体对象。
                    </div>
                    <Divider className="rule-divider" />
                    <div className="rule-section-head">
                      <span className="rule-section-title is-conclusion">结论</span>
                    </div>
                    {renderConclusion()}
                  </>
                ) : (
                  <div className="rule-dsl-editor">
                    <Input.TextArea
                      className="rule-dsl-input"
                      value={dslText}
                      onChange={(event) => setDslText(event.target.value)}
                      autoSize={{ minRows: 5, maxRows: 12 }}
                      placeholder="IF ?A belongs_to ?B AND ?B 是 Equipment THEN ?A 是 Equipment"
                      style={{ fontFamily: 'monospace' }}
                    />
                    <div className="rule-dsl-hint">
                      语法：IF 条件1 AND 条件2 THEN 结论；变量以 ? 开头；关系条件写作「变量 关系 变量」，类型判断写作「变量 是 对象类型」。
                    </div>
                  </div>
                )}

                {validating && (
                  <div className="rule-validating">
                    <Spin size="small" /> 正在校验规则…
                  </div>
                )}
                {editorIssues.length > 0 && (
                  <Alert
                    className="rule-editor-alert"
                    type={editorIssues.some((issue) => issue.severity === 'Violation') ? 'error' : 'warning'}
                    showIcon
                    title="校验提示"
                    description={(
                      <ul style={{ margin: 0, paddingLeft: 18 }}>
                        {editorIssues.map((issue, index) => (
                          <li key={`${issue.code}-${index}`}>
                            <code>{issue.code}</code>（{issue.severity}）
                            {issue.target?.field ? ` @ ${issue.target.field}` : ''}
                            {issue.params?.reason ? `：${String(issue.params.reason)}` : ''}
                          </li>
                        ))}
                      </ul>
                    )}
                  />
                )}
              </div>
            </div>
          </div>
        </Space>
      </Drawer>

      {/* 冲突报告 */}
      <Modal
        title="规则冲突报告"
        open={conflictsOpen}
        width={820}
        destroyOnHidden
        onCancel={() => setConflictsOpen(false)}
        footer={(
          <Space>
            <Button onClick={loadConflicts} loading={conflictsLoading}>刷新</Button>
            <Button type="primary" onClick={() => setConflictsOpen(false)}>关闭</Button>
          </Space>
        )}
      >
        {conflictsError ? (
          <Alert
            type="error"
            showIcon
            title={conflictsError}
            action={<Button size="small" onClick={loadConflicts}>重试</Button>}
          />
        ) : conflictsLoading ? (
          <div style={{ padding: 32, textAlign: 'center' }}><Spin /></div>
        ) : (
          <>
            {conflictsData?.summary && (
              <Space wrap style={{ marginBottom: 12 }}>
                <Tag color="red">失败 {conflictsData.summary.error}</Tag>
                <Tag color="orange">警告 {conflictsData.summary.warning}</Tag>
                <Tag color="green">通过 {conflictsData.summary.pass}</Tag>
                <Tag>合计 {conflictsData.summary.total}</Tag>
              </Space>
            )}
            {(conflictsData?.items || []).length === 0 ? (
              <Empty description="暂无规则冲突" />
            ) : (
              (conflictsData?.items || []).map(renderConflictItem)
            )}
          </>
        )}
      </Modal>

      {/* 导入 */}
      <Modal
        title="导入推理规则"
        open={importOpen}
        width={720}
        destroyOnHidden
        onCancel={() => setImportOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setImportOpen(false)}>取消</Button>,
          <Button key="dry" loading={importing} onClick={dryRunImport}>预检</Button>,
          <Button
            key="ok"
            type="primary"
            loading={importing}
            disabled={
              !importResult?.plan_hash
              || (importResult?.issues || []).some((issue) => issue.severity === 'Violation')
            }
            onClick={confirmImport}
          >
            确认导入
          </Button>,
        ]}
      >
        <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <Space>
            <span>导入模式</span>
            <Select
              value={importMode}
              onChange={setImportMode}
              style={{ width: 160 }}
              options={[
                { value: 'merge', label: '合并 merge' },
                { value: 'replace', label: '替换 replace' },
              ]}
            />
            <Upload
              accept=".yaml,.yml"
              showUploadList={false}
              beforeUpload={(file) => {
                const reader = new FileReader();
                reader.onload = () => setImportText(String(reader.result || ''));
                reader.readAsText(file);
                return false;
              }}
            >
              <Button size="small">选择 YAML 文件</Button>
            </Upload>
          </Space>
          <Input.TextArea
            value={importText}
            onChange={(event) => {
              setImportText(event.target.value);
              setImportResult(null);
            }}
            autoSize={{ minRows: 10, maxRows: 20 }}
            placeholder="粘贴 YAML 内容"
            style={{ fontFamily: 'monospace' }}
          />
          {importResult && (
            <Alert
              type={(importResult.issues || []).some((issue) => issue.severity === 'Violation') ? 'error' : 'info'}
              showIcon
              title="预检结果"
              description={(
                <div>
                  <div>
                    {Object.entries(importResult.summary || {})
                      .map(([key, value]) => `${key}: ${value}`)
                      .join(' · ')}
                  </div>
                  {(importResult.issues || []).length > 0 && (
                    <ul style={{ margin: '8px 0 0', paddingLeft: 18 }}>
                      {(importResult.issues || []).slice(0, 20).map((issue, index) => (
                        <li key={`${issue.code}-${index}`}>
                          <code>{issue.code}</code>（{issue.severity}）
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              )}
            />
          )}
        </Space>
      </Modal>

      {/* 试跑结果 */}
      <Modal
        title="规则试跑结果"
        open={previewOpen}
        width={900}
        destroyOnHidden
        footer={<Button onClick={() => setPreviewOpen(false)}>关闭</Button>}
        onCancel={() => setPreviewOpen(false)}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title="试跑基于知识库当前已有事实，只读不写回图，不受推理总闸 / 库级开关限制。"
        />
        {previewError ? (
          <Alert type="error" showIcon title={previewError} />
        ) : previewLoading ? (
          <div style={{ padding: 32, textAlign: 'center' }}><Spin /></div>
        ) : (
          <>
            {previewActions.length === 0 ? (
              <Empty description="没有可执行的规则" />
            ) : (
              <>
                <Table
                  rowKey={(row, index) => `${row.rule_key || 'r'}-${index}`}
                  size="small"
                  pagination={false}
                  dataSource={previewActions}
                  columns={[
                    {
                      title: '规则',
                      dataIndex: 'rule_key',
                      width: 180,
                      render: (value: string) => {
                        const matched = items.find((item) => item.rule_key === value);
                        return matched?.name || value || '草稿';
                      },
                    },
                    {
                      title: '结果状态',
                      width: 190,
                      render: (_: unknown, row) => {
                        const outcome = previewOutcome(row);
                        return <Tag color={outcome.color}>{outcome.label}</Tag>;
                      },
                    },
                    {
                      title: '数量',
                      width: 80,
                      render: (_: unknown, row) => {
                        const outcome = previewOutcome(row);
                        return row.count ?? outcome.count;
                      },
                    },
                    {
                      title: '原因',
                      render: (_: unknown, row) => previewOutcome(row).reason || '—',
                    },
                  ]}
                />
                <div style={{ fontWeight: 600, margin: '16px 0 8px' }}>
                  推导事实明细（{previewRows.length} 条）
                </div>
                {previewRows.length === 0 ? (
                  <Empty description="没有匹配到可推导事实" />
                ) : (
                  <Table
                    rowKey={(row, index) => `${row.rule_key || 'r'}-${index}`}
                    size="small"
                    pagination={{ pageSize: 10 }}
                    dataSource={previewRows}
                    columns={[
                      { title: '规则', dataIndex: 'rule_key', width: 140 },
                      { title: '主语', dataIndex: 's' },
                      { title: '关系 / 类型', dataIndex: 'p' },
                      { title: '宾语', dataIndex: 'o' },
                      {
                        title: '事实状态',
                        dataIndex: 'already_asserted',
                        width: 110,
                        render: (value: boolean) => (
                          <Tag color={value ? 'blue' : 'green'}>{value ? '已有事实' : '新推导'}</Tag>
                        ),
                      },
                      {
                        title: '来源文档',
                        width: 180,
                        ellipsis: true,
                        render: (_: unknown, row) => (row.premise?.doc_ids || []).join(', ') || '—',
                      },
                    ]}
                  />
                )}
              </>
            )}
            {(previewData?.skipped || []).length > 0 && (
              <Alert
                type="warning"
                showIcon
                style={{ marginTop: 12 }}
                title={`已跳过 ${previewData?.skipped?.length || 0} 条规则`}
                description={(
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {(previewData?.skipped || []).map((item, index) => (
                      <li key={`${item.rule_key || 'r'}-${index}`}>
                        {item.rule_key || '-'}：{item.reason || '未通过校验'}
                      </li>
                    ))}
                  </ul>
                )}
              />
            )}
            {(previewData?.issues || []).length > 0 && (
              <Alert
                type="error"
                showIcon
                style={{ marginTop: 12 }}
                title="试跑校验问题"
                description={issueSummary(previewData?.issues || [])}
              />
            )}
          </>
        )}
      </Modal>
    </div>
  );
};

export default ReasoningRulesTab;
