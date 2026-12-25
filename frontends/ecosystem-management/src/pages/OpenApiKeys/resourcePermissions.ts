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

/** 以规范资源键（service:/knowledge_base:）为键的草稿 */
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
};

export const RESOURCE_SCOPE_BY_TYPE: Record<OpenApiResourceType, string> = {
  service: 'service',
  knowledge_base: 'knowledge_base',
};

/** 权限 resource_scopes → 资源锚点类型（与后端 SCOPE_ANCHOR_KINDS 同口径） */
const SCOPE_ANCHOR_KIND: Record<string, string> = {
  space: 'key_space',
  service: 'service',
  knowledge_base: 'knowledge_base',
  ontology: 'knowledge_base',
  data_source: 'knowledge_base',
  task: 'key_space',
};

/**
 * 是否为「空间级权限」：全部适用资源范围都落在 Key 空间（不落资源树节点）。
 * 例如创建知识库、创建领域服务；未知范围按 fail-closed 返回 false。
 */
export function isSpaceLevelPermissionScopes(scopes: string[] | undefined): boolean {
  if (!Array.isArray(scopes) || scopes.length === 0) return false;
  return scopes.every((scope) => SCOPE_ANCHOR_KIND[scope] === 'key_space');
}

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
  if (resourceType === 'knowledge_base') return `knowledge_base:${knowledgeBaseId ?? ''}`;
  return `service:${serviceId ?? ''}`;
}

export function parseResourceNodeKey(key: string): {
  resourceType: OpenApiResourceType;
  serviceId: string | null;
  knowledgeBaseId: string | null;
} {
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

/** 权限码是否适用于指定资源类型（按 resource_scopes → 锚点映射，未知码 fail-closed） */
export function isPermissionApplicableToType(
  code: string,
  resourceType: OpenApiResourceType,
  metaMap: PermissionMetaMap,
): boolean {
  if (metaMap.size === 0) return true;
  const meta = metaMap.get(code);
  if (!meta) return false;
  const anchor = RESOURCE_SCOPE_BY_TYPE[resourceType];
  return meta.resource_scopes.some((scope) => SCOPE_ANCHOR_KIND[scope] === anchor);
}

/** 全局权限中适用于某类资源的权限码（按目录顺序） */
export function applicablePermissionsForType(
  resourceType: OpenApiResourceType,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): string[] {
  if (metaMap.size === 0) return sortPermissionCodes(globalCodes, metaMap);
  return sortPermissionCodes(
    globalCodes.filter((code) =>
      isPermissionApplicableToType(code, resourceType, metaMap),
    ),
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
    const resourceType = parseResourceNodeKey(key).resourceType;
    const filtered = node.permissions.filter(
      (code) =>
        globalSet.has(code) &&
        isPermissionApplicableToType(code, resourceType, metaMap),
    );
    if (samePermissionSet(filtered, node.permissions)) {
      nodes[key] = node;
    } else {
      changed = true;
      nodes[key] = { permissions: filtered, custom: true };
    }
  });
  return changed ? { nodes } : draft;
}

export function draftFromKey(
  record: OpenApiKeyItem,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
): OpenApiResourceDraft {
  const snapshot = Array.isArray(record.resource_permissions)
    ? record.resource_permissions
    : [];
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

interface ToggleServiceLike {
  id: string;
  kb_ids: string[];
}

/** 已绑定到任一服务的知识库 ID 集合 */
export function boundKbIdsOfServices(services: ToggleServiceLike[]): Set<string> {
  const ids = new Set<string>();
  services.forEach((service) => {
    service.kb_ids.forEach((kbId) => ids.add(kbId));
  });
  return ids;
}

/** 未关联到任何领域服务的知识库 ID（按传入知识库清单顺序） */
export function unboundKbIdsOfServices(
  services: ToggleServiceLike[],
  knowledgeBases: Array<{ id: string }>,
): string[] {
  const bound = boundKbIdsOfServices(services);
  return knowledgeBases.filter((kb) => !bound.has(kb.id)).map((kb) => kb.id);
}

export function toggleServiceDraft(
  draft: OpenApiResourceDraft,
  service: ToggleServiceLike,
  checked: boolean,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
  options?: { baseline?: OpenApiResourceDraft; allServices?: ToggleServiceLike[] },
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = { ...draft.nodes };
  const serviceKey = resourceNodeKey('service', service.id, null);
  if (!checked) {
    delete nodes[serviceKey];
    const remainingServiceIds = new Set<string>();
    Object.keys(nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.serviceId) remainingServiceIds.add(parsed.serviceId);
    });
    const stillBoundKbIds = new Set<string>();
    if (options?.allServices) {
      options.allServices.forEach((item) => {
        if (!remainingServiceIds.has(item.id)) return;
        item.kb_ids.forEach((kbId) => stillBoundKbIds.add(kbId));
      });
    } else if (remainingServiceIds.size > 0) {
      // 缺少全量服务绑定信息时保守保留，避免误删仍被其他服务引用的知识库节点
      service.kb_ids.forEach((kbId) => stillBoundKbIds.add(kbId));
    }
    service.kb_ids.forEach((kbId) => {
      if (stillBoundKbIds.has(kbId)) return;
      delete nodes[resourceNodeKey('knowledge_base', null, kbId)];
    });
    return { nodes };
  }

  const baseline = options?.baseline;
  if (baseline) {
    if (baseline.nodes[serviceKey]) nodes[serviceKey] = baseline.nodes[serviceKey];
    service.kb_ids.forEach((kbId) => {
      const kbKey = resourceNodeKey('knowledge_base', null, kbId);
      if (baseline.nodes[kbKey]) nodes[kbKey] = baseline.nodes[kbKey];
    });
    return { nodes };
  }

  if (!nodes[serviceKey]) {
    nodes[serviceKey] = {
      permissions: defaultPermissionsForType('service', globalCodes, metaMap),
      custom: false,
    };
  }
  service.kb_ids.forEach((kbId) => {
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

export function toggleKbDraft(
  draft: OpenApiResourceDraft,
  kbId: string,
  checked: boolean,
  globalCodes: string[],
  metaMap: PermissionMetaMap,
  options?: { baseline?: OpenApiResourceDraft },
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = { ...draft.nodes };
  const kbKey = resourceNodeKey('knowledge_base', null, kbId);
  if (!checked) {
    delete nodes[kbKey];
    return { nodes };
  }
  const baseline = options?.baseline;
  if (baseline) {
    if (baseline.nodes[kbKey]) nodes[kbKey] = baseline.nodes[kbKey];
    return { nodes };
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
  unboundKbIds: string[] = [],
): OpenApiResourceDraft {
  const nodes: Record<string, ResourcePermissionNode> = {};
  const kbIds = new Set<string>(unboundKbIds);
  services.forEach((service) => {
    nodes[resourceNodeKey('service', service.id, null)] = {
      permissions: defaultPermissionsForType('service', globalCodes, metaMap),
      custom: false,
    };
    service.kb_ids.forEach((kbId) => kbIds.add(kbId));
  });
  kbIds.forEach((kbId) => {
    nodes[resourceNodeKey('knowledge_base', null, kbId)] = {
      permissions: defaultPermissionsForType('knowledge_base', globalCodes, metaMap),
      custom: false,
    };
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
  globalPermissions: string[] = [],
): { highRisk: string[]; write: string[] } {
  const existing = snapshotMap(baseline?.resource_permissions);
  const existingGlobal = new Set(baseline?.permissions ?? []);
  const highRisk = new Set<string>();
  const write = new Set<string>();
  const recordRisk = (code: string) => {
    const flags = metaMap.get(code)?.confirmation_flags ?? [];
    if (flags.includes('high_risk')) highRisk.add(code);
    if (flags.includes('write')) write.add(code);
  };
  Object.entries(draft.nodes).forEach(([key, node]) => {
    const held = existing.get(key) ?? new Set<string>();
    node.permissions.forEach((code) => {
      if (held.has(code)) return;
      recordRisk(code);
    });
  });
  // 空间级权限不落资源节点，需按全局权限差量纳入确认范围
  globalPermissions.forEach((code) => {
    if (existingGlobal.has(code)) return;
    recordRisk(code);
  });
  return {
    highRisk: sortPermissionCodes(Array.from(highRisk), metaMap),
    write: sortPermissionCodes(Array.from(write), metaMap),
  };
}

export function originalSnapshotMap(
  record: OpenApiKeyItem,
): Map<string, Set<string>> {
  return snapshotMap(record.resource_permissions);
}
