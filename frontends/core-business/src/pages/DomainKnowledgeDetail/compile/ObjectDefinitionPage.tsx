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
  Typography,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  DeleteOutlined,
  EditOutlined,
  PlusOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import {
  createOntologyAttribute,
  createOntologyObject,
  deleteOntologyAttribute,
  deleteOntologyObject,
  getAttributeDeleteImpact,
  getDefinitionTree,
  getObjectDeleteImpact,
  getOntologyObjectDetail,
  listOntologyObjects,
  updateOntologyAttribute,
  updateOntologyObject,
} from '@/api/ontologyDefinitions';
import type {
  AttributeDataType,
  DefinitionTreeGroup,
  DeleteImpactResponse,
  OntologyAttributeDefinition,
  OntologyAttributeSavePayload,
  OntologyObjectDefinition,
  OntologyObjectDetail,
  OntologyObjectSavePayload,
  OntologyRelationDefinition,
} from '@/api/ontologyDefinitions';
import {
  AxiomList,
  ConstraintInlineList,
  DefinitionTreePanel,
  ImpactDetail,
  buildObjectNameMap,
  collectObjectOptions,
  dataTypeLabel,
  type ObjectOption,
} from './definitionsShared';

interface Props {
  kbId: string;
  canWrite?: boolean;
  /** 外部（YAML 导入 / 模板绑定）触发的刷新序号 */
  refreshKey?: number;
  /** 任何定义变更后通知外层刷新编译结果新鲜度 */
  onChanged?: () => void;
}

interface AttrRow extends OntologyAttributeDefinition {
  _source: 'self' | 'inherited';
  _depth: number;
  _key: string;
}

function firstTreeCode(groups: DefinitionTreeGroup[]): string | null {
  for (const group of groups) {
    if (group.kind === 'business_tree') {
      if (group.nodes?.length) return group.nodes[0].code;
    } else if (group.key === 'skill' && group.object?.code) {
      return group.object.code;
    }
  }
  for (const group of groups) {
    if (group.kind === 'builtin_object' && group.object?.code) return group.object.code;
  }
  return null;
}

/** 按 parent_attributes 计算缩进深度并在同一来源内做父子相邻排序。 */
function orderAttributes(
  own: OntologyAttributeDefinition[],
  inherited: OntologyAttributeDefinition[],
): AttrRow[] {
  const all = [...own, ...inherited];
  const codeToAttr = new Map<string, OntologyAttributeDefinition>();
  all.forEach((attr) => {
    if (!codeToAttr.has(attr.code)) codeToAttr.set(attr.code, attr);
  });

  const parentCodeOf = (attr: OntologyAttributeDefinition): string | null => {
    const refs = attr.parent_attributes || [];
    for (const raw of refs) {
      const code = raw.includes('.') ? raw.slice(raw.lastIndexOf('.') + 1) : raw;
      if (code !== attr.code && codeToAttr.has(code)) return code;
    }
    return null;
  };

  const depthCache = new Map<string, number>();
  const depthOf = (attr: OntologyAttributeDefinition, seen: Set<string>): number => {
    if (depthCache.has(attr.code)) return depthCache.get(attr.code) as number;
    const parentCode = parentCodeOf(attr);
    if (!parentCode || seen.has(attr.code)) {
      depthCache.set(attr.code, 0);
      return 0;
    }
    seen.add(attr.code);
    const parent = codeToAttr.get(parentCode);
    const depth = parent ? 1 + depthOf(parent, seen) : 0;
    depthCache.set(attr.code, depth);
    return depth;
  };

  const orderSource = (
    list: OntologyAttributeDefinition[],
    source: 'self' | 'inherited',
  ): AttrRow[] => {
    const sourceCodes = new Set(list.map((a) => a.code));
    const children = new Map<string, OntologyAttributeDefinition[]>();
    const roots: OntologyAttributeDefinition[] = [];
    list.forEach((attr) => {
      const parentCode = parentCodeOf(attr);
      if (parentCode && sourceCodes.has(parentCode)) {
        const arr = children.get(parentCode) || [];
        arr.push(attr);
        children.set(parentCode, arr);
      } else {
        roots.push(attr);
      }
    });
    const rows: AttrRow[] = [];
    const visited = new Set<string>();
    const dfs = (attr: OntologyAttributeDefinition) => {
      if (visited.has(attr.code)) return;
      visited.add(attr.code);
      rows.push({
        ...attr,
        _source: source,
        _depth: depthOf(attr, new Set()),
        _key: `${source}-${attr.code}`,
      });
      (children.get(attr.code) || []).forEach(dfs);
    };
    roots.forEach(dfs);
    list.forEach((attr) => {
      if (!visited.has(attr.code)) dfs(attr);
    });
    return rows;
  };

  return [...orderSource(own, 'self'), ...orderSource(inherited, 'inherited')];
}

// ─── 关系图 ────────────────────────────────────────────────────

interface RelationGraphProps {
  objectCode: string;
  objectName: string;
  relations: OntologyRelationDefinition[];
  resolveName: (code: string) => string;
  onSelectObject: (code: string) => void;
}

const RelationGraph: React.FC<RelationGraphProps> = ({
  objectCode,
  objectName,
  relations,
  resolveName,
  onSelectObject,
}) => {
  const neighbors = useMemo(() => {
    const set = new Set<string>();
    relations.forEach((rel) => {
      [...(rel.source_codes || []), ...(rel.target_codes || [])].forEach((code) => {
        if (code && code !== objectCode) set.add(code);
      });
    });
    return Array.from(set);
  }, [objectCode, relations]);

  const shownNeighbors = neighbors.slice(0, 8);
  const cx = 300;
  const cy = 115;
  const rx = 200;
  const ry = 78;

  const positions = shownNeighbors.map((code, index) => {
    if (shownNeighbors.length === 1) {
      return { code, x: cx + rx, y: cy };
    }
    const angle = -Math.PI / 2 + (index * 2 * Math.PI) / shownNeighbors.length;
    return {
      code,
      x: cx + rx * Math.cos(angle),
      y: cy + ry * Math.sin(angle),
    };
  });

  const truncated = (text: string, max: number) =>
    text.length > max ? `${text.slice(0, max)}…` : text;

  if (!relations.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无关联关系" />;
  }

  return (
    <div>
      <svg className="ontology-def-graph" viewBox="0 0 600 230" preserveAspectRatio="xMidYMid meet">
        {positions.map((pos) => {
          const relNames = relations
            .filter(
              (rel) =>
                (rel.source_codes || []).includes(pos.code) ||
                (rel.target_codes || []).includes(pos.code),
            )
            .map((rel) => rel.name || rel.code)
            .join(' / ');
          const midX = (cx + pos.x) / 2;
          const midY = (cy + pos.y) / 2;
          return (
            <g key={pos.code}>
              <line
                className="ontology-def-graph-edge"
                x1={cx}
                y1={cy}
                x2={pos.x}
                y2={pos.y}
              />
              <text
                className="ontology-def-graph-edge-label"
                x={midX}
                y={midY - 5}
                textAnchor="middle"
              >
                {truncated(relNames, 16)}
              </text>
            </g>
          );
        })}
        {positions.length === 0 ? (
          <>
            <path
              className="ontology-def-graph-edge"
              d={`M ${cx - 20} ${cy - 42} C ${cx - 70} ${cy - 95}, ${cx + 70} ${cy - 95}, ${cx + 20} ${cy - 42}`}
              fill="none"
            />
            <text className="ontology-def-graph-edge-label" x={cx} y={cy - 78} textAnchor="middle">
              {truncated(relations.map((r) => r.name || r.code).join(' / '), 24)}
            </text>
          </>
        ) : null}
        <circle className="ontology-def-graph-node-center" cx={cx} cy={cy} r={42} />
        <text className="ontology-def-graph-node-text-center" x={cx} y={cy}>
          {truncated(objectName || objectCode, 8)}
        </text>
        {positions.map((pos) => {
          const label = resolveName(pos.code);
          return (
            <g key={`node-${pos.code}`} onClick={() => onSelectObject(pos.code)}>
              <title>{`${label}（${pos.code}）`}</title>
              <circle className="ontology-def-graph-node-neighbor" cx={pos.x} cy={pos.y} r={30} />
              <text className="ontology-def-graph-node-text" x={pos.x} y={pos.y}>
                {truncated(label, 7)}
              </text>
            </g>
          );
        })}
      </svg>
      {neighbors.length > shownNeighbors.length ? (
        <div className="ontology-def-inline-muted">
          图中仅展示前 {shownNeighbors.length} 个关联对象，共 {neighbors.length} 个；其余请查看全部关系。
        </div>
      ) : null}
    </div>
  );
};

// ─── 对象新增 / 编辑弹窗 ───────────────────────────────────────

interface ObjectFormValues {
  name: string;
  code: string;
  description?: string;
  aliases?: string[];
  parent_codes?: string[];
  requirement?: string;
}

interface ObjectFormModalProps {
  open: boolean;
  editing: OntologyObjectDefinition | null;
  objectOptions: ObjectOption[];
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyObjectSavePayload) => void;
}

const ObjectFormModal: React.FC<ObjectFormModalProps> = ({
  open,
  editing,
  objectOptions,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<ObjectFormValues>();

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        code: editing.code,
        description: editing.description || '',
        aliases: editing.aliases || [],
        parent_codes: editing.parent_codes || [],
        requirement: editing.requirement || '',
      });
    } else {
      form.setFieldsValue({
        name: '',
        code: '',
        description: '',
        aliases: [],
        parent_codes: [],
        requirement: '',
      });
    }
  }, [editing, form, open]);

  const parentOptions = useMemo(
    () =>
      objectOptions
        .filter(
          (o) =>
            o.category === 'entity' &&
            !o.is_builtin &&
            (!editing || o.code !== editing.code),
        )
        .map((o) => ({ value: o.code, label: `${o.name}（${o.code}）` })),
    [editing, objectOptions],
  );

  const handleOk = async () => {
    const values = await form.validateFields();
    const payload: OntologyObjectSavePayload = {
      name: values.name.trim(),
      description: (values.description || '').trim(),
      aliases: (values.aliases || []).map((item) => item.trim()).filter(Boolean),
      parent_codes: values.parent_codes || [],
      requirement: (values.requirement || '').trim(),
    };
    if (!editing) {
      payload.code = values.code.trim();
    }
    onSubmit(payload);
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑对象' : '新增对象'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={560}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          label="对象名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入对象名称' }]}
        >
          <Input maxLength={128} placeholder="如 设备" />
        </Form.Item>
        <Form.Item
          label="英文标识（编码）"
          name="code"
          extra={editing ? '编码创建后不可修改' : '创建后不可修改，建议使用英文驼峰或下划线'}
          rules={[
            { required: true, whitespace: true, message: '请输入对象编码' },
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
          <Input maxLength={128} disabled={!!editing} placeholder="如 Equipment" />
        </Form.Item>
        <Form.Item label="描述" name="description">
          <Input.TextArea rows={2} maxLength={500} showCount placeholder="简要说明对象的业务含义" />
        </Form.Item>
        <Form.Item
          label="别名（选填）"
          name="aliases"
          extra="用于检索、规则与类型判断识别该对象的其他叫法；输入后回车添加多个"
        >
          <Select
            mode="tags"
            tokenSeparators={[',', '，']}
            placeholder="如 设备 / 装置 / Equipment"
          />
        </Form.Item>
        <Form.Item label="父类（多选）" name="parent_codes" extra="仅可选择业务实体；父类与子类不能成环">
          <Select
            mode="multiple"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择父类（可多选）"
            options={parentOptions}
          />
        </Form.Item>
        <Form.Item label="更多要求" name="requirement">
          <Input.TextArea rows={3} maxLength={1000} showCount placeholder="补充抽取要求或校验规则" />
        </Form.Item>
      </Form>
    </Modal>
  );
};

// ─── 属性新增 / 编辑弹窗 ───────────────────────────────────────

interface AttributeFormValues {
  name: string;
  code: string;
  description?: string;
  data_type: AttributeDataType;
  required?: boolean;
  parent_attributes?: string[];
  enum_values?: string[];
}

interface AttributeFormModalProps {
  open: boolean;
  editing: OntologyAttributeDefinition | null;
  parentOptions: { value: string; label: string }[];
  submitting: boolean;
  onCancel: () => void;
  onSubmit: (payload: OntologyAttributeSavePayload) => void;
}

const AttributeFormModal: React.FC<AttributeFormModalProps> = ({
  open,
  editing,
  parentOptions,
  submitting,
  onCancel,
  onSubmit,
}) => {
  const [form] = Form.useForm<AttributeFormValues>();
  const dataType = Form.useWatch('data_type', form) as AttributeDataType | undefined;

  useEffect(() => {
    if (!open) return;
    if (editing) {
      form.setFieldsValue({
        name: editing.name,
        code: editing.code,
        description: editing.description || '',
        data_type: editing.data_type,
        required: !!editing.required,
        parent_attributes: editing.parent_attributes || [],
        enum_values: editing.enum_values || [],
      });
    } else {
      form.setFieldsValue({
        name: '',
        code: '',
        description: '',
        data_type: 'string',
        required: false,
        parent_attributes: [],
        enum_values: [],
      });
    }
  }, [editing, form, open]);

  const handleOk = async () => {
    const values = await form.validateFields();
    const isEnum = values.data_type === 'enum';
    const payload: OntologyAttributeSavePayload = {
      name: values.name.trim(),
      description: (values.description || '').trim(),
      data_type: values.data_type,
      required: !!values.required,
      parent_attributes: values.parent_attributes || [],
      enum_values: isEnum ? values.enum_values || [] : [],
    };
    if (!editing) payload.code = values.code.trim();
    onSubmit(payload);
  };

  return (
    <Modal
      open={open}
      title={editing ? '编辑属性' : '新增属性'}
      onCancel={onCancel}
      onOk={handleOk}
      okText={editing ? '保存' : '创建'}
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={540}
    >
      <Form form={form} layout="vertical">
        <Form.Item
          label="属性名称"
          name="name"
          rules={[{ required: true, whitespace: true, message: '请输入属性名称' }]}
        >
          <Input maxLength={128} placeholder="如 额定功率" />
        </Form.Item>
        <Form.Item
          label="属性编码"
          name="code"
          extra={editing ? '编码创建后不可修改' : '创建后不可修改，对象内唯一'}
          rules={[
            { required: true, whitespace: true, message: '请输入属性编码' },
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
          <Input maxLength={128} disabled={!!editing} placeholder="如 rated_power" />
        </Form.Item>
        <Form.Item label="描述" name="description">
          <Input.TextArea rows={2} maxLength={500} placeholder="属性含义 / 取值说明" />
        </Form.Item>
        <Form.Item
          label="数据类型"
          name="data_type"
          rules={[{ required: true, message: '请选择数据类型' }]}
        >
          <Select
            options={[
              { value: 'string', label: '字符串' },
              { value: 'text', label: '文本' },
              { value: 'number', label: '数值' },
              { value: 'date', label: '日期' },
              { value: 'enum', label: '枚举' },
              { value: 'boolean', label: '布尔' },
            ]}
          />
        </Form.Item>
        {dataType === 'enum' ? (
          <Form.Item
            label="枚举值"
            name="enum_values"
            extra="输入后回车添加多个枚举值"
            rules={[{ required: true, message: '请至少添加一个枚举值' }]}
          >
            <Select mode="tags" tokenSeparators={[',', '，']} placeholder="如 operation / decision" />
          </Form.Item>
        ) : null}
        <Form.Item label="父属性（多选）" name="parent_attributes" extra="可跨对象选择；同类型或字符串/文本之间可继承">
          <Select
            mode="multiple"
            allowClear
            showSearch
            optionFilterProp="label"
            placeholder="选择父属性（选填）"
            options={parentOptions}
          />
        </Form.Item>
        <Form.Item label="是否必填" name="required" valuePropName="checked">
          <Switch />
        </Form.Item>
      </Form>
    </Modal>
  );
};

// ─── 主页面 ────────────────────────────────────────────────────

const ObjectDefinitionPage: React.FC<Props> = ({
  kbId,
  canWrite = false,
  refreshKey = 0,
  onChanged,
}) => {
  const [tree, setTree] = useState<DefinitionTreeGroup[] | null>(null);
  const [treeLoading, setTreeLoading] = useState(false);
  const [treeError, setTreeError] = useState<string | null>(null);
  const [treeKeyword, setTreeKeyword] = useState('');

  const [objects, setObjects] = useState<OntologyObjectDefinition[]>([]);

  const [selectedCode, setSelectedCode] = useState<string | null>(null);
  const [detail, setDetail] = useState<OntologyObjectDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [detailRefreshKey, setDetailRefreshKey] = useState(0);

  const [objectModal, setObjectModal] = useState<{
    open: boolean;
    editing: OntologyObjectDefinition | null;
  }>({ open: false, editing: null });
  const [attributeModal, setAttributeModal] = useState<{
    open: boolean;
    editing: OntologyAttributeDefinition | null;
  }>({ open: false, editing: null });
  const [submitting, setSubmitting] = useState(false);

  const [deleteTarget, setDeleteTarget] = useState<{
    type: 'object' | 'attribute';
    code: string;
    attributeCode?: string;
    name: string;
    impact: DeleteImpactResponse | null;
    loading: boolean;
    error: string | null;
    deleting: boolean;
  } | null>(null);

  const [allRelationsModalOpen, setAllRelationsModalOpen] = useState(false);
  const [allAxiomsModalOpen, setAllAxiomsModalOpen] = useState(false);
  const [allConstraintsModalOpen, setAllConstraintsModalOpen] = useState(false);

  const initializedRef = useRef(false);

  const loadTree = useCallback(
    async (keyword?: string) => {
      setTreeLoading(true);
      setTreeError(null);
      try {
        const res = await getDefinitionTree(kbId, keyword);
        setTree(res?.groups || []);
      } catch (e: any) {
        const msg = e?.message || '加载对象层级失败';
        setTreeError(msg);
        message.error(msg);
      } finally {
        setTreeLoading(false);
      }
    },
    [kbId],
  );

  const loadObjects = useCallback(async () => {
    try {
      const res = await listOntologyObjects(kbId);
      setObjects(res?.items || []);
    } catch (e: any) {
      message.error(e?.message || '加载对象列表失败');
    }
  }, [kbId]);

  useEffect(() => {
    loadTree(treeKeyword || undefined);
  }, [kbId, refreshKey]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    loadObjects();
  }, [loadObjects, refreshKey]);

  // 首次拿到树后默认选中第一个对象
  useEffect(() => {
    if (initializedRef.current) return;
    if (!tree) return;
    initializedRef.current = true;
    if (!selectedCode) {
      const first = firstTreeCode(tree);
      if (first) {
        setSelectedCode(first);
      }
    }
  }, [selectedCode, tree]);

  useEffect(() => {
    if (!selectedCode) {
      setDetail(null);
      return;
    }
    let cancelled = false;
    setDetailLoading(true);
    setDetailError(null);
    // 切换对象时先清掉旧对象详情，避免加载期间展示上一个对象的数据
    setDetail((prev) => (prev && prev.object?.code === selectedCode ? prev : null));
    getOntologyObjectDetail(kbId, selectedCode)
      .then((res) => {
        if (!cancelled) setDetail(res);
      })
      .catch((e: any) => {
        if (!cancelled) {
          const msg = e?.message || '加载对象详情失败';
          setDetail(null);
          setDetailError(msg);
          message.error(msg);
        }
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [kbId, selectedCode, detailRefreshKey, refreshKey]);

  const objectOptions = useMemo(() => {
    const fromTree = collectObjectOptions(tree || []);
    const map = new Map<string, ObjectOption>();
    fromTree.forEach((o) => map.set(o.code, o));
    objects.forEach((o) => {
      if (!map.has(o.code)) {
        map.set(o.code, {
          code: o.code,
          name: o.name,
          category: o.category || 'entity',
          is_builtin: !!o.is_builtin,
          parent_codes: o.parent_codes || [],
        });
      } else {
        const existing = map.get(o.code) as ObjectOption;
        map.set(o.code, {
          ...existing,
          name: o.name || existing.name,
          description: o.description ?? existing.description,
          parent_codes: o.parent_codes?.length ? o.parent_codes : existing.parent_codes,
        });
      }
    });
    return Array.from(map.values());
  }, [objects, tree]);

  const nameMap = useMemo(() => buildObjectNameMap(objectOptions), [objectOptions]);
  const resolveName = useCallback(
    (code: string) => {
      if (nameMap[code]) return nameMap[code];
      const relatedRelation = detail?.relations?.find((r) => r.code === code);
      if (relatedRelation?.name) return relatedRelation.name;
      return code;
    },
    [detail?.relations, nameMap],
  );

  const selectedOption = selectedCode
    ? objectOptions.find((o) => o.code === selectedCode)
    : undefined;

  const detailObject = detail?.object;
  const displayName = detailObject?.name || selectedOption?.name || selectedCode || '';
  const displayCode = detailObject?.code || selectedCode || '';
  const displayDesc = detailObject?.description || selectedOption?.description || '';
  const isBuiltinObject = !!(detailObject?.is_builtin ?? selectedOption?.is_builtin);

  const loadSelectedDetail = useCallback(() => {
    setDetailRefreshKey((k) => k + 1);
  }, []);

  const refreshAfterMutation = useCallback(
    (needDetail = true) => {
      loadTree(treeKeyword || undefined);
      loadObjects();
      if (needDetail) loadSelectedDetail();
      onChanged?.();
    },
    [loadObjects, loadSelectedDetail, loadTree, onChanged, treeKeyword],
  );

  const selectObject = (code: string) => {
    setSelectedCode(code);
  };

  // ─── 对象增删改 ─────────────────────────────────────────────

  const submitObject = async (payload: OntologyObjectSavePayload) => {
    setSubmitting(true);
    try {
      if (objectModal.editing) {
        await updateOntologyObject(kbId, objectModal.editing.code, payload);
        message.success('对象已更新');
      } else {
        await createOntologyObject(kbId, payload);
        message.success('对象已创建');
      }
      setObjectModal({ open: false, editing: null });
      refreshAfterMutation(true);
    } catch (e: any) {
      message.error(e?.message || '保存对象失败');
    } finally {
      setSubmitting(false);
    }
  };

  const openObjectDelete = async (obj: { code: string; name: string }) => {
    setDeleteTarget({
      type: 'object',
      code: obj.code,
      name: obj.name,
      impact: null,
      loading: true,
      error: null,
      deleting: false,
    });
    try {
      const impact = await getObjectDeleteImpact(kbId, obj.code);
      setDeleteTarget((prev) => (prev ? { ...prev, impact, loading: false } : prev));
    } catch (e: any) {
      const msg = e?.message || '查询关联内容失败';
      message.error(msg);
      setDeleteTarget((prev) =>
        prev ? { ...prev, loading: false, error: msg } : prev,
      );
    }
  };

  // ─── 属性增删改 ─────────────────────────────────────────────

  const submitAttribute = async (payload: OntologyAttributeSavePayload) => {
    if (!selectedCode) return;
    setSubmitting(true);
    try {
      if (attributeModal.editing) {
        await updateOntologyAttribute(
          kbId,
          selectedCode,
          attributeModal.editing.code,
          payload,
        );
        message.success('属性已更新');
      } else {
        await createOntologyAttribute(kbId, selectedCode, payload);
        message.success('属性已创建');
      }
      setAttributeModal({ open: false, editing: null });
      refreshAfterMutation(true);
    } catch (e: any) {
      message.error(e?.message || '保存属性失败');
    } finally {
      setSubmitting(false);
    }
  };

  const openAttributeDelete = async (attr: OntologyAttributeDefinition) => {
    if (!selectedCode) return;
    setDeleteTarget({
      type: 'attribute',
      code: selectedCode,
      attributeCode: attr.code,
      name: attr.name || attr.code,
      impact: null,
      loading: true,
      error: null,
      deleting: false,
    });
    try {
      const impact = await getAttributeDeleteImpact(kbId, selectedCode, attr.code);
      setDeleteTarget((prev) => (prev ? { ...prev, impact, loading: false } : prev));
    } catch (e: any) {
      const msg = e?.message || '查询关联内容失败';
      message.error(msg);
      setDeleteTarget((prev) =>
        prev ? { ...prev, loading: false, error: msg } : prev,
      );
    }
  };

  const confirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleteTarget((prev) => (prev ? { ...prev, deleting: true } : prev));
    try {
      if (deleteTarget.type === 'object') {
        await deleteOntologyObject(kbId, deleteTarget.code);
        message.success('对象及关联内容已删除');
        setDeleteTarget(null);
        setSelectedCode(null);
        setDetail(null);
        refreshAfterMutation(false);
      } else if (deleteTarget.attributeCode) {
        await deleteOntologyAttribute(kbId, deleteTarget.code, deleteTarget.attributeCode);
        message.success('属性及关联内容已删除');
        setDeleteTarget(null);
        refreshAfterMutation(true);
      }
    } catch (e: any) {
      message.error(e?.message || '删除失败');
      setDeleteTarget((prev) => (prev ? { ...prev, deleting: false } : prev));
    }
  };

  // ─── 属性面板数据 ───────────────────────────────────────────

  const attributeRows = useMemo<AttrRow[]>(() => {
    if (!detail) return [];
    return orderAttributes(
      detail.object?.attributes || [],
      detail.inherited_attributes || [],
    );
  }, [detail]);

  const attributeSummary = useMemo(() => {
    if (detail?.attribute_summary) return detail.attribute_summary;
    const own = detail?.object?.attributes?.length || 0;
    const inherited = detail?.inherited_attributes?.length || 0;
    return { own, inherited, total: own + inherited };
  }, [detail]);

  const parentAttributeOptions = useMemo(() => {
    if (!detail || !selectedCode) return [];
    const options: { value: string; label: string }[] = [];
    const seen = new Set<string>();
    const push = (value: string, label: string) => {
      if (seen.has(value)) return;
      if (attributeModal.editing && value === `${selectedCode}.${attributeModal.editing.code}`) return;
      seen.add(value);
      options.push({ value, label });
    };
    (detail.object?.attributes || []).forEach((attr) => {
      const value = `${selectedCode}.${attr.code}`;
      push(value, `${attr.name}（${value}）`);
    });
    (detail.inherited_attributes || []).forEach((attr) => {
      const owner = attr.source_attribute_ref
        ? attr.source_attribute_ref.slice(0, attr.source_attribute_ref.lastIndexOf('.'))
        : attr.inherited_from || selectedCode;
      const value = attr.source_attribute_ref || `${owner}.${attr.code}`;
      push(value, `${attr.name}（${value}，继承）`);
    });
    return options;
  }, [attributeModal.editing, detail, selectedCode]);

  // ─── 表格列定义 ─────────────────────────────────────────────

  const attributeColumns: ColumnsType<AttrRow> = [
    {
      title: '属性名称',
      dataIndex: 'name',
      key: 'name',
      render: (value: string, record) => (
        <span className="ontology-def-attr-name">
          {record._depth > 0 ? (
            <span className="ontology-def-attr-indent">
              {'　'.repeat(record._depth) + '└─ '}
            </span>
          ) : null}
          <span>{value}</span>
          <span className="ontology-def-attr-code">{record.code}</span>
          {record.required ? <Tag color="red">必填</Tag> : null}
          {record.is_primary_key ? <Tag color="gold">主键</Tag> : null}
        </span>
      ),
    },
    {
      title: '类型',
      dataIndex: 'data_type',
      key: 'data_type',
      width: 84,
      render: (value: string, record) => (
        <div>
          <span>{dataTypeLabel(value)}</span>
          {value === 'enum' && record.enum_values?.length ? (
            <div className="ontology-def-attr-code">{record.enum_values.join(' / ')}</div>
          ) : null}
        </div>
      ),
    },
    {
      title: '来源',
      key: 'source',
      width: 130,
      render: (_, record) => {
        if (record._source === 'inherited') {
          const ownerCode =
            record.inherited_from ||
            (record.source_attribute_ref
              ? record.source_attribute_ref.split('.')[0]
              : '');
          return (
            <Tag color="cyan">
              继承自 {ownerCode ? resolveName(ownerCode) : '父类'}
            </Tag>
          );
        }
        return (
          <span>
            自身
            {record.is_builtin ? (
              <Tag style={{ marginLeft: 6 }} color="purple">
                内置
              </Tag>
            ) : null}
          </span>
        );
      },
    },
    {
      title: '操作',
      key: 'actions',
      width: 150,
      render: (_, record) => {
        if (record._source === 'inherited' || record.readonly) {
          return <Typography.Text type="secondary">只读</Typography.Text>;
        }
        if (record.is_builtin) {
          return (
            <Tooltip title="内置属性不可修改或删除">
              <Space size={2}>
                <Button type="link" size="small" icon={<EditOutlined />} disabled>
                  编辑
                </Button>
                <Button type="link" size="small" danger icon={<DeleteOutlined />} disabled>
                  删除
                </Button>
              </Space>
            </Tooltip>
          );
        }
        return (
          <Space size={2}>
            <Tooltip title={!canWrite ? '无写权限' : undefined}>
              <span>
                <Button
                  type="link"
                  size="small"
                  icon={<EditOutlined />}
                  disabled={!canWrite}
                  onClick={() =>
                    setAttributeModal({ open: true, editing: record })
                  }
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
                  onClick={() => openAttributeDelete(record)}
                >
                  删除
                </Button>
              </span>
            </Tooltip>
          </Space>
        );
      },
    },
  ];

  const relationColumns: ColumnsType<OntologyRelationDefinition> = [
    {
      title: '关系名称',
      key: 'name',
      render: (_, record) => (
        <div>
          <strong>{record.name}</strong>
          <div className="ontology-def-attr-code">{record.code}</div>
        </div>
      ),
    },
    {
      title: '源对象',
      dataIndex: 'source_codes',
      key: 'source_codes',
      render: (codes: string[]) => (
        <span className="ontology-def-endpoint-tags">
          {(codes || []).map((code) => (
            <Tag key={code} color="blue">
              {resolveName(code)}
            </Tag>
          ))}
        </span>
      ),
    },
    {
      title: '目标对象',
      dataIndex: 'target_codes',
      key: 'target_codes',
      render: (codes: string[]) => (
        <span className="ontology-def-endpoint-tags">
          {(codes || []).map((code) => (
            <Tag key={code} color="green">
              {resolveName(code)}
            </Tag>
          ))}
        </span>
      ),
    },
    {
      title: '关系基数',
      dataIndex: 'cardinality',
      key: 'cardinality',
      width: 90,
      render: (value: string) => {
        const label =
          {
            one_to_one: '一对一',
            one_to_many: '一对多',
            many_to_one: '多对一',
            many_to_many: '多对多',
            custom: '自定义',
          }[value] || value;
        return label;
      },
    },
    {
      title: '逆关系',
      dataIndex: 'inverse_code',
      key: 'inverse_code',
      width: 110,
      render: (value: string) => value || '—',
    },
    {
      title: '状态',
      dataIndex: 'enabled',
      key: 'enabled',
      width: 80,
      render: (value: boolean) => (
        <Tag color={value ? 'green' : 'default'}>{value ? '启用' : '停用'}</Tag>
      ),
    },
  ];

  const renderDetailHeader = () => (
    <div className="ontology-def-detail-header">
      <div>
        <h3 className="ontology-def-detail-title">
          <span>{selectedCode ? displayName || displayCode : '对象定义'}</span>
          {selectedCode ? <span className="ontology-def-detail-code">{displayCode}</span> : null}
          {isBuiltinObject ? <Tag color="purple">内置</Tag> : null}
          {isBuiltinObject ? (
            <Typography.Text type="secondary" style={{ fontSize: 12, fontWeight: 400 }}>
              内置对象字段不可修改，可在详情中维护自定义属性
            </Typography.Text>
          ) : null}
        </h3>
        <p className="ontology-def-detail-desc">
          {selectedCode
            ? displayDesc || '暂无描述'
            : '选择左侧对象查看详情与关联定义。'}
        </p>
        {selectedCode && (detail?.object?.aliases?.length ?? 0) > 0 ? (
          <div className="ontology-def-detail-desc" style={{ marginTop: 4 }}>
            别名：
            {(detail?.object?.aliases || []).join('、')}
          </div>
        ) : null}
      </div>
      <Space wrap>
        <Tooltip title={!canWrite ? '无写权限' : undefined}>
          <span>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              disabled={!canWrite}
              onClick={() => setObjectModal({ open: true, editing: null })}
            >
              新增对象
            </Button>
          </span>
        </Tooltip>
        {selectedCode ? (
          <Tooltip title="刷新当前对象">
            <Button
              icon={<ReloadOutlined spin={detailLoading} />}
              onClick={() => {
                loadTree(treeKeyword || undefined);
                loadObjects();
                loadSelectedDetail();
              }}
            >
              刷新
            </Button>
          </Tooltip>
        ) : null}
        {selectedCode ? (
          <>
            <Tooltip
              title={
                isBuiltinObject
                  ? '内置对象字段不可修改'
                  : !canWrite
                    ? '无写权限'
                    : undefined
              }
            >
              <span>
                <Button
                  icon={<EditOutlined />}
                  disabled={!canWrite || isBuiltinObject}
                  onClick={() =>
                    setObjectModal({
                      open: true,
                      editing: detail?.object || ({ code: selectedCode, name: displayName } as OntologyObjectDefinition),
                    })
                  }
                >
                  编辑对象
                </Button>
              </span>
            </Tooltip>
            <Tooltip
              title={
                isBuiltinObject ? '内置对象不可删除' : !canWrite ? '无写权限' : undefined
              }
            >
              <span>
                <Button
                  danger
                  icon={<DeleteOutlined />}
                  disabled={!canWrite || isBuiltinObject}
                  onClick={() => openObjectDelete({ code: selectedCode, name: displayName })}
                >
                  删除对象
                </Button>
              </span>
            </Tooltip>
          </>
        ) : null}
      </Space>
    </div>
  );

  const renderDetailView = () => {
    if (detailLoading && !detail) {
      return (
        <div style={{ textAlign: 'center', padding: 48 }}>
          <Spin />
        </div>
      );
    }
    if (detailError) {
      return (
        <Alert
          type="error"
          showIcon
          message="加载对象详情失败"
          description={detailError}
          action={
            <Button size="small" onClick={loadSelectedDetail}>
              重试
            </Button>
          }
        />
      );
    }
    if (!detail) {
      return (
        <div className="ontology-def-detail-empty">
          <Empty description="请选择左侧对象查看详情" />
        </div>
      );
    }

    const relations = detail.relations || [];
    const axioms = detail.axioms || [];
    const constraints = detail.constraints || [];
    const hiddenAxioms = detail.hidden_axioms_count || 0;
    const constraintSummary = detail.constraint_summary || {
      own: constraints.filter((c) => c.source !== 'inherited').length,
      inherited: constraints.filter((c) => c.source === 'inherited').length,
      total: constraints.length,
    };

    return (
      <Spin spinning={detailLoading}>
        <div className="ontology-def-grid">
          {/* 属性定义 */}
          <div className="ontology-def-panel">
            <div className="ontology-def-panel-header">
              <span className="ontology-def-panel-title">
                属性定义
                <span className="ontology-def-panel-sub">
                  （自身 {attributeSummary.own} · 继承 {attributeSummary.inherited}）
                </span>
              </span>
              <Tooltip title={!canWrite ? '无写权限' : undefined}>
                <span>
                  <Button
                    type="link"
                    size="small"
                    icon={<PlusOutlined />}
                    disabled={!canWrite}
                    onClick={() => setAttributeModal({ open: true, editing: null })}
                  >
                    新增属性
                  </Button>
                </span>
              </Tooltip>
            </div>
            <div className="ontology-def-panel-body">
              <Table<AttrRow>
                columns={attributeColumns}
                dataSource={attributeRows}
                rowKey={(record) => record._key}
                pagination={false}
                size="small"
                locale={{
                  emptyText: (
                    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无属性" />
                  ),
                }}
              />
            </div>
          </div>

          {/* 关联关系 */}
          <div className="ontology-def-panel">
            <div className="ontology-def-panel-header">
              <span className="ontology-def-panel-title">
                关联关系
                <span className="ontology-def-panel-sub">（{relations.length}）</span>
              </span>
              {relations.length > 0 ? (
                <Button
                  type="link"
                  size="small"
                  onClick={() => setAllRelationsModalOpen(true)}
                >
                  查看全部
                </Button>
              ) : null}
            </div>
            <div className="ontology-def-panel-body">
              <RelationGraph
                objectCode={displayCode}
                objectName={displayName}
                relations={relations}
                resolveName={resolveName}
                onSelectObject={selectObject}
              />
            </div>
          </div>

          {/* 关联公理 */}
          <div className="ontology-def-panel">
            <div className="ontology-def-panel-header">
              <span className="ontology-def-panel-title">
                关联公理
                <span className="ontology-def-panel-sub">
                  （{axioms.length}
                  {hiddenAxioms > 0 ? ` · 已隐藏 ${hiddenAxioms} 条停用公理` : ''}）
                </span>
              </span>
              {axioms.length > 0 ? (
                <Button
                  type="link"
                  size="small"
                  onClick={() => setAllAxiomsModalOpen(true)}
                >
                  查看全部
                </Button>
              ) : null}
            </div>
            <div className="ontology-def-panel-body">
              <AxiomList
                axioms={axioms.slice(0, 4)}
                resolveName={resolveName}
                compact
              />
            </div>
          </div>

          {/* 关联约束 */}
          <div className="ontology-def-panel">
            <div className="ontology-def-panel-header">
              <span className="ontology-def-panel-title">
                关联约束
                <span className="ontology-def-panel-sub">
                  （{constraintSummary.total}
                  {constraintSummary.inherited > 0
                    ? ` · 继承 ${constraintSummary.inherited}`
                    : ''}）
                </span>
              </span>
              {constraints.length > 0 ? (
                <Button
                  type="link"
                  size="small"
                  onClick={() => setAllConstraintsModalOpen(true)}
                >
                  查看全部
                </Button>
              ) : null}
            </div>
            <div className="ontology-def-panel-body">
              <ConstraintInlineList
                constraints={constraints.slice(0, 4)}
                resolveName={resolveName}
                compact
              />
            </div>
          </div>
        </div>
      </Spin>
    );
  };

  return (
    <div className="ontology-def-layout">
      <DefinitionTreePanel
        tree={tree}
        loading={treeLoading}
        error={treeError}
        selectedCode={selectedCode}
        keyword={treeKeyword}
        title="对象层级"
        onSelect={(code) => {
          if (!code) {
            setSelectedCode(null);
            return;
          }
          selectObject(code);
        }}
        onSearch={(kw) => {
          setTreeKeyword(kw);
          loadTree(kw || undefined);
        }}
        onRefresh={() => loadTree(treeKeyword || undefined)}
        extra={
          <Tooltip title={!canWrite ? '无写权限' : '新增对象'}>
            <span>
              <Button
                type="text"
                size="small"
                icon={<PlusOutlined />}
                disabled={!canWrite}
                onClick={() => setObjectModal({ open: true, editing: null })}
              />
            </span>
          </Tooltip>
        }
      />

      <div className="ontology-def-main">
        {renderDetailHeader()}
        {renderDetailView()}
      </div>

      <ObjectFormModal
        open={objectModal.open}
        editing={objectModal.editing}
        objectOptions={objectOptions}
        submitting={submitting}
        onCancel={() => setObjectModal({ open: false, editing: null })}
        onSubmit={submitObject}
      />

      <AttributeFormModal
        open={attributeModal.open}
        editing={attributeModal.editing}
        parentOptions={parentAttributeOptions}
        submitting={submitting}
        onCancel={() => setAttributeModal({ open: false, editing: null })}
        onSubmit={submitAttribute}
      />

      {/* 删除确认（含级联影响明细） */}
      <Modal
        open={!!deleteTarget}
        title={
          deleteTarget?.type === 'object'
            ? `删除对象「${deleteTarget.name}」`
            : `删除属性「${deleteTarget?.name}」`
        }
        width={720}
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

      {/* 关联关系全部 */}
      <Modal
        open={allRelationsModalOpen}
        title={`关联关系（${detail?.relations?.length || 0}）`}
        width={860}
        footer={null}
        onCancel={() => setAllRelationsModalOpen(false)}
        destroyOnHidden
      >
        <Table<OntologyRelationDefinition>
          columns={relationColumns}
          dataSource={detail?.relations || []}
          rowKey={(record) => record.code || record.id}
          pagination={false}
          size="small"
        />
      </Modal>

      {/* 关联公理全部 */}
      <Modal
        open={allAxiomsModalOpen}
        title={`关联公理（${detail?.axioms?.length || 0}）`}
        width={720}
        footer={null}
        onCancel={() => setAllAxiomsModalOpen(false)}
        destroyOnHidden
      >
        <AxiomList
          axioms={detail?.axioms || []}
          resolveName={resolveName}
        />
      </Modal>

      {/* 关联约束全部 */}
      <Modal
        open={allConstraintsModalOpen}
        title={`关联约束（${detail?.constraints?.length || 0}）`}
        width={720}
        footer={null}
        onCancel={() => setAllConstraintsModalOpen(false)}
        destroyOnHidden
      >
        <ConstraintInlineList
          constraints={detail?.constraints || []}
          resolveName={resolveName}
        />
      </Modal>
    </div>
  );
};

export default ObjectDefinitionPage;
