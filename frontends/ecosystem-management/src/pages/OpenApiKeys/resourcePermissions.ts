import type {
  OpenApiKeyItem,
  OpenApiResourcePermission,
  OpenApiResourcePermissionInput,
  OpenApiResourceType,
} from '@/api/openApiKeys';
import type {
  OpenApiPermissionCategory,
  OpenApiPermissionItem,
} from '@/api/openApiPermissions';
import { samePermissionSet } from './permissionUtils';

export interface ResourcePermissionNode {
  permissions: string[];
  /** false = 沿用默认权限；true = 自定义 */
  custom: boolean;
}

/** 以规范资源键（service:/knowledge_base:/service_kb:）为键的草稿 */
export interface OpenApiResourceDraft {
  nodes: Record<string, ResourcePermissionNode>;
}

export interface PermissionMeta {
  code: string;
  order: number;
  resource_scopes: string[];
  risk_level: 'normal' | 'high';
  confirmation_flags: string[];
  implemented: boolean;
  grantable: boolean;
}

export type PermissionMetaMap = Map<string, PermissionMeta>;

const RESOURCE_TYPE_ORDER: Record<OpenApiResourceType, number> = {
  service: 0,
  knowledge_base: 1,
  service_kb: 2,
};

export const RESOURCE_SCOPE_BY_TYPE: Record<OpenApiResourceType, string> = {
  service: 'service',
  knowledge_base: 'knowledge_base',
  service_kb: 'service_kb',
};

/** 权限 resource_scopes → 资源锚点类型（与后端 SCOPE_ANCHOR_KINDS 同口径） */
const SCOPE_ANCHOR_KIND: Record<string, string> = {
  space: 'key_space',
  service: 'service',
  knowledge_base: 'knowledge_base',
  service_kb: 'service_kb',
  ontology: 'knowledge_base',
  data_source: 'knowledge_base',
  task: 'key_space',
};

export function buildPermissionMetaMap(
  categories: OpenApiPermissionCategory[],
): PermissionMetaMap {
  const map: PermissionMetaMap = new Map();
  let order = 0;
  categories.forEach((category) => {
    category.items.forEach((item) => {
      order += 1;
      const riskLevel = item.risk_level ?? 'normal';
      const confirmationFlags = Array.isArray(item.confirmation_flags)
        ? [...item.confirmation_flags]
        : riskLevel === 'high'
          ? ['high_risk', 'write']
          : [];
      map.set(item.code, {
        code: item.code,
        order,
        resource_scopes: Array.isArray(item.resource_scopes) ? item.resource_scopes : [],
        risk_level: riskLevel,
        confirmation_flags: confirmationFlags,
        implemented: item.implemented !== false,
        grantable: item.grantable !== false,
      });
    });
  });
  return map;
}

export function buildPermissionItemMap(
  categories: OpenApiPermissionCategory[],
): Map<string, OpenApiPermissionItem> {
  const map = new Map<string, OpenApiPermissionItem>();
  categories.forEach((category) => {
    category.items.forEach((item) => map.set(item.code, item));
  });
  return map;
}

export function resourceNodeKey(
  resourceType: OpenApiResourceType,
  serviceId?: string | null,
  knowledgeBaseId?: string | null,
): string {
  if (resourceType === 'service') return `service:${serviceId ?? ''}`;
  if (resourceType === 'knowledge_base') return `knowledge_base:${knowledgeBaseId ?? ''}`;
  return `service_kb:${serviceId ?? ''}::${knowledgeBaseId ?? ''}`;
}

export function parseResourceNodeKey(key: string): {
  resourceType: OpenApiResourceType;
  serviceId: string | null;
  knowledgeBaseId: string | null;
} {
  if (key.startsWith('service_kb:')) {
    const rest = key.slice('service_kb:'.length);
    const index = rest.indexOf('::');
    return {
      resourceType: 'service_kb',
      serviceId: rest.slice(0, index),
      knowledgeBaseId: rest.slice(index + 2),
    };
  }
  if (key.startsWith('knowledge_base:')) {
    return {
      resourceType: 'knowledge_base',
      serviceId: null,
      knowledgeBaseId: key.slice('knowledge_base:'.length),
    };
  }
  return {
    resourceType: 'service',
    serviceId: key.slice('service:'.length),
    knowledgeBaseId: null,
  };
}

export function sortPermissionCodes(
  codes: string[],
  metaMap: PermissionMetaMap,
): string[] {
  const unique = Array.from(new Set(codes));
  return unique.sort((a, b) => {
    const ay = metaMap.get(a)?.order ?? Number.MAX_SAFE_INTEGER;
    const by = metaMap.get(b)?.order ?? Number.MAX_SAFE_INTEGER;
    if (ay !== by) return ay - by;
    return a.localeCompare(b);
  });
}

/** 全局权限中适用于某类资源的权限码（按目录顺序） */
export function applicablePermissionsForType(
  resourceType: OpenApiResourceType,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): string[] {
  if (metaMap.size === 0) return sortPermissionCodes(globalCodes, metaMap);
  const anchor = RESOURCE_SCOPE_BY_TYPE[resourceType];
  return sortPermissionCodes(
    globalCodes.filter((code) => {
      const meta = metaMap.get(code);
      if (!meta) return false;
      return meta.resource_scopes.some(
        (scope) => SCOPE_ANCHOR_KIND[scope] === anchor,
      );
    }),
    metaMap,
  );
}

export function defaultPermissionsForType(
  resourceType: OpenApiResourceType,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): string[] {
  return applicablePermissionsForType(resourceType, globalCodes, metaMap);
}

function defaultPermissionsForKey(
  key: string,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): string[] {
  return defaultPermissionsForType(
    parseResourceNodeKey(key).resourceType,
    globalCodes,
    metaMap,
  );
}

/** 继承节点跟随全局权限重算；自定义节点保持不变 */
export function syncInheritedNodes(
  draft: OpenApiResourceDraft,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  if (metaMap.size === 0) return draft;
  let changed = false;
  const nodes: Record<string, ResourcePermissionNode> = {};
  Object.entries(draft.nodes).forEach(([key, node]) => {
    if (node.custom) {
      nodes[key] = node;
      return;
    }
    const nextPermissions = defaultPermissionsForKey(key, globalCodes, metaMap);
    if (samePermissionSet(nextPermissions, node.permissions)) {
      nodes[key] = node;
      return;
    }
    changed = true;
    nodes[key] = { permissions: nextPermissions, custom: false };
  });
  return changed ? { nodes } : draft;
}

/** 复核终态收敛：继承节点跟随默认；自定义节点只保留仍存在的全局权限（只减不增） */
export function syncReviewNodesWithGlobal(
  draft: OpenApiResourceDraft,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  if (metaMap.size === 0) return draft;
  const globalSet = new Set(globalCodes);
  let changed = false;
  const nodes: Record<string, ResourcePermissionNode> = {};
  Object.entries(draft.nodes).forEach(([key, node]) => {
    if (!node.custom) {
      const nextPermissions = defaultPermissionsForKey(key, globalCodes, metaMap);
      if (samePermissionSet(nextPermissions, node.permissions)) {
        nodes[key] = node;
      } else {
        changed = true;
        nodes[key] = { permissions: nextPermissions, custom: false };
      }
      return;
    }
    const filtered = node.permissions.filter((code) => globalSet.has(code));
    if (samePermissionSet(filtered, node.permissions)) {
      nodes[key] = node;
    } else {
      changed = true;
      nodes[key] = { permissions: filtered, custom: true };
    }
  });
  return changed ? { nodes } : draft;
}

function legacyFallbackNodes(
  record: OpenApiKeyItem,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = {};
  const globalSet = new Set(globalCodes);
  const addNode = (key: string, permissions: string[]) => {
    if (nodes[key]) return;
    const defaultCodes = defaultPermissionsForKey(key, globalCodes, metaMap);
    nodes[key] = {
      permissions,
      custom: !samePermissionSet(permissions, defaultCodes),
    };
  };
  const serviceLevels = new Map(
    (record.service_permissions ?? []).map((grant) => [
      grant.service_id,
      grant.permission_level,
    ]),
  );
  (record.service_permissions ?? []).forEach((grant) => {
    addNode(
      resourceNodeKey('service', grant.service_id, null),
      globalSet.has('knowledge.resource_read') ? ['knowledge.resource_read'] : [],
    );
  });
  const kbIds = new Set<string>();
  (record.kb_grants ?? []).forEach((grant) => {
    const callable = serviceLevels.get(grant.service_id) === 'call';
    addNode(
      resourceNodeKey('service_kb', grant.service_id, grant.knowledge_base_id),
      callable && globalSet.has('knowledge.search_qa') ? ['knowledge.search_qa'] : [],
    );
    kbIds.add(grant.knowledge_base_id);
    if (grant.can_write === 1) {
      addNode(
        resourceNodeKey('knowledge_base', null, grant.knowledge_base_id),
        globalSet.has('document.write') ? ['document.write'] : [],
      );
    }
  });
  kbIds.forEach((kbId) => {
    const key = resourceNodeKey('knowledge_base', null, kbId);
    if (!nodes[key] && globalSet.has('document.write')) {
      addNode(key, []);
    }
  });
  return { nodes };
}

export function draftFromKey(
  record: OpenApiKeyItem,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  const snapshot = Array.isArray(record.resource_permissions)
    ? record.resource_permissions
    : null;
  if (!snapshot || (record.permission_model === 'legacy' && snapshot.length === 0)) {
    return legacyFallbackNodes(record, globalCodes, metaMap);
  }
  const nodes: Record<string, ResourcePermissionNode> = {};
  snapshot.forEach((item) => {
    const key = resourceNodeKey(
      item.resource_type,
      item.service_id,
      item.knowledge_base_id,
    );
    const permissions = sortPermissionCodes(item.permissions ?? [], metaMap);
    const existing = nodes[key];
    if (existing) {
      existing.permissions = sortPermissionCodes(
        [...existing.permissions, ...permissions],
        metaMap,
      );
      return;
    }
    const defaultCodes = defaultPermissionsForKey(key, globalCodes, metaMap);
    nodes[key] = {
      permissions,
      custom:
        typeof item.custom === 'boolean'
          ? item.custom
          : !samePermissionSet(permissions, defaultCodes),
    };
  });
  return { nodes };
}

export function serializeResourcePermissions(
  draft: OpenApiResourceDraft,
  metaMap: PermissionMetaMap,
): OpenApiResourcePermissionInput[] {
  return Object.entries(draft.nodes)
    .map(([key, node]): OpenApiResourcePermissionInput => {
      const parsed = parseResourceNodeKey(key);
      return {
        resource_type: parsed.resourceType,
        service_id: parsed.serviceId,
        knowledge_base_id: parsed.knowledgeBaseId,
        permissions: sortPermissionCodes(node.permissions, metaMap),
        custom: node.custom,
      };
    })
    .sort((a, b) => {
      const typeDiff =
        (RESOURCE_TYPE_ORDER[a.resource_type] ?? 99) -
        (RESOURCE_TYPE_ORDER[b.resource_type] ?? 99);
      if (typeDiff !== 0) return typeDiff;
      const serviceDiff = (a.service_id ?? '').localeCompare(b.service_id ?? '');
      if (serviceDiff !== 0) return serviceDiff;
      return (a.knowledge_base_id ?? '').localeCompare(b.knowledge_base_id ?? '');
    });
}

function snapshotMap(
  items: OpenApiResourcePermission[] | undefined,
): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();
  (items ?? []).forEach((item) => {
    const key = resourceNodeKey(
      item.resource_type,
      item.service_id,
      item.knowledge_base_id,
    );
    const set = map.get(key) ?? new Set<string>();
    (item.permissions ?? []).forEach((code) => set.add(code));
    map.set(key, set);
  });
  return map;
}

/** 比较生效权限快照（含继承/自定义模式，忽略权限顺序），用于判断是否需要提交资源权限 */
export function sameResourceDraft(
  a: OpenApiResourceDraft,
  b: OpenApiResourceDraft,
): boolean {
  const aKeys = Object.keys(a.nodes);
  const bKeys = Object.keys(b.nodes);
  if (aKeys.length !== bKeys.length) return false;
  return aKeys.every((key) => {
    const bNode = b.nodes[key];
    if (!bNode) return false;
    const aNode = a.nodes[key];
    return (
      aNode.custom === bNode.custom &&
      samePermissionSet(aNode.permissions, bNode.permissions)
    );
  });
}

export function resourceDraftFromRecord(
  record: OpenApiKeyItem,
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = {};
  snapshotMap(record.resource_permissions).forEach((permissions, key) => {
    const list = sortPermissionCodes(Array.from(permissions), metaMap);
    const defaultCodes = defaultPermissionsForKey(
      key,
      record.permissions ?? [],
      metaMap,
    );
    nodes[key] = {
      permissions: list,
      custom: !samePermissionSet(list, defaultCodes),
    };
  });
  return { nodes };
}

export function resourceDraftSummary(draft: OpenApiResourceDraft): {
  services: number;
  kbs: number;
} {
  const serviceIds = new Set<string>();
  const kbIds = new Set<string>();
  Object.keys(draft.nodes).forEach((key) => {
    const parsed = parseResourceNodeKey(key);
    if (parsed.serviceId) serviceIds.add(parsed.serviceId);
    if (parsed.knowledgeBaseId) kbIds.add(parsed.knowledgeBaseId);
  });
  return { services: serviceIds.size, kbs: kbIds.size };
}

export function hasAnyResourceNode(draft: OpenApiResourceDraft): boolean {
  return Object.keys(draft.nodes).length > 0;
}

function removeOrphanKbNodes(
  nodes: Record<string, ResourcePermissionNode>,
): Record<string, ResourcePermissionNode> {
  const referenced = new Set<string>();
  Object.keys(nodes).forEach((key) => {
    const parsed = parseResourceNodeKey(key);
    if (parsed.resourceType === 'service_kb' && parsed.knowledgeBaseId) {
      referenced.add(parsed.knowledgeBaseId);
    }
  });
  const next: Record<string, ResourcePermissionNode> = {};
  Object.entries(nodes).forEach(([key, node]) => {
    const parsed = parseResourceNodeKey(key);
    if (
      parsed.resourceType === 'knowledge_base' &&
      parsed.knowledgeBaseId &&
      !referenced.has(parsed.knowledgeBaseId)
    ) {
      return;
    }
    next[key] = node;
  });
  return next;
}

interface ToggleServiceLike {
  id: string;
  kb_ids: string[];
}

export function toggleServiceDraft(
  draft: OpenApiResourceDraft,
  service: ToggleServiceLike,
  checked: boolean,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
  options?: { baseline?: OpenApiResourceDraft },
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = { ...draft.nodes };
  if (!checked) {
    delete nodes[resourceNodeKey('service', service.id, null)];
    Object.keys(nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.resourceType === 'service_kb' && parsed.serviceId === service.id) {
        delete nodes[key];
      }
    });
    return { nodes: removeOrphanKbNodes(nodes) };
  }

  const baseline = options?.baseline;
  if (baseline) {
    const serviceKey = resourceNodeKey('service', service.id, null);
    if (baseline.nodes[serviceKey]) nodes[serviceKey] = baseline.nodes[serviceKey];
    Object.keys(baseline.nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.serviceId !== service.id) return;
      if (parsed.resourceType === 'service_kb') {
        nodes[key] = baseline.nodes[key];
        const kbKey = resourceNodeKey('knowledge_base', null, parsed.knowledgeBaseId);
        if (baseline.nodes[kbKey]) nodes[kbKey] = baseline.nodes[kbKey];
      }
    });
    return { nodes };
  }

  const serviceKey = resourceNodeKey('service', service.id, null);
  if (!nodes[serviceKey]) {
    nodes[serviceKey] = {
      permissions: defaultPermissionsForType('service', globalCodes, metaMap),
      custom: false,
    };
  }
  service.kb_ids.forEach((kbId) => {
    const pairKey = resourceNodeKey('service_kb', service.id, kbId);
    if (!nodes[pairKey]) {
      nodes[pairKey] = {
        permissions: defaultPermissionsForType('service_kb', globalCodes, metaMap),
        custom: false,
      };
    }
    const kbKey = resourceNodeKey('knowledge_base', null, kbId);
    if (!nodes[kbKey]) {
      nodes[kbKey] = {
        permissions: defaultPermissionsForType('knowledge_base', globalCodes, metaMap),
        custom: false,
      };
    }
  });
  return { nodes };
}

export function toggleKbPairDraft(
  draft: OpenApiResourceDraft,
  serviceId: string,
  kbId: string,
  checked: boolean,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
  options?: { baseline?: OpenApiResourceDraft },
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = { ...draft.nodes };
  const pairKey = resourceNodeKey('service_kb', serviceId, kbId);
  const kbKey = resourceNodeKey('knowledge_base', null, kbId);
  if (!checked) {
    delete nodes[pairKey];
    return { nodes: removeOrphanKbNodes(nodes) };
  }
  const baseline = options?.baseline;
  if (baseline) {
    if (baseline.nodes[pairKey]) nodes[pairKey] = baseline.nodes[pairKey];
    if (baseline.nodes[kbKey]) nodes[kbKey] = baseline.nodes[kbKey];
    return { nodes };
  }
  if (!nodes[pairKey]) {
    nodes[pairKey] = {
      permissions: defaultPermissionsForType('service_kb', globalCodes, metaMap),
      custom: false,
    };
  }
  if (!nodes[kbKey]) {
    nodes[kbKey] = {
      permissions: defaultPermissionsForType('knowledge_base', globalCodes, metaMap),
      custom: false,
    };
  }
  return { nodes };
}

export function buildFullGrantDraft(
  services: ToggleServiceLike[],
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = {};
  services.forEach((service) => {
    nodes[resourceNodeKey('service', service.id, null)] = {
      permissions: defaultPermissionsForType('service', globalCodes, metaMap),
      custom: false,
    };
    service.kb_ids.forEach((kbId) => {
      nodes[resourceNodeKey('service_kb', service.id, kbId)] = {
        permissions: defaultPermissionsForType('service_kb', globalCodes, metaMap),
        custom: false,
      };
      nodes[resourceNodeKey('knowledge_base', null, kbId)] = {
        permissions: defaultPermissionsForType('knowledge_base', globalCodes, metaMap),
        custom: false,
      };
    });
  });
  return { nodes };
}

export function updateNodePermissions(
  draft: OpenApiResourceDraft,
  key: string,
  selected: string[],
  defaultCodes: string[],
  metaMap: PermissionMetaMap,
  /** 显式模式：true 时即便勾选集等于默认集合也保存为自定义；缺省时按集合差异推断 */
  custom?: boolean,
): OpenApiResourceDraft {
  const isCustom =
    typeof custom === 'boolean' ? custom : !samePermissionSet(selected, defaultCodes);
  const permissions = isCustom
    ? sortPermissionCodes(selected, metaMap)
    : sortPermissionCodes(defaultCodes, metaMap);
  return {
    nodes: {
      ...draft.nodes,
      [key]: { permissions, custom: isCustom },
    },
  };
}

/** 默认权限完全是当前生效权限的子集时，才允许自定义态切回继承态 */
export function canSwitchToInherited(
  defaultCodes: string[],
  currentCodes: string[],
): boolean {
  if (defaultCodes.length === 0) return false;
  const current = new Set(currentCodes);
  return defaultCodes.every((code) => current.has(code));
}

export function collectAddedRiskPermissions(
  draft: OpenApiResourceDraft,
  baseline: OpenApiKeyItem | null,
  metaMap: PermissionMetaMap,
): { highRisk: string[]; write: string[] } {
  const existing = snapshotMap(
    baseline?.permission_model === 'resource' ? baseline.resource_permissions : undefined,
  );
  const highRisk = new Set<string>();
  const write = new Set<string>();
  Object.entries(draft.nodes).forEach(([key, node]) => {
    const held = existing.get(key) ?? new Set<string>();
    node.permissions.forEach((code) => {
      if (held.has(code)) return;
      const flags = metaMap.get(code)?.confirmation_flags ?? [];
      if (flags.includes('high_risk')) highRisk.add(code);
      if (flags.includes('write')) write.add(code);
    });
  });
  return {
    highRisk: sortPermissionCodes(Array.from(highRisk), metaMap),
    write: sortPermissionCodes(Array.from(write), metaMap),
  };
}

/** 按全局权限集合新增差量识别高风险与写入类权限（legacy 等无每资源快照的路径） */
export function collectAddedRiskFromCodes(
  codes: string[],
  baselineCodes: string[],
  metaMap: PermissionMetaMap,
): { highRisk: string[]; write: string[] } {
  const held = new Set(baselineCodes);
  const highRisk = new Set<string>();
  const write = new Set<string>();
  codes.forEach((code) => {
    if (held.has(code)) return;
    const flags = metaMap.get(code)?.confirmation_flags ?? [];
    if (flags.includes('high_risk')) highRisk.add(code);
    if (flags.includes('write')) write.add(code);
  });
  return {
    highRisk: sortPermissionCodes(Array.from(highRisk), metaMap),
    write: sortPermissionCodes(Array.from(write), metaMap),
  };
}

/** 取单个权限码在某类确认标记下的归类（如 legacy 知识库写入变更） */
export function confirmationCodesForFlag(
  code: string,
  flag: 'high_risk' | 'write' | 'destructive',
  metaMap: PermissionMetaMap,
): boolean {
  return (metaMap.get(code)?.confirmation_flags ?? []).includes(flag);
}

export function originalSnapshotMap(
  record: OpenApiKeyItem,
): Map<string, Set<string>> {
  return snapshotMap(record.resource_permissions);
}
