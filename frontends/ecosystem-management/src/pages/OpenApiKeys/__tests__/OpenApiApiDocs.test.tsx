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
});
