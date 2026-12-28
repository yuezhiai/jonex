import React, { useMemo } from 'react';
import { Empty, Tooltip } from 'antd';
import type { OntologyRelationDefinition } from '@/api/ontologyDefinitions';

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


export default RelationGraph;
