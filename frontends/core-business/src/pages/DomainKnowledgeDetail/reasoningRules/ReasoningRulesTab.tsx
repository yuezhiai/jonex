import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  Alert, AutoComplete, Button, Divider, Drawer, Empty, Input, Modal, Popconfirm, Segmented,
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
import {
  type DictObject,
  type DictRelation,
  validationLabel,
  originLabel,
  importActionLabel,
  pickItems,
  collectTreeObjects,
  mergeObjects,
  downloadText,
  isForceError,
  showRuleIssuesError,
  cleanVar,
  VARIABLE_IDENTIFIER_RE,
  validateVariableName,
  deriveValidationResult,
  collectIssues,
  normalizeStructured,
  structuredToApi,
  structuredToDsl,
  defaultPremises,
  defaultConclusion,
  parseDslToStructured,
  RULE_TAB_KEY,
} from './reasoningRuleHelpers';


import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
interface Props {
  kbId: string;
  canWrite?: boolean;
  refreshKey?: number;
  onChanged?: () => void;
}

const TYPE_PREDICATE_VALUE = '__type_judgement__';
const ORIGIN_COLOR: Record<string, string> = {
  platform: 'blue',
  studio: 'purple',
  imported: 'default',
};

const VALIDATION_COLOR: Record<ValidationResult, string> = {
  pass: 'green',
  warning: 'orange',
  error: 'red',
};

// 非预期动作会被后端跳过或视为失败，需在预检与导入结果中显式提示。
const SKIPPED_IMPORT_ACTIONS = new Set(['conflict', 'failed', 'skip', 'skipped']);

const ReasoningRulesTab: React.FC<Props> = ({
  kbId, canWrite = false, refreshKey = 0, onChanged,
}) => {
  const { t } = useTranslation();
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
  // 变量下拉只使用扁平对象列表（不携带树形层级）。
  const [flatObjects, setFlatObjects] = useState<DictObject[]>([]);
  const [dictRelations, setDictRelations] = useState<DictRelation[]>([]);
  const [dictError, setDictError] = useState<string | null>(null);
  const [dictLoading, setDictLoading] = useState(false);
  const dictRequestSeq = useRef(0);
  const ruleRequestSeq = useRef(0);

  const loadDictionaries = useCallback(async () => {
    const seq = ++dictRequestSeq.current;
    setDictLoading(true);
    setDictError(null);
    try {
      const [objectsRes, treeRes, relationsRes] = await Promise.allSettled([
        Promise.resolve().then(() => listOntologyObjects(kbId)),
        Promise.resolve().then(() => getDefinitionTree(kbId)),
        Promise.resolve().then(() => listOntologyRelationDefs(kbId)),
      ]);
      if (seq !== dictRequestSeq.current) return;
      const listItems = objectsRes.status === 'fulfilled' ? pickItems(objectsRes.value) : [];
      const treeNodes = treeRes.status === 'fulfilled' ? collectTreeObjects(treeRes.value) : [];
      const relations = relationsRes.status === 'fulfilled'
        ? pickItems(relationsRes.value) as DictRelation[]
        : [];
      setDictObjects(mergeObjects(treeNodes, listItems));
      setFlatObjects(listItems.filter((item: any) => item?.code).map((item: any) => ({
        code: item.code,
        name: item.name || item.code,
      })));
      // 名称解析需要停用关系，下拉选项在 relationOptionsFor 里单独过滤。
      setDictRelations(relations.filter((item) => item?.code));
      const failed = [objectsRes, treeRes, relationsRes].filter((r) => r.status === 'rejected');
      if (failed.length > 0) {
        const first = failed[0] as PromiseRejectedResult;
        const base = getErrorMessage(first.reason, t(`${RULE_TAB_KEY}.dictLoadFailed`));
        setDictError(failed.length === 3
          ? base
          : t(`${RULE_TAB_KEY}.dictPartialFailed`, { reason: base }));
      }
    } catch (err) {
      if (seq !== dictRequestSeq.current) return;
      setDictError(getErrorMessage(err, t(`${RULE_TAB_KEY}.dictLoadFailed`)));
    } finally {
      if (seq === dictRequestSeq.current) setDictLoading(false);
    }
  }, [kbId, refreshKey, t]);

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
    return name && name !== code
      ? t(`${RULE_TAB_KEY}.optionLabel`, { name, code })
      : code;
  }, [objectNameMap, t]);
  const relationLabel = useCallback((code?: string) => {
    if (!code) return '—';
    const name = relationNameMap.get(code);
    return name && name !== code
      ? t(`${RULE_TAB_KEY}.optionLabel`, { name, code })
      : code;
  }, [relationNameMap, t]);

  const statementSentence = useCallback((atom: StructuredPremise): string => {
    if (atom.kind === 'relation') {
      return `${atom.subject || '?'} ${relationLabel(atom.relation)} ${atom.object || '?'}`;
    }
    return t(`${RULE_TAB_KEY}.sentence.type`, {
      subject: atom.subject || '?',
      type: objectLabel(atom.type),
    });
  }, [objectLabel, relationLabel, t]);

  // 搜索防抖
  useEffect(() => {
    const timer = setTimeout(() => {
      setKeyword(keywordInput.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [keywordInput]);

  const load = useCallback(async () => {
    const seq = ++ruleRequestSeq.current;
    setLoading(true);
    setLoadError(null);
    let refetching = false;
    try {
      const res = await listReasoningRules(kbId, {
        keyword: keyword || undefined,
        status: statusFilter === 'all' ? undefined : statusFilter,
        validation_result: validationFilter === 'all' ? undefined : validationFilter,
        page,
        page_size: PAGE_SIZE,
      });
      if (seq !== ruleRequestSeq.current) return;
      const nextItems = res.items || [];
      const nextTotal = res.total ?? nextItems.length;
      const maxPage = Math.max(1, Math.ceil(nextTotal / PAGE_SIZE));
      // 删除/启停/编辑后当前页可能越界，回退到最后一页避免空表与总数矛盾。
      if (page > maxPage) {
        refetching = true;
        setPage(maxPage);
        return;
      }
      setItems(nextItems);
      setTotal(nextTotal);
    } catch (err) {
      if (seq !== ruleRequestSeq.current) return;
      setLoadError(getErrorMessage(err, t(`${RULE_TAB_KEY}.loadFailed`)));
    } finally {
      if (seq === ruleRequestSeq.current && !refetching) setLoading(false);
    }
  }, [kbId, keyword, statusFilter, validationFilter, page, refreshKey, t]);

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
        ? t(forceFlag ? `${RULE_TAB_KEY}.statusForcedEnabled` : `${RULE_TAB_KEY}.statusEnabled`)
        : t(`${RULE_TAB_KEY}.statusDisabled`));
      await load();
      onChanged?.();
    } catch (err) {
      if (status === 'active' && !forceFlag && isForceError(err)) {
        const issues = ((err as ApiError)?.errorDetails?.issues || []) as RuleIssue[];
        const desc = issues.length > 0
          ? issues.map((issue) => `${issue.code} (${issue.severity})`).join(', ')
          : (getErrorMessage(err, t(`${RULE_TAB_KEY}.enableConflictConflict`)));
        Modal.confirm({
          title: t(`${RULE_TAB_KEY}.enableConflictTitle`),
          content: t(`${RULE_TAB_KEY}.enableConflictContent`, { desc }),
          okText: t(`${RULE_TAB_KEY}.forceEnable`),
          cancelText: t('common.cancel'),
          onOk: () => applyStatus(rule, status, true),
        });
      } else {
        message.error(getErrorMessage(err, t(`${RULE_TAB_KEY}.toggleFailed`)));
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
      message.success(t(`${RULE_TAB_KEY}.deleteSuccess`));
      await load();
      onChanged?.();
    } catch (err) {
      message.error(getErrorMessage(err, t(`${RULE_TAB_KEY}.deleteFailed`)));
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
  const validateSeq = useRef(0);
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
      label: obj.name && obj.name !== obj.code
        ? t(`${RULE_TAB_KEY}.optionLabel`, { name: obj.name, code: obj.code })
        : obj.code,
    })),
    [dictObjects, t],
  );

  const entityOptionMap = useMemo(
    () => new Map(entityOptions.map((item) => [item.value, item])),
    [entityOptions],
  );

  const objectOption = useCallback((code: string) => (
    entityOptionMap.get(code) || { value: code, label: code }
  ), [entityOptionMap]);

  const knownVariableNames = useMemo(() => {
    const codes: string[] = [];
    const push = (raw?: string) => {
      const code = cleanVar(raw);
      if (code && !codes.includes(code)) codes.push(code);
    };
    premises.forEach((atom) => {
      push(atom.subject);
      if (atom.kind === 'relation') push(atom.object);
    });
    push(conclusion.subject);
    if (conclusion.kind === 'relation') push(conclusion.object);
    return codes;
  }, [premises, conclusion]);

  // 变量候选来自当前规则已有变量 + 本体对象（对象编码作为变量值），不再使用 mock 的 A/B/C/D。
  const variableOptions = useMemo(() => {
    const out: { value: string; label: string }[] = [];
    const seen = new Set<string>();
    knownVariableNames.forEach((name) => {
      if (!seen.has(name)) {
        seen.add(name);
        out.push({ value: name, label: name });
      }
    });
    flatObjects.forEach((obj) => {
      const code = String(obj.code || '').trim();
      if (!code || seen.has(code) || !VARIABLE_IDENTIFIER_RE.test(code)) return;
      seen.add(code);
      const name = obj.name && obj.name !== code ? obj.name : code;
      out.push({
        value: code,
        label: t(`${RULE_TAB_KEY}.optionLabel`, { name, code }),
      });
    });
    return out;
  }, [flatObjects, knownVariableNames, t]);

  const conclusionVariableOptions = variableOptions;

  // 变量 ← 类型判断中声明的本体对象类型；用于关系端点过滤。
  const variableTypes = useMemo(() => {
    const map = new Map<string, Set<string>>();
    premises.forEach((atom) => {
      if (atom.kind !== 'type') return;
      const variable = cleanVar(atom.subject);
      if (!variable || !atom.type) return;
      const set = map.get(variable) || new Set<string>();
      set.add(atom.type);
      map.set(variable, set);
    });
    return map;
  }, [premises]);

  const typeRelated = useMemo(() => {
    const parentByCode = new Map(
      dictObjects.map((obj) => [obj.code, obj.parentCodes || []]),
    );
    const ancestorCache = new Map<string, Set<string>>();
    const ancestorsOf = (code: string, visiting: Set<string> = new Set()): Set<string> => {
      const cached = ancestorCache.get(code);
      if (cached) return cached;
      const result = new Set<string>([code]);
      if (!visiting.has(code)) {
        visiting.add(code);
        (parentByCode.get(code) || []).forEach((parent) => {
          result.add(parent);
          ancestorsOf(parent, visiting).forEach((item) => result.add(item));
        });
        visiting.delete(code);
      }
      ancestorCache.set(code, result);
      return result;
    };
    return (left: string, right: string) => {
      if (!left || !right) return false;
      if (left === right) return true;
      return ancestorsOf(left).has(right) || ancestorsOf(right).has(left);
    };
  }, [dictObjects]);

  const relationOptionsFor = useCallback((subjectVar?: string, objectVar?: string) => {
    const activeRelations = dictRelations.filter((rel) => rel.enabled !== false);
    const base = activeRelations.map((rel) => ({
      value: rel.code,
      label: rel.name && rel.name !== rel.code
        ? t(`${RULE_TAB_KEY}.optionLabel`, { name: rel.name, code: rel.code })
        : rel.code,
    }));
    const subjectKey = cleanVar(subjectVar);
    const objectKey = cleanVar(objectVar);
    if (!subjectKey && !objectKey) return base;
    const subjectTypes = subjectKey ? variableTypes.get(subjectKey) : undefined;
    const objectTypes = objectKey ? variableTypes.get(objectKey) : undefined;
    return activeRelations.filter((rel) => {
      if (subjectTypes?.size) {
        const sources = rel.source_codes || [];
        if (sources.length > 0 && !sources.some(
          (code) => [...subjectTypes].some((typeCode) => typeRelated(typeCode, code)),
        )) return false;
      }
      if (objectTypes?.size) {
        const targets = rel.target_codes || [];
        if (targets.length > 0 && !targets.some(
          (code) => [...objectTypes].some((typeCode) => typeRelated(typeCode, code)),
        )) return false;
      }
      return true;
    }).map((rel) => ({
      value: rel.code,
      label: rel.name && rel.name !== rel.code
        ? t(`${RULE_TAB_KEY}.optionLabel`, { name: rel.name, code: rel.code })
        : rel.code,
    }));
  }, [dictRelations, typeRelated, variableTypes, t]);

  const predicateOptions = useCallback((
    subjectObject?: string, objectObject?: string,
  ) => {
    const relations = relationOptionsFor(subjectObject, objectObject);
    const groups: Array<{ label: string; options: Array<{ value: string; label: string }> }> = [
      {
        label: t(`${RULE_TAB_KEY}.editor.predicate.typeGroup`),
        options: [{ value: TYPE_PREDICATE_VALUE, label: t(`${RULE_TAB_KEY}.editor.predicate.is`) }],
      },
    ];
    if (relations.length > 0) {
      groups.push({ label: t(`${RULE_TAB_KEY}.editor.predicate.relations`), options: relations });
    }
    return groups;
  }, [relationOptionsFor, t]);

  const buildStructuredPayload = (): { payload?: RuleSavePayload; error?: string } => {
    if (!name.trim()) return { error: t(`${RULE_TAB_KEY}.error.nameRequired`) };
    if (premises.length === 0) return { error: t(`${RULE_TAB_KEY}.error.premiseAtLeastOne`) };
    if (premises.length > 4) return { error: t(`${RULE_TAB_KEY}.error.premiseMaxFour`) };
    const premiseVariables = new Set<string>();
    for (let index = 0; index < premises.length; index += 1) {
      const atom = premises[index];
      const position = index + 1;
      if (!atom.subject) return { error: t(`${RULE_TAB_KEY}.error.premiseMissingSubject`, { index: position }) };
      const subjectError = validateVariableName(
        atom.subject,
        t(`${RULE_TAB_KEY}.label.premiseSubject`, { index: position }),
        t,
      );
      if (subjectError) return { error: subjectError };
      premiseVariables.add(cleanVar(atom.subject).trim());
      if (atom.kind === 'relation') {
        if (!atom.relation || !atom.object) {
          return { error: t(`${RULE_TAB_KEY}.error.premiseMissingRelationObject`, { index: position }) };
        }
        const objectError = validateVariableName(
          atom.object,
          t(`${RULE_TAB_KEY}.label.premiseObject`, { index: position }),
          t,
        );
        if (objectError) return { error: objectError };
        premiseVariables.add(cleanVar(atom.object).trim());
      } else if (!atom.type) {
        return { error: t(`${RULE_TAB_KEY}.error.premiseMissingType`, { index: position }) };
      }
    }
    if (premiseVariables.size > 4) return { error: t(`${RULE_TAB_KEY}.error.variablesMaxFour`) };
    if (!conclusion.subject) return { error: t(`${RULE_TAB_KEY}.error.conclusionMissingSubject`) };
    const conclusionSubjectError = validateVariableName(
      conclusion.subject,
      t(`${RULE_TAB_KEY}.label.conclusionSubject`),
      t,
    );
    if (conclusionSubjectError) return { error: conclusionSubjectError };
    if (!premiseVariables.has(cleanVar(conclusion.subject).trim())) {
      return { error: t(`${RULE_TAB_KEY}.error.conclusionMissingVariable`) };
    }
    if (conclusion.kind === 'relation') {
      if (!conclusion.relation || !conclusion.object) {
        return { error: t(`${RULE_TAB_KEY}.error.conclusionMissingRelationObject`) };
      }
      const conclusionObjectError = validateVariableName(
        conclusion.object,
        t(`${RULE_TAB_KEY}.label.conclusionObject`),
        t,
      );
      if (conclusionObjectError) return { error: conclusionObjectError };
      if (!premiseVariables.has(cleanVar(conclusion.object).trim())) {
        return { error: t(`${RULE_TAB_KEY}.error.conclusionMissingVariable`) };
      }
    } else if (!conclusion.type) {
      return { error: t(`${RULE_TAB_KEY}.error.conclusionMissingType`) };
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
    if (!name.trim()) return { error: t(`${RULE_TAB_KEY}.error.nameRequired`) };
    if (!dslText.trim()) return { error: t(`${RULE_TAB_KEY}.error.dslRequired`) };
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
    validateSeq.current += 1;
    if (validateTimer.current) clearTimeout(validateTimer.current);
    // 关闭抽屉或表单变为不完整时也要复位校验态，避免 spinner 永久停留。
    setValidating(false);
    if (!editorOpen) return undefined;
    const { payload } = buildEditorPayload();
    if (!payload) {
      setEditorIssues([]);
      return undefined;
    }
    validateTimer.current = setTimeout(async () => {
      const seq = ++validateSeq.current;
      setValidating(true);
      try {
        const res = await validateReasoningRules(kbId, [{
          ...payload,
          rule_key: editing?.rule_key || 'draft',
        }]);
        if (seq !== validateSeq.current) return;
        const draft = res.rules?.[0];
        setEditorIssues(collectIssues(draft?.issues, res.issues));
      } catch (err) {
        if (seq !== validateSeq.current) return;
        const issues = (err as ApiError)?.errorDetails?.issues;
        if (Array.isArray(issues)) setEditorIssues(issues);
      } finally {
        if (seq === validateSeq.current) setValidating(false);
      }
    }, 400);
    return () => {
      if (validateTimer.current) clearTimeout(validateTimer.current);
    };
  }, [editorOpen, editing?.rule_key, name, description, status, ruleMode, premises, conclusion, dslText, kbId, t]);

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
          } catch (err) {
            const issues = (err as ApiError)?.errorDetails?.issues;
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
        message.warning(t(`${RULE_TAB_KEY}.dslCannotConvert`));
      } catch (err) {
        const issues = (err as ApiError)?.errorDetails?.issues;
        if (Array.isArray(issues)) setEditorIssues(issues);
        message.warning(getErrorMessage(err, t(`${RULE_TAB_KEY}.dslParseFailed`)));
      }
    } finally {
      setConverting(false);
    }
  };

  const save = async () => {
    const { payload, error } = buildEditorPayload();
    if (error || !payload) {
      message.error(error || t(`${RULE_TAB_KEY}.error.missingInfo`));
      return;
    }
    setSaving(true);
    try {
      const body: RuleSavePayload = {
        ...payload,
        ...(editing?.content_revision != null ? { expected_content_revision: editing.content_revision } : {}),
      };
      if (editing) {
        await updateReasoningRule(kbId, editing.rule_key, body);
      } else {
        await createReasoningRule(kbId, body);
      }
      message.success(editing
        ? t(`${RULE_TAB_KEY}.updated`)
        : t(`${RULE_TAB_KEY}.created`));
      setEditorOpen(false);
      await load();
      onChanged?.();
    } catch (err) {
      // create/update 不支持 force：1003 是名称重复/版本冲突，1001 是校验失败。
      showRuleIssuesError(t(`${RULE_TAB_KEY}.error.saveFailed`), err, t);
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
    } catch (err) {
      setPreviewError(getErrorMessage(err, t(`${RULE_TAB_KEY}.preview.failed`)));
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
      ? {
        rule_key: rule.rule_key, name: rule.name, rule_mode: 'dsl',
        dsl: rule.dsl || rule.text || '', status: rule.status,
      }
      : {
        rule_key: rule.rule_key,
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
      message.error(error || t(`${RULE_TAB_KEY}.error.missingInfo`));
      return;
    }
    const previewRule = {
      ...payload,
      rule_key: editing?.rule_key || payload.rule_key || 'draft',
    };
    return openPreview(() => previewReasoning(kbId, {
      ...(payload.rule_mode === 'structured'
        ? { ruleMode: 'structured' as RuleMode, structuredRule: payload.structured_rule || null }
        : { ruleMode: 'dsl' as RuleMode, dsl: payload.dsl || '' }),
      rule: previewRule,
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
        label: t(unfinished ? `${RULE_TAB_KEY}.preview.unfinished` : `${RULE_TAB_KEY}.preview.failedStatus`),
        color: unfinished ? 'orange' : 'red',
        count: 0,
        fresh,
        asserted,
        reason: reason || t(unfinished ? `${RULE_TAB_KEY}.preview.unfinishedReason` : `${RULE_TAB_KEY}.preview.failedReason`),
      };
    }
    if (derived.length === 0) {
      return {
        label: t(`${RULE_TAB_KEY}.preview.noMatch`),
        color: 'default',
        count: 0,
        fresh: 0,
        asserted: 0,
        reason: result.reason || t(`${RULE_TAB_KEY}.preview.noMatchReason`),
      };
    }
    if (fresh > 0 && asserted > 0) {
      return {
        label: t(`${RULE_TAB_KEY}.preview.newAndExisting`, { fresh, asserted }),
        color: 'green',
        count: derived.length,
        fresh,
        asserted,
        reason: '—',
      };
    }
    if (fresh > 0) {
      return {
        label: t(`${RULE_TAB_KEY}.preview.newOnly`, { fresh }),
        color: 'green',
        count: derived.length,
        fresh,
        asserted,
        reason: '—',
      };
    }
    return {
      label: t(`${RULE_TAB_KEY}.preview.existingOnly`, { asserted }),
      color: 'blue',
      count: derived.length,
      fresh,
      asserted,
      reason: '—',
    };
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
    } catch (err) {
      const msg = getErrorMessage(err, t(`${RULE_TAB_KEY}.conflicts.loadFailed`));
      setConflictsError(msg);
      message.error(msg);
    } finally {
      setConflictsLoading(false);
    }
  }, [kbId, t]);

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
  const [importSkipped, setImportSkipped] = useState<{
    keys: string[];
    skipped: number;
    conflict: number;
    failed: number;
  } | null>(null);
  const [importing, setImporting] = useState(false);

  const dryRunImport = async () => {
    if (!importText.trim()) {
      message.error(t(`${RULE_TAB_KEY}.import.empty`));
      return;
    }
    setImporting(true);
    setImportSkipped(null);
    try {
      const res = await importReasoningRules(kbId, importText, {
        dryRun: true, mode: importMode,
      });
      setImportResult(res);
    } catch (err) {
      setImportResult(null);
      showRuleIssuesError(t(`${RULE_TAB_KEY}.import.precheckFailed`), err, t);
    } finally {
      setImporting(false);
    }
  };

  const confirmImport = async () => {
    if (!importResult?.plan_hash) {
      message.error(t(`${RULE_TAB_KEY}.import.needPrecheck`));
      return;
    }
    setImporting(true);
    try {
      const skippedKeys = (importResult.plan || [])
        .filter((item) => SKIPPED_IMPORT_ACTIONS.has(item.action))
        .map((item) => item.rule_key);
      const res = await importReasoningRules(kbId, importText, {
        dryRun: false, mode: importMode, planHash: importResult.plan_hash,
      });
      const summary = res.summary || {};
      const conflict = Number(summary.conflict || 0);
      const failed = Number(summary.failed || 0);
      const skipped = Math.max(
        conflict + failed + Number(summary.skip || 0) + Number(summary.skipped || 0),
        skippedKeys.length,
      );
      await load();
      loadDictionaries();
      onChanged?.();
      if (skipped > 0) {
        // 后端会跳过 plan.action=conflict 的条目，必须把跳过结果明确告知，不能报成功。
        setImportSkipped({ keys: skippedKeys, skipped, conflict, failed });
        setImportResult(res);
        message.warning(t(`${RULE_TAB_KEY}.import.partial`, { count: skipped }));
        return;
      }
      message.success(t(`${RULE_TAB_KEY}.import.success`));
      setImportOpen(false);
      setImportText('');
      setImportResult(null);
      setImportSkipped(null);
    } catch (err) {
      message.error(getErrorMessage(err, t(`${RULE_TAB_KEY}.import.failed`)));
    } finally {
      setImporting(false);
    }
  };

  const exportRules = async () => {
    try {
      const res = await exportReasoningRules(kbId);
      downloadText(res.filename || `${kbId}_reasoning_rules.yaml`, res.yaml_text || '');
    } catch (err) {
      message.error(getErrorMessage(err, t(`${RULE_TAB_KEY}.exportFailed`)));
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
          {t(`${RULE_TAB_KEY}.expression.premiseCount`, { count: structured.premises.length })}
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
          {t(expanded ? `${RULE_TAB_KEY}.expression.collapse` : `${RULE_TAB_KEY}.expression.expand`)}
        </Button>
      </div>
    );
  };

  const columns: ColumnsType<ReasoningRule> = [
    {
      title: t(`${RULE_TAB_KEY}.columns.name`),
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
      title: t(`${RULE_TAB_KEY}.columns.expression`),
      dataIndex: 'dsl',
      render: (_: unknown, record) => renderExpression(record),
    },
    {
      title: t(`${RULE_TAB_KEY}.columns.validation`),
      width: 110,
      render: (_: unknown, record) => {
        const result = deriveValidationResult(record);
        const color = VALIDATION_COLOR[result];
        const issues = record.issues || [];
        const tag = <Tag color={color}>{validationLabel(result, t)}</Tag>;
        if (issues.length === 0) return tag;
        return (
          <Tooltip title={(
            <div>
              {issues.map((issue, index) => (
                <div key={`${issue.code}-${index}`}>
                  {issue.code} ({issue.severity})
                  {issue.params?.reason
                    ? t(`${RULE_TAB_KEY}.issueReason`, { reason: String(issue.params.reason) })
                    : ''}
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
      title: t(`${RULE_TAB_KEY}.columns.status`),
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
      title: t(`${RULE_TAB_KEY}.columns.origin`),
      dataIndex: 'origin',
      width: 100,
      render: (value: string) => (
        <Tag color={ORIGIN_COLOR[value] || 'default'}>
          {originLabel(value, t)}
        </Tag>
      ),
    },
    {
      title: t(`${RULE_TAB_KEY}.columns.actions`),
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
            {t(`${RULE_TAB_KEY}.actions.preview`)}
          </Button>
          <Button
            type="link"
            size="small"
            icon={<EditOutlined />}
            disabled={!canWrite}
            onClick={() => openEdit(record)}
          >
            {t('common.edit')}
          </Button>
          <Popconfirm
            title={t(`${RULE_TAB_KEY}.deleteConfirmTitle`)}
            description={t(`${RULE_TAB_KEY}.deleteConfirmDesc`)}
            okText={t('common.delete')}
            cancelText={t('common.cancel')}
            disabled={!canWrite}
            onConfirm={() => remove(record)}
          >
            <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled={!canWrite}>
              {t('common.delete')}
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
        <AutoComplete
          style={{ flex: 1, minWidth: 0 }}
          value={atom.subject || ''}
          options={variableOptions}
          filterOption={(input, option) => String(option?.label || '')
            .toLowerCase()
            .includes(input.toLowerCase())}
          onChange={(value) => patchPremise(index, { subject: cleanVar(value) })}
        >
          <Input placeholder={t(`${RULE_TAB_KEY}.editor.subjectPlaceholder`)} />
        </AutoComplete>
        <Select
          showSearch
          optionFilterProp="label"
          style={{ flex: 1.2, minWidth: 0 }}
          value={predicateValue}
          placeholder={t(`${RULE_TAB_KEY}.editor.predicatePlaceholder`)}
          options={predicateOptions(
            atom.subject,
            atom.kind === 'relation' ? atom.object : undefined,
          )}
          onChange={(value) => selectPremisePredicate(index, atom, value)}
        />
        {atom.kind === 'relation' ? (
          <AutoComplete
            style={{ flex: 1, minWidth: 0 }}
            value={atom.object || ''}
            options={variableOptions}
            filterOption={(input, option) => String(option?.label || '')
              .toLowerCase()
              .includes(input.toLowerCase())}
            onChange={(value) => patchPremise(index, { object: cleanVar(value) })}
          >
            <Input placeholder={t(`${RULE_TAB_KEY}.editor.objectPlaceholder`)} />
          </AutoComplete>
        ) : (
          <Select
            showSearch
            optionFilterProp="label"
            style={{ flex: 1, minWidth: 0 }}
            value={atom.type || undefined}
            placeholder={t(`${RULE_TAB_KEY}.editor.objectTypePlaceholder`)}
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
          showSearch
          optionFilterProp="label"
          style={{ flex: 1, minWidth: 0 }}
          value={conclusion.subject || undefined}
          placeholder={t(`${RULE_TAB_KEY}.editor.conclusionVarPlaceholder`)}
          options={conclusionVariableOptions}
          onChange={(value) => patchConclusion({ subject: value })}
        />
        <Select
          showSearch
          optionFilterProp="label"
          style={{ flex: 1.2, minWidth: 0 }}
          value={predicateValue}
          placeholder={t(`${RULE_TAB_KEY}.editor.predicatePlaceholder`)}
          options={predicateOptions(
            conclusion.subject,
            conclusion.kind === 'relation' ? conclusion.object : undefined,
          )}
          onChange={selectConclusionPredicate}
        />
        {conclusion.kind === 'relation' ? (
          <Select
            showSearch
            optionFilterProp="label"
            style={{ flex: 1, minWidth: 0 }}
            value={conclusion.object || undefined}
            placeholder={t(`${RULE_TAB_KEY}.editor.conclusionVarPlaceholder`)}
            options={conclusionVariableOptions}
            onChange={(value) => patchConclusion({ object: value })}
          />
        ) : (
          <Select
            showSearch
            optionFilterProp="label"
            style={{ flex: 1, minWidth: 0 }}
            value={conclusion.type || undefined}
            placeholder={t(`${RULE_TAB_KEY}.editor.objectTypePlaceholder`)}
            options={entityOptions}
            onChange={(value) => patchConclusion({ type: value })}
          />
        )}
      </div>
    );
  };

  // ── 冲突报告渲染 ────────────────────────────────────────
  const renderConflictItem = (item: RuleConflictItem) => {
    const result = item.validation_result || 'warning';
    const color = VALIDATION_COLOR[result] || VALIDATION_COLOR.warning;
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
          <Tag color={color}>{validationLabel(result, t)}</Tag>
        </Space>
        <div>{issueSummary(item.issues || [])}</div>
        {(item.issues || []).length > 0 && (
          <ul style={{ margin: '8px 0 0', paddingLeft: 18, fontSize: 12 }}>
            {(item.issues || []).map((issue, index) => (
              <li key={`${issue.code}-${index}`}>
                <code>{issue.code}</code> ({issue.severity})
                {issue.target?.field ? ` @ ${issue.target.field}` : ''}
                {issue.target?.id ? ` · ${issue.target.id}` : ''}
                {issue.params?.reason
                  ? t(`${RULE_TAB_KEY}.issueReason`, { reason: String(issue.params.reason) })
                  : ''}
              </li>
            ))}
          </ul>
        )}
      </div>
    );
  };

  const plannedSkipKeys = (importResult?.plan || [])
    .filter((item) => SKIPPED_IMPORT_ACTIONS.has(item.action))
    .map((item) => item.rule_key);
  const summarySkipCount = Number(importResult?.summary?.conflict || 0)
    + Number(importResult?.summary?.failed || 0)
    + Number(importResult?.summary?.skip || 0)
    + Number(importResult?.summary?.skipped || 0);
  const skipCount = importSkipped?.skipped ?? Math.max(summarySkipCount, plannedSkipKeys.length);
  const skipKeys = importSkipped?.keys?.length ? importSkipped.keys : plannedSkipKeys;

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
            placeholder={t(`${RULE_TAB_KEY}.searchPlaceholder`)}
            style={{ width: 200 }}
          />
          <Select
            value={statusFilter}
            onChange={(value) => { setStatusFilter(value); setPage(1); }}
            style={{ width: 130 }}
            options={[
              { value: 'all', label: t(`${RULE_TAB_KEY}.statusAll`) },
              { value: 'active', label: t(`${RULE_TAB_KEY}.statusActive`) },
              { value: 'inactive', label: t(`${RULE_TAB_KEY}.statusInactive`) },
            ]}
          />
          <Select
            value={validationFilter}
            onChange={(value) => { setValidationFilter(value); setPage(1); }}
            style={{ width: 150 }}
            options={[
              { value: 'all', label: t(`${RULE_TAB_KEY}.validationAll`) },
              { value: 'pass', label: validationLabel('pass', t) },
              { value: 'warning', label: validationLabel('warning', t) },
              { value: 'error', label: validationLabel('error', t) },
            ]}
          />
          <Button icon={<ReloadOutlined />} loading={loading} onClick={load}>
            {t(`${RULE_TAB_KEY}.refresh`)}
          </Button>
        </Space>
        <Space wrap>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!canWrite}
            onClick={openCreate}
          >
            {t(`${RULE_TAB_KEY}.createRule`)}
          </Button>
          <Button
            icon={<ImportOutlined />}
            disabled={!canWrite}
            onClick={() => {
              setImportSkipped(null);
              setImportOpen(true);
            }}
          >
            {t(`${RULE_TAB_KEY}.importButton`)}
          </Button>
          <Button icon={<ExportOutlined />} onClick={exportRules}>
            {t(`${RULE_TAB_KEY}.exportButton`)}
          </Button>
          <Button icon={<WarningOutlined />} onClick={openConflicts}>
            {t(`${RULE_TAB_KEY}.conflictReport`)}
          </Button>
        </Space>
      </div>

      {dictError && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          title={t(`${RULE_TAB_KEY}.dictErrorAlert`)}
          action={(
            <Button size="small" loading={dictLoading} onClick={loadDictionaries}>
              {t(`${RULE_TAB_KEY}.retry`)}
            </Button>
          )}
        />
      )}

      {loadError ? (
        <Alert
          type="error"
          showIcon
          title={loadError}
          action={<Button size="small" onClick={load}>{t(`${RULE_TAB_KEY}.retry`)}</Button>}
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
            emptyText: <Empty description={t(`${RULE_TAB_KEY}.empty`)} />,
          }}
          pagination={total > 0 ? {
            current: Math.min(page, Math.max(1, Math.ceil(total / PAGE_SIZE))),
            pageSize: PAGE_SIZE,
            total,
            showSizeChanger: false,
            onChange: (nextPage) => setPage(nextPage),
          } : false}
        />
      )}
      {!loadError && !loading && total > 0 && (
        <div style={{ marginTop: 8, color: 'var(--yx-text-muted)', fontSize: 12 }}>
          {t(`${RULE_TAB_KEY}.total`, { count: total })}
        </div>
      )}

      {/* 新建 / 编辑抽屉 */}
      <Drawer
        title={editing
          ? t(`${RULE_TAB_KEY}.editor.editTitle`)
          : t(`${RULE_TAB_KEY}.editor.createTitle`)}
        size="large"
        open={editorOpen}
        onClose={() => setEditorOpen(false)}
        destroyOnHidden
        styles={{
          body: {
            display: 'flex',
            flexDirection: 'column',
            paddingBottom: 0,
          },
        }}
      >
        <div className="rule-editor-scroll">
          <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <div>
            <div style={{ marginBottom: 4 }}>
              {t(`${RULE_TAB_KEY}.editor.name`)} <span style={{ color: '#ff4d4f' }}>*</span>
            </div>
            <Input
              value={name}
              maxLength={128}
              placeholder={t(`${RULE_TAB_KEY}.editor.namePlaceholder`)}
              onChange={(event) => setName(event.target.value)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>{t(`${RULE_TAB_KEY}.editor.description`)}</div>
            <Input.TextArea
              rows={2}
              maxLength={500}
              value={description}
              placeholder={t(`${RULE_TAB_KEY}.editor.descriptionPlaceholder`)}
              onChange={(event) => setDescription(event.target.value)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>{t(`${RULE_TAB_KEY}.editor.status`)}</div>
            <Switch
              checked={status === 'active'}
              checkedChildren={t(`${RULE_TAB_KEY}.editor.enabled`)}
              unCheckedChildren={t(`${RULE_TAB_KEY}.editor.disabled`)}
              onChange={(checked) => setStatus(checked ? 'active' : 'inactive')}
            />
          </div>
          <div className="rule-editor-section">
            <div className="rule-editor-label">{t(`${RULE_TAB_KEY}.editor.rule`)}</div>
            <div className="rule-editor-card">
              <div className="rule-editor-toolbar">
                <Segmented
                  value={ruleMode}
                  disabled={converting}
                  onChange={(value) => switchMode(value as RuleMode)}
                  options={[
                    { value: 'structured', label: t(`${RULE_TAB_KEY}.editor.structured`) },
                    { value: 'dsl', label: t(`${RULE_TAB_KEY}.editor.dsl`) },
                  ]}
                />
              </div>

              <div className="rule-editor-body">
                {ruleMode === 'structured' ? (
                  <>
                    <div className="rule-section-head">
                      <span className="rule-section-title">{t(`${RULE_TAB_KEY}.editor.conditions`)}</span>
                      <span className="rule-section-hint">{t(`${RULE_TAB_KEY}.editor.conditionsHint`)}</span>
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
                        {t(`${RULE_TAB_KEY}.editor.addPremise`)}
                      </Button>
                    </div>
                    <div className="rule-limit-hint">
                      {t(`${RULE_TAB_KEY}.editor.limitHint`)}
                    </div>
                    <Divider className="rule-divider" />
                    <div className="rule-section-head">
                      <span className="rule-section-title is-conclusion">{t(`${RULE_TAB_KEY}.editor.conclusion`)}</span>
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
                      placeholder={t(`${RULE_TAB_KEY}.editor.dslPlaceholder`)}
                      style={{ fontFamily: 'monospace' }}
                    />
                    <div className="rule-dsl-hint">
                      {t(`${RULE_TAB_KEY}.editor.dslHint`)}
                    </div>
                  </div>
                )}

                {validating && (
                  <div className="rule-validating">
                    <Spin size="small" /> {t(`${RULE_TAB_KEY}.editor.validating`)}
                  </div>
                )}
                {editorIssues.length > 0 && (
                  <Alert
                    className="rule-editor-alert"
                    type={editorIssues.some((issue) => issue.severity === 'Violation') ? 'error' : 'warning'}
                    showIcon
                    title={t(`${RULE_TAB_KEY}.editor.validationTitle`)}
                    description={(
                      <ul style={{ margin: 0, paddingLeft: 18 }}>
                        {editorIssues.map((issue, index) => (
                          <li key={`${issue.code}-${index}`}>
                            <code>{issue.code}</code> ({issue.severity})
                            {issue.target?.field ? ` @ ${issue.target.field}` : ''}
                            {issue.params?.reason
                              ? t(`${RULE_TAB_KEY}.issueReason`, { reason: String(issue.params.reason) })
                              : ''}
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
        </div>
        <div className="rule-editor-actions">
          <Space>
            <Button loading={previewLoading} onClick={runPreviewEditor}>
              {t(`${RULE_TAB_KEY}.actions.preview`)}
            </Button>
            <Button onClick={() => setEditorOpen(false)}>{t('common.cancel')}</Button>
            <Button type="primary" loading={saving} disabled={!canWrite} onClick={() => save()}>
              {t('common.save')}
            </Button>
          </Space>
        </div>
      </Drawer>

      {/* 冲突报告 */}
      <Modal
        title={t(`${RULE_TAB_KEY}.conflicts.title`)}
        open={conflictsOpen}
        width={820}
        destroyOnHidden
        onCancel={() => setConflictsOpen(false)}
        footer={(
          <Space>
            <Button onClick={loadConflicts} loading={conflictsLoading}>
              {t(`${RULE_TAB_KEY}.conflicts.refresh`)}
            </Button>
            <Button type="primary" onClick={() => setConflictsOpen(false)}>
              {t(`${RULE_TAB_KEY}.conflicts.close`)}
            </Button>
          </Space>
        )}
      >
        {conflictsError ? (
          <Alert
            type="error"
            showIcon
            title={conflictsError}
            action={<Button size="small" onClick={loadConflicts}>{t(`${RULE_TAB_KEY}.retry`)}</Button>}
          />
        ) : conflictsLoading ? (
          <div style={{ padding: 32, textAlign: 'center' }}><Spin /></div>
        ) : (
          <>
            {conflictsData?.summary && (
              <Space wrap style={{ marginBottom: 12 }}>
                <Tag color="red">
                  {t(`${RULE_TAB_KEY}.conflicts.summaryError`, { count: conflictsData.summary.error })}
                </Tag>
                <Tag color="orange">
                  {t(`${RULE_TAB_KEY}.conflicts.summaryWarning`, { count: conflictsData.summary.warning })}
                </Tag>
                <Tag color="green">
                  {t(`${RULE_TAB_KEY}.conflicts.summaryPass`, { count: conflictsData.summary.pass })}
                </Tag>
                <Tag>{t(`${RULE_TAB_KEY}.conflicts.summaryTotal`, { count: conflictsData.summary.total })}</Tag>
              </Space>
            )}
            {(conflictsData?.items || []).length === 0 ? (
              <Empty description={t(`${RULE_TAB_KEY}.conflicts.empty`)} />
            ) : (
              (conflictsData?.items || []).map(renderConflictItem)
            )}
          </>
        )}
      </Modal>

      {/* 导入 */}
      <Modal
        title={t(`${RULE_TAB_KEY}.import.title`)}
        open={importOpen}
        width={720}
        destroyOnHidden
        onCancel={() => setImportOpen(false)}
        footer={[
          <Button key="cancel" onClick={() => setImportOpen(false)}>{t('common.cancel')}</Button>,
          <Button key="dry" loading={importing} onClick={dryRunImport}>
            {t(`${RULE_TAB_KEY}.import.precheck`)}
          </Button>,
          <Button
            key="ok"
            type="primary"
            loading={importing}
            disabled={
              !importResult?.plan_hash
              || !importResult?.dry_run
              || (importResult?.issues || []).some((issue) => issue.severity === 'Violation')
            }
            onClick={confirmImport}
          >
            {t(`${RULE_TAB_KEY}.import.confirm`)}
          </Button>,
        ]}
      >
        <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <Space>
            <span>{t(`${RULE_TAB_KEY}.import.mode`)}</span>
            <Select
              value={importMode}
              onChange={(value) => {
                setImportMode(value);
                setImportResult(null);
                setImportSkipped(null);
              }}
              style={{ width: 160 }}
              options={[
                { value: 'merge', label: t(`${RULE_TAB_KEY}.import.modeMerge`) },
                { value: 'replace', label: t(`${RULE_TAB_KEY}.import.modeReplace`) },
              ]}
            />
            <Upload
              accept=".yaml,.yml"
              showUploadList={false}
              beforeUpload={(file) => {
                const reader = new FileReader();
                reader.onload = () => {
                  setImportText(String(reader.result || ''));
                  setImportResult(null);
                  setImportSkipped(null);
                };
                reader.readAsText(file);
                return false;
              }}
            >
              <Button size="small">{t(`${RULE_TAB_KEY}.import.chooseFile`)}</Button>
            </Upload>
          </Space>
          <Input.TextArea
            value={importText}
            onChange={(event) => {
              setImportText(event.target.value);
              setImportResult(null);
              setImportSkipped(null);
            }}
            autoSize={{ minRows: 10, maxRows: 20 }}
            placeholder={t(`${RULE_TAB_KEY}.import.placeholder`)}
            style={{ fontFamily: 'monospace' }}
          />
          {importResult && (
            <>
              <Alert
                type={(importResult.issues || []).some((issue) => issue.severity === 'Violation')
                  ? 'error'
                  : skipCount > 0 ? 'warning' : 'info'}
                showIcon
                title={t(importResult.dry_run
                  ? `${RULE_TAB_KEY}.import.precheckResult`
                  : `${RULE_TAB_KEY}.import.resultTitle`)}
                description={(
                  <div>
                    <div>
                      {Object.entries(importResult.summary || {})
                        .map(([key, value]) => `${importActionLabel(key, t)}: ${value}`)
                        .join(' · ')}
                    </div>
                    {(importResult.issues || []).length > 0 && (
                      <ul style={{ margin: '8px 0 0', paddingLeft: 18 }}>
                        {(importResult.issues || []).slice(0, 20).map((issue, index) => (
                          <li key={`${issue.code}-${index}`}>
                            <code>{issue.code}</code> ({issue.severity})
                          </li>
                        ))}
                      </ul>
                    )}
                    {(importResult.warnings || []).length > 0 && (
                      <ul style={{ margin: '8px 0 0', paddingLeft: 18 }}>
                        {(importResult.warnings || []).slice(0, 20).map((warning, index) => (
                          <li key={`warn-${index}`}>{warning}</li>
                        ))}
                      </ul>
                    )}
                  </div>
                )}
              />
              {(skipCount > 0 || skipKeys.length > 0) && (
                <Alert
                  type="warning"
                  showIcon
                  title={t(importSkipped
                    ? `${RULE_TAB_KEY}.import.skippedTitle`
                    : `${RULE_TAB_KEY}.import.willSkipTitle`, { count: skipCount })}
                  description={(
                    <div>
                      {importSkipped && (importSkipped.conflict > 0 || importSkipped.failed > 0) && (
                        <div>
                          {t(`${RULE_TAB_KEY}.import.skippedBreakdown`, {
                            conflict: importSkipped.conflict,
                            failed: importSkipped.failed,
                          })}
                        </div>
                      )}
                      {skipKeys.length > 0 && (
                        <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                          {skipKeys.map((key) => (
                            <li key={key}><code>{key}</code></li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}
                />
              )}
            </>
          )}
        </Space>
      </Modal>

      {/* 试跑结果 */}
      <Modal
        title={t(`${RULE_TAB_KEY}.preview.title`)}
        open={previewOpen}
        width={900}
        destroyOnHidden
        footer={<Button onClick={() => setPreviewOpen(false)}>{t(`${RULE_TAB_KEY}.preview.close`)}</Button>}
        onCancel={() => setPreviewOpen(false)}
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={t(`${RULE_TAB_KEY}.preview.disclaimer`)}
        />
        {previewError ? (
          <Alert type="error" showIcon title={previewError} />
        ) : previewLoading ? (
          <div style={{ padding: 32, textAlign: 'center' }}><Spin /></div>
        ) : (
          <>
            {previewActions.length === 0 ? (
              <Empty description={t(`${RULE_TAB_KEY}.preview.noExecutable`)} />
            ) : (
              <>
                <Table
                  rowKey={(row, index) => `${row.rule_key || 'r'}-${index}`}
                  size="small"
                  pagination={false}
                  dataSource={previewActions}
                  columns={[
                    {
                      title: t(`${RULE_TAB_KEY}.preview.columnRule`),
                      dataIndex: 'rule_key',
                      width: 180,
                      render: (value: string) => {
                        const matched = items.find((item) => item.rule_key === value);
                        return matched?.name || value || t(`${RULE_TAB_KEY}.editor.draft`);
                      },
                    },
                    {
                      title: t(`${RULE_TAB_KEY}.preview.columnStatus`),
                      width: 190,
                      render: (_: unknown, row) => {
                        const outcome = previewOutcome(row);
                        return <Tag color={outcome.color}>{outcome.label}</Tag>;
                      },
                    },
                    {
                      title: t(`${RULE_TAB_KEY}.preview.columnCount`),
                      width: 80,
                      render: (_: unknown, row) => {
                        const outcome = previewOutcome(row);
                        return row.count ?? outcome.count;
                      },
                    },
                    {
                      title: t(`${RULE_TAB_KEY}.preview.columnReason`),
                      render: (_: unknown, row) => previewOutcome(row).reason || '—',
                    },
                  ]}
                />
                <div style={{ fontWeight: 600, margin: '16px 0 8px' }}>
                  {t(`${RULE_TAB_KEY}.preview.derivedTitle`, { count: previewRows.length })}
                </div>
                {previewRows.length === 0 ? (
                  <Empty description={t(`${RULE_TAB_KEY}.preview.derivedEmpty`)} />
                ) : (
                  <Table
                    rowKey={(row, index) => `${row.rule_key || 'r'}-${index}`}
                    size="small"
                    pagination={{ pageSize: 10 }}
                    dataSource={previewRows}
                    columns={[
                      { title: t(`${RULE_TAB_KEY}.preview.columnRule`), dataIndex: 'rule_key', width: 140 },
                      { title: t(`${RULE_TAB_KEY}.preview.columnSubject`), dataIndex: 's' },
                      { title: t(`${RULE_TAB_KEY}.preview.columnPredicate`), dataIndex: 'p' },
                      { title: t(`${RULE_TAB_KEY}.preview.columnObject`), dataIndex: 'o' },
                      {
                        title: t(`${RULE_TAB_KEY}.preview.columnFactStatus`),
                        dataIndex: 'already_asserted',
                        width: 110,
                        render: (value: boolean) => (
                          <Tag color={value ? 'blue' : 'green'}>
                            {t(value
                              ? `${RULE_TAB_KEY}.preview.alreadyAsserted`
                              : `${RULE_TAB_KEY}.preview.fresh`)}
                          </Tag>
                        ),
                      },
                      {
                        title: t(`${RULE_TAB_KEY}.preview.columnSourceDocs`),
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
                title={t(`${RULE_TAB_KEY}.preview.skippedTitle`, {
                  count: previewData?.skipped?.length || 0,
                })}
                description={(
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {(previewData?.skipped || []).map((item, index) => (
                      <li key={`${item.rule_key || 'r'}-${index}`}>
                        {item.rule_key || '-'}: {item.reason || t(`${RULE_TAB_KEY}.preview.skippedReason`)}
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
                title={t(`${RULE_TAB_KEY}.preview.issuesTitle`)}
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
