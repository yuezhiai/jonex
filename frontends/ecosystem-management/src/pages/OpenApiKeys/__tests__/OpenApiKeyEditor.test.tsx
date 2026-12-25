import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createI18nInstance } from '@jonex/i18n-resources';
import zhLocales from '@/locales/zh.json';
import enLocales from '@/locales/en.json';
import { getOpenApiCatalog } from '@/api/openApiCatalog';
import { getOpenApiPermissionCatalog } from '@/api/openApiPermissions';
import { listKnowledgeBases } from '@/api/spaces';
import {
  createOpenApiKey,
  getOpenApiKey,
  getOpenApiKeyQuota,
  listOpenApiKeys,
  updateOpenApiKey,
  type OpenApiKeyItem,
} from '@/api/openApiKeys';
import OpenApiKeyEditor from '../editor';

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
  return {
    ...actual,
    createOpenApiKey: vi.fn(),
    getOpenApiKey: vi.fn(),
    getOpenApiKeyQuota: vi.fn(),
    listOpenApiKeys: vi.fn(),
    updateOpenApiKey: vi.fn(),
  };
});

vi.mock('@jonex/shell-sdk', async () => {
  const actual = await vi.importActual<typeof import('@jonex/shell-sdk')>('@jonex/shell-sdk');
  return { ...actual, readPersistedSpaceId: () => 'space_1' };
});

vi.mock('@jonex/shared-lib', async () => {
  const actual = await vi.importActual<typeof import('@jonex/shared-lib')>('@jonex/shared-lib');
  return {
    ...actual,
    usePermission: () => ({
      permissions: ['openapi:key:manage', 'openapi:key:grant', 'openapi:key:view'],
      hasPerm: () => true,
    }),
  };
});

const mockedCatalog = vi.mocked(getOpenApiCatalog);
const mockedPermissionCatalog = vi.mocked(getOpenApiPermissionCatalog);
const mockedListKnowledgeBases = vi.mocked(listKnowledgeBases);
const mockedCreate = vi.mocked(createOpenApiKey);
const mockedGetKey = vi.mocked(getOpenApiKey);
const mockedUpdate = vi.mocked(updateOpenApiKey);
const mockedList = vi.mocked(listOpenApiKeys);
const mockedQuota = vi.mocked(getOpenApiKeyQuota);

const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

function permission(code: string, name: string, order: number, scopes: string[], risk: 'normal' | 'high') {
  return {
    code,
    name,
    names: {},
    name_key: '',
    category_code: code.startsWith('knowledge.search') ? 'knowledge_service' : 'knowledge_resource',
    order,
    actions: [],
    selectable: true,
    resource_scopes: scopes,
    risk_level: risk,
    confirmation_flags: (risk === 'high' ? ['high_risk', 'write'] : []) as Array<'high_risk' | 'write' | 'destructive'>,
    implemented: true,
    grantable: true,
    runtime_actions: [],
  };
}

beforeAll(async () => {
  await i18n.changeLanguage('zh');
});

beforeEach(() => {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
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
  mockedCatalog.mockResolvedValue({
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
  mockedPermissionCatalog.mockResolvedValue({
    total: 3,
    locale: 'zh-CN',
    categories: [
      {
        code: 'knowledge_resource',
        name: '知识资源',
        names: {},
        order: 1,
        count: 2,
        items: [
          permission(
            'knowledge.resource_read',
            '读取资源',
            1,
            ['space', 'service', 'knowledge_base'],
            'normal',
          ),
          permission('document.write', '写入文档', 2, ['knowledge_base'], 'high'),
        ],
      },
      {
        code: 'knowledge_service',
        name: '知识服务',
        names: {},
        order: 2,
        count: 1,
        items: [
          permission('knowledge.search_qa', '问答检索', 1, ['service'], 'normal'),
        ],
      },
    ],
  });
  mockedListKnowledgeBases.mockReset();
  mockedListKnowledgeBases.mockResolvedValue([
    { id: 'kb_1', name: '制度库', space_id: 'space_1' },
  ]);
  mockedQuota.mockResolvedValue({
    tenant: { limit: 0, used: 0, remaining: -1 },
    space: null,
  });
  mockedList.mockResolvedValue({ items: [], total: 0 });
  mockedCreate.mockResolvedValue({
    id: 'key_new',
    name: '测试 Key',
    note: null,
    key_prefix: 'yxa_new',
    space_id: 'space_1',
    permissions: [],
    permissions_initialized: true,
    resource_permissions: [],
    status: 'active',
    review_status: 'normal',
    client_request_id: 'req',
    created_by: null,
    created_by_name: null,
    created_at: null,
    expires_at: null,
    disabled_at: null,
    revoked_at: null,
    revoked_by: null,
    last_used_at: null,
    last_used_ip: null,
    plaintext: 'yxa_secret',
    idempotent: false,
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

async function openPermissionModal(trigger: HTMLElement) {
  const button = within(trigger).getByRole('button', { name: /调整权限/ }) as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  expect(await screen.findByText('调整资源权限')).toBeTruthy();
}

function getKbPermissionGroup(resourcePanel: HTMLElement, label: string): HTMLElement {
  const kbRow = resourcePanel.querySelector('.open-api-key-editor-kb-row') as HTMLElement;
  const found = Array.from(
    kbRow.querySelectorAll('.open-api-key-editor-permission-group'),
  ).find((item) => item.textContent?.includes(label)) as HTMLElement | undefined;
  expect(found).toBeTruthy();
  return found!;
}

async function confirmPermissionModal() {
  fireEvent.click(screen.getByRole('button', { name: /^确\s*认$/ }));
  await waitFor(() => expect(screen.queryByText('调整资源权限')).toBeNull());
}

function fullResourceRecord(): OpenApiKeyItem {
  return {
    id: 'key_1',
    name: '资源 Key',
    note: null,
    key_prefix: 'yxa_res',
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
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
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
}

describe('OpenApiKeyEditor resource model', () => {
  it('创建时提交两类资源节点快照，并为高风险/写入权限带上确认标记', async () => {
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    expect(panels).toBeTruthy();
    const permissionPanel = panels?.children[0] as HTMLElement;
    const resourcePanel = panels?.children[1] as HTMLElement;
    await waitFor(() =>
      expect(permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length).toBe(2),
    );
    const categoryChecks = permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]');
    fireEvent.click(categoryChecks[0]);
    fireEvent.click(categoryChecks[1]);

    const nameInput = screen.getByPlaceholderText('请输入 Key 名称');
    fireEvent.change(nameInput, { target: { value: '测试 Key' } });

    const serviceCheckbox = resourcePanel.querySelector(
      '.open-api-key-editor-row input[type="checkbox"]',
    ) as HTMLInputElement;
    await waitFor(() => expect(serviceCheckbox.disabled).toBe(false));
    fireEvent.click(serviceCheckbox);

    fireEvent.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('本次授权将新增高风险或写入权限')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.permissions).toEqual([
      'knowledge.resource_read',
      'document.write',
      'knowledge.search_qa',
    ]);
    expect(payload.resource_permissions).toEqual([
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
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
    ]);
    expect(payload.confirm_high_risk).toBe(true);
    expect(payload.confirm_write).toBe(true);
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
  });

  it('新建页资源节点仅展示权限胶囊，不渲染继承/自定义 Tag 与灰色权限名', async () => {
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    const resourcePanel = panels?.children[1] as HTMLElement;
    await waitFor(() =>
      expect(
        permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length,
      ).toBe(2),
    );
    const categoryChecks = permissionPanel.querySelectorAll(
      '.open-api-key-editor-row input[type="checkbox"]',
    );
    fireEvent.click(categoryChecks[0]);
    fireEvent.click(categoryChecks[1]);

    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    const serviceCheckbox = serviceRow.querySelector('input[type="checkbox"]') as HTMLInputElement;
    await waitFor(() => expect(serviceCheckbox.disabled).toBe(false));
    fireEvent.click(serviceCheckbox);
    expect(
      serviceRow.querySelector('.open-api-key-node-permission-capsule')?.textContent,
    ).toBe('2 项');
    expect(serviceRow.textContent).not.toContain('继承');
    expect(resourcePanel.querySelector('.open-api-key-editor-permission-text')).toBeNull();
    expect(resourcePanel.textContent).not.toContain('读取资源');

    const chevron = serviceRow.querySelector('.open-api-key-editor-chevron') as HTMLButtonElement;
    fireEvent.click(chevron);
    await waitFor(() =>
      expect(resourcePanel.querySelector('.open-api-key-editor-kb-row')).toBeTruthy(),
    );
    const kbCapsules = Array.from(
      resourcePanel.querySelectorAll(
        '.open-api-key-editor-kb-row .open-api-key-node-permission-capsule',
      ),
    ).map((item) => item.textContent ?? '');
    expect(kbCapsules).toEqual(['2 项']);
    expect(resourcePanel.textContent).not.toContain('读取资源');
    expect(resourcePanel.textContent).not.toContain('写入文档');
    expect(resourcePanel.textContent).not.toContain('问答检索');

    // 权限弹窗隐藏继承默认权限页签，仅保留自定义权限
    const kbGroup = Array.from(
      resourcePanel.querySelectorAll('.open-api-key-editor-permission-group'),
    ).find((item) => item.textContent?.includes('知识库权限')) as HTMLElement;
    await openPermissionModal(kbGroup);
    expect(screen.queryByRole('radio', { name: '继承默认权限' })).toBeNull();
    expect(screen.queryByText('继承默认权限')).toBeNull();
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    await confirmPermissionModal();
    expect(
      Array.from(
        resourcePanel.querySelectorAll(
          '.open-api-key-editor-kb-row .open-api-key-node-permission-capsule',
        ),
      ).map((item) => item.textContent ?? ''),
    ).toContain('自定义 · 2 项');
  });

  it('创建时可将两类节点显式切换为自定义权限，并以默认权限集合提交 custom=true', async () => {
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    const resourcePanel = panels?.children[1] as HTMLElement;
    await waitFor(() =>
      expect(
        permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length,
      ).toBe(2),
    );
    const categoryChecks = permissionPanel.querySelectorAll(
      '.open-api-key-editor-row input[type="checkbox"]',
    );
    fireEvent.click(categoryChecks[0]);
    fireEvent.click(categoryChecks[1]);
    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '自定义 Key' },
    });

    const serviceCheckbox = resourcePanel.querySelector(
      '.open-api-key-editor-row input[type="checkbox"]',
    ) as HTMLInputElement;
    await waitFor(() => expect(serviceCheckbox.disabled).toBe(false));
    fireEvent.click(serviceCheckbox);

    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    await openPermissionModal(serviceRow);
    expect(screen.queryByRole('radio', { name: '继承默认权限' })).toBeNull();
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    const permissionCheckbox = screen.getByRole('checkbox', {
      name: '读取资源',
    }) as HTMLInputElement;
    expect(permissionCheckbox.checked).toBe(true);
    expect(permissionCheckbox.disabled).toBe(false);
    await confirmPermissionModal();

    const chevron = serviceRow.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    fireEvent.click(chevron);
    await waitFor(() =>
      expect(resourcePanel.querySelector('.open-api-key-editor-kb-row')).toBeTruthy(),
    );

    await openPermissionModal(getKbPermissionGroup(resourcePanel, '知识库权限'));
    expect(screen.queryByRole('radio', { name: '继承默认权限' })).toBeNull();
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    await confirmPermissionModal();

    fireEvent.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('本次授权将新增高风险或写入权限')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.resource_permissions).toEqual([
      {
        resource_type: 'service',
        service_id: 'svc_1',
        knowledge_base_id: null,
        permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
        custom: true,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: true,
      },
    ]);
  });

  it('编辑时仅切换节点为自定义也会提交完整 resource_permissions，且不触发风险确认', async () => {
    const resourceRecord = fullResourceRecord();
    mockedGetKey.mockResolvedValue(resourceRecord);
    mockedUpdate.mockResolvedValue(resourceRecord);

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
            <Route path="/open-api-keys" element={<div>列表页</div>} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const resourcePanel = panels?.children[1] as HTMLElement;
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    expect(
      serviceRow.querySelector('.open-api-key-node-permission-capsule')?.textContent,
    ).toBe('2 项');
    expect(serviceRow.textContent).not.toContain('继承');
    await openPermissionModal(serviceRow);
    expect(screen.queryByRole('radio', { name: '继承默认权限' })).toBeNull();
    expect(screen.queryByText('继承默认权限')).toBeNull();
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    await confirmPermissionModal();

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('确认保存授权？')).toBeTruthy();
    expect(screen.queryByText('本次授权将新增高风险或写入权限')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedUpdate).toHaveBeenCalledTimes(1));
    const payload = mockedUpdate.mock.calls[0][1];
    expect(payload.resource_permissions).toEqual([
      {
        resource_type: 'service',
        service_id: 'svc_1',
        knowledge_base_id: null,
        permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
        custom: true,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
    ]);
    expect(payload.permissions).toBeUndefined();
    expect(payload.confirm_high_risk).toBeUndefined();
    expect(payload.confirm_write).toBeUndefined();
  });

  it('存量旧授权行仅返回 resource_permissions 视图时正常渲染，编辑授权时提交 resource_permissions', async () => {
    const resourceViewOnlyRecord: OpenApiKeyItem = {
      ...fullResourceRecord(),
      permissions_initialized: false,
    };
    mockedGetKey.mockResolvedValue(resourceViewOnlyRecord);
    mockedUpdate.mockResolvedValue(resourceViewOnlyRecord);

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    expect(screen.getByText('资源授权')).toBeTruthy();
    expect(screen.queryByText('领域服务授权')).toBeNull();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const resourcePanel = panels?.children[1] as HTMLElement;
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    await openPermissionModal(serviceRow);
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
    await confirmPermissionModal();

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('确认保存授权？')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedUpdate).toHaveBeenCalledTimes(1));
    const payload = mockedUpdate.mock.calls[0][1];
    expect(payload.resource_permissions).toEqual([
      {
        resource_type: 'service',
        service_id: 'svc_1',
        knowledge_base_id: null,
        permissions: ['knowledge.resource_read', 'knowledge.search_qa'],
        custom: true,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
    ]);
    expect(payload.permissions).toBeUndefined();
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
  });

  it('编辑页隐藏继承默认权限页签，仅保留自定义权限', async () => {
    const baseRecord = fullResourceRecord();
    const customRecord: OpenApiKeyItem = {
      ...baseRecord,
      resource_permissions: (baseRecord.resource_permissions ?? []).map((item) =>
        item.resource_type === 'service' ? { ...item, custom: true } : item,
      ),
    };
    mockedGetKey.mockResolvedValue(customRecord);
    mockedUpdate.mockResolvedValue(customRecord);

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
            <Route path="/open-api-keys" element={<div>列表页</div>} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const resourcePanel = panels?.children[1] as HTMLElement;
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    await openPermissionModal(serviceRow);
    expect(screen.queryByRole('radio', { name: '继承默认权限' })).toBeNull();
    expect(screen.queryByText('继承默认权限')).toBeNull();
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    await confirmPermissionModal();
  });

  it('新建页隐藏全量授权按钮，且空权限时不展示服务权限提示且知识库显示无适用权限', async () => {
    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    expect(screen.queryByText('全选资源')).toBeNull();
    expect(screen.queryByRole('button', { name: /全量授权/ })).toBeNull();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    const resourcePanel = panels?.children[1] as HTMLElement;
    await waitFor(() =>
      expect(permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length).toBe(2),
    );
    expect(screen.getByText('已选 0 / 3')).toBeTruthy();

    // 不勾选任何接口权限，仅勾选资源授权
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    const serviceCheckbox = serviceRow.querySelector('input[type="checkbox"]') as HTMLInputElement;
    await waitFor(() => expect(serviceCheckbox.disabled).toBe(false));
    fireEvent.click(serviceCheckbox);
    expect(serviceRow.textContent).not.toContain('无适用权限');

    const chevron = serviceRow.querySelector('.open-api-key-editor-chevron') as HTMLButtonElement;
    fireEvent.click(chevron);
    await waitFor(() =>
      expect(resourcePanel.querySelector('.open-api-key-editor-kb-row')).toBeTruthy(),
    );
    const kbRow = resourcePanel.querySelector('.open-api-key-editor-kb-row') as HTMLElement;
    expect(kbRow.textContent).not.toContain('组合权限');
    expect(kbRow.textContent).toContain('知识库权限');
    expect(kbRow.textContent).toContain('无适用权限');
  });

  it('编辑页同样隐藏全量授权按钮', async () => {
    mockedGetKey.mockResolvedValue(fullResourceRecord());

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    await waitFor(() =>
      expect(permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length).toBe(2),
    );
    expect(screen.queryByRole('button', { name: /全量授权/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /API 接入文档/ })).toBeNull();
  });

  it('全局权限收缩导致资源节点为空时保留后端错误提示，不提示已保存', async () => {
    const resourceRecord: OpenApiKeyItem = {
      id: 'key_1',
      name: '资源 Key',
      note: null,
      key_prefix: 'yxa_res',
      space_id: 'space_1',
      permissions: [
        'knowledge.resource_read',
        'document.write',
        'knowledge.search_qa',
      ],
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
          permissions: ['knowledge.resource_read', 'document.write'],
          custom: false,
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
    mockedGetKey.mockResolvedValue(resourceRecord);
    const error = new Error('resource_permission_empty') as Error & {
      errorDetails?: Record<string, unknown>;
    };
    error.errorDetails = {
      reason: 'resource_permission_empty',
      resource_key: 'service:svc_1',
    };
    mockedUpdate.mockRejectedValue(error);

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    await waitFor(() =>
      expect(permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length).toBe(2),
    );
    // 取消「知识资源」分类，服务与知识库节点的继承权限被收缩为空
    const categoryChecks = permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]');
    fireEvent.click(categoryChecks[0]);

    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('确认保存授权？')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedUpdate).toHaveBeenCalledTimes(1));
    const payload = mockedUpdate.mock.calls[0][1];
    expect(payload.permissions).toEqual(['knowledge.search_qa']);
    expect(payload.resource_permissions).toEqual([
      {
        resource_type: 'service',
        service_id: 'svc_1',
        knowledge_base_id: null,
        permissions: ['knowledge.search_qa'],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: [],
        custom: false,
      },
    ]);
    expect(
      (await screen.findAllByText('存在没有任何有效权限的资源节点，请调整或移除该资源')).length,
    ).toBeGreaterThan(0);
    expect(screen.queryByText('更新成功')).toBeNull();
  });

  it('仅修改基本信息时不回写资源权限快照', async () => {
    const resourceRecord: OpenApiKeyItem = {
      id: 'key_1',
      name: '资源 Key',
      note: null,
      key_prefix: 'yxa_res',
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
    mockedGetKey.mockResolvedValue(resourceRecord);
    mockedUpdate.mockResolvedValue(resourceRecord);

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/0123456789abcdef0123456789abcdef/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
            <Route path="/open-api-keys" element={<div>列表页</div>} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const nameInput = screen.getByDisplayValue('资源 Key');
    fireEvent.change(nameInput, { target: { value: '资源 Key 2' } });
    fireEvent.click(screen.getByRole('button', { name: /保\s*存/ }));
    expect(await screen.findByText('确认保存授权？')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedUpdate).toHaveBeenCalledTimes(1));
    const payload = mockedUpdate.mock.calls[0][1];
    expect(payload.name).toBe('资源 Key 2');
    expect(payload.resource_permissions).toBeUndefined();
    expect(payload.permissions).toBeUndefined();
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
  });

  it('精细化授权跳转带入基础信息，接口权限与资源授权保持空白', async () => {
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter
          initialEntries={[
            {
              pathname: '/open-api-keys/new',
              state: {
                basicInfo: {
                  name: '带入名称',
                  note: '带入说明',
                  expiry_type: '6m',
                  expiry_custom: null,
                },
              },
            },
          ]}
        >
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByDisplayValue('带入名称')).toBeTruthy();
    expect(screen.getByDisplayValue('带入说明')).toBeTruthy();
    expect(await screen.findByText('0 项接口权限 / 0 个领域服务 / 0 个知识库')).toBeTruthy();
  });

  it('服务节点可勾选检索问答与智能问数，知识库节点不展示服务专属权限，未关联知识库可独立授权', async () => {
    mockedListKnowledgeBases.mockResolvedValue([
      { id: 'kb_1', name: '制度库', space_id: 'space_1' },
      { id: 'kb_unbound', name: '未关联库', space_id: 'space_1' },
    ]);
    mockedPermissionCatalog.mockResolvedValue({
      total: 4,
      locale: 'zh-CN',
      categories: [
        {
          code: 'knowledge_resource',
          name: '知识资源',
          names: {},
          order: 1,
          count: 2,
          items: [
            permission(
              'knowledge.resource_read',
              '读取资源',
              1,
              ['service', 'knowledge_base'],
              'normal',
            ),
            permission('document.write', '写入文档', 2, ['knowledge_base'], 'high'),
          ],
        },
        {
          code: 'knowledge_service',
          name: '知识服务',
          names: {},
          order: 2,
          count: 2,
          items: [
            permission('knowledge.search_qa', '问答检索', 1, ['service'], 'normal'),
            permission('knowledge.ask_data', '智能问数', 2, ['service'], 'normal'),
          ],
        },
      ],
    });

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    expect(await screen.findByText('未关联知识库')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels') as HTMLElement;
    const permissionPanel = panels.children[0] as HTMLElement;
    const resourcePanel = panels.children[1] as HTMLElement;
    await waitFor(() =>
      expect(
        permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length,
      ).toBe(2),
    );
    const categoryChecks = permissionPanel.querySelectorAll(
      '.open-api-key-editor-row input[type="checkbox"]',
    );
    fireEvent.click(categoryChecks[0]);
    fireEvent.click(categoryChecks[1]);

    // 仅勾选未关联知识库时不产生服务节点
    const unboundGroupRow = resourcePanel.querySelector(
      '.open-api-key-editor-unbound-row',
    ) as HTMLElement;
    const unboundChevron = unboundGroupRow.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    fireEvent.click(unboundChevron);
    const unboundRow = await waitFor(() => {
      const row = Array.from(
        resourcePanel.querySelectorAll('.open-api-key-editor-kb-row'),
      ).find((item) => item.textContent?.includes('未关联库')) as HTMLElement | undefined;
      expect(row).toBeTruthy();
      return row!;
    });
    const unboundCheckbox = unboundRow.querySelector('input[type="checkbox"]') as HTMLInputElement;
    fireEvent.click(unboundCheckbox);
    expect(screen.getByText('0 个领域服务 / 1 个知识库')).toBeTruthy();

    // 未关联知识库权限弹窗仅提供知识库自身权限，不包含检索问答/智能问数
    const unboundCapsule = unboundRow.querySelector(
      '.open-api-key-node-permission-capsule',
    ) as HTMLButtonElement;
    await waitFor(() => expect(unboundCapsule.disabled).toBe(false));
    fireEvent.click(unboundCapsule);
    expect(await screen.findByText('调整资源权限')).toBeTruthy();
    expect(screen.getByText('写入文档')).toBeTruthy();
    expect(screen.queryByText('问答检索')).toBeNull();
    expect(screen.queryByText('智能问数')).toBeNull();
    await confirmPermissionModal();

    // 领域服务节点权限弹窗可勾选检索问答与智能问数
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    const serviceCheckbox = serviceRow.querySelector('input[type="checkbox"]') as HTMLInputElement;
    await waitFor(() => expect(serviceCheckbox.disabled).toBe(false));
    fireEvent.click(serviceCheckbox);
    await openPermissionModal(serviceRow);
    expect(screen.getByText('问答检索')).toBeTruthy();
    expect(screen.getByText('智能问数')).toBeTruthy();
    await confirmPermissionModal();

    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '两层授权 Key' },
    });
    fireEvent.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('本次授权将新增高风险或写入权限')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.permissions).toEqual([
      'knowledge.resource_read',
      'document.write',
      'knowledge.search_qa',
      'knowledge.ask_data',
    ]);
    expect(payload.resource_permissions).toEqual([
      {
        resource_type: 'service',
        service_id: 'svc_1',
        knowledge_base_id: null,
        permissions: [
          'knowledge.resource_read',
          'knowledge.search_qa',
          'knowledge.ask_data',
        ],
        custom: true,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_unbound',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: true,
      },
    ]);
  });

  it('左侧展示可勾选的空间级创建权限，确认标记生效且允许仅空间级权限提交空资源快照', async () => {
    mockedPermissionCatalog.mockResolvedValue({
      total: 2,
      locale: 'zh-CN',
      categories: [
        {
          code: 'knowledge_resource',
          name: '知识资源',
          names: {},
          order: 1,
          count: 1,
          items: [
            permission('knowledge.kb_create', '创建知识库', 1, ['space'], 'high'),
          ],
        },
        {
          code: 'knowledge_service',
          name: '知识服务',
          names: {},
          order: 2,
          count: 1,
          items: [
            permission('service.create', '创建领域服务', 1, ['space'], 'high'),
          ],
        },
      ],
    });

    const { container } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/new']}>
          <Routes>
            <Route path="/open-api-keys/new" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = container.querySelector('.open-api-key-editor-panels') as HTMLElement;
    const permissionPanel = panels.children[0] as HTMLElement;
    const chevrons = permissionPanel.querySelectorAll(
      '.open-api-key-editor-row .open-api-key-editor-chevron',
    ) as NodeListOf<HTMLButtonElement>;
    fireEvent.click(chevrons[0]);
    const kbCreateCheckbox = (await screen.findByRole('checkbox', {
      name: /创建知识库/,
    })) as HTMLInputElement;
    expect(kbCreateCheckbox.disabled).toBe(false);
    expect(screen.getAllByText('空间级').length).toBeGreaterThan(0);
    fireEvent.click(kbCreateCheckbox);
    fireEvent.click(chevrons[1]);
    const serviceCreateCheckbox = (await screen.findByRole('checkbox', {
      name: /创建领域服务/,
    })) as HTMLInputElement;
    expect(serviceCreateCheckbox.disabled).toBe(false);
    fireEvent.click(serviceCreateCheckbox);
    expect(screen.getByText('已选 2 / 2')).toBeTruthy();

    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '空间级权限 Key' },
    });
    fireEvent.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('本次授权将新增高风险或写入权限')).toBeTruthy();
    expect(screen.getByText(/高风险权限：.*创建知识库/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));

    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.permissions).toEqual(['knowledge.kb_create', 'service.create']);
    expect(payload.resource_permissions).toEqual([]);
    expect(payload.confirm_high_risk).toBe(true);
    expect(payload.confirm_write).toBe(true);
  });
});
