/**
 * 多源视图的实体节点：**只读**。与编辑画布的 EntityNode 同款外形
 * （头部名字 + 属性预览 6 条），加了来源徽章与所属概念行；拖拽/连线/展开
 * 一概不挂——只读先行，属性展开要看请回单源画布。
 */
import type { ReactNode } from 'react';
import { Handle, Position, type Node, type NodeProps } from '@xyflow/react';
import { useTranslation } from 'react-i18next';

import { AttributeRow, splitNodeAttributes } from '../components/entityAttributes.js';
import type { MultiSourceEntity } from './model.js';

export interface MultiSourceNodeData extends Record<string, unknown> {
  entity: MultiSourceEntity;
  /** 源色（与区域框同色） */
  color: string;
  /** 是否展开全部属性（只读查看，不进入编辑画布） */
  expanded?: boolean;
  onToggle?: (id: string) => void;
}

export type MultiSourceNodeType = Node<MultiSourceNodeData, 'msEntity'>;

export function MultiSourceEntityNode({ data }: NodeProps<MultiSourceNodeType>): ReactNode {
  const { t } = useTranslation();
  const { entity, color, expanded = false, onToggle } = data;
  const { visible, rest } = splitNodeAttributes(entity.attributes);
  const attributes = expanded ? entity.attributes : visible;
  const managedTitle = entity.managed
    ? `${entity.managed.sourceSchema || ''}.${entity.managed.sourceTable || ''}`
    : undefined;

  return (
    <div className="ms-node">
      <Handle type="target" position={Position.Left} />
      <div className="ms-node-header">
        <strong>{entity.displayName || entity.name}</strong>
        <span className="ms-node-badge" style={{ background: color }}>{entity.sourceName}</span>
        {entity.managed ? (
          <span className="ms-node-managed" title={managedTitle}>
            {t('managedIngestion.entry')}
          </span>
        ) : null}
      </div>
      <code className="ms-node-code">{entity.name}</code>
      <div className="ms-node-attributes">
        {attributes.length
          ? attributes.map((attribute) => <AttributeRow key={attribute.id} attribute={attribute} />)
          : <span className="node-empty">—</span>}
      </div>
      {rest.length > 0 || expanded ? (
        <button
          type="button"
          className="ms-node-more"
          title={expanded ? '收起属性' : '展开全部属性'}
          onClick={(event) => {
            event.stopPropagation();
            onToggle?.(entity.id);
          }}
        >
          {expanded ? '收起' : `+${rest.length}`}
        </button>
      ) : null}
      {entity.concepts.length ? (
        <div className="ms-node-concepts">
          {entity.concepts.map((name) => <span key={name} className="ms-node-concept">{name}</span>)}
        </div>
      ) : null}
      <Handle type="source" position={Position.Right} />
    </div>
  );
}
