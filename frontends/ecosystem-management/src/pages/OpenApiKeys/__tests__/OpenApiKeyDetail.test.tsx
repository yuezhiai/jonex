import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createI18nInstance } from '@jonex/i18n-resources';
import zhLocales from '@/locales/zh.json';
import enLocales from '@/locales/en.json';
import { getOpenApiCatalog } from '@/api/openApiCatalog';
import { getOpenApiPermissionCatalog } from '@/api/openApiPermissions';
import { listKnowledgeBases } from '@/api/spaces';
import { getOpenApiKey, type OpenApiKeyItem } from '@/api/openApiKeys';
import OpenApiKeyDetail from '../detail';

vi.mock('@/api/openApiCatalog', () => ({
  getOpenApiCatalog: vi.fn(),
}));

vi.mock('@/api/openApiPermissions', () => ({
  getOpenApiPermissionCatalog: vi.fn(),
}));

vi.mock('@/api/spaces', () => ({
  listKnowledgeBases: vi.fn(),
}));

vi.mock('@/api/openApiKeys', async () => {
  const actual = await vi.importActual<typeof import('@/api/openApiKeys')>('@/api/openApiKeys');
  return { ...actual, getOpenApiKey: vi.fn() };
});

vi.mock('@jonex/shared-lib', async () => {
  const actual = await vi.importActual<typeof import('@jonex/shared-lib')>('@jonex/shared-lib');
  return {
    ...actual,
    usePermission: () => ({
      permissions: ['openapi:key:view'],
      hasPerm: () => true,
    }),
  };
});

const mockedGet = vi.mocked(getOpenApiCatalog);
const mockedPermissionCatalog = vi.mocked(getOpenApiPermissionCatalog);
const mockedListKnowledgeBases = vi.mocked(listKnowledgeBases);
const mockedGetKey = vi.mocked(getOpenApiKey);

// 显式传 lng，避免测试环境读取 localStorage
const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

const record: OpenApiKeyItem = {
  id: 'key_1',
  name: '测试 Key',
  note: null,
  key_prefix: 'yxa_test',
  space_id: 'space_1',
  permissions: ['knowledge.resource_read', 'document.write'],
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
      resource_type: 'service',
      service_id: 'svc_missing',
      knowledge_base_id: null,
      permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
      custom: false,
    },
    {
      resource_type: 'knowledge_base',
      knowledge_base_id: 'kb_1',
      service_id: null,
      permissions: ['document.write'],
      custom: true,
    },
  ],
  status: 'active',
  review_status: 'normal',
  client_request_id: null,
  created_by: 'u1',
  created_by_name: '张三',
  created_at: '2026-12-01T00:00:00Z',
  expires_at: null,
  disabled_at: null,
  revoked_at: null,
  revoked_by: null,
  last_used_at: null,
  last_used_ip: null,
};

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: vi.fn().mockImplementation((query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
  mockedGet.mockReset();
  mockedListKnowledgeBases.mockReset();
  mockedListKnowledgeBases.mockResolvedValue([
    { id: 'kb_1', name: '制度库', space_id: 'space_1' },
  ]);
  mockedGetKey.mockReset();
  mockedGetKey.mockResolvedValue(record);
  mockedPermissionCatalog.mockReset();
  mockedPermissionCatalog.mockResolvedValue({
    total: 2,
    locale: 'zh-CN',
    categories: [
      {
        code: 'knowledge_resource',
        name: '知识资源',
        names: {},
        order: 1,
        count: 2,
        items: [
          {
            code: 'knowledge.resource_read',
            name: '知识资源读取',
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
            name: '文档写入',
            names: {},
            name_key: '',
            category_code: 'knowledge_resource',
            order: 2,
            actions: [],
            selectable: true,
            resource_scopes: ['knowledge_base'],
            risk_level: 'high',
            implemented: true,
            grantable: true,
            runtime_actions: [],
          },
        ],
      },
    ],
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPage() {
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef']}>
        <Routes>
          <Route path="/open-api-keys/:keyId" element={<OpenApiKeyDetail />} />
        </Routes>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

describe('OpenApiKeyDetail', () => {
  it('按创建页同构展示只读接口权限与资源授权，并保留目录中缺失的授权服务', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces: [{ id: 'space_1', name: '研发空间' }],
      total: 1,
      items: [
        {
          id: 'svc_1',
          name: '检索服务',
          space_id: 'space_1',
          space_name: '研发空间',
          enabled: 1,
          service_status: 'active',
          selectable: true,
          kbs: [{ id: 'kb_1', name: '制度库' }],
          access: {
            endpoint: '/open/v1/services/svc_1/search',
            method: 'POST',
            auth: 'bearer',
            auth_header: 'Authorization: Bearer yxa_...',
            sample_payload: null,
            base_url: null,
            endpoints: [
              {
                key: 'open_api_search',
                title: '知识检索',
                method: 'POST',
                path: '/open/v1/services/svc_1/search',
              },
              {
                key: 'open_api_document_upload',
                title: '文档上传',
                method: 'POST',
                path: '/open/v1/services/svc_1/documents',
              },
            ],
          },
        },
      ],
    });

    const { container } = renderPage();

    await waitFor(() => expect(mockedGet).toHaveBeenCalledWith('space_1'));
    expect(await screen.findByText('已选 2 / 2')).toBeTruthy();
    expect(screen.getByText('知识资源')).toBeTruthy();
    expect(screen.getAllByText('检索服务').length).toBeGreaterThan(0);
    expect(screen.getAllByText('服务不存在或无权访问').length).toBeGreaterThan(0);
    // 目录中缺失的服务保留占位；2 条知识库授权记录去重后计 1 个知识库
    expect(screen.getByText('2 个领域服务 / 1 个知识库')).toBeTruthy();
    // 详情页不再展示「服务接口地址」卡片
    expect(screen.queryByText('服务接口地址')).toBeNull();
    const backButton = screen.getByRole('button', { name: '返回' });
    expect((backButton as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText('API 接入文档')).toBeNull();

    const panels = container.querySelector('.open-api-key-editor-panels') as HTMLElement;
    const panelCards = panels.querySelectorAll('.open-api-key-editor-panel');
    const permissionPanel = panelCards[0] as HTMLElement;
    const resourcePanel = panelCards[1] as HTMLElement;

    const permissionSearch = screen.getByPlaceholderText('搜索接口权限') as HTMLInputElement;
    const resourceSearch = screen.getByPlaceholderText(
      '搜索领域服务或知识库',
    ) as HTMLInputElement;
    expect(permissionSearch.disabled).toBe(false);
    expect(resourceSearch.disabled).toBe(false);

    const filterCheckboxes = panels.querySelectorAll<HTMLInputElement>(
      '.open-api-key-editor-toolbar input[type="checkbox"]',
    );
    expect(filterCheckboxes.length).toBe(2);
    filterCheckboxes.forEach((checkbox) => expect(checkbox.disabled).toBe(false));
    fireEvent.click(filterCheckboxes[0]);
    await waitFor(() => expect(filterCheckboxes[0].checked).toBe(true));

    const permissionChevron = permissionPanel.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    expect(permissionChevron.disabled).toBe(false);
    fireEvent.click(permissionChevron);
    expect((await screen.findAllByText('知识资源读取')).length).toBeGreaterThan(0);

    const serviceChevron = resourcePanel.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    expect(serviceChevron.disabled).toBe(false);
    fireEvent.click(serviceChevron);
    expect((await screen.findAllByText('制度库')).length).toBeGreaterThan(0);

    const authCheckboxes = panels.querySelectorAll<HTMLInputElement>(
      '.open-api-key-editor-row input[type="checkbox"], ' +
        '.open-api-key-editor-item input[type="checkbox"], ' +
        '.open-api-key-editor-kb-row input[type="checkbox"]',
    );
    expect(authCheckboxes.length).toBeGreaterThan(0);
    authCheckboxes.forEach((checkbox) => expect(checkbox.disabled).toBe(true));

    const refreshButtons = Array.from(panels.querySelectorAll('button')).filter((button) =>
      (button.textContent ?? '').replace(/\s/g, '').includes('刷新'),
    ) as HTMLButtonElement[];
    expect(refreshButtons.length).toBe(2);
    refreshButtons.forEach((button) => expect(button.disabled).toBe(false));
    const beforeCatalogCalls = mockedPermissionCatalog.mock.calls.length;
    fireEvent.click(refreshButtons[0]);
    await waitFor(() =>
      expect(mockedPermissionCatalog.mock.calls.length).toBeGreaterThan(beforeCatalogCalls),
    );
    const beforeGetCalls = mockedGet.mock.calls.length;
    fireEvent.click(refreshButtons[1]);
    await waitFor(() =>
      expect(mockedGet.mock.calls.length).toBeGreaterThan(beforeGetCalls),
    );
  });

  it('历史未初始化 Key 展示兼容权限提示', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces: [],
      total: 0,
      items: [],
    });
    mockedGetKey.mockResolvedValue({
      ...record,
      permissions: ['knowledge.resource_read', 'document.write', 'knowledge.search_qa'],
      permissions_initialized: false,
    });
    renderPage();
    expect(
      await screen.findByText(
        '该 Key 为历史未初始化 Key，当前按兼容权限生效；修改接口权限并保存后将正式初始化。',
      ),
    ).toBeTruthy();
  });

  it('详情页展示最近使用信息，不再渲染接口地址列表', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces: [{ id: 'space_1', name: '研发空间' }],
      total: 1,
      items: [
        {
          id: 'svc_1',
          name: '检索服务',
          space_id: 'space_1',
          space_name: '研发空间',
          enabled: 1,
          service_status: 'active',
          selectable: true,
          kbs: [],
          access: {
            endpoint: '/open/v1/services/svc_1/search',
            method: 'POST',
            auth: 'bearer',
            sample_payload: null,
            base_url: 'https://api.example.com/',
            endpoints: [
              {
                key: 'open_api_search',
                method: 'POST',
                path: '/open/v1/services/svc_1/search',
              },
            ],
          },
        },
      ],
    });
    mockedGetKey.mockResolvedValue({
      ...record,
      last_used_at: '2026-12-10T08:30:00',
      last_used_ip: '10.0.0.8',
    });

    renderPage();
    expect(await screen.findByText('2026-12-10 08:30:00')).toBeTruthy();
    expect(screen.getByText('10.0.0.8')).toBeTruthy();
    expect(screen.queryByText('https://api.example.com/open/v1/services/svc_1/search')).toBeNull();
    expect(screen.queryByText('服务接口地址')).toBeNull();
  });

  it('详情页隐藏右侧继承态资源权限文本，保留自定义权限展示', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces: [{ id: 'space_1', name: '研发空间' }],
      total: 1,
      items: [
        {
          id: 'svc_1',
          name: '检索服务',
          space_id: 'space_1',
          space_name: '研发空间',
          enabled: 1,
          service_status: 'active',
          selectable: true,
          kbs: [{ id: 'kb_1', name: '制度库' }],
          access: null,
        },
      ],
    });
    mockedGetKey.mockResolvedValue({
      ...record,
      permissions: ['knowledge.resource_read'],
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
          knowledge_base_id: 'kb_1',
          service_id: null,
          permissions: ['document.write'],
          custom: true,
        },
      ],
    });

    mockedPermissionCatalog.mockResolvedValue({
      total: 2,
      locale: 'zh-CN',
      categories: [
        {
          code: 'knowledge_resource',
          name: '知识资源',
          names: {},
          order: 1,
          count: 2,
          items: [
            {
              code: 'knowledge.resource_read',
              name: '知识资源读取',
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
              code: 'document.write',
              name: '文档写入',
              names: {},
              name_key: '',
              category_code: 'knowledge_resource',
              order: 2,
              actions: [],
              selectable: true,
              resource_scopes: ['knowledge_base'],
              risk_level: 'high',
              implemented: true,
              grantable: true,
              runtime_actions: [],
            },
          ],
        },
      ],
    });
    const { container } = renderPage();
    const panels = (await waitFor(() => {
      const el = container.querySelector('.open-api-key-editor-panels') as HTMLElement;
      expect(el).toBeTruthy();
      return el;
    })) as HTMLElement;
    const resourcePanel = panels.querySelectorAll('.open-api-key-editor-panel')[1] as HTMLElement;
    const serviceChevron = resourcePanel.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    fireEvent.click(serviceChevron);
    expect(await screen.findByText('制度库')).toBeTruthy();
    // 领域服务、知识库权限的继承态文本均隐藏
    expect(screen.queryByText('继承')).toBeNull();
    // 自定义知识库权限仍展示
    expect(screen.getByText('自定义')).toBeTruthy();
  });

  it('详情页展示未关联知识库分组，保留已授权的未关联知识库节点', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces: [{ id: 'space_1', name: '研发空间' }],
      total: 1,
      items: [
        {
          id: 'svc_1',
          name: '检索服务',
          space_id: 'space_1',
          space_name: '研发空间',
          enabled: 1,
          service_status: 'active',
          selectable: true,
          kbs: [{ id: 'kb_1', name: '制度库' }],
          access: null,
        },
      ],
    });
    mockedListKnowledgeBases.mockResolvedValue([
      { id: 'kb_1', name: '制度库', space_id: 'space_1' },
      { id: 'kb_unbound', name: '未关联库', space_id: 'space_1' },
    ]);
    mockedGetKey.mockResolvedValue({
      ...record,
      permissions: ['knowledge.resource_read', 'document.write'],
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
          knowledge_base_id: 'kb_unbound',
          permissions: ['document.write'],
          custom: true,
        },
      ],
    });

    const { container } = renderPage();
    expect(await screen.findByText('检索服务')).toBeTruthy();
    const unboundGroupRow = await waitFor(() => {
      const row = container.querySelector('.open-api-key-editor-unbound-row') as HTMLElement | null;
      expect(row).toBeTruthy();
      return row!;
    });
    expect(unboundGroupRow.textContent).toContain('未关联知识库');
    const unboundChevron = unboundGroupRow.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    fireEvent.click(unboundChevron);
    expect(await screen.findAllByText('未关联库')).not.toHaveLength(0);
    expect(screen.getByText('1 个领域服务 / 1 个知识库')).toBeTruthy();
  });
});
