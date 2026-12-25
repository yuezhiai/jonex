import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createI18nInstance } from '@jonex/i18n-resources';
import zhLocales from '@/locales/zh.json';
import enLocales from '@/locales/en.json';
import { getOpenApiDocs, type OpenApiDocsResponse } from '@/api/openApiDocs';
import { getOpenApiCatalog } from '@/api/openApiCatalog';
import { getOpenApiPermissionCatalog } from '@/api/openApiPermissions';
import OpenApiApiDocs from '../apiDocs';

vi.mock('@/api/openApiDocs', () => ({
  getOpenApiDocs: vi.fn(),
}));
vi.mock('@/api/openApiCatalog', () => ({
  getOpenApiCatalog: vi.fn(),
}));
vi.mock('@/api/openApiPermissions', () => ({
  getOpenApiPermissionCatalog: vi.fn(),
}));

const mockedDocs = vi.mocked(getOpenApiDocs);
const mockedCatalog = vi.mocked(getOpenApiCatalog);
const mockedPermissions = vi.mocked(getOpenApiPermissionCatalog);

const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

const docs: OpenApiDocsResponse = {
  version: '1.0',
  updated_at: '2026-12-01',
  locale: 'zh-CN',
  base_url: null,
  prefix: '/open/v1',
  auth: { header_template: 'Authorization: Bearer yxa_...' },
  response_format: {},
  error_codes: [],
  endpoints: [
    {
      action: 'open_api_submit_document',
      method: 'POST',
      path: '/services/{service_id}/documents',
      full_path: '/open/v1/services/{service_id}/documents',
      group: 'documents',
      group_name: '文档',
      title: '提交文档',
      permission_code: 'document.write',
      parameters: [],
      request_body: {
        content_types: ['multipart/form-data', 'application/json'],
        schema: {
          type: 'object',
          required: ['required_field'],
          properties: { required_field: { type: 'string' } },
        },
        modes: {
          'multipart/form-data': {
            schema: {
              type: 'object',
              properties: { file: { type: 'binary' } },
            },
            example: { file: '<binary>' },
          },
          'application/json': {
            schema: {
              type: 'object',
              properties: { file_name: { type: 'string' } },
            },
          },
        },
      },
      responses: [
        { status: '202', description: '已受理', schema: null },
        { status: '400', description: '参数错误', schema: null },
      ],
    },
  ],
};

const SERVICE_ACCESS = {
  endpoint: '/open/v1/services/svc_1/search',
  method: 'POST',
  auth: 'bearer',
  auth_header: 'Authorization: Bearer yxa_...',
  endpoints: [
    {
      key: 'open_api_search',
      title: '检索',
      method: 'POST',
      path: '/open/v1/services/svc_1/search',
    },
    {
      key: 'open_api_query',
      title: '查询',
      method: 'POST',
      path: '/open/v1/services/svc_1/query',
    },
  ],
};

function makeCatalogResponse(
  baseUrl: string | null,
  accessBaseUrl: string | null = null,
) {
  return {
    space_id: 'space_1',
    base_url: baseUrl,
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
        access: { ...SERVICE_ACCESS, base_url: accessBaseUrl },
      },
    ],
  };
}

const storage = new Map<string, string>();

beforeAll(async () => {
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => {
      storage.set(key, String(value));
    },
    removeItem: (key: string) => {
      storage.delete(key);
    },
    clear: () => {
      storage.clear();
    },
  });
  await i18n.changeLanguage('zh');
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  storage.clear();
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
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => storage.get(key) ?? null,
    setItem: (key: string, value: string) => {
      storage.set(key, String(value));
    },
    removeItem: (key: string) => {
      storage.delete(key);
    },
    clear: () => {
      storage.clear();
    },
  });
  storage.set('jonex:core-business:selected-space-id', 'space_1');
  mockedDocs.mockReset();
  mockedDocs.mockResolvedValue(docs);
  mockedCatalog.mockReset();
  mockedCatalog.mockResolvedValue({
    space_id: 'space_1',
    base_url: null,
    spaces: [{ id: 'space_1', name: '研发空间' }],
    items: [],
    total: 0,
  });
  mockedPermissions.mockReset();
  mockedPermissions.mockResolvedValue({ total: 0, locale: 'zh-CN', categories: [] });
});

function renderPage() {
  return render(
    <I18nextProvider i18n={i18n}>
      <MemoryRouter initialEntries={['/open-api-keys/api-docs']}>
        <Routes>
          <Route path="/open-api-keys/api-docs" element={<OpenApiApiDocs />} />
        </Routes>
      </MemoryRouter>
    </I18nextProvider>,
  );
}

describe('OpenApiApiDocs', () => {
  it('页头与提示条固定在吸顶容器内，接口分组默认折叠，展开后展示请求体双模式与响应状态码样式', async () => {
    renderPage();
    expect(await screen.findByText('提交文档')).toBeTruthy();
    const sticky = document.querySelector('.open-api-docs-sticky') as HTMLElement;
    expect(sticky).toBeTruthy();
    expect(sticky.querySelector('h1')?.textContent).toBe('API 接入文档');
    expect(sticky.querySelector('.ant-alert')).toBeTruthy();
    // 所有接口分组默认折叠
    expect(document.querySelector('.ant-collapse-item-active')).toBeNull();
    expect(screen.queryByText('file')).toBeNull();
    fireEvent.click(screen.getByText('提交文档'));
    await waitFor(() => expect(screen.getByText('file')).toBeTruthy());
    expect(screen.getAllByText('multipart/form-data').length).toBeGreaterThan(0);
    expect(screen.getAllByText('application/json').length).toBeGreaterThan(0);
    expect(screen.getByText('file_name')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('状态码：202')).toBeTruthy());
    const errorTag = screen.getByText('状态码：400').closest('.ant-tag');
    expect(errorTag?.className).toContain('ant-tag-error');
  });

  it('文档接口返回 403 时展示无权限结果', async () => {
    mockedDocs.mockRejectedValue(Object.assign(new Error('Forbidden'), { status: 403 }));
    renderPage();
    expect(await screen.findByText('当前账号缺少查看开放 API 文档的权限')).toBeTruthy();
  });

  it('按 operation 覆盖的权限码展示为独立标签', async () => {
    mockedDocs.mockResolvedValue({
      ...docs,
      endpoints: [
        {
          ...docs.endpoints[0],
          action: 'open_api_manage_knowledge_base',
          title: '管理知识库',
          group_name: '知识库目录',
          permission_code: 'knowledge.kb_manage',
          operation_permission_codes: { create: 'knowledge.kb_create' },
        },
      ],
    });
    mockedPermissions.mockResolvedValue({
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
              code: 'knowledge.kb_manage',
              name: '知识库管理',
              names: {},
              name_key: '',
              category_code: 'knowledge_resource',
              order: 1,
              actions: [],
              selectable: true,
              resource_scopes: ['knowledge_base'],
              risk_level: 'high',
              confirmation_flags: ['high_risk', 'write'],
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
          ],
        },
      ],
    });
    renderPage();

    const title = await screen.findByText('管理知识库');
    fireEvent.click(title);
    expect(await screen.findByText('create → 创建知识库')).toBeTruthy();
  });

  it('docs.base_url 为 null 时展示未配置说明（展示相对路径）', async () => {
    renderPage();
    expect(
      await screen.findByText(
        '文档版本 1.0 · 更新于 2026-12-01 · 对外基址 未配置（展示相对路径）',
      ),
    ).toBeTruthy();
  });

  it('服务端点区 base_url 为 null 时展示相对路径，不拼页面 origin', async () => {
    mockedCatalog.mockResolvedValue(makeCatalogResponse(null));
    renderPage();

    const serviceName = await screen.findByText('检索服务');
    const serviceSection = serviceName.closest('section') as HTMLElement;
    expect(serviceSection).toBeTruthy();
    expect(serviceSection.textContent).toContain('/open/v1/services/svc_1/search');
    expect(serviceSection.textContent).not.toMatch(/https?:\/\//);
    expect(serviceSection.textContent).not.toContain(window.location.origin);

    fireEvent.click(serviceName);
    const queryPath = await screen.findByText('/open/v1/services/svc_1/query');
    expect(queryPath).toBeTruthy();
    expect(queryPath.textContent).not.toMatch(/https?:\/\//);
    expect(queryPath.textContent).not.toContain(window.location.origin);
    expect(document.querySelectorAll('.open-api-docs-service-endpoint-path')).toHaveLength(2);
  });

  it('服务端点区配置 base_url 时展示完整地址并规范尾斜杠', async () => {
    mockedCatalog.mockResolvedValue(makeCatalogResponse('https://api.example.com///'));
    renderPage();

    const serviceName = await screen.findByText('检索服务');
    const serviceSection = serviceName.closest('section') as HTMLElement;
    expect(serviceSection).toBeTruthy();
    expect(
      serviceSection.textContent,
    ).toContain('https://api.example.com/open/v1/services/svc_1/search');
    expect(serviceSection.textContent).not.toContain('https://api.example.com//');

    fireEvent.click(serviceName);
    expect(
      await screen.findByText('https://api.example.com/open/v1/services/svc_1/query'),
    ).toBeTruthy();
    const paths = Array.from(
      document.querySelectorAll('.open-api-docs-service-endpoint-path'),
    ).map((node) => node.textContent);
    expect(paths).toEqual([
      'https://api.example.com/open/v1/services/svc_1/search',
      'https://api.example.com/open/v1/services/svc_1/query',
    ]);
  });

  it('服务级 base_url 优先于目录级 base_url 并规范尾斜杠', async () => {
    mockedCatalog.mockResolvedValue(
      makeCatalogResponse('https://catalog.example.com/', 'https://svc.example.com//'),
    );
    renderPage();

    const serviceName = await screen.findByText('检索服务');
    const serviceSection = serviceName.closest('section') as HTMLElement;
    expect(serviceSection).toBeTruthy();
    expect(
      serviceSection.textContent,
    ).toContain('https://svc.example.com/open/v1/services/svc_1/search');
    expect(serviceSection.textContent).not.toContain('catalog.example.com');

    fireEvent.click(serviceName);
    expect(
      await screen.findByText('https://svc.example.com/open/v1/services/svc_1/query'),
    ).toBeTruthy();
  });
});
