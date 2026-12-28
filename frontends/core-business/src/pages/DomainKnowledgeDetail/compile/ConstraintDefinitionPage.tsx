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
  createOntologyConstraintDef,
  deleteOntologyConstraintDef,
  listOntologyConstraintDefs,
  listOntologyObjects,
  listOntologyRelationDefs,
  updateOntologyConstraintDef,
} from '@/api/ontologyDefinitions';
import type {
  ConstraintTargetType,
  ConstraintType,
  OntologyConstraintDefinition,
  OntologyConstraintSavePayload,
  OntologyObjectDefinition,
  OntologyRelationDefinition,
} from '@/api/ontologyDefinitions';
import {
  CONSTRAINT_ALLOWED_TARGET_TYPES,
  CONSTRAINT_EXPRESSION_REQUIRED,
  CONSTRAINT_TARGET_COUNT_RULE,
  CONSTRAINT_TARGET_TYPE_OPTIONS,
  CONSTRAINT_TYPE_LABELS,
  CONSTRAINT_TYPE_OPTIONS,
  constraintTargetTypeLabel,
  constraintTypeLabel,
  normalizeConstraintTargetType,
  normalizeConstraintType,
  objectDisplayName,
} from './definitionsShared';

interface Props {
  kbId: string;
  canWrite?: boolean;
  refreshKey?: number;
  onChanged?: () => void;
}

interface ConstraintFormValues {
  name: string;
  target_type: ConstraintTargetType;
  targets: string[];
  constraint_type: ConstraintType;
  expression?: string;
  suggestion?: string;
  status: boolean;
}

interface ConstraintFormModalProps {
  open: boolean;
  editing: OntologyConstraintDefinition | null;
  objects: OntologyObjectDefinition[];
  relations: OntologyRelationDefinition[];
  optionsLoading: boolean;
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyConstraintSavePayload) => void;
}

const ConstraintFormModal: React.FC<ConstraintFormModalProps> = ({
  open,
  editing,
  objects,
  relations,
  optionsLoading,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<ConstraintFormValues>();
  const constraintType =
    (Form.useWatch('constraint_type', form) as ConstraintType | undefined) || 'required';
  const targetType =
    (Form.useWatch('target_type', form) as ConstraintTargetType | undefined) || 'attribute';

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        target_type: normalizeConstraintTargetType(editing.target_type),
        targets: editing.targets || [],
        constraint_type: normalizeConstraintType(editing.constraint_type),
        expression: editing.expression || '',
        suggestion: editing.suggestion || '',
        status: editing.status !== 'inactive',
      });
    } else {
      form.setFieldsValue({
        name: '',
        target_type: 'attribute',
        targets: [],
        constraint_type: 'required',
        expression: '',
        suggestion: '',
        status: true,
      });
    }
  }, [editing, form, open]);

  const objectTargetOptions = useMemo(
    () =>
      objects.map((o) => ({
        value: o.code,
        label: `${objectDisplayName(o)}（${o.code}）`,
      })),
    [objects],
  );

  const attributeTargetOptions = useMemo(() => {
    const out: { value: string; label: string }[] = [];
    objects.forEach((o) => {
      (o.attributes || []).forEach((attr) => {
        const value = `${o.code}.${attr.code}`;
        out.push({
          value,
          label: `${objectDisplayName(o)}.${attr.name}（${value}）`,
        });
      });
    });
    return out;
  }, [objects]);

  const relationTargetOptions = useMemo(
    () =>
      relations.map((r) => ({
        value: r.code,
        label: `${r.name}（${r.code}）${r.enabled === false ? ' · 已停用' : ''}`,
      })),
    [relations],
  );

  const allowedTargetTypes = CONSTRAINT_ALLOWED_TARGET_TYPES[constraintType] || [];
  const countRule = CONSTRAINT_TARGET_COUNT_RULE[constraintType] || 'any';
  const expressionRequired = !!CONSTRAINT_EXPRESSION_REQUIRED[constraintType];

  const handleChangeConstraintType = (next: ConstraintType) => {
    const allowed = CONSTRAINT_ALLOWED_TARGET_TYPES[next] || [];
    const currentTargetType = form.getFieldValue('target_type') as ConstraintTargetType;
    if (allowed.length && !allowed.includes(currentTargetType)) {
      form.setFieldsValue({ target_type: allowed[0], targets: [] });
    }
  };

  const handleOk = async () => {
    const values = await form.validateFields().catch(() => null);
    if (!values) return;
    const ctype = values.constraint_type;
    const ttype = values.target_type;
    const targets = (values.targets || []).map((t) => t.trim()).filter(Boolean);

    if (!CONSTRAINT_ALLOWED_TARGET_TYPES[ctype]?.includes(ttype)) {
      message.error(
        `${CONSTRAINT_TYPE_LABELS[ctype]} 约束只能作用于：${CONSTRAINT_ALLOWED_TARGET_TYPES[ctype]
          .map((t) => CONSTRAINT_TARGET_TYPE_OPTIONS.find((o) => o.value === t)?.label || t)
          .join(' / ')}`,
      );
      return;
    }
    const rule = CONSTRAINT_TARGET_COUNT_RULE[ctype];
    if (rule === 'one' && targets.length !== 1) {
      message.error('该约束类型需要且只能指定 1 个目标');
      return;
    }
    if (rule === 'multi' && targets.length < 2) {
      message.error('该约束类型至少需要指定 2 个目标');
      return;
    }
    if (rule === 'any' && targets.length < 1) {
      message.error('请至少指定 1 个目标');
      return;
    }
    const expression = (values.expression || '').trim();
    if (CONSTRAINT_EXPRESSION_REQUIRED[ctype] && !expression) {
      message.error('该约束类型必须填写表达式');
      return;
    }

    onSubmit({
      name: values.name.trim(),
      target_type: ttype,
      targets,
      constraint_type: ctype,
      expression,
      suggestion: (values.suggestion || '').trim(),
      status: values.status ? 'active' : 'inactive',
    });
  };

  const renderTargetInput = () => {
    if (targetType === 'object') {
      return (
        <Select
          mode="multiple"
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="选择对象（可多选）"
          options={objectTargetOptions}
          loading={optionsLoading}
        />
      );
    }
    if (targetType === 'relation') {
      return (
        <Select
          mode="multiple"
          allowClear
          showSearch
          optionFilterProp="label"
          placeholder="选择关系（可多选）"
          options={relationTargetOptions}
          loading={optionsLoading}
        />
      );
    }
    return (
      <Select
        mode="tags"
        allowClear
        showSearch
        optionFilterProp="label"
        placeholder="选择或输入 对象.属性，如 Equipment.rated_power"
        options={attributeTargetOptions}
        loading={optionsLoading}
        tokenSeparators={[',', '，', ' ']}
      />
    );
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑约束' : '新增约束'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={620}
    >
      <Form
        form={form}
        layout="vertical"
        onValuesChange={(changed) => {
          // 切换目标类型后旧目标不属于新类型，立即清空，避免串类型提交。
          if (Object.prototype.hasOwnProperty.call(changed, 'target_type')) {
            form.setFieldsValue({ targets: [] });
          }
        }}
      >
        <Form.Item
          label="约束名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入约束名称' }]}
        >
          <Input maxLength={128} placeholder="如 额定功率取值范围" />
        </Form.Item>
        <Form.Item
          label="目标类型"
          name="target_type"
          rules={[{ required: true, message: '请选择目标类型' }]}
        >
          <Select
            options={
              allowedTargetTypes.length
                ? CONSTRAINT_TARGET_TYPE_OPTIONS.filter((o) =>
                    allowedTargetTypes.includes(o.value),
                  )
                : CONSTRAINT_TARGET_TYPE_OPTIONS
            }
          />
        </Form.Item>
        <Form.Item
          label="目标"
          name="targets"
          rules={[{ required: true, message: '请指定约束目标' }]}
          extra={
            <span className="ontology-def-inline-muted">
              {CONSTRAINT_TYPE_LABELS[constraintType]} 约束的允许目标类型：
              {(allowedTargetTypes || []).map(constraintTargetTypeLabel).join(' / ') || '—'}；目标数量：
              {countRule === 'one' ? '恰好 1 个' : countRule === 'multi' ? '至少 2 个' : '至少 1 个'}
            </span>
          }
        >
          {renderTargetInput()}
        </Form.Item>
        <Form.Item
          label="约束类型"
          name="constraint_type"
          rules={[{ required: true, message: '请选择约束类型' }]}
        >
          <Select
            options={CONSTRAINT_TYPE_OPTIONS}
            onChange={(value) => handleChangeConstraintType(value as ConstraintType)}
          />
        </Form.Item>
        <Form.Item
          label="表达式"
          name="expression"
          rules={[
            {
              validator: (_, value: string) => {
                if (expressionRequired && !(value || '').trim()) {
                  return Promise.reject(new Error('该约束类型必须填写表达式'));
                }
                return Promise.resolve();
              },
            },
          ]}
          extra={
            expressionRequired
              ? '该约束类型表达式必填，如 0 <= value <= 100'
              : '选填；留空时由服务端按目标生成默认表达式'
          }
        >
          <Input.TextArea
            rows={2}
            maxLength={500}
            placeholder="描述约束的判定条件，如 0 <= value <= 100"
          />
        </Form.Item>
        <Form.Item label="建议" name="suggestion">
          <Input.TextArea
            rows={2}
            maxLength={500}
            placeholder="给抽取 / 人工核对 / NL2SQL 的提示"
          />
        </Form.Item>
        <Form.Item
          label="状态"
          name="status"
          valuePropName="checked"
          extra="开启即启用，关闭即停用；停用后不参与投影与继承"
        >
          <Switch checkedChildren="启用" unCheckedChildren="停用" />
        </Form.Item>
      </Form>
      <Alert
        type="info"
        showIcon
        message="约束继承规则"
        description="必填 / 值域要求 / 枚举 / 自定义（对象或属性）按类继承；唯一、多目标约束不继承；基数限制由关系端点扩展生效。"
      />
    </Modal>
  );
};

const ConstraintDefinitionPage: React.FC<Props> = ({
  kbId,
  canWrite = false,
  refreshKey = 0,
  onChanged,
}) => {
  const [items, setItems] = useState<OntologyConstraintDefinition[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [keywordInput, setKeywordInput] = useState('');
  const [appliedKeyword, setAppliedKeyword] = useState('');
  const [typeFilter, setTypeFilter] = useState<ConstraintType | ''>('');

  const [objects, setObjects] = useState<OntologyObjectDefinition[]>([]);
  const [relations, setRelations] = useState<OntologyRelationDefinition[]>([]);
  const [optionsLoading, setOptionsLoading] = useState(false);

  const [modalState, setModalState] = useState<{
    open: boolean;
    editing: OntologyConstraintDefinition | null;
  }>({ open: false, editing: null });
  const [submitting, setSubmitting] = useState(false);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<{
    record: OntologyConstraintDefinition;
    deleting: boolean;
  } | null>(null);

  // 旧响应丢弃：切库或快速切换关键词/约束类型时，只认最新一次请求的结果。
  const kbIdRef = useRef(kbId);
  kbIdRef.current = kbId;
  const constraintsSeqRef = useRef(0);
  const optionsSeqRef = useRef(0);

  const loadConstraints = useCallback(async () => {
    const requestedKbId = kbId;
    const seq = ++constraintsSeqRef.current;
    const isCurrent = () =>
      seq === constraintsSeqRef.current && kbIdRef.current === requestedKbId;
    setLoading(true);
    setLoadError(null);
    try {
      const res = await listOntologyConstraintDefs(requestedKbId, {
        keyword: appliedKeyword || undefined,
        constraint_type: typeFilter || undefined,
      });
      if (!isCurrent()) return;
      const list = res?.items || [];
      setItems(list);
      setTotal(res?.total ?? list.length);
    } catch (e) {
      if (!isCurrent()) return;
      const msg = getErrorMessage(e, '加载约束定义失败');
      setLoadError(msg);
      message.error(msg);
      setItems([]);
      setTotal(0);
    } finally {
      if (isCurrent()) setLoading(false);
    }
  }, [appliedKeyword, kbId, typeFilter]);

  const loadTargetOptions = useCallback(async () => {
    const requestedKbId = kbId;
    const seq = ++optionsSeqRef.current;
    const isCurrent = () =>
      seq === optionsSeqRef.current && kbIdRef.current === requestedKbId;
    setOptionsLoading(true);
    try {
      const [objResult, relResult] = await Promise.allSettled([
        listOntologyObjects(requestedKbId),
        listOntologyRelationDefs(requestedKbId),
      ]);
      if (!isCurrent()) return;
      if (objResult.status === 'fulfilled') {
        setObjects(objResult.value?.items || []);
      } else {
        setObjects([]);
        message.error(getErrorMessage(objResult.reason, '加载对象选项失败'));
      }
      if (relResult.status === 'fulfilled') {
        setRelations(relResult.value?.items || []);
      } else {
        setRelations([]);
        message.error(getErrorMessage(relResult.reason, '加载关系选项失败'));
      }
    } finally {
      if (isCurrent()) setOptionsLoading(false);
    }
  }, [kbId]);

  useEffect(() => {
    loadConstraints();
  }, [loadConstraints, refreshKey]);

  useEffect(() => {
    loadTargetOptions();
  }, [loadTargetOptions, refreshKey]);

  const openCreateModal = () => {
    setModalState({ open: true, editing: null });
    loadTargetOptions();
  };

  const openEditModal = (record: OntologyConstraintDefinition) => {
    setModalState({ open: true, editing: record });
    loadTargetOptions();
  };

  const submitConstraint = async (payload: OntologyConstraintSavePayload) => {
    setSubmitting(true);
    try {
      if (modalState.editing) {
        await updateOntologyConstraintDef(kbId, modalState.editing.id, payload);
        message.success('约束已更新');
      } else {
        await createOntologyConstraintDef(kbId, payload);
        message.success('约束已创建');
      }
      setModalState({ open: false, editing: null });
      loadConstraints();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '保存约束失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const toggleStatus = async (record: OntologyConstraintDefinition, active: boolean) => {
    setTogglingId(record.id);
    try {
      await updateOntologyConstraintDef(kbId, record.id, {
        status: active ? 'active' : 'inactive',
      });
      message.success(active ? '约束已启用' : '约束已停用');
      loadConstraints();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '切换约束状态失败'));
    } finally {
      setTogglingId(null);
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleteTarget((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      await deleteOntologyConstraintDef(kbId, deleteTarget.record.id);
      message.success('约束已删除');
      setDeleteTarget(null);
      loadConstraints();
      onChanged?.();
    } catch (e) {
      message.error(getErrorMessage(e, '删除约束失败'));
      setDeleteTarget((prev) => (prev ? { ...prev, deleting: false } : prev));
    }
  };

  const columns: ColumnsType<OntologyConstraintDefinition> = [
    {
      title: '约束名称',
      dataIndex: 'name',
      key: 'name',
      width: 200,
      render: (value: string, record) => (
        <div>
          <strong>{value}</strong>
          {record.suggestion ? (
            <Tooltip title={record.suggestion}>
              <div className="ontology-def-attr-code" style={{ cursor: 'help' }}>
                查看建议
              </div>
            </Tooltip>
          ) : null}
        </div>
      ),
    },
    {
      title: '目标类型',
      dataIndex: 'target_type',
      key: 'target_type',
      width: 92,
      render: (value: string) => <Tag color="blue">{constraintTargetTypeLabel(value)}</Tag>,
    },
    {
      title: '目标对象',
      dataIndex: 'targets',
      key: 'targets',
      width: 200,
      render: (targets: string[]) =>
        targets?.length ? (
          <span className="ontology-def-endpoint-tags">
            {targets.map((target) => (
              <Tag key={target} color="geekblue">
                {target}
              </Tag>
            ))}
          </span>
        ) : (
          '—'
        ),
    },
    {
      title: '约束类型',
      dataIndex: 'constraint_type',
      key: 'constraint_type',
      width: 130,
      render: (value: string) => (
        <Tag color="geekblue">{constraintTypeLabel(value)}</Tag>
      ),
    },
    {
      title: '表达式',
      dataIndex: 'expression',
      key: 'expression',
      render: (value: string) =>
        value ? (
          <Tooltip title={value}>
            <span
              style={{
                fontFamily: 'ui-monospace, SFMono-Regular, Menlo, monospace',
                fontSize: 12,
              }}
            >
              {value}
            </span>
          </Tooltip>
        ) : (
          '—'
        ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      width: 88,
      render: (value: string, record) => (
        <Tooltip title={!canWrite ? '无写权限' : undefined}>
          <span>
            <Switch
              size="small"
              checked={value !== 'inactive'}
              loading={togglingId === record.id}
              disabled={!canWrite}
              onChange={(checked) => toggleStatus(record, checked)}
            />
          </span>
        </Tooltip>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 150,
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
                onClick={() => setDeleteTarget({ record, deleting: false })}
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
    <div className="ontology-def-layout ontology-def-layout--single">
      <div className="ontology-def-toolbar">
        <Input.Search
          allowClear
          style={{ width: 260 }}
          placeholder="搜索约束名称 / 对象 / 属性"
          value={keywordInput}
          onChange={(e) => {
            const value = e.target.value;
            setKeywordInput(value);
            if (!value) setAppliedKeyword('');
          }}
          onSearch={(value) => setAppliedKeyword(value.trim())}
        />
        <Select<ConstraintType | ''>
          allowClear
          style={{ width: 160 }}
          placeholder="全部约束类型"
          value={typeFilter || undefined}
          onChange={(value) => setTypeFilter((value as ConstraintType) || '')}
          options={CONSTRAINT_TYPE_OPTIONS}
        />
        <div className="ontology-def-toolbar-spacer" />
        <Button icon={<ReloadOutlined />} onClick={() => loadConstraints()}>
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
              新增约束
            </Button>
          </span>
        </Tooltip>
      </div>

      {loadError ? (
        <Alert
          type="error"
          showIcon
          message="加载约束定义失败"
          description={loadError}
          action={
            <Button size="small" onClick={() => loadConstraints()}>
              重试
            </Button>
          }
          style={{ marginBottom: 12 }}
        />
      ) : null}

      <Table<OntologyConstraintDefinition>
        columns={columns}
        dataSource={items}
        rowKey={(record) => record.id || `${record.name}-${record.expression || ''}`}
        loading={loading}
        pagination={false}
        size="middle"
        scroll={{ x: 1000 }}
        locale={{
          emptyText: (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={
                appliedKeyword || typeFilter
                  ? '未找到匹配的约束'
                  : '暂无约束定义，点击「新增约束」开始配置'
              }
            />
          ),
        }}
      />
      <div className="ontology-def-footer-total">共 {total} 个约束</div>

      <ConstraintFormModal
        open={modalState.open}
        editing={modalState.editing}
        objects={objects}
        relations={relations}
        optionsLoading={optionsLoading}
        submitting={submitting}
        onCancel={() => setModalState({ open: false, editing: null })}
        onSubmit={submitConstraint}
      />

      <Modal
        open={!!deleteTarget}
        title={`删除约束「${deleteTarget?.record.name || ''}」`}
        onCancel={() => {
          if (!deleteTarget?.deleting) setDeleteTarget(null);
        }}
        footer={
          <Space>
            <Button
              disabled={!!deleteTarget?.deleting}
              onClick={() => setDeleteTarget(null)}
            >
              取消
            </Button>
            <Button
              danger
              type="primary"
              loading={!!deleteTarget?.deleting}
              onClick={confirmDelete}
            >
              确认删除
            </Button>
          </Space>
        }
      >
        <div>
          确认删除约束「<strong>{deleteTarget?.record.name}</strong>」？
          {deleteTarget?.record.targets?.length
            ? `目标：${deleteTarget.record.targets.join('、')}。`
            : ''}
          删除后不可恢复。
        </div>
      </Modal>
    </div>
  );
};

export default ConstraintDefinitionPage;
