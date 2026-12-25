/**
 * `http.*` 审计动作的客户可读操作名。
 *
 * Sidecar 对平台 REST 写请求只记录 `http.post` / `http.put` / `http.patch` /
 * `http.delete` 四个泛化 action，直接在页面展示方法名客户看不懂。这里按
 * 「规范化路径 + HTTP 方法」映射成业务操作名；未识别的路径回落到
 * 「创建/修改/删除平台数据」，避免把裸 HTTP 方法暴露给页面。
 */

function isZh(locale?: string): boolean {
  return (locale || 'zh').toLowerCase().startsWith('zh');
}

function pick(locale: string | undefined, zh: string, en: string): string {
  return isZh(locale) ? zh : en;
}

function normalizePath(path?: string | null): string {
  if (!path) return '';
  let value = path.trim();
  value = value.replace(/^https?:\/\/[^/]+/i, '');
  value = value.split(/[?#]/)[0];
  value = value.replace(/^\/+/, '');
  value = value.replace(/^api\/v1\//i, '');
  return value.replace(/\/+$/, '');
}

function methodVerb(method: string): { zh: string; en: string } {
  switch (method) {
    case 'POST':
      return { zh: '创建', en: 'Create' };
    case 'PUT':
    case 'PATCH':
      return { zh: '修改', en: 'Update' };
    case 'DELETE':
      return { zh: '删除', en: 'Delete' };
    default:
      return { zh: '操作', en: 'Operate' };
  }
}

const SYSTEM_CONFIG_LABELS: Record<string, { zh: string; en: string }> = {
  default_language: { zh: '修改默认语言', en: 'Update Default Language' },
  timezone: { zh: '修改时区', en: 'Update Timezone' },
  platform_name: { zh: '修改平台名称', en: 'Update Platform Name' },
  lock_duration: { zh: '修改账号锁定时长', en: 'Update Account Lock Duration' },
  login_lock_threshold: { zh: '修改登录失败锁定阈值', en: 'Update Login Lock Threshold' },
  password_min_length: { zh: '修改密码最小长度', en: 'Update Minimum Password Length' },
  session_timeout: { zh: '修改会话超时时间', en: 'Update Session Timeout' },
  logo_url: { zh: '修改平台 Logo', en: 'Update Platform Logo' },
};

const RESOURCE_LABELS: Record<string, { zh: string; en: string }> = {
  menus: { zh: '菜单', en: 'Menu' },
  applications: { zh: '应用', en: 'Application' },
  'task-schedules': { zh: '任务调度', en: 'Task Schedule' },
  'system-configs': { zh: '系统配置', en: 'System Config' },
  'tenant-security-config': { zh: '租户安全配置', en: 'Tenant Security Config' },
  'identity-integration': { zh: '企业身份集成', en: 'Identity Integration' },
  'open-api-keys': { zh: '开放 API Key', en: 'Open API Key' },
  'mcp-keys': { zh: 'MCP Key', en: 'MCP Key' },
  'mcp-services': { zh: 'MCP 服务', en: 'MCP Service' },
  users: { zh: '用户', en: 'User' },
  roles: { zh: '角色', en: 'Role' },
  tenants: { zh: '租户', en: 'Tenant' },
  permissions: { zh: '权限', en: 'Permission' },
  'role-permissions': { zh: '角色权限', en: 'Role Permission' },
  'user-roles': { zh: '用户角色', en: 'User Role' },
  'audit-logs': { zh: '审计日志', en: 'Audit Log' },
  frontend: { zh: '前端配置', en: 'Frontend Config' },
};

type HttpRule = {
  pattern: RegExp;
  methods?: string[];
  zh: string;
  en: string;
};

const SPECIFIC_RULES: HttpRule[] = [
  {
    pattern: /^platform\/tenant-security-config(?:\/[^/]+)?$/,
    methods: ['PUT', 'PATCH'],
    zh: '修改租户安全配置',
    en: 'Update Tenant Security Config',
  },
  {
    pattern: /^platform\/tenant-security-config(?:\/[^/]+)?$/,
    methods: ['DELETE'],
    zh: '恢复租户安全配置默认值',
    en: 'Reset Tenant Security Config',
  },
  { pattern: /^platform\/menus$/, methods: ['POST'], zh: '创建菜单', en: 'Create Menu' },
  { pattern: /^platform\/menus\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新菜单', en: 'Update Menu' },
  { pattern: /^platform\/menus\/[^/]+$/, methods: ['DELETE'], zh: '删除菜单', en: 'Delete Menu' },
  { pattern: /^platform\/applications$/, methods: ['POST'], zh: '注册应用', en: 'Register Application' },
  { pattern: /^platform\/applications\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新应用', en: 'Update Application' },
  { pattern: /^platform\/applications\/[^/]+$/, methods: ['DELETE'], zh: '注销应用', en: 'Deregister Application' },
  { pattern: /^platform\/task-schedules$/, methods: ['POST'], zh: '创建任务调度', en: 'Create Task Schedule' },
  {
    pattern: /^platform\/task-schedules\/[^/]+\/trigger$/,
    methods: ['POST'],
    zh: '触发任务调度',
    en: 'Trigger Task Schedule',
  },
  {
    pattern: /^platform\/task-schedules\/[^/]+$/,
    methods: ['PUT', 'PATCH'],
    zh: '更新任务调度',
    en: 'Update Task Schedule',
  },
  {
    pattern: /^platform\/task-schedules\/[^/]+$/,
    methods: ['DELETE'],
    zh: '删除任务调度',
    en: 'Delete Task Schedule',
  },
  {
    pattern: /^platform\/identity-integration\/test-connection$/,
    methods: ['POST'],
    zh: '测试企业身份集成连接',
    en: 'Test Identity Integration Connection',
  },
  {
    pattern: /^platform\/identity-integration\/sync$/,
    methods: ['POST'],
    zh: '同步企业用户',
    en: 'Sync Enterprise Users',
  },
  {
    pattern: /^platform\/identity-integration$/,
    methods: ['PUT', 'PATCH'],
    zh: '更新企业身份集成配置',
    en: 'Update Identity Integration Config',
  },
  { pattern: /^platform\/open-api-keys$/, methods: ['POST'], zh: '创建开放 API Key', en: 'Create Open API Key' },
  {
    pattern: /^platform\/open-api-keys\/tenant-super$/,
    methods: ['POST'],
    zh: '创建租户超管 API Key',
    en: 'Create Tenant Super Admin API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/tenant-super$/,
    methods: ['PUT', 'PATCH'],
    zh: '编辑租户超管 API Key',
    en: 'Update Tenant Super Admin API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/tenant-super\/reset$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '重置租户超管 API Key',
    en: 'Reset Tenant Super Admin API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/tenant-super\/toggle$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '停用/启用租户超管 API Key',
    en: 'Enable/Disable Tenant Super Admin API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/tenant-super\/revoke$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '撤销租户超管 API Key',
    en: 'Revoke Tenant Super Admin API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+$/,
    methods: ['PUT', 'PATCH'],
    zh: '更新开放 API Key',
    en: 'Update Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+$/,
    methods: ['DELETE'],
    zh: '删除开放 API Key',
    en: 'Delete Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+\/toggle$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '停用/启用开放 API Key',
    en: 'Enable/Disable Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+\/revoke$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '撤销开放 API Key',
    en: 'Revoke Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+\/recreate$/,
    methods: ['POST'],
    zh: '重新创建开放 API Key',
    en: 'Recreate Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+\/review$/,
    methods: ['POST'],
    zh: '复核开放 API Key',
    en: 'Review Open API Key',
  },
  {
    pattern: /^platform\/open-api-keys\/[^/]+\/reset$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '重置开放 API Key',
    en: 'Reset Open API Key',
  },
  { pattern: /^platform\/mcp-keys$/, methods: ['POST'], zh: '创建 MCP Key', en: 'Create MCP Key' },
  { pattern: /^platform\/mcp-keys\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新 MCP Key', en: 'Update MCP Key' },
  { pattern: /^platform\/mcp-keys\/[^/]+$/, methods: ['DELETE'], zh: '删除 MCP Key', en: 'Delete MCP Key' },
  {
    pattern: /^platform\/mcp-keys\/[^/]+\/toggle$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '停用/启用 MCP Key',
    en: 'Enable/Disable MCP Key',
  },
  {
    pattern: /^platform\/mcp-keys\/[^/]+\/revoke$/,
    methods: ['POST', 'PUT', 'PATCH'],
    zh: '撤销 MCP Key',
    en: 'Revoke MCP Key',
  },
  {
    pattern: /^platform\/mcp-keys\/[^/]+\/recreate$/,
    methods: ['POST'],
    zh: '重新创建 MCP Key',
    en: 'Recreate MCP Key',
  },
  { pattern: /^platform\/mcp-services$/, methods: ['POST'], zh: '创建 MCP 服务', en: 'Create MCP Service' },
  {
    pattern: /^platform\/mcp-services\/[^/]+\/publish$/,
    methods: ['POST'],
    zh: '发布 MCP 服务',
    en: 'Publish MCP Service',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+\/unpublish$/,
    methods: ['POST'],
    zh: '取消发布 MCP 服务',
    en: 'Unpublish MCP Service',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+\/start$/,
    methods: ['POST'],
    zh: '启用 MCP 服务',
    en: 'Start MCP Service',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+\/stop$/,
    methods: ['POST'],
    zh: '停用 MCP 服务',
    en: 'Stop MCP Service',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+\/tool$/,
    methods: ['PUT', 'PATCH'],
    zh: '保存 MCP 服务 Tool 配置',
    en: 'Save MCP Service Tool Config',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+$/,
    methods: ['PUT', 'PATCH'],
    zh: '更新 MCP 服务',
    en: 'Update MCP Service',
  },
  {
    pattern: /^platform\/mcp-services\/[^/]+$/,
    methods: ['DELETE'],
    zh: '删除 MCP 服务',
    en: 'Delete MCP Service',
  },
  { pattern: /^platform\/users$/, methods: ['POST'], zh: '创建用户', en: 'Create User' },
  {
    pattern: /^platform\/users\/[^/]+\/disable$/,
    methods: ['POST'],
    zh: '停用用户',
    en: 'Disable User',
  },
  {
    pattern: /^platform\/users\/[^/]+\/enable$/,
    methods: ['POST'],
    zh: '启用用户',
    en: 'Enable User',
  },
  {
    pattern: /^platform\/users\/[^/]+\/roles$/,
    methods: ['PUT', 'PATCH', 'POST'],
    zh: '设置用户角色',
    en: 'Set User Roles',
  },
  {
    pattern: /^platform\/users\/[^/]+\/roles$/,
    methods: ['DELETE'],
    zh: '移除用户角色',
    en: 'Remove User Roles',
  },
  { pattern: /^platform\/users\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新用户', en: 'Update User' },
  { pattern: /^platform\/users\/[^/]+$/, methods: ['DELETE'], zh: '删除用户', en: 'Delete User' },
  { pattern: /^platform\/roles$/, methods: ['POST'], zh: '创建角色', en: 'Create Role' },
  {
    pattern: /^platform\/roles\/[^/]+\/permissions$/,
    methods: ['PUT', 'PATCH', 'POST'],
    zh: '设置角色权限',
    en: 'Set Role Permissions',
  },
  {
    pattern: /^platform\/roles\/[^/]+\/permissions$/,
    methods: ['DELETE'],
    zh: '移除角色权限',
    en: 'Remove Role Permissions',
  },
  {
    pattern: /^platform\/roles\/[^/]+\/users$/,
    methods: ['PUT', 'PATCH', 'POST'],
    zh: '设置角色用户',
    en: 'Set Role Users',
  },
  {
    pattern: /^platform\/roles\/[^/]+\/users$/,
    methods: ['DELETE'],
    zh: '移除角色用户',
    en: 'Remove Role Users',
  },
  { pattern: /^platform\/roles\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新角色', en: 'Update Role' },
  { pattern: /^platform\/roles\/[^/]+$/, methods: ['DELETE'], zh: '删除角色', en: 'Delete Role' },
  { pattern: /^platform\/tenants$/, methods: ['POST'], zh: '创建租户', en: 'Create Tenant' },
  { pattern: /^platform\/tenants\/[^/]+$/, methods: ['PUT', 'PATCH'], zh: '更新租户', en: 'Update Tenant' },
  { pattern: /^platform\/tenants\/[^/]+$/, methods: ['DELETE'], zh: '删除租户', en: 'Delete Tenant' },
];

export function getHttpOperationLabel(
  method?: string | null,
  path?: string | null,
  locale?: string,
): string {
  const upper = (method || '').toUpperCase();
  const normalized = normalizePath(path);
  if (!normalized) {
    return pick(locale, '执行平台操作', 'Platform Operation');
  }

  const configMatch = normalized.match(/^platform\/system-configs\/([^/]+)$/);
  if (configMatch && (upper === 'PUT' || upper === 'PATCH')) {
    const config = SYSTEM_CONFIG_LABELS[configMatch[1]];
    if (config) return pick(locale, config.zh, config.en);
    return pick(locale, '修改系统配置', 'Update System Config');
  }

  for (const rule of SPECIFIC_RULES) {
    if (!rule.pattern.test(normalized)) continue;
    if (rule.methods && !rule.methods.includes(upper)) continue;
    return pick(locale, rule.zh, rule.en);
  }

  const segments = normalized.split('/').filter(Boolean);
  const resourceKey = segments[0] === 'platform' ? segments[1] : segments[0];
  const resource = resourceKey ? RESOURCE_LABELS[resourceKey] : undefined;
  const verb = methodVerb(upper);
  if (resource) {
    // 资源下的子操作未知时，不能套用「创建/修改资源」这类与真实语义不符的动词
    if (segments.length > 3) {
      return pick(locale, `${resource.zh}操作`, `${resource.en} Operation`);
    }
    return pick(
      locale,
      `${verb.zh}${resource.zh}`,
      `${verb.en} ${resource.en}`,
    );
  }
  return pick(locale, `${verb.zh}平台数据`, `${verb.en} Platform Data`);
}
