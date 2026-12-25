import { describe, expect, it } from 'vitest';
import type { OpenApiKeyItem } from '@/api/openApiKeys';
import type { OpenApiPermissionCategory } from '@/api/openApiPermissions';
import {
  applicablePermissionsForType,
  buildFullGrantDraft,
  buildPermissionMetaMap,
  canSwitchToInherited,
  collectAddedRiskPermissions,
  draftFromKey,
  isPermissionApplicableToType,
  isSpaceLevelPermissionScopes,
  parseResourceNodeKey,
  resourceNodeKey,
  sameResourceDraft,
  serializeResourcePermissions,
  syncInheritedNodes,
  toggleKbDraft,
  toggleServiceDraft,
  unboundKbIdsOfServices,
  updateNodePermissions,
  type OpenApiResourceDraft,
} from '../resourcePermissions';

const categories: OpenApiPermissionCategory[] = [
  {
    code: 'knowledge_resource',
    name: '知识资源',
    names: {},
    order: 1,
    count: 3,
    items: [
      {
        code: 'knowledge.resource_read',
        name: '读取资源',
        names: {},
        name_key: '',
        category_code: 'knowledge_resource',
        order: 1,
        actions: [],
        selectable: true,
        resource_scopes: ['service', 'knowledge_base'],
        risk_level: 'normal',
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
      {
        code: 'knowledge.kb_create',
        name: '创建知识库',
        names: {},
        name_key: '',
        category_code: 'knowledge_resource',
        order: 2,
        actions: [],
        selectable: true,
        resource_scopes: ['space'],
        risk_level: 'high',
        confirmation_flags: ['high_risk', 'write'],
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
      {
        code: 'document.write',
        name: '写入文档',
        names: {},
        name_key: '',
        category_code: 'knowledge_resource',
        order: 3,
        actions: [],
        selectable: true,
        resource_scopes: ['knowledge_base'],
        risk_level: 'high',
        confirmation_flags: ['high_risk', 'write', 'destructive'],
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
    ],
  },
  {
    code: 'knowledge_service',
    name: '知识服务',
    names: {},
    order: 2,
    count: 3,
    items: [
      {
        code: 'service.create',
        name: '创建领域服务',
        names: {},
        name_key: '',
        category_code: 'knowledge_service',
        order: 1,
        actions: [],
        selectable: true,
        resource_scopes: ['space'],
        risk_level: 'high',
        confirmation_flags: ['high_risk', 'write'],
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
      {
        code: 'knowledge.search_qa',
        name: '问答检索',
        names: {},
        name_key: '',
        category_code: 'knowledge_service',
        order: 2,
        actions: [],
        selectable: true,
        resource_scopes: ['service'],
        risk_level: 'normal',
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
      {
        code: 'knowledge.ask_data',
        name: '智能问数',
        names: {},
        name_key: '',
        category_code: 'knowledge_service',
        order: 3,
        actions: [],
        selectable: true,
        resource_scopes: ['service'],
        risk_level: 'normal',
        implemented: true,
        grantable: true,
        runtime_actions: [],
      },
    ],
  },
];

const metaMap = buildPermissionMetaMap(categories);

const service = { id: 'svc_1', kb_ids: ['kb_1'] };

const record: OpenApiKeyItem = {
  id: 'key_1',
  name: '资源 Key',
  note: null,
  key_prefix: 'yxa_test',
  space_id: 'space_1',
  permissions: ['knowledge.resource_read', 'document.write', 'knowledge.search_qa'],
  permissions_initialized: true,
  resource_permissions: [
    {
      resource_type: 'service',
      service_id: 'svc_1',
      knowledge_base_id: null,
      permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
      custom: false,
    },
    {
      resource_type: 'knowledge_base',
      service_id: null,
      knowledge_base_id: 'kb_1',
      permissions: ['document.write'],
      custom: true,
    },
  ],
  status: 'active',
  review_status: 'normal',
  client_request_id: null,
  created_by: null,
  created_by_name: null,
  created_at: null,
  expires_at: null,
  disabled_at: null,
  revoked_at: null,
  revoked_by: null,
  last_used_at: null,
  last_used_ip: null,
};

describe('resourcePermissions', () => {
  it('从响应还原两类规范节点并保留 custom 状态', () => {
    const draft = draftFromKey(record, record.permissions, metaMap);
    expect(Object.keys(draft.nodes).sort()).toEqual([
      'knowledge_base:kb_1',
      'service:svc_1',
    ]);
    expect(draft.nodes['service:svc_1'].custom).toBe(false);
    expect(draft.nodes['knowledge_base:kb_1']).toEqual({
      permissions: ['document.write'],
      custom: true,
    });
    expect(parseResourceNodeKey('knowledge_base:kb_1')).toEqual({
      resourceType: 'knowledge_base',
      serviceId: null,
      knowledgeBaseId: 'kb_1',
    });
    expect(parseResourceNodeKey('service:svc_1')).toEqual({
      resourceType: 'service',
      serviceId: 'svc_1',
      knowledgeBaseId: null,
    });
  });

  it('draftFromKey 只按 resource_permissions 生成，忽略残留旧字段且空快照得空节点', () => {
    const withLegacyResidue = {
      ...record,
      permission_model: 'legacy',
      service_permissions: [{ service_id: 'svc_legacy', permission_level: 'call' }],
      kb_grants: [
        { service_id: 'svc_legacy', knowledge_base_id: 'kb_legacy', can_write: 1 },
      ],
    } as unknown as OpenApiKeyItem;
    const draft = draftFromKey(withLegacyResidue, record.permissions, metaMap);
    expect(Object.keys(draft.nodes).sort()).toEqual([
      'knowledge_base:kb_1',
      'service:svc_1',
    ]);
    expect(draft.nodes['service:svc_legacy']).toBeUndefined();
    expect(draft.nodes['knowledge_base:kb_legacy']).toBeUndefined();

    const emptySnapshot = {
      ...record,
      permission_model: 'legacy',
      resource_permissions: [],
      service_permissions: [{ service_id: 'svc_legacy', permission_level: 'call' }],
      kb_grants: [
        { service_id: 'svc_legacy', knowledge_base_id: 'kb_legacy', can_write: 1 },
      ],
    } as unknown as OpenApiKeyItem;
    expect(draftFromKey(emptySnapshot, record.permissions, metaMap)).toEqual({ nodes: {} });

    const missingSnapshot = {
      ...record,
      permission_model: 'legacy',
      resource_permissions: undefined,
      service_permissions: [{ service_id: 'svc_legacy', permission_level: 'call' }],
      kb_grants: [
        { service_id: 'svc_legacy', knowledge_base_id: 'kb_legacy', can_write: 1 },
      ],
    } as unknown as OpenApiKeyItem;
    expect(draftFromKey(missingSnapshot, record.permissions, metaMap)).toEqual({ nodes: {} });
  });

  it('draftFromKey 合并重复资源键并排序权限码，custom 缺失时按默认权限推导', () => {
    const duplicated = {
      ...record,
      resource_permissions: [
        {
          resource_type: 'service',
          service_id: 'svc_1',
          knowledge_base_id: null,
          permissions: ['knowledge.search_qa', 'knowledge.resource_read'],
        },
        {
          resource_type: 'service',
          service_id: 'svc_1',
          knowledge_base_id: null,
          permissions: ['knowledge.resource_read'],
        },
        {
          resource_type: 'knowledge_base',
          service_id: null,
          knowledge_base_id: 'kb_1',
          permissions: ['knowledge.resource_read', 'document.write'],
        },
      ],
    } as unknown as OpenApiKeyItem;
    const draft = draftFromKey(duplicated, record.permissions, metaMap);
    expect(draft.nodes['service:svc_1']).toEqual({
      permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
      custom: false,
    });
    expect(draft.nodes['knowledge_base:kb_1']).toEqual({
      permissions: ['knowledge.resource_read', 'document.write'],
      custom: false,
    });
  });

  it('勾选服务创建服务与绑定知识库节点，取消知识库仅移除知识库节点', () => {
    const globalCodes = record.permissions;
    const selected = toggleServiceDraft(
      { nodes: {} },
      service,
      true,
      globalCodes,
      metaMap,
    );
    expect(Object.keys(selected.nodes).sort()).toEqual([
      'knowledge_base:kb_1',
      'service:svc_1',
    ]);
    expect(selected.nodes['service:svc_1'].permissions).toEqual([
      'knowledge.resource_read',
      'knowledge.search_qa',
    ]);
    expect(selected.nodes['knowledge_base:kb_1'].permissions).toEqual([
      'knowledge.resource_read',
      'document.write',
    ]);

    const unselected = toggleKbDraft(selected, 'kb_1', false, globalCodes, metaMap);
    expect(unselected.nodes['knowledge_base:kb_1']).toBeUndefined();
    expect(unselected.nodes['service:svc_1']).toBeDefined();

    const serviceUnselected = toggleServiceDraft(
      selected,
      service,
      false,
      globalCodes,
      metaMap,
      { allServices: [service] },
    );
    expect(serviceUnselected.nodes).toEqual({});
  });

  it('取消共享知识库绑定的其中一个服务时保留仍被其他已选服务引用的知识库节点', () => {
    const sharedA = { id: 'svc_a', kb_ids: ['kb_shared'] };
    const sharedB = { id: 'svc_b', kb_ids: ['kb_shared'] };
    const globalCodes = record.permissions;
    let draft = toggleServiceDraft({ nodes: {} }, sharedA, true, globalCodes, metaMap);
    draft = toggleServiceDraft(draft, sharedB, true, globalCodes, metaMap);
    const afterUncheckA = toggleServiceDraft(
      draft,
      sharedA,
      false,
      globalCodes,
      metaMap,
      { allServices: [sharedA, sharedB] },
    );
    expect(afterUncheckA.nodes['service:svc_b']).toBeDefined();
    expect(afterUncheckA.nodes['knowledge_base:kb_shared']).toBeDefined();
    expect(afterUncheckA.nodes['service:svc_a']).toBeUndefined();
  });

  it('未关联知识库可独立勾选为 knowledge_base 节点，并进入全量授权', () => {
    const globalCodes = record.permissions;
    const selected = toggleKbDraft(
      { nodes: {} },
      'kb_unbound',
      true,
      globalCodes,
      metaMap,
    );
    expect(Object.keys(selected.nodes)).toEqual(['knowledge_base:kb_unbound']);
    expect(selected.nodes['knowledge_base:kb_unbound'].permissions).toEqual([
      'knowledge.resource_read',
      'document.write',
    ]);
    expect(
      unboundKbIdsOfServices(
        [{ id: 'svc_1', kb_ids: ['kb_1'] }],
        [{ id: 'kb_1' }, { id: 'kb_unbound' }],
      ),
    ).toEqual(['kb_unbound']);

    const full = buildFullGrantDraft(
      [service],
      [...globalCodes, 'knowledge.kb_create'],
      metaMap,
      ['kb_unbound'],
    );
    expect(Object.keys(full.nodes).sort()).toEqual([
      'knowledge_base:kb_1',
      'knowledge_base:kb_unbound',
      'service:svc_1',
    ]);
    expect(full.nodes['knowledge_base:kb_unbound'].permissions).not.toContain(
      'knowledge.search_qa',
    );
  });

  it('全局权限新增时继承节点跟随，自定义节点保持不变', () => {
    const draft: OpenApiResourceDraft = {
      nodes: {
        [resourceNodeKey('service', 'svc_1', null)]: {
          permissions: ['knowledge.resource_read'],
          custom: false,
        },
        [resourceNodeKey('knowledge_base', null, 'kb_1')]: {
          permissions: ['document.write'],
          custom: true,
        },
      },
    };
    const synced = syncInheritedNodes(
      draft,
      ['knowledge.resource_read', 'document.write', 'knowledge.search_qa'],
      metaMap,
    );
    expect(synced.nodes['service:svc_1'].permissions).toEqual([
      'knowledge.resource_read',
      'knowledge.search_qa',
    ]);
    expect(synced.nodes['knowledge_base:kb_1']).toEqual({
      permissions: ['document.write'],
      custom: true,
    });

    const added = syncInheritedNodes(
      draft,
      ['knowledge.resource_read', 'document.write'],
      metaMap,
    );
    expect(added.nodes['knowledge_base:kb_1'].permissions).toEqual(['document.write']);
    expect(added.nodes['service:svc_1'].permissions).toEqual(['knowledge.resource_read']);
  });

  it('提交快照包含两类节点并按资源类型稳定排序，差异比较纳入 custom 且忽略顺序', () => {
    const draft = draftFromKey(record, record.permissions, metaMap);
    const serialized = serializeResourcePermissions(draft, metaMap);
    expect(serialized.map((item) => item.resource_type)).toEqual([
      'service',
      'knowledge_base',
    ]);
    expect(serialized.find((item) => item.resource_type === 'knowledge_base')?.custom).toBe(
      true,
    );
    const sameFlagsReordered: OpenApiResourceDraft = {
      nodes: {
        'knowledge_base:kb_1': {
          permissions: ['document.write'],
          custom: true,
        },
        'service:svc_1': {
          permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
          custom: false,
        },
      },
    };
    expect(sameResourceDraft(draft, sameFlagsReordered)).toBe(true);

    const customChanged: OpenApiResourceDraft = {
      nodes: {
        ...sameFlagsReordered.nodes,
        'service:svc_1': {
          permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
          custom: true,
        },
      },
    };
    expect(sameResourceDraft(draft, customChanged)).toBe(false);
  });

  it('支持显式切换继承/自定义模式，即使权限集合等于默认集合也保留自定义', () => {
    const defaultCodes = ['knowledge.resource_read'];
    const inherited: OpenApiResourceDraft = {
      nodes: {
        'service:svc_1': { permissions: defaultCodes, custom: false },
      },
    };

    const custom = updateNodePermissions(
      inherited,
      'service:svc_1',
      defaultCodes,
      defaultCodes,
      metaMap,
      true,
    );
    expect(custom.nodes['service:svc_1']).toEqual({
      permissions: defaultCodes,
      custom: true,
    });
    expect(custom.nodes['service:svc_1'].custom).toBe(true);
    expect(sameResourceDraft(inherited, custom)).toBe(false);
    expect(collectAddedRiskPermissions(custom, null, metaMap)).toEqual({
      highRisk: [],
      write: [],
    });

    const backToInherited = updateNodePermissions(
      custom,
      'service:svc_1',
      ['document.write'],
      defaultCodes,
      metaMap,
      false,
    );
    expect(backToInherited.nodes['service:svc_1']).toEqual({
      permissions: defaultCodes,
      custom: false,
    });
    expect(sameResourceDraft(inherited, backToInherited)).toBe(true);
  });

  it('确认分类以目录 confirmation_flags 为唯一来源，并纳入空间级全局权限差量', () => {
    const flagsMap = buildPermissionMetaMap([
      {
        ...categories[0],
        items: [
          {
            ...categories[0].items[0],
            risk_level: 'normal',
            confirmation_flags: ['write'],
          },
          {
            ...categories[0].items[1],
            risk_level: 'high',
            confirmation_flags: ['high_risk', 'write', 'destructive'],
          },
        ],
      },
    ]);
    expect(flagsMap.get('knowledge.resource_read')?.confirmation_flags).toEqual(['write']);
    expect(flagsMap.get('knowledge.kb_create')?.confirmation_flags).toEqual([
      'high_risk',
      'write',
      'destructive',
    ]);
    expect(flagsMap.get('knowledge.kb_create')?.risk_level).toBe('high');
    // 缺失 confirmation_flags 时按 risk_level 降级兼容
    const fallbackItem = { ...categories[0].items[1] };
    delete fallbackItem.confirmation_flags;
    const fallbackMap = buildPermissionMetaMap([
      { ...categories[0], items: [fallbackItem] },
    ]);
    expect(fallbackMap.get('knowledge.kb_create')?.confirmation_flags).toEqual([
      'high_risk',
      'write',
    ]);

    const globalOnly = collectAddedRiskPermissions(
      { nodes: {} },
      null,
      metaMap,
      ['knowledge.kb_create', 'service.create'],
    );
    expect(globalOnly).toEqual({
      highRisk: ['knowledge.kb_create', 'service.create'],
      write: ['knowledge.kb_create', 'service.create'],
    });
    const existingGlobal = collectAddedRiskPermissions(
      { nodes: {} },
      record,
      metaMap,
      [...record.permissions, 'knowledge.kb_create'],
    );
    expect(existingGlobal).toEqual({
      highRisk: ['knowledge.kb_create'],
      write: ['knowledge.kb_create'],
    });
  });

  it('识别新增的高风险与写入权限，并限制继承态切换只在默认权限为当前子集时成立', () => {
    const draft = draftFromKey(record, record.permissions, metaMap);
    const risk = collectAddedRiskPermissions(draft, null, metaMap);
    expect(risk.highRisk).toEqual(['document.write']);
    expect(risk.write).toEqual(['document.write']);

    const editing = collectAddedRiskPermissions(draft, record, metaMap);
    expect(editing).toEqual({ highRisk: [], write: [] });

    expect(canSwitchToInherited(['knowledge.resource_read'], ['knowledge.resource_read'])).toBe(
      true,
    );
    expect(
      canSwitchToInherited(
        ['knowledge.resource_read', 'document.write'],
        ['knowledge.resource_read'],
      ),
    ).toBe(false);
    expect(canSwitchToInherited([], ['knowledge.resource_read'])).toBe(false);
  });

  it('collectAddedRiskPermissions 以 baseline.resource_permissions 计算差量', () => {
    const baseline = {
      ...record,
      resource_permissions: [
        {
          resource_type: 'service',
          service_id: 'svc_1',
          knowledge_base_id: null,
          permissions: ['knowledge.resource_read'],
          custom: false,
        },
        {
          resource_type: 'knowledge_base',
          service_id: null,
          knowledge_base_id: 'kb_1',
          permissions: ['knowledge.resource_read'],
          custom: true,
        },
      ],
    } as unknown as OpenApiKeyItem;
    const draft: OpenApiResourceDraft = {
      nodes: {
        'service:svc_1': {
          permissions: ['knowledge.resource_read'],
          custom: false,
        },
        'knowledge_base:kb_1': {
          permissions: ['knowledge.resource_read', 'document.write'],
          custom: true,
        },
      },
    };
    expect(collectAddedRiskPermissions(draft, baseline, metaMap)).toEqual({
      highRisk: ['document.write'],
      write: ['document.write'],
    });

    // 基线不依赖 legacy/resource 标记，仅看 resource_permissions 快照
    const legacyFlaggedBaseline = {
      ...baseline,
      permission_model: 'legacy',
    } as unknown as OpenApiKeyItem;
    expect(collectAddedRiskPermissions(draft, legacyFlaggedBaseline, metaMap)).toEqual({
      highRisk: ['document.write'],
      write: ['document.write'],
    });

    const emptyBaseline = {
      ...record,
      resource_permissions: [],
    } as unknown as OpenApiKeyItem;
    expect(collectAddedRiskPermissions(draft, emptyBaseline, metaMap)).toEqual({
      highRisk: ['document.write'],
      write: ['document.write'],
    });

    const noBaseline = {
      ...record,
      permission_model: 'resource',
      resource_permissions: undefined,
    } as unknown as OpenApiKeyItem;
    expect(collectAddedRiskPermissions(draft, noBaseline, metaMap)).toEqual({
      highRisk: ['document.write'],
      write: ['document.write'],
    });
  });

  it('按资源锚点映射计算适用范围：服务专属权限不落入知识库，空间级权限不落入资源树', () => {
    const makeItem = (
      code: string,
      resource_scopes: string[],
      order: number,
      category_code: string,
    ) => ({
      code,
      name: code,
      names: {},
      name_key: '',
      category_code,
      order,
      actions: [],
      selectable: true,
      resource_scopes,
      risk_level: 'normal' as const,
      implemented: true,
      grantable: true,
      runtime_actions: [],
    });
    const anchoredCategories: OpenApiPermissionCategory[] = [
      ...categories,
      {
        code: 'ontology_management',
        name: '本体管理',
        names: {},
        order: 3,
        count: 1,
        items: [
          makeItem('ontology.read', ['ontology'], 1, 'ontology_management'),
        ],
      },
      {
        code: 'data_access',
        name: '数据接入',
        names: {},
        order: 4,
        count: 1,
        items: [
          makeItem(
            'data_source.read',
            ['space', 'data_source'],
            1,
            'data_access',
          ),
        ],
      },
      {
        code: 'knowledge_service_extra',
        name: '知识服务',
        names: {},
        order: 5,
        count: 1,
        items: [
          makeItem('service.read', ['service'], 1, 'knowledge_service_extra'),
        ],
      },
    ];
    const anchoredMetaMap = buildPermissionMetaMap(anchoredCategories);
    const globalCodes = [
      'knowledge.resource_read',
      'knowledge.kb_create',
      'service.create',
      'document.write',
      'knowledge.search_qa',
      'knowledge.ask_data',
      'ontology.read',
      'data_source.read',
      'service.read',
    ];
    expect(
      applicablePermissionsForType('knowledge_base', globalCodes, anchoredMetaMap),
    ).toEqual([
      'knowledge.resource_read',
      'document.write',
      'ontology.read',
      'data_source.read',
    ]);
    expect(
      applicablePermissionsForType('service', globalCodes, anchoredMetaMap),
    ).toEqual([
      'knowledge.resource_read',
      'knowledge.search_qa',
      'knowledge.ask_data',
      'service.read',
    ]);
    // 组合权限层已移除，旧类型不再有适用权限
    expect(
      isPermissionApplicableToType(
        'knowledge.search_qa',
        'knowledge_base',
        anchoredMetaMap,
      ),
    ).toBe(false);
    expect(
      isPermissionApplicableToType(
        'knowledge.ask_data',
        'knowledge_base',
        anchoredMetaMap,
      ),
    ).toBe(false);
    expect(isPermissionApplicableToType('knowledge.kb_create', 'service', anchoredMetaMap)).toBe(
      false,
    );
    expect(isSpaceLevelPermissionScopes(['space'])).toBe(true);
    expect(isSpaceLevelPermissionScopes(['space', 'task'])).toBe(true);
    expect(isSpaceLevelPermissionScopes(['space', 'service', 'knowledge_base'])).toBe(false);
    expect(isSpaceLevelPermissionScopes(['service_kb'])).toBe(false);
  });
});
