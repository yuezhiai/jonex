import type {
  DefinitionTreeGroup,
  OntologyAttributeDefinition,
} from '@/api/ontologyDefinitions';

export interface AttrRow extends OntologyAttributeDefinition {
  _source: 'self' | 'inherited';
  _depth: number;
  _key: string;
}

export function firstTreeCode(groups: DefinitionTreeGroup[]): string | null {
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
export function orderAttributes(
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
