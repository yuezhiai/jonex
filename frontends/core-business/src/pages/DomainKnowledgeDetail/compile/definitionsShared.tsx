/**
 * 编译配置定义页（对象 / 关系 / 约束）共享的展示工具与小组件。
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Alert, Button, Empty, Input, Space, Spin, Tag, Tooltip, Tree, Typography } from 'antd';
import type { TreeDataNode } from 'antd';
import { ApartmentOutlined, ReloadOutlined, SearchOutlined, ThunderboltOutlined } from '@ant-design/icons';
import type {
  AttributeDataType,
  ConstraintTargetType,
  ConstraintType,
  DefinitionAxiom,
  DefinitionAxiomRef,
  DefinitionBuiltinObject,
  DefinitionTreeGroup,
  DefinitionTreeNode,
  DeleteImpactResponse,
  ObjectCategory,
  OntologyConstraintDefinition,
  RelationCardinality,
} from '@/api/ontologyDefinitions';
import './definitions.scss';

// ─── 中文标签 ──────────────────────────────────────────────────

export const DATA_TYPE_LABELS: Record<AttributeDataType, string> = {
  string: '字符串',
  text: '文本',
  number: '数值',
  date: '日期',
  enum: '枚举',
  boolean: '布尔',
};

export const DATA_TYPE_OPTIONS = (
  Object.keys(DATA_TYPE_LABELS) as AttributeDataType[]
).map((value) => ({ value, label: DATA_TYPE_LABELS[value] }));

export const CARDINALITY_LABELS: Record<RelationCardinality, string> = {
  one_to_one: '一对一',
  one_to_many: '一对多',
  many_to_one: '多对一',
  many_to_many: '多对多',
  custom: '自定义',
};

/** 可选择的基数不含 `custom`（仅保留历史数据的展示映射）。 */
const CARDINALITY_OPTION_VALUES: RelationCardinality[] = [
  'one_to_one',
  'one_to_many',
  'many_to_one',
  'many_to_many',
];

export const CARDINALITY_OPTIONS = CARDINALITY_OPTION_VALUES.map((value) => ({
  value,
  label: CARDINALITY_LABELS[value],
}));

export const CONSTRAINT_TARGET_TYPE_LABELS: Record<ConstraintTargetType, string> = {
  object: '对象',
  attribute: '属性',
  relation: '关系',
};

export const CONSTRAINT_TARGET_TYPE_OPTIONS = (
  Object.keys(CONSTRAINT_TARGET_TYPE_LABELS) as ConstraintTargetType[]
).map((value) => ({ value, label: CONSTRAINT_TARGET_TYPE_LABELS[value] }));

export const CONSTRAINT_TYPE_LABELS: Record<ConstraintType, string> = {
  required: '必填',
  unique: '唯一',
  value_range: '值域要求',
  mutually_exclusive: '互斥',
  custom: '自定义',
  cardinality: '基数限制',
  relation_validity: '对象关系合法性',
  enum: '枚举',
};

export const CONSTRAINT_TYPE_OPTIONS = (
  Object.keys(CONSTRAINT_TYPE_LABELS) as ConstraintType[]
).map((value) => ({ value, label: CONSTRAINT_TYPE_LABELS[value] }));

/** 约束类型允许的目标类型（用于表单联动与提交前校验）。 */
export const CONSTRAINT_ALLOWED_TARGET_TYPES: Record<ConstraintType, ConstraintTargetType[]> = {
  required: ['attribute'],
  unique: ['attribute', 'relation'],
  value_range: ['attribute'],
  mutually_exclusive: ['object'],
  custom: ['object', 'attribute', 'relation'],
  cardinality: ['relation'],
  relation_validity: ['relation'],
  enum: ['attribute'],
};

/** 目标数量要求：'one' 必须恰好 1 个；'multi' 至少 2 个；'any' 至少 1 个。 */
export const CONSTRAINT_TARGET_COUNT_RULE: Record<ConstraintType, 'one' | 'multi' | 'any'> = {
  required: 'one',
  unique: 'one',
  value_range: 'one',
  mutually_exclusive: 'multi',
  custom: 'any',
  cardinality: 'one',
  relation_validity: 'any',
  enum: 'one',
};

/** 表达式是否必填。 */
export const CONSTRAINT_EXPRESSION_REQUIRED: Record<ConstraintType, boolean> = {
  required: false,
  unique: false,
  value_range: true,
  mutually_exclusive: false,
  custom: true,
  cardinality: true,
  relation_validity: false,
  enum: false,
};

const CONSTRAINT_TYPE_ALIASES: Record<string, ConstraintType> = {
  required: 'required',
  required_attribute: 'required',
  必填: 'required',
  unique: 'unique',
  unique_attribute: 'unique',
  唯一: 'unique',
  唯一性: 'unique',
  value_range: 'value_range',
  值域要求: 'value_range',
  取值范围: 'value_range',
  mutually_exclusive: 'mutually_exclusive',
  mutex: 'mutually_exclusive',
  互斥: 'mutually_exclusive',
  custom: 'custom',
  business_rule: 'custom',
  自定义: 'custom',
  基础业务约束: 'custom',
  业务口径: 'custom',
  cardinality: 'cardinality',
  relation_cardinality: 'cardinality',
  基数限制: 'cardinality',
  关系基数: 'cardinality',
  relation_validity: 'relation_validity',
  对象关系合法性: 'relation_validity',
  enum: 'enum',
  枚举: 'enum',
};

/** 旧约束类型（中文 / 别名）归一为英文枚举；未知值按自定义处理。 */
export function normalizeConstraintType(value?: string | null): ConstraintType {
  if (!value) return 'custom';
  return CONSTRAINT_TYPE_ALIASES[value] || 'custom';
}

export function normalizeConstraintTargetType(value?: string | null): ConstraintTargetType {
  if (value === 'entity' || value === 'object') return 'object';
  if (value === 'attribute') return 'attribute';
  if (value === 'relation') return 'relation';
  return 'object';
}

export function constraintTypeLabel(value?: string | null): string {
  const key = normalizeConstraintType(value);
  return CONSTRAINT_TYPE_LABELS[key] || value || '—';
}

export function constraintTargetTypeLabel(value?: string | null): string {
  return CONSTRAINT_TARGET_TYPE_LABELS[normalizeConstraintTargetType(value)];
}

export function cardinalityLabel(value?: string | null): string {
  if (!value) return '—';
  return CARDINALITY_LABELS[value as RelationCardinality] || value;
}

export function dataTypeLabel(value?: string | null): string {
  if (!value) return '—';
  return DATA_TYPE_LABELS[value as AttributeDataType] || value;
}

export function categoryLabel(value?: string | null): string {
  if (value === 'skill') return 'Skill';
  if (value === 'action') return 'Action';
  return '业务实体';
}

/** 内置技能 / 动作统一展示为 Skill / Action，其它对象用自身名称。 */
export function objectDisplayName(obj: {
  code?: string | null;
  name?: string | null;
  category?: string | null;
}): string {
  if (obj.category === 'skill') return 'Skill';
  if (obj.category === 'action') return 'Action';
  return obj.name || obj.code || '';
}

export function statusLabel(value?: string | null): string {
  if (value === 'active') return '已启用';
  if (value === 'inactive') return '已停用';
  if (value === 'proposed') return '待确认';
  if (value === 'rejected') return '已停用';
  return value || '—';
}

export function statusColor(value?: string | null): string {
  if (value === 'active') return 'green';
  if (value === 'inactive' || value === 'rejected') return 'default';
  if (value === 'proposed') return 'gold';
  return 'default';
}

// ─── 对象树扁平化 ──────────────────────────────────────────────

export interface ObjectOption {
  code: string;
  name: string;
  description?: string | null;
  category: ObjectCategory | 'entity';
  is_builtin: boolean;
}

/** 从树里收集全部对象（业务实体递归 + 内置 Skill / Action），按 code 去重。 */
export function collectObjectOptions(groups?: DefinitionTreeGroup[]): ObjectOption[] {
  const map = new Map<string, ObjectOption>();
  const walk = (nodes: DefinitionTreeNode[]) => {
    nodes.forEach((node) => {
      if (!map.has(node.code)) {
        map.set(node.code, {
          code: node.code,
          name: node.name,
          description: node.description || '',
          category: 'entity',
          is_builtin: !!node.is_builtin,
        });
      }
      if (node.children?.length) walk(node.children);
    });
  };
  (groups || []).forEach((group) => {
    if (group.kind === 'business_tree') {
      walk(group.nodes || []);
    } else if (group.kind === 'builtin_object' && group.object) {
      const obj = group.object;
      if (!map.has(obj.code)) {
        const category = obj.category || (group.key === 'skill' ? 'skill' : 'action');
        map.set(obj.code, {
          code: obj.code,
          name: objectDisplayName({ code: obj.code, name: obj.name, category }),
          category,
          is_builtin: true,
        });
      }
    }
  });
  return Array.from(map.values());
}

export function buildObjectNameMap(options: ObjectOption[]): Record<string, string> {
  const map: Record<string, string> = {};
  options.forEach((o) => {
    map[o.code] = o.name || o.code;
  });
  return map;
}

// ─── 左侧定义树 ────────────────────────────────────────────────

interface DefinitionTreePanelProps {
  tree: DefinitionTreeGroup[] | null;
  loading: boolean;
  error?: string | null;
  selectedCode?: string | null;
  keyword?: string;
  onSelect: (code: string | null) => void;
  onSearch: (keyword: string) => void;
  onRefresh: () => void;
  title?: string;
  extra?: React.ReactNode;
  /** 搜索框右侧的快捷操作（如新增对象） */
  searchExtra?: React.ReactNode;
  /** 是否在头部显示刷新按钮；对象定义页把刷新入口收掉后传 false */
  showRefresh?: boolean;
  /** 业务对象节点的悬浮操作区（如「…」菜单） */
  renderNodeMore?: (node: DefinitionTreeNode) => React.ReactNode;
  /** 内置对象节点（Skill / Action）的悬浮操作区 */
  renderBuiltinNodeMore?: (node: DefinitionBuiltinObject) => React.ReactNode;
}

interface FlatTreeResult {
  nodes: TreeDataNode[];
  keyToCode: Record<string, string>;
  allKeys: string[];
  groupKeys: string[];
  expandableKeys: string[];
}

function buildTreeData(
  groups: DefinitionTreeGroup[],
  renderNodeMore?: (node: DefinitionTreeNode) => React.ReactNode,
  renderBuiltinNodeMore?: (node: DefinitionBuiltinObject) => React.ReactNode,
): FlatTreeResult {
  const keyToCode: Record<string, string> = {};
  const allKeys: string[] = [];
  const groupKeys: string[] = [];
  const expandableKeys: string[] = [];

  const renderNodeTitle = (node: DefinitionTreeNode) => (
    <span className="ontology-def-tree-title">
      <span className="ontology-def-tree-title-content">
        <Tooltip
          title={node.name || node.code}
          placement="topLeft"
          styles={{ container: { maxWidth: 420, wordBreak: 'break-all' } }}
        >
          <span className="ontology-def-tree-name">{node.name || node.code}</span>
        </Tooltip>
        {node.is_builtin ? (
          <Tag className="ontology-def-tree-tag">内置</Tag>
        ) : null}
      </span>
      {renderNodeMore?.(node)}
    </span>
  );

  const walk = (nodes: DefinitionTreeNode[], parentPath: string): TreeDataNode[] =>
    nodes.map((node) => {
      const key = `${parentPath}/${node.code}`;
      keyToCode[key] = node.code;
      allKeys.push(key);
      if (node.children?.length) expandableKeys.push(key);
      return {
        key,
        title: renderNodeTitle(node),
        children: node.children?.length ? walk(node.children, key) : undefined,
      };
    });

  const nodes: TreeDataNode[] = [];
  groups.forEach((group) => {
    const groupKey = `group:${group.key}`;
    if (group.kind === 'business_tree') {
      // 业务实体不再包一层分组：顶层对象直接展示，子对象仍可按父类层级展开。
      nodes.push(...walk(group.nodes || [], groupKey));
      return;
    }
    groupKeys.push(groupKey);
    allKeys.push(groupKey);
    // Skill / Action 本身即内置对象节点：直接可选中，不再包一层分组 + 子对象。
    const obj = group.object;
    const objectKey = groupKey;
    const builtinCategory = obj.category || (group.key === 'skill' ? 'skill' : 'action');
    const builtinName = objectDisplayName({
      code: obj.code,
      name: obj.name,
      category: builtinCategory,
    });
    const BuiltinIcon = builtinCategory === 'action' ? ThunderboltOutlined : ApartmentOutlined;
    keyToCode[objectKey] = obj.code;
    allKeys.push(objectKey);
    nodes.push({
      key: objectKey,
      isLeaf: true,
      title: (
        <span className="ontology-def-tree-title">
          <span className="ontology-def-tree-title-content">
            <BuiltinIcon className="ontology-def-tree-node-icon" aria-hidden="true" />
            <Tooltip
              title={builtinName}
              placement="topLeft"
              styles={{ container: { maxWidth: 420, wordBreak: 'break-all' } }}
            >
              <span className="ontology-def-tree-name">{builtinName}</span>
            </Tooltip>
            <Tag className="ontology-def-tree-tag">内置</Tag>
          </span>
          {renderBuiltinNodeMore?.(obj)}
        </span>
      ),
    });
  });

  return { nodes, keyToCode, allKeys, groupKeys, expandableKeys };
}

export const DefinitionTreePanel: React.FC<DefinitionTreePanelProps> = ({
  tree,
  loading,
  error,
  selectedCode,
  keyword = '',
  onSelect,
  onSearch,
  onRefresh,
  title = '对象层级',
  extra,
  searchExtra,
  showRefresh = true,
  renderNodeMore,
  renderBuiltinNodeMore,
}) => {
  const [inputValue, setInputValue] = useState(keyword);
  const [expandedKeys, setExpandedKeys] = useState<React.Key[]>([]);

  useEffect(() => {
    setInputValue(keyword);
  }, [keyword]);

  const flat = useMemo(
    () => buildTreeData(tree || [], renderNodeMore, renderBuiltinNodeMore),
    [tree, renderNodeMore, renderBuiltinNodeMore],
  );

  useEffect(() => {
    // 搜索时展开全部命中路径；否则默认展开所有带子对象的层级，
    // 去掉「业务实体」分组后仍能直接看出树形父子关系。
    setExpandedKeys(keyword ? flat.allKeys : [...flat.expandableKeys, ...flat.groupKeys]);
  }, [flat, keyword]);

  const selectedKey = useMemo(() => {
    if (!selectedCode) return undefined;
    const hit = Object.entries(flat.keyToCode).find(([, code]) => code === selectedCode);
    return hit ? hit[0] : undefined;
  }, [flat.keyToCode, selectedCode]);

  return (
    <div className="ontology-def-tree">
      <div className="ontology-def-tree-header">
        <Typography.Text strong>{title}</Typography.Text>
        <Space size={4}>
          {extra}
          {showRefresh ? (
            <Tooltip title="刷新">
              <Button
                type="text"
                size="small"
                icon={<ReloadOutlined spin={loading} />}
                onClick={onRefresh}
              />
            </Tooltip>
          ) : null}
        </Space>
      </div>
      <div className="ontology-def-tree-search-row">
        <Input
          allowClear
          size="small"
          value={inputValue}
          prefix={<SearchOutlined />}
          placeholder="搜索对象名称/编码"
          onChange={(e) => {
            const value = e.target.value;
            setInputValue(value);
            if (!value) onSearch('');
          }}
          onPressEnter={() => onSearch(inputValue.trim())}
          className="ontology-def-tree-search"
        />
        {searchExtra ? <span className="ontology-def-tree-search-extra">{searchExtra}</span> : null}
      </div>
      {error ? (
        <Alert
          type="error"
          showIcon
          message="加载层级失败"
          description={error}
          action={
            <Button size="small" onClick={onRefresh}>
              重试
            </Button>
          }
        />
      ) : loading && !tree ? (
        <div className="ontology-def-tree-state">
          <Spin />
        </div>
      ) : !tree || flat.nodes.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无对象定义" />
      ) : (
        <Spin spinning={loading}>
          <Tree
            blockNode
            treeData={flat.nodes}
            expandedKeys={expandedKeys}
            selectedKeys={selectedKey ? [selectedKey] : []}
            onExpand={(keys) => setExpandedKeys(keys)}
            onSelect={(keys, info) => {
              const key = String(info.node.key);
              const code = flat.keyToCode[key];
              if (!code) return;
              if (keys.length === 0) {
                onSelect(null);
                return;
              }
              onSelect(code);
            }}
          />
        </Spin>
      )}
    </div>
  );
};

// ─── 公理中文句式与列表 ────────────────────────────────────────

export const AXIOM_KIND_LABELS: Record<string, string> = {
  subClassOf: '子类',
  disjointWith: '不相交',
  equivalentClass: '等价类',
  subPropertyOf: '子属性',
  transitive: '传递',
  symmetric: '对称',
  functional: '函数型',
  inverseFunctional: '逆函数型',
  reflexive: '自反',
  irreflexive: '非自反',
  asymmetric: '非对称',
  propertyChain: '属性链',
  datatypeFacet: '数据类型 facet',
};

export const AXIOM_FACET_LABELS: Record<string, string> = {
  pattern: '匹配模式',
  minLength: '最小长度',
  maxLength: '最大长度',
  totalDigits: '总位数',
  fractionDigits: '小数位数',
  minInclusive: '最小值(含)',
  maxInclusive: '最大值(含)',
};

export function axiomKindLabel(kind?: string | null): string {
  return AXIOM_KIND_LABELS[kind || ''] || kind || '公理';
}

/** 把公理引用渲染为对象名.属性名 / 关系名，找不到名称时回退编码。 */
export function axiomRefLabel(
  ref: DefinitionAxiomRef | null | undefined,
  resolveName: (code: string) => string,
): string {
  if (!ref) return '—';
  if (ref.kind === 'attribute') {
    const owner = ref.owner ? resolveName(ref.owner) : '';
    return owner ? `${owner}.${ref.ref}` : ref.ref;
  }
  return resolveName(ref.ref);
}

/** 按 kind + subject/object/chain/facets 渲染中文句式（文案不依赖后端 display_text）。 */
export function formatAxiomSentence(
  axiom: DefinitionAxiom,
  resolveName: (code: string) => string,
): string {
  const subject = axiomRefLabel(axiom.subject, resolveName);
  const object = axiomRefLabel(axiom.object, resolveName);
  const isAttr = axiom.subject?.kind === 'attribute' || axiom.object?.kind === 'attribute';
  const chain = (axiom.chain || []).map((r) => axiomRefLabel(r, resolveName));
  const facets = (axiom.facets || [])
    .map((f) => `${AXIOM_FACET_LABELS[f.kind] || f.kind} ${f.value}`)
    .join('，');

  switch (axiom.kind) {
    case 'subClassOf':
      return `${subject} 是 ${object} 的子类`;
    case 'subPropertyOf':
      return `${subject} 是 ${object} 的${isAttr || axiom.subject?.kind === 'attribute' ? '子属性' : '子关系'}`;
    case 'equivalentClass':
      return `${subject} 与 ${object} 等价`;
    case 'disjointWith':
      return `${subject} 与 ${object} 互斥`;
    case 'transitive':
      return `${subject} 具有传递性`;
    case 'symmetric':
      return `${subject} 具有对称性`;
    case 'functional':
      return `${subject} 具有单值性`;
    case 'inverseFunctional':
      return `${subject} 具有逆单值性`;
    case 'reflexive':
      return `${subject} 具有自反性`;
    case 'irreflexive':
      return `${subject} 具有非自反性`;
    case 'asymmetric':
      return `${subject} 具有非对称性`;
    case 'propertyChain':
      if (chain.length > 0) return `${subject} 是 ${chain.join(' ∘ ')} 推出得到的关系`;
      return `${subject} 的属性链`;
    case 'datatypeFacet':
      return facets ? `${subject} 取值限制：${facets}` : `${subject} 的数据取值限制`;
    default:
      return axiom.expression || `${subject} ${axiom.kind}`;
  }
}

interface AxiomListProps {
  axioms: DefinitionAxiom[];
  resolveName: (code: string) => string;
  compact?: boolean;
}

export const AxiomList: React.FC<AxiomListProps> = ({ axioms, resolveName, compact }) => {
  if (!axioms.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无关联公理" />;
  }
  return (
    <div className={`ontology-def-axiom-list${compact ? ' is-compact' : ''}`}>
      {axioms.map((axiom, index) => {
        const sentence = formatAxiomSentence(axiom, resolveName);
        const derived = !!axiom.derived || axiom.source === 'parent_definition';
        return (
          <div className="ontology-def-axiom-item" key={axiom.axiom_key || `derived-${index}`}>
            <div className="ontology-def-axiom-main">
              <Tag color="blue">{axiomKindLabel(axiom.kind)}</Tag>
              <Tooltip title={axiom.expression || undefined}>
                <span className="ontology-def-axiom-sentence">{sentence}</span>
              </Tooltip>
            </div>
            <div className="ontology-def-axiom-meta">
              {derived ? <Tag color="purple">父字段派生</Tag> : null}
              {axiom.readonly || derived ? <Tag>只读</Tag> : null}
              <Tag color={statusColor(axiom.status || 'active')}>
                {statusLabel(axiom.status || 'active')}
              </Tag>
            </div>
          </div>
        );
      })}
    </div>
  );
};

// ─── 关联约束列表（对象详情 / 关系详情共用） ───────────────────

interface ConstraintInlineListProps {
  constraints: OntologyConstraintDefinition[];
  resolveName?: (code: string) => string;
  compact?: boolean;
}

export const ConstraintInlineList: React.FC<ConstraintInlineListProps> = ({
  constraints,
  resolveName,
  compact,
}) => {
  if (!constraints.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无关联约束" />;
  }
  const targetText = (target: string) => {
    if (!resolveName || !target.includes('.')) return resolveName ? resolveName(target) : target;
    const [obj, attr] = target.split('.');
    return `${resolveName(obj)}.${attr}`;
  };
  return (
    <div className={`ontology-def-constraint-list${compact ? ' is-compact' : ''}`}>
      {constraints.map((constraint) => (
        <div className="ontology-def-constraint-item" key={constraint.id}>
          <div className="ontology-def-constraint-main">
            <Tag color="geekblue">{constraintTypeLabel(constraint.constraint_type)}</Tag>
            <span className="ontology-def-constraint-name">{constraint.name}</span>
            <span className="ontology-def-constraint-targets">
              {(constraint.targets || []).map(targetText).join('、') || '—'}
            </span>
          </div>
          <div className="ontology-def-constraint-meta">
            {constraint.source === 'inherited' && constraint.inherited_from ? (
              <Tag>继承自 {resolveName ? resolveName(constraint.inherited_from) : constraint.inherited_from}</Tag>
            ) : null}
            {constraint.readonly ? <Tag>只读</Tag> : null}
            <Tag color={statusColor(constraint.status || 'active')}>
              {statusLabel(constraint.status || 'active')}
            </Tag>
          </div>
        </div>
      ))}
    </div>
  );
};

// ─── 删除影响面明细 ────────────────────────────────────────────

const SUMMARY_LABELS: Record<string, string> = {
  attributes_deleted: '删除属性',
  relations_deleted: '删除关系',
  relations_updated: '更新关系端点',
  constraints_deleted: '删除约束',
  axioms_deleted: '删除公理',
  rules_deleted: '删除推理规则',
  parent_references_removed: '清理父类/父属性引用',
  inverse_references_cleared: '清空逆关系引用',
};

interface ImpactDetailProps {
  impact: DeleteImpactResponse | null;
  loading?: boolean;
  error?: string | null;
}

export const ImpactDetail: React.FC<ImpactDetailProps> = ({ impact, loading, error }) => {
  if (loading) {
    return (
      <div className="ontology-def-impact-state">
        <Spin size="small" /> <span>正在查询关联内容…</span>
      </div>
    );
  }
  if (error) {
    return <Alert type="error" showIcon message="查询关联内容失败" description={error} />;
  }
  if (!impact) return null;

  const toDelete = impact.to_delete || {};
  const toUpdate = impact.to_update || {};
  const attributes = toDelete.attributes || [];
  const relations = toDelete.relations || [];
  const constraints = toDelete.constraints || [];
  const axioms = toDelete.axioms || [];
  const rules = toDelete.rules || [];
  const parentRefs = toUpdate.parent_references || [];
  const relationEndpoints = toUpdate.relation_endpoints || [];
  const inverseRefs = toUpdate.inverse_references || [];

  const isEmpty =
    !attributes.length &&
    !relations.length &&
    !constraints.length &&
    !axioms.length &&
    !rules.length &&
    !parentRefs.length &&
    !relationEndpoints.length &&
    !inverseRefs.length;

  const renderBlock = (title: string, items: string[], emptyText: string) =>
    items.length ? (
      <div className="ontology-def-impact-block">
        <div className="ontology-def-impact-block-title">
          {title}（{items.length}）
        </div>
        <ul className="ontology-def-impact-list">
          {items.map((text, idx) => (
            <li key={idx}>{text}</li>
          ))}
        </ul>
      </div>
    ) : (
      <div className="ontology-def-impact-block">
        <div className="ontology-def-impact-block-title">{title}</div>
        <div className="ontology-def-impact-empty">{emptyText}</div>
      </div>
    );

  return (
    <div className="ontology-def-impact">
      <Alert
        type="warning"
        showIcon
        message="删除会级联影响以下内容，请确认后继续"
        description="所有删除均在同一个事务内完成；确认后无法自动恢复。"
        style={{ marginBottom: 12 }}
      />
      {impact.target ? (
        <div style={{ marginBottom: 12 }}>
          删除目标：{impact.target.name || impact.target.code || '—'}
          {impact.target.code ? `（${impact.target.code}）` : ''}
        </div>
      ) : null}
      {isEmpty ? (
        <Typography.Text type="secondary">除目标本身外，无关联内容会被级联删除或更新。</Typography.Text>
      ) : (
        <>
          <div className="ontology-def-impact-grid">
            {renderBlock(
              '将删除 · 属性',
              attributes.map((a) => `${a.name || a.code || '属性'}${a.code ? `（${a.code}）` : ''}`),
              '无',
            )}
            {renderBlock(
              '将删除 · 关系',
              relations.map(
                (r) =>
                  `${r.name || r.code || '关系'}${r.code ? `（${r.code}）` : ''}${r.reason ? ` · ${r.reason}` : ''}`,
              ),
              '无',
            )}
            {renderBlock(
              '将删除 · 约束',
              constraints.map(
                (c) =>
                  `${c.name || '约束'}${c.targets?.length ? ` · ${c.targets.join('、')}` : ''}${
                    c.reason ? ` · ${c.reason}` : ''
                  }`,
              ),
              '无',
            )}
            {renderBlock(
              '将删除 · 公理',
              axioms.map(
                (a) => `${axiomKindLabel(a.kind)}${a.expression ? `：${a.expression}` : ''}${a.reason ? ` · ${a.reason}` : ''}`,
              ),
              '无',
            )}
            {renderBlock(
              '将删除 · 推理规则',
              rules.map((r) => `${r.name || r.rule_key || '规则'}${r.reason ? ` · ${r.reason}` : ''}`),
              '无',
            )}
            {renderBlock(
              '将更新 · 父类/父属性引用',
              parentRefs.map((p: any) => {
                if (p.parent_attribute || p.attribute_code) {
                  const owner = p.object_code || '';
                  const attr = p.attribute_code || '';
                  const parentAttr = p.parent_attribute || p.parent_code || '';
                  return `${owner}${attr ? `.${attr}` : ''}：父属性 ${parentAttr}`;
                }
                if (p.object_code) {
                  return `${p.object_code}${p.parent_code ? `：父类 ${p.parent_code}` : ''}`;
                }
                return JSON.stringify(p);
              }),
              '无',
            )}
            {renderBlock(
              '将更新 · 关系端点',
              relationEndpoints.map(
                (ep) => `${ep.code || ep.id || '关系'} · ${ep.field || '端点'} 移除 ${ep.removed_code || ''}`,
              ),
              '无',
            )}
            {renderBlock(
              '将更新 · 逆关系引用',
              inverseRefs.map((ref) => `${ref.code || ref.id || '关系'} 的逆关系 ${ref.inverse_code || ''} 将被清空`),
              '无',
            )}
          </div>
          {impact.summary ? (
            <div className="ontology-def-impact-summary">
              {Object.entries(impact.summary).map(([key, value]) => (
                <Tag key={key}>
                  {SUMMARY_LABELS[key] || key}：{value}
                </Tag>
              ))}
            </div>
          ) : null}
        </>
      )}
    </div>
  );
};
