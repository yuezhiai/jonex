import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import {
  Alert, Button, Checkbox, Empty, Input, Modal, Popconfirm, Select, Space, Spin,
  Switch, Table, Tag, Tooltip, message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
import {
  ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined, EditOutlined, PlusOutlined,
  ReloadOutlined, WarningOutlined,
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
  refreshKey?: number;
  onChanged?: () => void;
}

import {
  DictAttribute,
  DictObject,
  DictRelation,
  KindMeta,
  KINDS,
  KIND_META,
  FACET_KINDS,
  FACET_KIND_SET,
  NUMERIC_FACETS,
  AXIOM_TAB_KEY,
  AXIOM_NOTE_KEYS,
  kindLabel,
  facetLabel,
  SEVERITY_COLOR,
  pickItems,
  collectTreeObjects,
  mergeObjects,
  optionLabel,
  facetText,
  xsdTypeOf,
  createNameResolver,
  NameResolver,
  axiomSentence,
  quoteIfNeeded,
  localManchester,
  FormFacet,
  AxiomFormState,
  emptyForm,
  formFromAxiom,
  facetValueToPayload,
  buildAxiomPayload,
  isImpactConflictError,
  showAxiomIssuesError,
} from './axiomHelpers';
const AxiomTab: React.FC<Props> = ({
  kbId, canWrite = false, refreshKey = 0, onChanged,
}) => {
  const { t } = useTranslation();
  // 列表状态
  const [items, setItems] = useState<OntologyAxiom[]>([]);
  const [total, setTotal] = useState(0);
  const [kindCounts, setKindCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const listRequestSeq = useRef(0);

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
  const dictRequestSeq = useRef(0);
  const attrsSeq = useRef(0);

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
  const validateSeq = useRef(0);

  // 切换 KB 时重置缓存/筛选/弹窗状态，并让旧 KB 的在途请求全部失效。
  useEffect(() => {
    listRequestSeq.current += 1;
    dictRequestSeq.current += 1;
    attrsSeq.current += 1;
    validateSeq.current += 1;
    setItems([]);
    setTotal(0);
    setKindCounts({});
    setLoading(false);
    setLoadError(null);
    setDictObjects([]);
    setDictRelations([]);
    setDictError(null);
    setDictLoading(false);
    setAttrsCache({});
    fetchingOwners.current.clear();
    setPage(1);
    setKindFilter('all');
    setStatusFilter('all');
    setKeywordInput('');
    setKeyword('');
    setModalOpen(false);
    setPending(null);
    setValidating(false);
    setPreviewExpression('');
    setPreviewIssues([]);
  }, [kbId]);

  // 搜索防抖
  useEffect(() => {
    const timer = setTimeout(() => {
      setKeyword(keywordInput.trim());
      setPage(1);
    }, 300);
    return () => clearTimeout(timer);
  }, [keywordInput]);

  const load = useCallback(async () => {
    const seq = ++listRequestSeq.current;
    setLoading(true);
    setLoadError(null);
    let refetching = false;
    try {
      const res = await listOntologyAxioms(kbId, {
        kind: kindFilter === 'all' ? undefined : kindFilter,
        status: statusFilter === 'all' ? undefined : statusFilter,
        keyword: keyword || undefined,
        page,
        page_size: PAGE_SIZE,
      });
      if (seq !== listRequestSeq.current) return;
      const nextItems = res.items || [];
      const nextTotal = res.total ?? nextItems.length;
      const maxPage = Math.max(1, Math.ceil(nextTotal / PAGE_SIZE));
      // 筛选/变更导致当前页越界时回退到最后一页，避免列表与分页控件一起消失。
      if (page > maxPage) {
        refetching = true;
        setPage(maxPage);
        return;
      }
      setItems(nextItems);
      setTotal(nextTotal);
      setKindCounts(res.kind_counts || {});
    } catch (err) {
      if (seq !== listRequestSeq.current) return;
      setLoadError(getErrorMessage(err, t(`${AXIOM_TAB_KEY}.loadFailed`)));
    } finally {
      if (seq === listRequestSeq.current && !refetching) setLoading(false);
    }
  }, [kbId, kindFilter, statusFilter, keyword, page, refreshKey, t]);

  useEffect(() => {
    load();
  }, [load]);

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
      const merged = mergeObjects(treeNodes, listItems);
      setDictObjects(merged);
      // 名称解析保留停用关系，下拉选项在 relationOptions 单独过滤。
      setDictRelations(relations.filter((item) => item?.code));
      const failed = [objectsRes, treeRes, relationsRes].filter((r) => r.status === 'rejected');
      if (failed.length > 0) {
        const first = failed[0] as PromiseRejectedResult;
        const base = getErrorMessage(first.reason, t(`${AXIOM_TAB_KEY}.dictLoadFailed`));
        setDictError(failed.length === 3
          ? base
          : t(`${AXIOM_TAB_KEY}.dictPartialFailed`, { reason: base }));
      }
    } catch (err) {
      if (seq !== dictRequestSeq.current) return;
      setDictError(getErrorMessage(err, t(`${AXIOM_TAB_KEY}.dictLoadFailed`)));
    } finally {
      if (seq === dictRequestSeq.current) setDictLoading(false);
    }
  }, [kbId, refreshKey, t]);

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
    const seq = attrsSeq.current;
    fetchingOwners.current.add(ownerCode);
    try {
      const res = await listOntologyAttributes(kbId, ownerCode);
      if (seq !== attrsSeq.current) return;
      setAttrsCache((prev) => ({ ...prev, [ownerCode]: pickItems(res) as DictAttribute[] }));
    } catch {
      if (seq !== attrsSeq.current) return;
      // 属性明细拉取失败不阻断编辑；下拉为空时仍可手动保存并在校验里暴露问题
      setAttrsCache((prev) => ({ ...prev, [ownerCode]: [] }));
    } finally {
      if (seq === attrsSeq.current) fetchingOwners.current.delete(ownerCode);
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
          message.info(t(`${AXIOM_TAB_KEY}.statusUnchanged`));
          return;
        }
        setForce(false);
        setPending({ axiom: record, target, data });
      } else {
        await setOntologyAxiomStatus(kbId, record.axiom_key, target, {
          expectedStatus: record.status,
        });
        message.success(t(`${AXIOM_TAB_KEY}.disabledSuccess`));
        await load();
        onChanged?.();
      }
    } catch (err) {
      message.error(getErrorMessage(err, t(`${AXIOM_TAB_KEY}.toggleFailed`)));
    } finally {
      setTogglingKey(null);
    }
  };

  const applyPending = async (forceFlag: boolean) => {
    if (!pending) return;
    setApplying(true);
    try {
      await setOntologyAxiomStatus(kbId, pending.axiom.axiom_key, pending.target, {
        force: forceFlag,
        expectedStatus: pending.axiom.status,
      });
      message.success(forceFlag
        ? t(`${AXIOM_TAB_KEY}.forcedEnabled`)
        : t(`${AXIOM_TAB_KEY}.statusUpdated`));
      setPending(null);
      await load();
      onChanged?.();
    } catch (err) {
      if (!forceFlag && isImpactConflictError(err)) {
        Modal.confirm({
          title: t(`${AXIOM_TAB_KEY}.enableConflictTitle`),
          content: getErrorMessage(err, t(`${AXIOM_TAB_KEY}.enableConflictContent`)),
          okText: t(`${AXIOM_TAB_KEY}.forceEnable`),
          cancelText: t('common.cancel'),
          onOk: () => applyPending(true),
        });
      } else {
        message.error(getErrorMessage(err, t(`${AXIOM_TAB_KEY}.applyFailed`)));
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

  const selectAttributeRef = (side: 'subject' | 'object', value?: string) => {
    const hit = attributeRefOptions.find((item) => item.value === value);
    if (side === 'subject') {
      patchForm({ subjectOwner: hit?.owner || '', subjectAttr: hit?.attr || '' });
    } else {
      patchForm({ objectOwner: hit?.owner || '', objectAttr: hit?.attr || '' });
    }
  };

  const addChainMember = () => patchForm({ chain: [...form.chain, ''] });
  const updateChainMember = (index: number, value: string) => {
    patchForm({
      chain: form.chain.map((item, i) => (i === index ? value : item)),
    });
  };
  const removeChainMember = (index: number) => {
    patchForm({ chain: form.chain.filter((_, i) => i !== index) });
  };
  const moveChainMember = (index: number, offset: -1 | 1) => {
    const target = index + offset;
    if (target < 0 || target >= form.chain.length) return;
    const next = [...form.chain];
    [next[index], next[target]] = [next[target], next[index]];
    patchForm({ chain: next });
  };

  const subjectAttributeValue = form.subjectOwner && form.subjectAttr
    ? `${form.subjectOwner}.${form.subjectAttr}`
    : '';
  const objectAttributeValue = form.objectOwner && form.objectAttr
    ? `${form.objectOwner}.${form.objectAttr}`
    : '';

  // 未保存表单实时校验 + 表达式预览（防抖）
  useEffect(() => {
    validateSeq.current += 1;
    if (validateTimer.current) clearTimeout(validateTimer.current);
    // 任何离开校验态的变化（关闭弹窗、表单不完整、请求在途）都必须复位 spinner。
    setValidating(false);
    if (!modalOpen) return undefined;
    const { payload } = buildAxiomPayload(form, t);
    if (!payload) {
      setPreviewExpression('');
      setPreviewIssues([]);
      return undefined;
    }
    validateTimer.current = setTimeout(async () => {
      const seq = ++validateSeq.current;
      setValidating(true);
      try {
        const res = await validateOntologyAxioms(kbId, [{
          ...payload,
          ...(editing ? { axiom_key: editing.axiom_key } : {}),
        }]);
        if (seq !== validateSeq.current) return;
        const first = res.axioms?.[0];
        setPreviewExpression(first?.expression || localManchester(payload, names));
        // 顶层 issues 已汇总单条 issues，二者直接拼接会重复展示同一条告警。
        const issues = (res.issues && res.issues.length > 0)
          ? res.issues
          : (first?.issues || []);
        setPreviewIssues(issues);
      } catch (err) {
        if (seq !== validateSeq.current) return;
        setPreviewExpression(localManchester(payload, names));
        const issues = (err as ApiError)?.errorDetails?.issues;
        setPreviewIssues(Array.isArray(issues) ? issues : []);
      } finally {
        if (seq === validateSeq.current) setValidating(false);
      }
    }, 400);
    return () => {
      if (validateTimer.current) clearTimeout(validateTimer.current);
    };
  }, [modalOpen, form, kbId, names, editing?.axiom_key, t]);

  const save = async (forceFlag = false) => {
    const { payload, error } = buildAxiomPayload(form, t);
    if (error || !payload) {
      message.error(error || t(`${AXIOM_TAB_KEY}.missingInfo`));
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
      message.success(editing
        ? t(`${AXIOM_TAB_KEY}.updated`)
        : t(`${AXIOM_TAB_KEY}.created`));
      setModalOpen(false);
      await load();
      onChanged?.();
    } catch (err) {
      if (!forceFlag && isImpactConflictError(err)) {
        Modal.confirm({
          title: t(`${AXIOM_TAB_KEY}.saveConflictTitle`),
          content: getErrorMessage(err, t(`${AXIOM_TAB_KEY}.saveConflictContent`)),
          okText: t(`${AXIOM_TAB_KEY}.forceSave`),
          cancelText: t('common.cancel'),
          onOk: () => save(true),
        });
      } else {
        showAxiomIssuesError(t(`${AXIOM_TAB_KEY}.error.saveFailed`), err, t);
      }
    } finally {
      setSaving(false);
    }
  };

  const remove = async (record: OntologyAxiom, forceFlag = false) => {
    try {
      await deleteOntologyAxiom(kbId, record.axiom_key, { force: forceFlag });
      message.success(t(`${AXIOM_TAB_KEY}.deleted`));
      onChanged?.();
      await load();
    } catch (err) {
      if (!forceFlag && isImpactConflictError(err)) {
        Modal.confirm({
          title: t(`${AXIOM_TAB_KEY}.deleteConflictTitle`),
          content: getErrorMessage(err, t(`${AXIOM_TAB_KEY}.deleteConflictContent`)),
          okText: t(`${AXIOM_TAB_KEY}.forceDelete`),
          cancelText: t('common.cancel'),
          onOk: () => remove(record, true),
        });
      } else {
        showAxiomIssuesError(t(`${AXIOM_TAB_KEY}.deleteFailed`), err, t);
      }
    }
  };

  // ── 下拉选项 ──────────────────────────────────────────────
  const entityOptions = useMemo(
    () => dictObjects.map((obj) => ({ value: obj.code, label: optionLabel(obj.name, obj.code, t) })),
    [dictObjects, t],
  );
  const relationOptions = useMemo(
    () => dictRelations
      .filter((rel) => rel.enabled !== false)
      .map((rel) => ({ value: rel.code, label: optionLabel(rel.name, rel.code, t) })),
    [dictRelations, t],
  );
  const ownerOptions = entityOptions;
  const attributeRefOptions = useMemo(() => {
    const out: {
      value: string;
      label: string;
      name: string;
      code: string;
      owner: string;
      attr: string;
    }[] = [];
    const seen = new Set<string>();
    dictObjects.forEach((obj) => {
      const attrs = attrsByOwner[obj.code] || obj.attributes || [];
      attrs.forEach((attr) => {
        if (!attr?.code) return;
        const value = `${obj.code}.${attr.code}`;
        if (seen.has(value)) return;
        seen.add(value);
        const name = `${obj.name || obj.code}.${attr.name || attr.code}`;
        out.push({
          value,
          // 选中回填显示「对象名.属性名(对象编码.属性)」；下拉项用 optionRender 展示两行名称/编码。
          label: `${name}(${value})`,
          name,
          code: value,
          owner: obj.code,
          attr: attr.code,
        });
      });
    });
    return out;
  }, [attrsByOwner, dictObjects]);

  const renderAttributeOption = (option: any) => {
    const data = option?.data;
    if (!data) return option?.label;
    return (
      <span className="axiom-attribute-option">
        <span className="axiom-attribute-option-name">{data.name}</span>
        <span className="axiom-attribute-option-code">{data.code}</span>
      </span>
    );
  };

  const filterAttributeOption = (input: string, option: any) => {
    const keyword = input.trim().toLowerCase();
    if (!keyword) return true;
    const data = option?.data;
    const haystack = `${data?.name || ''} ${data?.code || ''}`.toLowerCase();
    return haystack.includes(keyword);
  };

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
      title: t(`${AXIOM_TAB_KEY}.columns.kind`),
      dataIndex: 'kind',
      width: 170,
      render: (value: string) => {
        const meta = KIND_META[value];
        return (
          <Space orientation="vertical" size={0}>
            <span style={{ fontWeight: 500 }}>{kindLabel(value, t)}</span>
            <span style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>
              {meta?.code || value}
            </span>
          </Space>
        );
      },
    },
    {
      title: t(`${AXIOM_TAB_KEY}.columns.expression`),
      dataIndex: 'expression',
      render: (_: unknown, record) => {
        const sentence = axiomSentence(record, names, t);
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
      title: t(`${AXIOM_TAB_KEY}.columns.description`),
      dataIndex: 'description',
      ellipsis: true,
      width: 200,
      render: (value: string | null | undefined) => value || '—',
    },
    {
      title: t(`${AXIOM_TAB_KEY}.columns.status`),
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
      title: t(`${AXIOM_TAB_KEY}.columns.actions`),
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
            {t('common.edit')}
          </Button>
          <Popconfirm
            title={t(`${AXIOM_TAB_KEY}.deleteConfirmTitle`)}
            description={t(`${AXIOM_TAB_KEY}.deleteConfirmDesc`)}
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
  const draftPayload = buildAxiomPayload(form, t).payload;
  const fallbackExpression = draftPayload ? localManchester(draftPayload, names) : '';
  const shownExpression = previewExpression || fallbackExpression;
  const maxPage = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const displayedPage = Math.min(page, maxPage);
  const pendingNotes = Array.from(new Set(pending?.data.notes || []))
    .filter((note) => Boolean(AXIOM_NOTE_KEYS[note]))
    .map((note) => ({ key: note, text: t(AXIOM_NOTE_KEYS[note]) }));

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
              <div className="ontology-def-nav-title">{t(`${AXIOM_TAB_KEY}.allAxioms`)}</div>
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
                  <div className="ontology-def-nav-title">{kindLabel(meta.kind, t)}</div>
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
            placeholder={t(`${AXIOM_TAB_KEY}.searchPlaceholder`)}
            style={{ width: 260 }}
          />
          <Select
            value={statusFilter}
            onChange={(value) => { setStatusFilter(value); setPage(1); }}
            style={{ width: 140 }}
            options={[
              { value: 'all', label: t(`${AXIOM_TAB_KEY}.statusAll`) },
              { value: 'active', label: t(`${AXIOM_TAB_KEY}.statusActive`) },
              { value: 'inactive', label: t(`${AXIOM_TAB_KEY}.statusInactive`) },
            ]}
          />
          <div className="ontology-def-toolbar-spacer" />
          <Button icon={<ReloadOutlined />} loading={loading} onClick={load}>
            {t(`${AXIOM_TAB_KEY}.refresh`)}
          </Button>
          <Button
            type="primary"
            icon={<PlusOutlined />}
            disabled={!canWrite}
            onClick={openCreate}
          >
            {t(`${AXIOM_TAB_KEY}.createAxiom`)}
          </Button>
        </div>

        {loadError ? (
          <Alert
            type="error"
            showIcon
            title={loadError}
            action={<Button size="small" onClick={load}>{t(`${AXIOM_TAB_KEY}.retry`)}</Button>}
          />
        ) : loading ? (
          <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>
        ) : total === 0 ? (
          <Empty description={t(`${AXIOM_TAB_KEY}.empty`)} />
        ) : (
          <Table
            rowKey="axiom_key"
            size="small"
            dataSource={items}
            columns={columns}
            pagination={{
              current: displayedPage,
              pageSize: PAGE_SIZE,
              total,
              showSizeChanger: false,
              showTotal: (count) => t(`${AXIOM_TAB_KEY}.total`, {
                count,
                pageSize: PAGE_SIZE,
              }),
              onChange: (nextPage) => setPage(nextPage),
            }}
          />
        )}
      </div>

      {/* 新建 / 编辑弹窗 */}
      <Modal
        title={editing ? t(`${AXIOM_TAB_KEY}.modal.editTitle`) : t(`${AXIOM_TAB_KEY}.modal.createTitle`)}
        open={modalOpen}
        width={720}
        destroyOnHidden
        onCancel={() => setModalOpen(false)}
        footer={(
          <Space>
            <Button onClick={() => setModalOpen(false)}>{t('common.cancel')}</Button>
            <Button type="primary" loading={saving} disabled={!canWrite} onClick={() => save(false)}>
              {t('common.save')}
            </Button>
          </Space>
        )}
      >
        <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
          <div>
            <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.kind`)}</div>
            <Select
              value={form.kind}
              style={{ width: '100%' }}
              onChange={changeKind}
              options={KINDS.map((meta) => ({
                value: meta.kind,
                label: t(`${AXIOM_TAB_KEY}.form.kindOption`, {
                  label: kindLabel(meta.kind, t),
                  code: meta.kind,
                }),
              }))}
            />
          </div>

          <div style={{ marginTop: -8, fontSize: 12, color: 'var(--yx-text-muted)' }}>
            {t(`${AXIOM_TAB_KEY}.form.switchKindHint`)}
          </div>

          {currentKindMeta.target === 'entity-entity' && (
            <>
              <div>
                <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: '100%' }}
                  value={form.subjectEntity || undefined}
                  placeholder={t(`${AXIOM_TAB_KEY}.form.selectObject`)}
                  options={entityOptions}
                  onChange={(value) => patchForm({ subjectEntity: value })}
                />
                <div style={{ marginTop: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                  {t(`${AXIOM_TAB_KEY}.form.referenceOnlyHint`)}
                </div>
              </div>
              <div>
                <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.object`)}</div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: '100%' }}
                  value={form.objectEntity || undefined}
                  placeholder={t(`${AXIOM_TAB_KEY}.form.selectObject`)}
                  options={entityOptions}
                  onChange={(value) => patchForm({ objectEntity: value })}
                />
              </div>
            </>
          )}

          {currentKindMeta.target === 'subProperty' && (
            <>
              <div>
                <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.propertyType`)}</div>
                <Select
                  style={{ width: '100%' }}
                  value={form.scope}
                  onChange={(value: 'relation' | 'attribute') => patchForm({ scope: value })}
                  options={[
                    { value: 'relation', label: t(`${AXIOM_TAB_KEY}.form.relationProperty`) },
                    { value: 'attribute', label: t(`${AXIOM_TAB_KEY}.form.dataProperty`) },
                  ]}
                />
              </div>
              {form.scope === 'relation' ? (
                <>
                  <div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
                    <Select
                      showSearch
                      optionFilterProp="label"
                      style={{ width: '100%' }}
                      value={form.subjectRelation || undefined}
                      placeholder={t(`${AXIOM_TAB_KEY}.form.selectRelation`)}
                      options={relationOptions}
                      onChange={(value) => patchForm({ subjectRelation: value })}
                    />
                    <div style={{ marginTop: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                      {t(`${AXIOM_TAB_KEY}.form.referenceOnlyHint`)}
                    </div>
                  </div>
                  <div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.object`)}</div>
                    <Select
                      showSearch
                      optionFilterProp="label"
                      style={{ width: '100%' }}
                      value={form.objectRelation || undefined}
                      placeholder={t(`${AXIOM_TAB_KEY}.form.selectRelation`)}
                      options={relationOptions}
                      onChange={(value) => patchForm({ objectRelation: value })}
                    />
                  </div>
                </>
              ) : (
                <>
                  <div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
                    <Select
                      showSearch
                      filterOption={filterAttributeOption}
                      optionRender={renderAttributeOption}
                      style={{ width: '100%' }}
                      value={subjectAttributeValue || undefined}
                      placeholder={t(`${AXIOM_TAB_KEY}.form.selectOwnerAttribute`)}
                      options={attributeRefOptions}
                      onChange={(value) => selectAttributeRef('subject', value)}
                    />
                    <div style={{ marginTop: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                      {t(`${AXIOM_TAB_KEY}.form.referenceOnlyHint`)}
                    </div>
                  </div>
                  <div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.object`)}</div>
                    <Select
                      showSearch
                      filterOption={filterAttributeOption}
                      optionRender={renderAttributeOption}
                      style={{ width: '100%' }}
                      value={objectAttributeValue || undefined}
                      placeholder={t(`${AXIOM_TAB_KEY}.form.selectOwnerAttribute`)}
                      options={attributeRefOptions}
                      onChange={(value) => selectAttributeRef('object', value)}
                    />
                  </div>
                </>
              )}
            </>
          )}

          {currentKindMeta.target === 'relation-only' && (
            <div>
              <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
              <Select
                showSearch
                optionFilterProp="label"
                style={{ width: '100%' }}
                value={form.subjectRelation || undefined}
                placeholder={t(`${AXIOM_TAB_KEY}.form.selectRelation`)}
                options={relationOptions}
                onChange={(value) => patchForm({ subjectRelation: value })}
              />
              <div style={{ marginTop: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                {t(`${AXIOM_TAB_KEY}.form.referenceOnlyHint`)}
              </div>
            </div>
          )}

          {currentKindMeta.target === 'relation-chain' && (
            <>
              <div>
                <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
                <Select
                  showSearch
                  optionFilterProp="label"
                  style={{ width: '100%' }}
                  value={form.subjectRelation || undefined}
                  placeholder={t(`${AXIOM_TAB_KEY}.form.selectRelation`)}
                  options={relationOptions}
                  onChange={(value) => patchForm({ subjectRelation: value })}
                />
              </div>
              <div>
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    marginBottom: 8,
                  }}
                >
                  <span>{t(`${AXIOM_TAB_KEY}.form.propertyChain`)}</span>
                  <Button size="small" icon={<PlusOutlined />} onClick={addChainMember}>
                    {t(`${AXIOM_TAB_KEY}.form.addChainMember`)}
                  </Button>
                </div>
                {form.chain.length === 0 ? (
                  <div style={{ color: 'var(--yx-text-muted)', fontSize: 12 }}>
                    {t(`${AXIOM_TAB_KEY}.form.chainMinHint`)}
                  </div>
                ) : null}
                {form.chain.map((ref, index) => (
                  <div
                    key={index}
                    style={{
                      border: '1px solid var(--yx-border-light, #e5e7eb)',
                      borderRadius: 8,
                      padding: '10px 12px',
                      marginBottom: 8,
                      background: 'var(--yx-bg-subtle, #fafbfc)',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        marginBottom: 8,
                      }}
                    >
                      <span style={{ fontWeight: 500 }}>{t(`${AXIOM_TAB_KEY}.form.member`, { index: index + 1 })}</span>
                      <Space size={0}>
                        <Button
                          type="text"
                          size="small"
                          icon={<ArrowUpOutlined />}
                          aria-label={t(`${AXIOM_TAB_KEY}.form.moveUp`, { index: index + 1 })}
                          disabled={index === 0}
                          onClick={() => moveChainMember(index, -1)}
                        />
                        <Button
                          type="text"
                          size="small"
                          icon={<ArrowDownOutlined />}
                          aria-label={t(`${AXIOM_TAB_KEY}.form.moveDown`, { index: index + 1 })}
                          disabled={index === form.chain.length - 1}
                          onClick={() => moveChainMember(index, 1)}
                        />
                        <Button
                          type="text"
                          danger
                          size="small"
                          icon={<DeleteOutlined />}
                          aria-label={t(`${AXIOM_TAB_KEY}.form.removeMember`, { index: index + 1 })}
                          onClick={() => removeChainMember(index)}
                        />
                      </Space>
                    </div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.relation`)}</div>
                    <Select
                      showSearch
                      optionFilterProp="label"
                      style={{ width: '100%' }}
                      value={ref || undefined}
                      placeholder={t(`${AXIOM_TAB_KEY}.form.selectRelation`)}
                      options={relationOptions}
                      onChange={(value) => updateChainMember(index, value)}
                    />
                  </div>
                ))}
              </div>
            </>
          )}

          {currentKindMeta.target === 'attribute-facet' && (
            <>
              <div>
                <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.subject`)}</div>
                <Select
                  allowClear
                  showSearch
                  filterOption={filterAttributeOption}
                  optionRender={renderAttributeOption}
                  style={{ width: '100%' }}
                  value={subjectAttributeValue || undefined}
                  placeholder={t(`${AXIOM_TAB_KEY}.form.selectOwnerAttribute`)}
                  options={attributeRefOptions}
                  onChange={(value) => selectAttributeRef('subject', value)}
                />
                <div style={{ marginTop: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                  {t(`${AXIOM_TAB_KEY}.form.referenceOnlyHint`)}
                </div>
              </div>
              <div>
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    marginBottom: 8,
                  }}
                >
                  <span>{t(`${AXIOM_TAB_KEY}.form.datatypeFacet`)}</span>
                  <Button
                    size="small"
                    icon={<PlusOutlined />}
                    onClick={() => patchForm({
                      facets: [...form.facets, { kind: 'minInclusive', value: '' }],
                    })}
                  >
                    {t(`${AXIOM_TAB_KEY}.form.addFacet`)}
                  </Button>
                </div>
                {form.facets.map((facet, index) => (
                  <div
                    key={index}
                    style={{
                      border: '1px solid var(--yx-border-light, #e5e7eb)',
                      borderRadius: 8,
                      padding: '10px 12px',
                      marginBottom: 8,
                      background: 'var(--yx-bg-subtle, #fafbfc)',
                    }}
                  >
                    <div
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        marginBottom: 8,
                      }}
                    >
                      <span style={{ fontWeight: 500 }}>
                        {facetLabel(facet.kind, t)}
                      </span>
                      <Button
                        danger
                        type="text"
                        size="small"
                        icon={<DeleteOutlined />}
                        aria-label={t(`${AXIOM_TAB_KEY}.form.removeFacet`, { index: index + 1 })}
                        onClick={() => patchForm({
                          facets: form.facets.filter((_, i) => i !== index),
                        })}
                      />
                    </div>
                    <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.facet`)}</div>
                    <Select
                      style={{ width: '100%' }}
                      value={facet.kind}
                      options={FACET_KINDS.map((value) => ({
                        value,
                        label: facetLabel(value, t),
                      }))}
                      onChange={(value) => {
                        patchForm({
                          facets: form.facets.map((item, i) => (
                            i === index ? { ...item, kind: value } : item
                          )),
                        });
                      }}
                    />
                    <div style={{ marginTop: 8, marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.facetValue`)}</div>
                    <Input
                      value={facet.value}
                      placeholder={NUMERIC_FACETS.has(facet.kind)
                        ? t(`${AXIOM_TAB_KEY}.form.numericPlaceholder`)
                        : t(`${AXIOM_TAB_KEY}.form.textPlaceholder`)}
                      onChange={(event) => {
                        patchForm({
                          facets: form.facets.map((item, i) => (
                            i === index ? { ...item, value: event.target.value } : item
                          )),
                        });
                      }}
                    />
                  </div>
                ))}
              </div>
            </>
          )}

          <div>
            <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.description`)}</div>
            <Input.TextArea
              rows={2}
              maxLength={500}
              value={form.description}
              onChange={(event) => patchForm({ description: event.target.value })}
              placeholder={t(`${AXIOM_TAB_KEY}.form.descriptionPlaceholder`)}
            />
          </div>
          <div>
            <div style={{ marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.form.status`)}</div>
            <Switch
              checked={form.status === 'active'}
              checkedChildren={t(`${AXIOM_TAB_KEY}.form.enabled`)}
              unCheckedChildren={t(`${AXIOM_TAB_KEY}.form.disabled`)}
              onChange={(checked) => patchForm({ status: checked ? 'active' : 'inactive' })}
            />
          </div>

          <div>
            <div style={{ marginBottom: 4 }}>
              {t(`${AXIOM_TAB_KEY}.form.expressionPreview`)} {validating && <Spin size="small" style={{ marginLeft: 8 }} />}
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
              {shownExpression || t(`${AXIOM_TAB_KEY}.form.expressionPlaceholder`)}
            </div>
            <div style={{ color: 'var(--yx-text-muted)', fontSize: 12, marginTop: 4 }}>
              {t(`${AXIOM_TAB_KEY}.form.sentencePreview`, {
                sentence: draftPayload
                  ? axiomSentence({ ...draftPayload, kind: form.kind }, names, t)
                  : t(`${AXIOM_TAB_KEY}.form.noSentence`),
              })}
            </div>
            {dictError && (
              <Alert
                type="warning"
                showIcon
                style={{ marginTop: 8 }}
                title={t(`${AXIOM_TAB_KEY}.dictErrorAlert`)}
                action={<Button size="small" onClick={loadDictionaries} loading={dictLoading}>{t(`${AXIOM_TAB_KEY}.retry`)}</Button>}
              />
            )}
            {previewIssues.length > 0 && (
              <Alert
                type={previewIssues.some((issue) => issue.severity === 'Violation') ? 'error' : 'warning'}
                showIcon
                style={{ marginTop: 8 }}
                title={t(`${AXIOM_TAB_KEY}.form.validationTitle`)}
                description={(
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {previewIssues.map((issue, index) => (
                      <li key={`${issue.code}-${index}`}>
                        <code>{issue.code}</code> ({issue.severity})
                        {issue.params?.reason
                          ? t(`${AXIOM_TAB_KEY}.form.issueReason`, { reason: String(issue.params.reason) })
                          : ''}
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
        title={pending?.target === 'active'
          ? t(`${AXIOM_TAB_KEY}.confirm.enableTitle`)
          : t(`${AXIOM_TAB_KEY}.confirm.disableTitle`)}
        open={!!pending}
        width={760}
        destroyOnHidden
        onCancel={() => setPending(null)}
        footer={(
          <Space>
            <Button onClick={() => setPending(null)}>{t('common.cancel')}</Button>
            <Button
              type="primary"
              loading={applying}
              disabled={!!pending?.data.has_violation && !force}
              onClick={() => applyPending(force)}
            >
              {t(`${AXIOM_TAB_KEY}.confirm.confirm`)}
            </Button>
          </Space>
        )}
      >
        {pending ? (
          <div>
            <Alert
              type="info"
              showIcon
              title={t(`${AXIOM_TAB_KEY}.confirm.impactTitle`)}
              description={(
                <div>
                  <div>
                    <code>{pending.axiom.kind}</code> · {axiomSentence(pending.axiom, names, t)}
                  </div>
                  <div style={{ marginTop: 4 }}>
                    {t(`${AXIOM_TAB_KEY}.confirm.impactSummary`, {
                      entities: pending.data.impact.summary.entities,
                      relations: pending.data.impact.summary.relations,
                      attributes: pending.data.impact.summary.attributes,
                      characteristics: pending.data.impact.summary.characteristics,
                      rules: pending.data.affected_rules.length,
                    })}
                  </div>
                </div>
              )}
            />
            {pendingNotes.map((note) => (
              <Alert
                key={note.key}
                type="warning"
                showIcon
                style={{ marginTop: 8 }}
                title={note.text}
              />
            ))}
            {(pending.data.new_axiom_issues || []).length > 0 && (
              <div style={{ marginTop: 12 }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.confirm.axiomIssues`)}</div>
                {renderIssues(pending.data.new_axiom_issues || [])}
              </div>
            )}
            {renderChanges(t(`${AXIOM_TAB_KEY}.confirm.entityImpact`), pending.data.impact.entities)}
            {renderChanges(t(`${AXIOM_TAB_KEY}.confirm.relationImpact`), pending.data.impact.relations)}
            {renderChanges(t(`${AXIOM_TAB_KEY}.confirm.attributeImpact`), pending.data.impact.attributes)}
            {renderChanges(t(`${AXIOM_TAB_KEY}.confirm.characteristicImpact`), pending.data.impact.characteristics)}
            {pending.data.affected_rules.length > 0 ? (
              <div style={{ marginTop: 12 }}>
                <div style={{ fontWeight: 600, marginBottom: 4 }}>{t(`${AXIOM_TAB_KEY}.confirm.affectedRules`)}</div>
                <Table
                  rowKey="rule_key"
                  size="small"
                  pagination={false}
                  dataSource={pending.data.affected_rules}
                  columns={[
                    {
                      title: t(`${AXIOM_TAB_KEY}.confirm.rule`),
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
                      title: t(`${AXIOM_TAB_KEY}.confirm.newIssues`),
                      render: (_: unknown, row) => renderIssues(row.new_issues),
                    },
                    {
                      title: t(`${AXIOM_TAB_KEY}.confirm.resolvedIssues`),
                      render: (_: unknown, row) => renderIssues(row.resolved_issues),
                    },
                  ]}
                />
              </div>
            ) : (
              <div style={{ marginTop: 12, color: 'var(--yx-text-muted)', fontSize: 12 }}>
                {t(`${AXIOM_TAB_KEY}.confirm.noAffectedRules`)}
              </div>
            )}
            {pending.data.has_violation && (
              <Alert
                type="error"
                showIcon
                style={{ marginTop: 12 }}
                title={t(`${AXIOM_TAB_KEY}.confirm.violationTitle`)}
                description={(
                  <Checkbox checked={force} onChange={(event) => setForce(event.target.checked)}>
                    {t(`${AXIOM_TAB_KEY}.confirm.forceCheckbox`)}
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
