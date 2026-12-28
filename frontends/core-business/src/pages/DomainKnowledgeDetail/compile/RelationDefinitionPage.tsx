import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Button,
  Empty,
  Form,
  Input,
  Modal,
  Select,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Tooltip,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { DeleteOutlined, EditOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { getErrorMessage } from '@jonex/shared-lib';
import {
  createOntologyRelationDef,
  deleteOntologyRelationDef,
  getDefinitionTree,
  getOntologyRelationDef,
  getRelationDeleteImpact,
  listOntologyObjects,
  listOntologyRelationDefs,
  setOntologyRelationEnabled,
  updateOntologyRelationDef,
} from '@/api/ontologyDefinitions';
import type {
  DefinitionTreeGroup,
  DeleteImpactResponse,
  OntologyObjectDefinition,
  OntologyRelationDefinition,
  OntologyRelationDetail,
  OntologyRelationSavePayload,
  RelationCardinality,
  RelationObjectRole,
} from '@/api/ontologyDefinitions';
import {
  AxiomList,
  CARDINALITY_OPTIONS,
  ConstraintInlineList,
  DefinitionTreePanel,
  ImpactDetail,
  buildObjectNameMap,
  cardinalityLabel,
  collectObjectOptions,
  objectDisplayName,
  type ObjectOption,
} from './definitionsShared';

interface Props {
  kbId: string;
  canWrite?: boolean;
  refreshKey?: number;
  onChanged?: () => void;
}

type StatusFilter = 'all' | 'enabled' | 'disabled';

interface RelationFormValues {
  name: string;
  code: string;
  description?: string;
  source_codes: string[];
  target_codes: string[];
  cardinality: RelationCardinality;
  inverse_code?: string | null;
  enabled: boolean;
}

interface RelationFormModalProps {
  open: boolean;
  editing: OntologyRelationDefinition | null;
  objectOptions: ObjectOption[];
  inverseOptions: OntologyRelationDefinition[];
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyRelationSavePayload) => void;
}

const RelationFormModal: React.FC<RelationFormModalProps> = ({
  open,
  editing,
  objectOptions,
  inverseOptions,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<RelationFormValues>();

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        code: editing.code,
        description: editing.description || '',
        source_codes: editing.source_codes || [],
        target_codes: editing.target_codes || [],
        cardinality: editing.cardinality as RelationCardinality,
        inverse_code: editing.inverse_code || undefined,
        enabled: editing.enabled !== false,
      });
    } else {
      form.setFieldsValue({
        name: '',
        code: '',
        description: '',
        source_codes: [],
        target_codes: [],
        cardinality: 'one_to_many',
        inverse_code: undefined,
        enabled: true,
      });
    }
  }, [editing, form, open]);

  const objectSelectOptions = useMemo(
    () =>
      objectOptions.map((o) => ({
        value: o.code,
        label: `${o.name}（${o.code}）${o.is_builtin ? ' · 内置' : ''}`,
      })),
    [objectOptions],
  );

  const inverseSelectOptions = useMemo(
    () =>
      inverseOptions
        .filter(
          (rel) =>
            rel.code !== editing?.code &&
            (rel.enabled !== false || rel.code === editing?.inverse_code),
        )
        .map((rel) => ({
          value: rel.code,
          label: `${rel.name}（${rel.code}）${rel.enabled === false ? ' · 已停用' : ''}`,
        })),
    [editing, inverseOptions],
  );

  const handleOk = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    const payload: OntologyRelationSavePayload = {
      name: values.name.trim(),
      description: (values.description || '').trim(),
      source_codes: values.source_codes || [],
      target_codes: values.target_codes || [],
      cardinality: values.cardinality,
      inverse_code: values.inverse_code || null,
      enabled: !!values.enabled,
    };
    if (!editing) payload.code = values.code.trim();
    onSubmit(payload);
  };

  const requireNonEmptyArray = (_: unknown, value?: string[]) => {
    if (!value || value.length === 0) return Promise.reject(new Error('请至少选择一个对象'));
    return Promise.resolve();
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑关系' : '新增关系'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={620}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          label="关系名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入关系名称' }]}
        >
          <Input maxLength={128} placeholder="如 包含部件" />
        </Form.Item>
        <Form.Item
          label="关系编码"
          name="code"
          extra={editing ? '编码创建后不可修改' : '创建后不可修改，KB 内唯一'}
          rules={[
            { required: true, whitespace: true, message: '请输入关系编码' },
            {
              validator: (_, value: string) => {
                if (value && value.includes('.')) {
                  return Promise.reject(new Error('编码不能包含 "."'));
                }
                return Promise.resolve();
              },
            },
          ]}
        >
          <Input maxLength={128} disabled={!!editing} placeholder="如 HAS_PART" />
        </Form.Item>
        <Form.Item label="描述" name="description">
          <Input.TextArea rows={2} maxLength={500} showCount placeholder="说明该关系表达的业务语义" />
        </Form.Item>
        <Form.Item
          label="源对象（多选）"
          name="source_codes"
          rules={[{ validator: requireNonEmptyArray }]}
        >
          <Select
            mode="multiple"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择源对象（可多选）"
            options={objectSelectOptions}
          />
        </Form.Item>
        <Form.Item
          label="目标对象（多选）"
          name="target_codes"
          rules={[{ validator: requireNonEmptyArray }]}
        >
          <Select
            mode="multiple"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择目标对象（可多选）"
            options={objectSelectOptions}
          />
        </Form.Item>
        <Form.Item
          label="关系基数"
          name="cardinality"
          rules={[{ required: true, message: '请选择关系基数' }]}
        >
          <Select options={CARDINALITY_OPTIONS} />
        </Form.Item>
        <Form.Item
          label="逆关系"
          name="inverse_code"
          extra="选填；必须选择 KB 内另一条已启用关系，双方互指时须保持一致"
        >
          <Select
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择已有关系（选填）"
            options={inverseSelectOptions}
          />
        </Form.Item>
        <Form.Item label="状态" name="enabled" valuePropName="checked">
          <Switch checkedChildren="启用" unCheckedChildren="停用" />
        </Form.Item>
      </Form>
    </Modal>
  );
};

const RelationDefinitionPage: React.FC<Props> = ({
  kbId,
  canWrite = false,
  refreshKey = 0,
  onChanged,
}) => {
  const [tree, setTree] = useState<DefinitionTreeGroup[] | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [treeKeyword, setTreeKeyword] = useState('');
  const [selectedObjectCode, setSelectedObjectCode] = useState<string | null>(null);

  const [objects, setObjects] = useState<OntologyObjectDefinition[]>([]);

  const [keywordInput, setKeywordInput] = useState('');
  const [appliedKeyword, setAppliedKeyword] = useState('');
  const [direction, setDirection] = useState<RelationObjectRole>('all');
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all');

  const [relations, setRelations] = useState<OntologyRelationDefinition[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [relationModal, setRelationModal] = useState<{
    open: boolean;
    editing: OntologyRelationDefinition | null;
  }>({ open: false, editing: null });
  const [inverseOptions, setInverseOptions] = useState<OntologyRelationDefinition[]>([]);
  const [submitting, setSubmitting] = useState(false);
  const [togglingCode, setTogglingCode] = useState<string | null>(null);

  const [relatedModal, setRelatedModal] = useState<{
    open: boolean;
    code: string;
    name: string;
    loading: boolean;
    error: string | null;
    detail: OntologyRelationDetail | null;
  }>({ open: false, code: '', name: '', loading: false, error: null, detail: null });

  const [deleteTarget, setDeleteTarget] = useState<{
    code: string;
    name: string;
    impact: DeleteImpactResponse | null;
    loading: boolean;
    error: string | null;
    deleting: boolean;
  } | null>(null);

  // 旧响应丢弃：切库/快速切换筛选或对象时，只认最新一次请求的结果。
  const kbIdRef = useRef(kbId);
  kbIdRef.current = kbId;
  const treeSeqRef = useRef(0);
  const objectsSeqRef = useRef(0);
  const relationsSeqRef = useRef(0);
  const inverseSeqRef = useRef(0);
  const relatedSeqRef = useRef(0);
  const deleteImpactSeqRef = useRef(0);

  const loadTree = useCallback(
    async (kw?: string) => {
      const requestedKbId = kbId;
      const seq = ++treeSeqRef.current;
      const isCurrent = () =>
        seq === treeSeqRef.current && kbIdRef.current === requestedKbId;
      setTreeLoading(true);
      setTreeError(null);
      try {
        const res = await getDefinitionTree(requestedKbId, kw);
        if (!isCurrent()) return;
        setTree(res?.groups || []);
      } catch (e) {
        if (!isCurrent()) return;
        const msg = getErrorMessage(e, '加载对象层级失败');
        setTreeError(msg);
        message.error(msg);
      } finally {
        if (isCurrent()) setTreeLoading(false);
      }
    },
    [kbId],
  );

  const loadObjects = useCallback(async () => {
    const requestedKbId = kbId;
    const seq = ++objectsSeqRef.current;
    const isCurrent = () =>
      seq === objectsSeqRef.current && kbIdRef.current === requestedKbId;
    try {
      const res = await listOntologyObjects(requestedKbId);
      if (!isCurrent()) return;
      setObjects(res?.items || []);
    } catch (e) {
      if (!isCurrent()) return;
      // 对象列表仅用于名称映射与下拉选项；失败时退回树上的名称
      setObjects([]);
      message.error(getErrorMessage(e, '加载对象列表失败'));
    }
  }, [kbId]);

  const loadRelations = useCallback(async () => {
    const requestedKbId = kbId;
    const seq = ++relationsSeqRef.current;
    const isCurrent = () =>
      seq === relationsSeqRef.current && kbIdRef.current === requestedKbId;
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listOntologyRelationDefs(requestedKbId, {
        keyword: appliedKeyword || undefined,
        object_code: selectedObjectCode || undefined,
        object_role: selectedObjectCode ? direction : undefined,
        enabled:
          statusFilter === 'enabled'
            ? true
            : statusFilter === 'disabled'
              ? false
              : undefined,
      });
      if (!isCurrent()) return;
      const items = res?.items || [];
      setRelations(items);
      setTotal(res?.total ?? items.length);
    } catch (e) {
      if (!isCurrent()) return;
      const msg = getErrorMessage(e, '加载关系定义失败');
      setLoadError(msg);
      message.error(msg);
      setRelations([]);
      setTotal(0);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [appliedKeyword, direction, kbId, selectedObjectCode, statusFilter]);

  useEffect(() => {
    loadTree(treeKeyword || undefined);
  }, [kbId, refreshKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    loadObjects();
  }, [loadObjects, refreshKey]);

  useEffect(() => {
    loadRelations();
  }, [loadRelations, refreshKey]);

  const objectOptions = useMemo(() => {
    const fromTree = collectObjectOptions(tree || []);
    const map = new Map<string, ObjectOption>();
    fromTree.forEach((o) => map.set(o.code, o));
    objects.forEach((o) => {
      const displayName = objectDisplayName({
        code: o.code,
        name: o.name,
        category: o.category || (o.is_builtin ? (o.code.toLowerCase() === 'skill' ? 'skill' : 'action') : 'entity'),
      });
      if (!map.has(o.code)) {
        map.set(o.code, {
          code: o.code,
          name: displayName,
          category: o.category || 'entity',
          is_builtin: !!o.is_builtin,
        });
      } else {
        const existing = map.get(o.code) as ObjectOption;
        map.set(o.code, { ...existing, name: displayName || existing.name });
      }
    });
    return Array.from(map.values());
  }, [objects, tree]);

  const nameMap = useMemo(() => buildObjectNameMap(objectOptions), [objectOptions]);
  const resolveName = useCallback(
    (code: string) => {
      if (nameMap[code]) return nameMap[code];
      const knownRelation =
        relations.find((r) => r.code === code) ||
        inverseOptions.find((r) => r.code === code);
      if (knownRelation?.name) return knownRelation.name;
      return code;
    },
    [inverseOptions, nameMap, relations],
  );

  const loadInverseOptions = useCallback(async () => {
    const requestedKbId = kbId;
    const seq = ++inverseSeqRef.current;
    const isCurrent = () =>
      seq === inverseSeqRef.current && kbIdRef.current === requestedKbId;
    try {
      const res = await listOntologyRelationDefs(requestedKbId);
      if (!isCurrent()) return;
      setInverseOptions(res?.items || []);
    } catch {
      // 逆关系字典失败时不影响主列表与名称回退。
    }
  }, [kbId]);

  useEffect(() => {
    loadInverseOptions();
  }, [loadInverseOptions, refreshKey]);

  const openCreateModal = () => {
    setRelationModal({ open: true, editing: null });
    loadInverseOptions();
  };

  const openEditModal = (record: OntologyRelationDefinition) => {
    setRelationModal({ open: true, editing: record });
    loadInverseOptions();
  };

  const showDisableWarnings = (res: any) => {
    if (!res?.warnings?.length) return;
    const names = res.warnings
      .flatMap((w: { constraint_names?: string[] }) => w.constraint_names || [])
      .filter(Boolean);
    if (names.length) {
      message.warning(`以下约束因目标关系停用而暂不生效：${names.join('、')}`);
    }
  };

  const submitRelation = async (payload: OntologyRelationSavePayload) => {
    setSubmitting(true);
    try {
      if (relationModal.editing) {
        const res = await updateOntologyRelationDef(kbId, relationModal.editing.code, payload);
        message.success('关系已更新');
        showDisableWarnings(res);
      } else {
        await createOntologyRelationDef(kbId, payload);
        message.success('关系已创建');
      }
      setRelationModal({ open: false, editing: null });
      loadRelations();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '保存关系失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const toggleEnabled = async (record: OntologyRelationDefinition, enabled: boolean) => {
    setTogglingCode(record.code);
    try {
      const res = await setOntologyRelationEnabled(kbId, record.code, enabled);
      message.success(enabled ? '关系已启用' : '关系已停用');
      showDisableWarnings(res);
      loadRelations();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '切换关系状态失败'));
    } finally {
      setTogglingCode(null);
    }
  };

  const openRelated = async (record: OntologyRelationDefinition) => {
    const requestedKbId = kbId;
    const seq = ++relatedSeqRef.current;
    const isCurrent = () =>
      seq === relatedSeqRef.current && kbIdRef.current === requestedKbId;
    setRelatedModal({
      open: true,
      code: record.code,
      name: record.name,
      loading: true,
      error: null,
      detail: null,
    });
    try {
      const detail = await getOntologyRelationDef(requestedKbId, record.code);
      if (!isCurrent()) return;
      setRelatedModal((prev) =>
        prev && prev.code === record.code
          ? { ...prev, loading: false, detail }
          : prev,
      );
    } catch (e) {
      if (!isCurrent()) return;
      const msg = getErrorMessage(e, '加载关联定义失败');
      message.error(msg);
      setRelatedModal((prev) =>
        prev && prev.code === record.code
          ? { ...prev, loading: false, error: msg }
          : prev,
      );
    }
  };

  const openDelete = async (record: OntologyRelationDefinition) => {
    const requestedKbId = kbId;
    const seq = ++deleteImpactSeqRef.current;
    const isCurrent = () =>
      seq === deleteImpactSeqRef.current && kbIdRef.current === requestedKbId;
    setDeleteTarget({
      code: record.code,
      name: record.name,
      impact: null,
      loading: true,
      error: null,
      deleting: false,
    });
    try {
      const impact = await getRelationDeleteImpact(requestedKbId, record.code);
      if (!isCurrent()) return;
      setDeleteTarget((prev) =>
        prev && prev.code === record.code ? { ...prev, impact, loading: false } : prev,
      );
    } catch (e) {
      if (!isCurrent()) return;
      const msg = getErrorMessage(e, '查询关联内容失败');
      message.error(msg);
      setDeleteTarget((prev) =>
        prev && prev.code === record.code ? { ...prev, loading: false, error: msg } : prev,
      );
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleteTarget((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      await deleteOntologyRelationDef(kbId, deleteTarget.code);
      message.success('关系及关联内容已删除');
      setDeleteTarget(null);
      loadRelations();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '删除关系失败'));
      setDeleteTarget((prev) => (prev ? { ...prev, deleting: false } : prev));
    }
  };

  const columns: ColumnsType<OntologyRelationDefinition> = [
    {
      title: '源对象',
      dataIndex: 'source_codes',
      key: 'source_codes',
      width: 110,
      render: (codes: string[]) =>
        codes?.length ? (
          <span className="ontology-def-endpoint-tags">
            {codes.map((code) => (
              <Tag key={code} color="blue">
                {resolveName(code)}
              </Tag>
            ))}
          </span>
        ) : (
          '—'
        ),
    },
    {
      title: '关系名称',
      key: 'name',
      width: 150,
      render: (_, record) => (
        <div>
          <strong>{record.name}</strong>
          <div className="ontology-def-attr-code">{record.code}</div>
        </div>
      ),
    },
    {
      title: '目标对象',
      dataIndex: 'target_codes',
      key: 'target_codes',
      width: 110,
      render: (codes: string[]) =>
        codes?.length ? (
          <span className="ontology-def-endpoint-tags">
            {codes.map((code) => (
              <Tag key={code} color="green">
                {resolveName(code)}
              </Tag>
            ))}
          </span>
        ) : (
          '—'
        ),
    },
    {
      title: '描述',
      dataIndex: 'description',
      key: 'description',
      width: 160,
      ellipsis: true,
      render: (value: string) => value || '—',
    },
    {
      title: '关系基数',
      dataIndex: 'cardinality',
      key: 'cardinality',
      width: 84,
      render: (value: string) => cardinalityLabel(value),
    },
    {
      title: '逆关系',
      dataIndex: 'inverse_code',
      key: 'inverse_code',
      width: 100,
      render: (value: string) => (value ? resolveName(value) : '—'),
    },
    {
      title: '关联定义',
      key: 'related',
      width: 130,
      render: (_, record) => {
        const axiomCount = record.related_axiom_count ?? 0;
        const constraintCount = record.related_constraint_count ?? 0;
        return (
          <Button type="link" size="small" onClick={() => openRelated(record)}>
            公理 {axiomCount} · 约束 {constraintCount}
          </Button>
        );
      },
    },
    {
      title: '状态',
      dataIndex: 'enabled',
      key: 'enabled',
      width: 76,
      render: (enabled: boolean, record) => (
        <Tooltip title={!canWrite ? '无写权限' : undefined}>
          <span>
            <Switch
              size="small"
              checked={enabled !== false}
              loading={togglingCode === record.code}
              disabled={!canWrite}
              onChange={(checked) => toggleEnabled(record, checked)}
            />
          </span>
        </Tooltip>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 136,
      render: (_, record) => (
        <Space size={2}>
          <Tooltip title={!canWrite ? '无写权限' : undefined}>
            <span>
              <Button
                type="link"
                size="small"
                icon={<EditOutlined />}
                disabled={!canWrite}
                onClick={() => openEditModal(record)}
              >
                编辑
              </Button>
            </span>
          </Tooltip>
          <Tooltip title={!canWrite ? '无写权限' : undefined}>
            <span>
              <Button
                type="link"
                size="small"
                danger
                icon={<DeleteOutlined />}
                disabled={!canWrite}
                onClick={() => openDelete(record)}
              >
                删除
              </Button>
            </span>
          </Tooltip>
        </Space>
      ),
    },
  ];

  return (
    <div className="ontology-def-layout">
      <DefinitionTreePanel
        tree={tree}
        loading={treeLoading}
        error={treeError}
        selectedCode={selectedObjectCode}
        keyword={treeKeyword}
        title="对象层级"
        onSelect={(code) => {
          setSelectedObjectCode(code);
          if (!code) setDirection('all');
        }}
        onSearch={(kw) => {
          setTreeKeyword(kw);
          loadTree(kw || undefined);
        }}
        onRefresh={() => {
          loadTree(treeKeyword || undefined);
          loadObjects();
          loadRelations();
        }}
      />

      <div className="ontology-def-main">
        <div className="ontology-def-toolbar">
          <Input.Search
            allowClear
            style={{ width: 240 }}
            placeholder="搜索关系名称 / 英文标识"
            value={keywordInput}
            onChange={(e) => {
              const value = e.target.value;
              setKeywordInput(value);
              if (!value) setAppliedKeyword('');
            }}
            onSearch={(value) => setAppliedKeyword(value.trim())}
          />
          <Tooltip title={!selectedObjectCode ? '请先在左侧选择对象' : undefined}>
            <span>
              <Select<RelationObjectRole>
                value={direction}
                style={{ width: 132 }}
                disabled={!selectedObjectCode}
                onChange={(value) => setDirection(value)}
                options={[
                  { value: 'all', label: '全部关联' },
                  { value: 'source', label: '作为源对象' },
                  { value: 'target', label: '作为目标对象' },
                ]}
              />
            </span>
          </Tooltip>
          <Select<StatusFilter>
            value={statusFilter}
            style={{ width: 120 }}
            onChange={(value) => setStatusFilter(value)}
            options={[
              { value: 'all', label: '全部状态' },
              { value: 'enabled', label: '启用' },
              { value: 'disabled', label: '停用' },
            ]}
          />
          <div className="ontology-def-toolbar-spacer" />
          <Button icon={<ReloadOutlined />} onClick={() => loadRelations()}>
            刷新
          </Button>
          <Tooltip title={!canWrite ? '无写权限' : undefined}>
            <span>
              <Button
                type="primary"
                icon={<PlusOutlined />}
                disabled={!canWrite}
                onClick={openCreateModal}
              >
                新增关系
              </Button>
            </span>
          </Tooltip>
        </div>

        {loadError ? (
          <Alert
            type="error"
            showIcon
            message="加载关系定义失败"
            description={loadError}
            action={
              <Button size="small" onClick={() => loadRelations()}>
                重试
              </Button>
            }
            style={{ marginBottom: 12 }}
          />
        ) : null}

        <Table<OntologyRelationDefinition>
          columns={columns}
          dataSource={relations}
          rowKey={(record) => record.code || record.id}
          loading={loading}
          pagination={false}
          size="middle"
          scroll={{ x: 1040 }}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="暂无关系定义，点击「新增关系」开始配置"
              />
            ),
          }}
        />
        <div className="ontology-def-footer-total">共 {total} 个关系</div>
      </div>

      <RelationFormModal
        open={relationModal.open}
        editing={relationModal.editing}
        objectOptions={objectOptions}
        inverseOptions={inverseOptions}
        submitting={submitting}
        onCancel={() => setRelationModal({ open: false, editing: null })}
        onSubmit={submitRelation}
      />

      <Modal
        open={relatedModal.open}
        title={`关联定义 · ${relatedModal.name || relatedModal.code}`}
        width={780}
        footer={null}
        onCancel={() =>
          setRelatedModal({ open: false, code: '', name: '', loading: false, error: null, detail: null })
        }
        destroyOnHidden
      >
        {relatedModal.loading ? (
          <div style={{ textAlign: 'center', padding: 32 }}>
            <Spin />
          </div>
        ) : relatedModal.error ? (
          <Alert type="error" showIcon message="加载关联定义失败" description={relatedModal.error} />
        ) : relatedModal.detail ? (
          <>
            <div className="ontology-def-modal-section">
              <div className="ontology-def-modal-section-title">
                关联公理（{relatedModal.detail.axioms?.length || 0}）
              </div>
              <AxiomList
                axioms={relatedModal.detail.axioms || []}
                resolveName={resolveName}
                compact
              />
            </div>
            <div className="ontology-def-modal-section">
              <div className="ontology-def-modal-section-title">
                关联约束（{relatedModal.detail.constraints?.length || 0}）
              </div>
              <ConstraintInlineList
                constraints={relatedModal.detail.constraints || []}
                resolveName={resolveName}
                compact
              />
            </div>
          </>
        ) : null}
      </Modal>

      <Modal
        open={!!deleteTarget}
        title={`删除关系「${deleteTarget?.name || ''}」`}
        width={720}
        onCancel={() => {
          if (!deleteTarget?.deleting) setDeleteTarget(null);
        }}
        footer={
          <Space>
            <Button disabled={!!deleteTarget?.deleting} onClick={() => setDeleteTarget(null)}>
              取消
            </Button>
            <Button
              danger
              type="primary"
              loading={!!deleteTarget?.deleting}
              disabled={!deleteTarget || deleteTarget.loading || !!deleteTarget.error}
              onClick={confirmDelete}
            >
              确认删除
            </Button>
          </Space>
        }
      >
        <ImpactDetail
          impact={deleteTarget?.impact || null}
          loading={deleteTarget?.loading}
          error={deleteTarget?.error}
        />
      </Modal>
    </div>
  );
};

export default RelationDefinitionPage;
