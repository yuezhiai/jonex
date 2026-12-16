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
import {
  createOpenApiKey,
  getOpenApiKey,
  getOpenApiKeyQuota,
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

vi.mock('@/api/openApiKeys', async () => {
  const actual = await vi.importActual<typeof import('@/api/openApiKeys')>('@/api/openApiKeys');
  return {
    ...actual,
    createOpenApiKey: vi.fn(),
    getOpenApiKey: vi.fn(),
    getOpenApiKeyQuota: vi.fn(),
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
const mockedCreate = vi.mocked(createOpenApiKey);
const mockedGetKey = vi.mocked(getOpenApiKey);
const mockedUpdate = vi.mocked(updateOpenApiKey);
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
          permission('knowledge.search_qa', '问答检索', 1, ['service_kb'], 'normal'),
        ],
      },
    ],
  });
  mockedQuota.mockResolvedValue({
    tenant: { limit: 0, used: 0, remaining: -1 },
    space: null,
  });
  mockedCreate.mockResolvedValue({
    id: 'key_new',
    name: '测试 Key',
    note: null,
    key_prefix: 'yxa_new',
    space_id: 'space_1',
    permissions: [],
    permissions_initialized: true,
    permission_model: 'resource',
    resource_permissions: [],
    service_permissions: [],
    kb_grants: [],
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
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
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
}

describe('OpenApiKeyEditor resource model', () => {
  it('创建时提交三类资源节点快照，并为高风险/写入权限带上确认标记', async () => {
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
        permissions: ['knowledge.resource_read'],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
      {
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
        custom: false,
      },
    ]);
    expect(payload.confirm_high_risk).toBe(true);
    expect(payload.confirm_write).toBe(true);
    expect(payload.service_permissions).toBeUndefined();
    expect(payload.kb_grants).toBeUndefined();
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
    ).toContain('继承 · 1 项');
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
    expect(kbCapsules).toEqual(expect.arrayContaining(['继承 · 1 项', '继承 · 2 项']));
    expect(resourcePanel.textContent).not.toContain('读取资源');
    expect(resourcePanel.textContent).not.toContain('写入文档');
    expect(resourcePanel.textContent).not.toContain('问答检索');

    // 打开知识库节点权限弹窗切换自定义，胶囊同步更新为自定义与权限数量
    const kbGroup = Array.from(
      resourcePanel.querySelectorAll('.open-api-key-editor-permission-group'),
    ).find((item) => item.textContent?.includes('知识库权限')) as HTMLElement;
    await openPermissionModal(kbGroup);
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
    await confirmPermissionModal();
    expect(
      Array.from(
        resourcePanel.querySelectorAll(
          '.open-api-key-editor-kb-row .open-api-key-node-permission-capsule',
        ),
      ).map((item) => item.textContent ?? ''),
    ).toContain('自定义 · 2 项');
  });

  it('创建时可将三类节点显式切换为自定义权限，并以默认权限集合提交 custom=true', async () => {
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
    expect(
      (screen.getByRole('radio', { name: '继承默认权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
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

    await openPermissionModal(getKbPermissionGroup(resourcePanel, '组合权限'));
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
    await confirmPermissionModal();

    await openPermissionModal(getKbPermissionGroup(resourcePanel, '知识库权限'));
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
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
        permissions: ['knowledge.resource_read'],
        custom: true,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: true,
      },
      {
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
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
        <MemoryRouter initialEntries={['/open-api-keys/key_1/edit']}>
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
    expect(
      (screen.getByRole('radio', { name: '继承默认权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: '自定义权限' }));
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
        permissions: ['knowledge.resource_read'],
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
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
        custom: false,
      },
    ]);
    expect(payload.permissions).toBeUndefined();
    expect(payload.confirm_high_risk).toBeUndefined();
    expect(payload.confirm_write).toBeUndefined();
  });

  it('legacy 编辑页不展示允许知识库区域', async () => {
    const legacyRecord: OpenApiKeyItem = {
      ...fullResourceRecord(),
      permission_model: 'legacy',
      resource_permissions: [],
      kb_grants: [{ service_id: 'svc_1', knowledge_base_id: 'kb_1', can_write: 0 }],
    };
    mockedGetKey.mockResolvedValue(legacyRecord);
    mockedUpdate.mockResolvedValue(legacyRecord);

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/open-api-keys/key_1/edit']}>
          <Routes>
            <Route path="/open-api-keys/:keyId/edit" element={<OpenApiKeyEditor />} />
          </Routes>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(await screen.findByText('领域服务授权')).toBeTruthy();
    expect(screen.queryByText('允许知识库')).toBeNull();
  });

  it('编辑时将自定义节点切回继承会以 custom=false 与默认权限集合提交', async () => {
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
        <MemoryRouter initialEntries={['/open-api-keys/key_1/edit']}>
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
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: '继承默认权限' }));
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
        permissions: ['knowledge.resource_read'],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
      {
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
        custom: false,
      },
    ]);
    expect(payload.permissions).toBeUndefined();
    expect(payload.confirm_high_risk).toBeUndefined();
    expect(payload.confirm_write).toBeUndefined();
  });

  it('全量授权同时全选接口权限与全部资源，并按写入确认提交全量载荷', async () => {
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
    const panels = container.querySelector('.open-api-key-editor-panels');
    const permissionPanel = panels?.children[0] as HTMLElement;
    await waitFor(() =>
      expect(permissionPanel.querySelectorAll('.open-api-key-editor-row input[type="checkbox"]').length).toBe(2),
    );
    // 不预先勾选任何接口权限：全量授权应自行全选左侧可授予权限
    expect(screen.getByText('已选 0 / 3')).toBeTruthy();

    const nameInput = screen.getByPlaceholderText('请输入 Key 名称');
    fireEvent.change(nameInput, { target: { value: '全量 Key' } });

    const fullGrantButton = screen.getByRole('button', { name: /全量授权/ }) as HTMLButtonElement;
    await waitFor(() => expect(fullGrantButton.disabled).toBe(false));
    fireEvent.click(fullGrantButton);
    const fullConfirm = await screen.findByRole('button', { name: /确认全量授权/ });
    expect((fullConfirm as HTMLButtonElement).disabled).toBe(true);
    expect(
      await screen.findByText(
        '将全选左侧全部 3 项可授予接口权限，并为当前空间全部 1 个可用领域服务及其关联的 1 个知识库授予继承默认权限。',
      ),
    ).toBeTruthy();
    fireEvent.click(await screen.findByText('我已知晓全量授权的影响，确认继续'));
    await waitFor(() => expect((fullConfirm as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(fullConfirm);

    expect(await screen.findByText('已选 3 / 3')).toBeTruthy();
    expect(screen.getByText('3 项接口权限 / 1 个领域服务 / 1 个知识库')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /创\s*建/ }));
    expect(await screen.findByText('确认保存授权？')).toBeTruthy();
    expect(screen.getByText('本次授权将新增高风险或写入权限')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /确认保存/ }));
    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.grant_source).toBe('full_with_write_confirm');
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
        permissions: ['knowledge.resource_read'],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.resource_read', 'document.write'],
        custom: false,
      },
      {
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
        custom: false,
      },
    ]);
    expect(payload.confirm_high_risk).toBe(true);
    expect(payload.confirm_write).toBe(true);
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
          permissions: ['knowledge.resource_read', 'document.write'],
          custom: false,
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
        <MemoryRouter initialEntries={['/open-api-keys/key_1/edit']}>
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
        permissions: [],
        custom: false,
      },
      {
        resource_type: 'knowledge_base',
        service_id: null,
        knowledge_base_id: 'kb_1',
        permissions: [],
        custom: false,
      },
      {
        resource_type: 'service_kb',
        service_id: 'svc_1',
        knowledge_base_id: 'kb_1',
        permissions: ['knowledge.search_qa'],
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
          resource_type: 'service_kb',
          service_id: 'svc_1',
          knowledge_base_id: 'kb_1',
          permissions: ['knowledge.search_qa'],
          custom: false,
        },
      ],
      service_permissions: [{ service_id: 'svc_1', permission_level: 'call' }],
      kb_grants: [{ service_id: 'svc_1', knowledge_base_id: 'kb_1', can_write: 0 }],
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
        <MemoryRouter initialEntries={['/open-api-keys/key_1/edit']}>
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
});
