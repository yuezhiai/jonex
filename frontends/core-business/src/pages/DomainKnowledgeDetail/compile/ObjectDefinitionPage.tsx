import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert,
  Button,
  Dropdown,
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
import { getErrorMessage } from '@jonex/shared-lib';
import {
  DeleteOutlined,
  EditOutlined,
  EllipsisOutlined,
  PlusOutlined,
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
  DefinitionBuiltinObject,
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
  objectDisplayName,
  type ObjectOption,
} from './definitionsShared';
import RelationGraph from './RelationGraph';
import ObjectFormModal from './DefinitionObjectFormModal';
import AttributeFormModal from './AttributeFormModal';
import { firstTreeCode, orderAttributes, type AttrRow } from './objectDefinitionUtils';

interface Props {
  kbId: string;
  canWrite?: boolean;
  /** 外部（YAML 导入 / 模板绑定）触发的刷新序号 */
  refreshKey?: number;
  /** 任何定义变更后通知外层刷新编译结果新鲜度 */
  onChanged?: () => void;
}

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
  const kbIdRef = useRef(kbId);
  kbIdRef.current = kbId;
  // 删除影响面请求序号：关闭/改删其他目标后，旧响应必须丢弃。
  const deleteImpactSeqRef = useRef(0);

  const loadTree = useCallback(
    async (keyword?: string) => {
      setTreeLoading(true);
      setTreeError(null);
      try {
        const res = await getDefinitionTree(kbId, keyword);
        setTree(res?.groups || []);
      } catch (e) {
        const msg = getErrorMessage(e, '加载对象层级失败');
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
    } catch (e) {
      message.error(getErrorMessage(e, '加载对象列表失败'));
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
      .catch((e: unknown) => {
        if (!cancelled) {
          const msg = getErrorMessage(e, '加载对象详情失败');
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
        map.set(o.code, {
          ...existing,
          name: displayName || existing.name,
          description: o.description ?? existing.description,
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
  // 详情未加载/加载失败时只有占位对象（仅 code/name），不能拿来回填编辑表单，
  // 否则保存会清空描述、别名、父类与更多要求。
  const detailReady = !!detailObject && detailObject.code === selectedCode;
  const displayCode = detailObject?.code || selectedCode || '';
  const isBuiltinObject = !!(detailObject?.is_builtin ?? selectedOption?.is_builtin);
  const displayName = objectDisplayName({
    code: displayCode,
    name: detailObject?.name || selectedOption?.name || selectedCode || '',
    category:
      detailObject?.category ||
      selectedOption?.category ||
      (isBuiltinObject ? (displayCode.toLowerCase() === 'skill' ? 'skill' : 'action') : null),
  });
  const displayDesc = detailObject?.description || selectedOption?.description || '';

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
    } catch (e) {
      message.error(getErrorMessage(e, '保存对象失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const openObjectDelete = useCallback(
    async (obj: { code: string; name: string }) => {
      const requestedKbId = kbId;
      const seq = ++deleteImpactSeqRef.current;
      const isCurrent = () =>
        seq === deleteImpactSeqRef.current && kbIdRef.current === requestedKbId;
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
        const impact = await getObjectDeleteImpact(requestedKbId, obj.code);
        if (!isCurrent()) return;
        setDeleteTarget((prev) =>
          prev && prev.type === 'object' && prev.code === obj.code
            ? { ...prev, impact, loading: false }
            : prev,
        );
      } catch (e) {
        if (!isCurrent()) return;
        const msg = getErrorMessage(e, '查询关联内容失败');
        message.error(msg);
        setDeleteTarget((prev) =>
          prev && prev.type === 'object' && prev.code === obj.code
            ? { ...prev, loading: false, error: msg }
            : prev,
        );
      }
    },
    [kbId],
  );

  const renderObjectMoreMenu = useCallback(
    (node: { code: string; name?: string; is_builtin?: boolean }) => {
      const builtin = !!node.is_builtin;
      const deleteDisabled = !canWrite || builtin;
      return (
        <Dropdown
          trigger={['click']}
          menu={{
            items: [
              {
                key: 'delete',
                label: '删除对象',
                icon: <DeleteOutlined />,
                danger: true,
                disabled: deleteDisabled,
              },
            ],
            onClick: ({ key, domEvent }) => {
              domEvent.stopPropagation();
              if (key === 'delete' && !deleteDisabled) {
                void openObjectDelete({ code: node.code, name: node.name || node.code });
              }
            },
          }}
        >
          <Button
            type="text"
            size="small"
            icon={<EllipsisOutlined />}
            className="ontology-def-tree-node-more"
            aria-label={`对象操作：${node.name || node.code}`}
            onClick={(e) => e.stopPropagation()}
            onMouseDown={(e) => e.stopPropagation()}
          />
        </Dropdown>
      );
    },
    [canWrite, openObjectDelete],
  );

  const renderBuiltinNodeMore = useCallback(
    (node: DefinitionBuiltinObject) =>
      renderObjectMoreMenu({
        code: node.code,
        name: objectDisplayName({
          code: node.code,
          name: node.name,
          category: node.category || (node.code.toLowerCase() === 'skill' ? 'skill' : 'action'),
        }),
        is_builtin: true,
      }),
    [renderObjectMoreMenu],
  );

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
    } catch (e) {
      message.error(getErrorMessage(e, '保存属性失败'));
    } finally {
      setSubmitting(false);
    }
  };

  const openAttributeDelete = async (attr: OntologyAttributeDefinition) => {
    if (!selectedCode) return;
    const requestedKbId = kbId;
    const objectCode = selectedCode;
    const seq = ++deleteImpactSeqRef.current;
    const isCurrent = () =>
      seq === deleteImpactSeqRef.current && kbIdRef.current === requestedKbId;
    setDeleteTarget({
      type: 'attribute',
      code: objectCode,
      attributeCode: attr.code,
      name: attr.name || attr.code,
      impact: null,
      loading: true,
      error: null,
      deleting: false,
    });
    try {
      const impact = await getAttributeDeleteImpact(requestedKbId, objectCode, attr.code);
      if (!isCurrent()) return;
      setDeleteTarget((prev) =>
        prev &&
        prev.type === 'attribute' &&
        prev.code === objectCode &&
        prev.attributeCode === attr.code
          ? { ...prev, impact, loading: false }
          : prev,
      );
    } catch (e) {
      if (!isCurrent()) return;
      const msg = getErrorMessage(e, '查询关联内容失败');
      message.error(msg);
      setDeleteTarget((prev) =>
        prev &&
        prev.type === 'attribute' &&
        prev.code === objectCode &&
        prev.attributeCode === attr.code
          ? { ...prev, loading: false, error: msg }
          : prev,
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
    } catch (e) {
      message.error(getErrorMessage(e, '删除失败'));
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
    // 后端允许父属性跨对象引用；补齐其它对象的属性选项。
    objects.forEach((obj) => {
      const rawAttrs = (obj as any).attributes;
      if (!Array.isArray(rawAttrs)) return;
      rawAttrs.forEach((attr: any) => {
        if (!attr?.code) return;
        const value = `${obj.code}.${attr.code}`;
        push(value, `${obj.name || obj.code}.${attr.name || attr.code}（${value}）`);
      });
    });
    return options;
  }, [attributeModal.editing, detail, objects, selectedCode]);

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
        {selectedCode ? (
          <Tooltip
            title={
              isBuiltinObject
                ? '内置对象字段不可修改'
                : !canWrite
                  ? '无写权限'
                  : !detailReady || detailLoading
                    ? '对象详情尚未加载完成'
                    : undefined
            }
          >
            <span>
              <Button
                icon={<EditOutlined />}
                disabled={!canWrite || isBuiltinObject || !detailReady || detailLoading}
                onClick={() => {
                  if (!detailReady || detailLoading || !detailObject) return;
                  setObjectModal({
                    open: true,
                    editing: detailObject,
                  });
                }}
              >
                编辑对象
              </Button>
            </span>
          </Tooltip>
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
          {detail.attribute_conflicts && detail.attribute_conflicts.length > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ gridColumn: '1 / -1' }}
              message="继承属性存在类型冲突"
              description={detail.attribute_conflicts.map((item) => (
                `${item.code || '属性'}：${
                  (item.sources || [])
                    .map((src) => `${src.object_code || '父类'}(${src.data_type || '未知类型'})`)
                    .join('、')
                }`
              )).join('；')}
            />
          )}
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
        showRefresh={false}
        renderNodeMore={renderObjectMoreMenu}
        renderBuiltinNodeMore={renderBuiltinNodeMore}
        searchExtra={
          <Tooltip title={!canWrite ? '无写权限' : '新增对象'}>
            <span>
              <Button
                type="text"
                size="small"
                icon={<PlusOutlined />}
                aria-label="新增对象"
                disabled={!canWrite}
                onClick={() =>
                  setObjectModal({ open: true, editing: null })
                }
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
