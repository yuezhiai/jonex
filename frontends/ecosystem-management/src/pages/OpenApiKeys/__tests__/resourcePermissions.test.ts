import { describe, expect, it } from 'vitest';
import type { OpenApiKeyItem } from '@/api/openApiKeys';
import type { OpenApiPermissionCategory } from '@/api/openApiPermissions';
import {
  applicablePermissionsForType,
  buildPermissionMetaMap,
  canSwitchToInherited,
  collectAddedRiskFromCodes,
  collectAddedRiskPermissions,
  confirmationCodesForFlag,
  draftFromKey,
  parseResourceNodeKey,
  resourceNodeKey,
  sameResourceDraft,
  serializeResourcePermissions,
  syncInheritedNodes,
  toggleKbPairDraft,
  toggleServiceDraft,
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
        resource_scopes: ['space', 'service', 'knowledge_base'],
        risk_level: 'normal',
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
        order: 2,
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
    count: 1,
    items: [
      {
        code: 'knowledge.search_qa',
        name: '问答检索',
        names: {},
        name_key: '',
        category_code: 'knowledge_service',
        order: 1,
        actions: [],
        selectable: true,
        resource_scopes: ['service_kb'],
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
  permission_model: 'resource',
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
      permissions: ['document.write'],
      custom: true,
    },
    {
      resource_type: 'service_kb',
      service_id: 'svc_1',
      knowledge_base_id: 'kb_1',
      permissions: ['knowledge.search_qa'],
      custom: false,
    },
  ],
  service_permissions: [{ service_id: 'svc_1', permission_level: 'call' }],
  kb_grants: [{ service_id: 'svc_1', knowledge_base_id: 'kb_1', can_write: 1 }],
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
  it('从响应还原三类规范节点并保留 custom 状态', () => {
    const draft = draftFromKey(record, record.permissions, metaMap);
    expect(Object.keys(draft.nodes).sort()).toEqual([
      'knowledge_base:kb_1',
      'service:svc_1',
      'service_kb:svc_1::kb_1',
    ]);
    expect(draft.nodes['service:svc_1'].custom).toBe(false);
    expect(draft.nodes['knowledge_base:kb_1']).toEqual({
      permissions: ['document.write'],
      custom: true,
    });
    expect(parseResourceNodeKey('service_kb:svc_1::kb_1')).toEqual({
      resourceType: 'service_kb',
      serviceId: 'svc_1',
      knowledgeBaseId: 'kb_1',
    });
  });

  it('勾选服务创建三类节点，取消知识库后移除孤立的知识库节点', () => {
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
      'service_kb:svc_1::kb_1',
    ]);
    expect(selected.nodes['service:svc_1'].permissions).toEqual([
      'knowledge.resource_read',
    ]);
    expect(selected.nodes['service_kb:svc_1::kb_1'].permissions).toEqual([
      'knowledge.search_qa',
    ]);
    expect(selected.nodes['knowledge_base:kb_1'].permissions).toEqual([
      'knowledge.resource_read',
      'document.write',
    ]);

    const unselected = toggleKbPairDraft(
      selected,
      'svc_1',
      'kb_1',
      false,
      globalCodes,
      metaMap,
    );
    expect(unselected.nodes['service_kb:svc_1::kb_1']).toBeUndefined();
    expect(unselected.nodes['knowledge_base:kb_1']).toBeUndefined();
    expect(unselected.nodes['service:svc_1']).toBeDefined();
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

  it('提交快照包含三类节点并按资源类型稳定排序，差异比较纳入 custom 且忽略顺序', () => {
    const draft = draftFromKey(record, record.permissions, metaMap);
    const serialized = serializeResourcePermissions(draft, metaMap);
    expect(serialized.map((item) => item.resource_type)).toEqual([
      'service',
      'knowledge_base',
      'service_kb',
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
        'service_kb:svc_1::kb_1': {
          permissions: ['knowledge.search_qa'],
          custom: false,
        },
        'service:svc_1': {
          permissions: ['knowledge.resource_read'],
          custom: false,
        },
      },
    };
    expect(sameResourceDraft(draft, sameFlagsReordered)).toBe(true);

    const customChanged: OpenApiResourceDraft = {
      nodes: {
        ...sameFlagsReordered.nodes,
        'service:svc_1': {
          permissions: ['knowledge.resource_read'],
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

  it('确认分类以目录 confirmation_flags 为唯一来源', () => {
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
    expect(flagsMap.get('document.write')?.confirmation_flags).toEqual([
      'high_risk',
      'write',
      'destructive',
    ]);
    expect(
      collectAddedRiskFromCodes(
        ['knowledge.resource_read', 'document.write'],
        [],
        flagsMap,
      ),
    ).toEqual({
      highRisk: ['document.write'],
      write: ['knowledge.resource_read', 'document.write'],
    });
    expect(confirmationCodesForFlag('document.write', 'destructive', flagsMap)).toBe(true);
    expect(confirmationCodesForFlag('document.write', 'high_risk', flagsMap)).toBe(true);
    // 缺失 confirmation_flags 时按 risk_level 降级兼容
    const fallbackItem = { ...categories[0].items[1] };
    delete fallbackItem.confirmation_flags;
    const fallbackMap = buildPermissionMetaMap([
      { ...categories[0], items: [fallbackItem] },
    ]);
    expect(fallbackMap.get('document.write')?.confirmation_flags).toEqual([
      'high_risk',
      'write',
    ]);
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

  it('按资源锚点映射计算适用范围：本体与数据源权限落入知识库节点', () => {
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
      'document.write',
      'knowledge.search_qa',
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
      applicablePermissionsForType('service_kb', globalCodes, anchoredMetaMap),
    ).toEqual(['knowledge.search_qa']);
    expect(
      applicablePermissionsForType('service', globalCodes, anchoredMetaMap),
    ).toEqual(['knowledge.resource_read', 'service.read']);
  });
});
