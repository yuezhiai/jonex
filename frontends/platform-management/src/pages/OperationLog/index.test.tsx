// @vitest-environment jsdom
/**
 * 操作日志页筛选契约：
 *  ① 「操作」筛选项来自后端动作大类，选项值与显示名以后端为准；
 *  ② 筛选值翻译为 `action_group` 传给列表接口，且保留分页参数；
 *  ③ 表格仍按具体 action 标签展示，不被大类替换。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/react';
import type { ReactElement } from 'react';

const apiMocks = vi.hoisted(() => ({
  listAuditLogs: vi.fn(),
  getAuditLog: vi.fn(),
  listAuditActions: vi.fn(),
  listAuditActionGroups: vi.fn(),
  listAuditResourceTypes: vi.fn(),
}));

vi.mock('../../api/auditLogs', () => apiMocks);

type FilterProp = {
  key: string;
  label?: string;
  placeholder?: string;
  options?: Array<{ label: string; value: string }>;
};
type ColumnProp = {
  key?: string;
  render: (value: string, record: { action: string; method?: string | null; path?: string | null }) => ReactElement;
};
type CapturedTableProps = {
  filters?: FilterProp[];
  columns?: ColumnProp[];
  fetch: (params: Record<string, unknown>) => Promise<{ list: unknown[]; total: number }>;
};

let capturedTableProps: CapturedTableProps | null = null;

vi.mock('@jonex/shared-lib', () => ({
  PageHeader: () => null,
  PageContent: ({ children }: { children: unknown }) => children,
  CommonTable: (props: CapturedTableProps) => {
    capturedTableProps = props;
    return null;
  },
}));

vi.mock('./LogDetailModal', () => ({ default: () => null }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { language: 'zh-CN' },
  }),
}));

import OperationLog, { getActionGroupLabel, getOperationLabel } from './index';

const ACTIONS = [
  { action: 'upload_document', label_zh: '上传文档', label_en: 'Upload Document' },
  { action: 'open_api_search', label_zh: 'Open API 检索', label_en: 'Open API Search' },
];

const GROUPS = [
  { group_code: 'open_api', label_zh: 'Open API', label_en: 'Open API' },
  {
    group_code: 'knowledge_base',
    label_zh: '知识库与数据治理',
    label_en: 'Knowledge Base & Data Governance',
  },
];

beforeEach(() => {
  capturedTableProps = null;
  apiMocks.listAuditLogs.mockReset();
  apiMocks.getAuditLog.mockReset();
  apiMocks.listAuditActions.mockReset().mockResolvedValue(ACTIONS);
  apiMocks.listAuditActionGroups.mockReset().mockResolvedValue(GROUPS);
  apiMocks.listAuditResourceTypes.mockReset().mockResolvedValue([]);
});

afterEach(() => {
  cleanup();
});

describe('操作日志页动作大类筛选', () => {
  it('操作筛选项使用后端大类，并保留具体动作标签', async () => {
    render(<OperationLog />);

    await waitFor(() => {
      const actionFilter = capturedTableProps?.filters?.find((f) => f.key === 'actionGroup');
      expect(actionFilter?.options).toEqual([
        { label: 'Open API', value: 'open_api' },
        { label: '知识库与数据治理', value: 'knowledge_base' },
      ]);
    });

    expect(capturedTableProps?.filters?.some((f) => f.key === 'action')).toBe(false);
    expect(capturedTableProps?.filters?.some((f) => f.key === 'keyId')).toBe(false);

    const keyPrefixFilter = capturedTableProps?.filters?.find((f) => f.key === 'keyPrefix');
    expect(keyPrefixFilter).toEqual({
      key: 'keyPrefix',
      label: 'operationLog.keyPrefix',
      type: 'input',
      placeholder: 'operationLog.keyPrefixPlaceholder',
    });

    const actionColumn = capturedTableProps?.columns?.find((c) => c.key === 'action');
    expect(actionColumn).toBeTruthy();
    await waitFor(() => {
      const cell = actionColumn?.render('upload_document', { action: 'upload_document' });
      const view = render(cell as ReactElement);
      expect(view.container.textContent).toContain('上传文档');
      view.unmount();
    });
  });

  it('筛选值作为 action_group 与 key_prefix 传给列表接口', async () => {
    apiMocks.listAuditLogs.mockResolvedValue({ total: 0, items: [] });
    render(<OperationLog />);

    await waitFor(() => expect(capturedTableProps?.fetch).toBeTypeOf('function'));

    await capturedTableProps?.fetch({
      page: 2,
      pageSize: 20,
      actionGroup: 'open_api',
      keyPrefix: '  yxa_7vyk  ',
    });

    expect(apiMocks.listAuditLogs).toHaveBeenCalledWith(
      expect.objectContaining({
        page: 2,
        page_size: 20,
        action_group: 'open_api',
        key_prefix: 'yxa_7vyk',
      }),
    );
    expect(apiMocks.listAuditLogs.mock.calls[0][0]).not.toHaveProperty('action');
    expect(apiMocks.listAuditLogs.mock.calls[0][0]).not.toHaveProperty('key_id');
  });

  it('大类标签按当前语言取后端字段', () => {
    expect(getActionGroupLabel(GROUPS[1], 'zh-CN')).toBe('知识库与数据治理');
    expect(getActionGroupLabel(GROUPS[1], 'en-US')).toBe('Knowledge Base & Data Governance');
  });

  it('http 动作按方法+路径显示客户可读业务名', () => {
    expect(getOperationLabel('zh-CN', [], 'http.put', 'PUT', 'platform/system-configs/timezone')).toBe(
      '修改时区',
    );
    expect(
      getOperationLabel(
        'zh-CN',
        [],
        'http.post',
        'POST',
        'platform/identity-integration/test-connection',
      ),
    ).toBe('测试企业身份集成连接');
    expect(getOperationLabel('zh-CN', [], 'http.delete', 'DELETE', 'platform/task-schedules/3')).toBe(
      '删除任务调度',
    );
    expect(getOperationLabel('zh-CN', [], 'http.post', 'POST', 'platform/menus')).toBe('创建菜单');
    expect(getOperationLabel('en-US', [], 'http.put', 'PUT', 'platform/system-configs/timezone')).toBe(
      'Update Timezone',
    );
    // 其他服务器走 HTTPS 时，审计 path 可能是完整 URL 或带反向代理前缀
    expect(
      getOperationLabel(
        'zh-CN',
        [],
        'http.put',
        'PUT',
        'https://jonex.example.com/api/v1/platform/system-configs/timezone?x=1#top',
      ),
    ).toBe('修改时区');
    expect(
      getOperationLabel(
        'zh-CN',
        [],
        'http.post',
        'POST',
        'HTTPS://jonex.example.com/api/v1/platform/mcp-keys/abc/toggle',
      ),
    ).toBe('停用/启用 MCP Key');
    // 未识别路径也不展示裸 HTTP 方法
    expect(getOperationLabel('zh-CN', [], 'http.post', 'POST', 'platform/unknown-resource')).toBe(
      '创建平台数据',
    );
  });

  it('mcp、开放 API Key 与账号角色子操作显示业务名而非裸方法名', () => {
    const cases: Array<[string, string, string, string]> = [
      ['POST', 'platform/mcp-keys/abc/toggle', '停用/启用 MCP Key', 'Enable/Disable MCP Key'],
      [
        'POST',
        'platform/mcp-services/abc/start',
        '启用 MCP 服务',
        'Start MCP Service',
      ],
      [
        'POST',
        'platform/mcp-services/abc/stop',
        '停用 MCP 服务',
        'Stop MCP Service',
      ],
      [
        'POST',
        'platform/mcp-services/abc/publish',
        '发布 MCP 服务',
        'Publish MCP Service',
      ],
      [
        'POST',
        'platform/mcp-services/abc/unpublish',
        '取消发布 MCP 服务',
        'Unpublish MCP Service',
      ],
      [
        'PUT',
        'platform/mcp-services/abc/tool',
        '保存 MCP 服务 Tool 配置',
        'Save MCP Service Tool Config',
      ],
      [
        'POST',
        'platform/open-api-keys/abc/toggle',
        '停用/启用开放 API Key',
        'Enable/Disable Open API Key',
      ],
      [
        'POST',
        'platform/open-api-keys/abc/revoke',
        '撤销开放 API Key',
        'Revoke Open API Key',
      ],
      [
        'POST',
        'platform/open-api-keys/tenant-super/revoke',
        '撤销租户超管 API Key',
        'Revoke Tenant Super Admin API Key',
      ],
      ['PUT', 'platform/users/97/roles', '设置用户角色', 'Set User Roles'],
      ['PUT', 'platform/roles/101/permissions', '设置角色权限', 'Set Role Permissions'],
      ['PUT', 'platform/roles/88/users', '设置角色用户', 'Set Role Users'],
    ];
    for (const [method, path, zh, en] of cases) {
      expect(getOperationLabel('zh-CN', [], `http.${method.toLowerCase()}`, method, path)).toBe(zh);
      expect(getOperationLabel('en-US', [], `http.${method.toLowerCase()}`, method, path)).toBe(en);
    }
    // 未知子操作不套用「创建/修改资源」动词
    expect(
      getOperationLabel('zh-CN', [], 'http.post', 'POST', 'platform/mcp-services/abc/unknown'),
    ).toBe('MCP 服务操作');
  });
});
