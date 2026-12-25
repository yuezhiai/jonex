import React from 'react';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createI18nInstance } from '@jonex/i18n-resources';
import zhLocales from '@/locales/zh.json';
import enLocales from '@/locales/en.json';
import { getOpenApiCatalog } from '@/api/openApiCatalog';
import { getOpenApiPermissionCatalog } from '@/api/openApiPermissions';
import { listKnowledgeBases } from '@/api/spaces';
import { reviewOpenApiKey, type OpenApiKeyItem } from '@/api/openApiKeys';
import OpenApiKeyReviewDrawer from '../OpenApiKeyReviewDrawer';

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
  return { ...actual, reviewOpenApiKey: vi.fn() };
});

const mockedCatalog = vi.mocked(getOpenApiCatalog);
const mockedPermissionCatalog = vi.mocked(getOpenApiPermissionCatalog);
const mockedListKnowledgeBases = vi.mocked(listKnowledgeBases);
const mockedReview = vi.mocked(reviewOpenApiKey);

const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

const record: OpenApiKeyItem = {
  id: 'key_1',
  name: '待复核 Key',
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
  review_status: 'needs_review',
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
            resource_scopes: ['service'],
            risk_level: 'normal',
            implemented: true,
            grantable: true,
            runtime_actions: [],
          },
        ],
      },
    ],
  });
  mockedListKnowledgeBases.mockReset();
  mockedListKnowledgeBases.mockResolvedValue([
    { id: 'kb_1', name: '制度库', space_id: 'space_1' },
  ]);
  mockedReview.mockResolvedValue({ ...record, review_status: 'normal' });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderDrawer(onSaved = vi.fn(), current: OpenApiKeyItem = record) {
  const { container } = render(
    <I18nextProvider i18n={i18n}>
      <OpenApiKeyReviewDrawer open record={current} onClose={vi.fn()} onSaved={onSaved} />
    </I18nextProvider>,
  );
  return { onSaved, container };
}

function getResourcePanel(container: HTMLElement): HTMLElement {
  const root = document.body;
  const panels = root.querySelectorAll('.open-api-key-editor-panel');
  return (panels[0] ?? container.querySelector('.open-api-key-editor-panel')) as HTMLElement;
}

async function openKbNodePermissionModal(container: HTMLElement, label: string) {
  const resourcePanel = getResourcePanel(container);
  const chevron = resourcePanel.querySelector(
    '.open-api-key-editor-chevron',
  ) as HTMLButtonElement;
  await waitFor(() => expect(chevron.disabled).toBe(false));
  fireEvent.click(chevron);
  const group = await waitFor(() => {
    const kbRow = resourcePanel.querySelector('.open-api-key-editor-kb-row');
    expect(kbRow).toBeTruthy();
    const found = Array.from(
      kbRow!.querySelectorAll('.open-api-key-editor-permission-group'),
    ).find((item) => item.textContent?.includes(label)) as HTMLElement | undefined;
    expect(found).toBeTruthy();
    return found!;
  });
  const button = group.querySelector('button') as HTMLButtonElement;
  await waitFor(() => expect(button.disabled).toBe(false));
  fireEvent.click(button);
  expect(await screen.findByText('调整资源权限')).toBeTruthy();
}

describe('OpenApiKeyReviewDrawer resource model', () => {
  it('保留授权只提交 decision=keep', async () => {
    renderDrawer();
    expect(document.body.querySelector('.open-api-key-editor-panel')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    expect(mockedReview.mock.calls[0][1]).toEqual({ decision: 'keep' });
  });

  it('收窄提交 resource_permissions 完整快照，不携带旧授权字段', async () => {
    const { onSaved } = renderDrawer();
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    const payload = mockedReview.mock.calls[0][1];
    expect(payload.decision).toBe('narrow');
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
        permissions: ['document.write'],
        custom: true,
      },
    ]);
    expect(payload.permissions).toBeUndefined();
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it('收窄时修改接口权限会同时提交必要 permissions', async () => {
    renderDrawer();
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    const panels = document.body.querySelectorAll('.open-api-key-editor-panel');
    const permissionPanel = panels[1] as HTMLElement;
    const categoryChevron = permissionPanel.querySelector(
      '.open-api-key-editor-row .open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    await waitFor(() => expect(categoryChevron.disabled).toBe(false));
    fireEvent.click(categoryChevron);
    const writeCheckbox = await waitFor(() => {
      const label = Array.from(
        permissionPanel.querySelectorAll('.open-api-key-editor-item label'),
      ).find((item) => item.textContent?.includes('写入文档'));
      expect(label).toBeTruthy();
      return label!.querySelector('input[type="checkbox"]') as HTMLInputElement;
    });
    fireEvent.click(writeCheckbox);

    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    const payload = mockedReview.mock.calls[0][1];
    expect(payload.decision).toBe('narrow');
    expect(payload.permissions).toEqual(['knowledge.resource_read', 'knowledge.search_qa']);
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
  });

  it('复核收窄节点仅展示权限胶囊，不展示灰色权限名与原始权限码', async () => {
    const { container } = renderDrawer();
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();

    const resourcePanel = getResourcePanel(container);
    await waitFor(() =>
      expect(
        resourcePanel.querySelectorAll('.open-api-key-node-permission-capsule').length,
      ).toBeGreaterThan(0),
    );
    expect(resourcePanel.querySelector('.open-api-key-editor-permission-text')).toBeNull();
    const serviceRow = resourcePanel.querySelector('.open-api-key-editor-row') as HTMLElement;
    expect(serviceRow.textContent).toContain('2 项');
    expect(serviceRow.textContent).not.toContain('继承');

    const chevron = resourcePanel.querySelector(
      '.open-api-key-editor-chevron',
    ) as HTMLButtonElement;
    await waitFor(() => expect(chevron.disabled).toBe(false));
    fireEvent.click(chevron);
    await waitFor(() =>
      expect(resourcePanel.querySelector('.open-api-key-editor-kb-row')).toBeTruthy(),
    );
    const kbCapsules = Array.from(
      resourcePanel.querySelectorAll(
        '.open-api-key-editor-kb-row .open-api-key-node-permission-capsule',
      ),
    ).map((item) => item.textContent ?? '');
    expect(kbCapsules).toEqual(['自定义 · 1 项']);
    expect(resourcePanel.textContent).not.toContain('写入文档');
    expect(resourcePanel.textContent).not.toContain('问答检索');
    expect(resourcePanel.textContent).not.toContain('读取资源');

    expect(screen.queryByText('knowledge.resource_read')).toBeNull();
    expect(screen.queryByText('document.write')).toBeNull();
    expect(screen.queryByText('knowledge.search_qa')).toBeNull();

    // 点击胶囊仍可打开权限弹窗，弹窗内展示本地化权限名称
    const kbGroup = Array.from(
      resourcePanel.querySelectorAll('.open-api-key-editor-permission-group'),
    ).find((item) => item.textContent?.includes('知识库权限')) as HTMLElement;
    const capsule = kbGroup.querySelector('button') as HTMLButtonElement;
    fireEvent.click(capsule);
    expect(await screen.findByText('调整资源权限')).toBeTruthy();
    expect((await screen.findAllByText('写入文档')).length).toBeGreaterThan(0);
  });

  it('复核中自定义权限缺少默认权限子集时不能切换为继承默认', async () => {
    const { container } = renderDrawer();
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    await openKbNodePermissionModal(container, '知识库权限');

    const customRadio = screen.getByRole('radio', {
      name: '自定义权限',
    }) as HTMLInputElement;
    expect(customRadio.checked).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: '继承默认权限' }));

    expect(
      (
        await screen.findAllByText(
          '默认权限包含当前未授予的权限，不能直接切换为继承默认',
        )
      ).length,
    ).toBeGreaterThan(0);
    expect(
      (screen.getByRole('radio', { name: '自定义权限' }) as HTMLInputElement).checked,
    ).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(screen.queryByText('调整资源权限')).toBeNull());
    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    const payload = mockedReview.mock.calls[0][1];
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
        permissions: ['document.write'],
        custom: true,
      },
    ]);
  });

  it('复核中默认权限仍为当前子集时允许切回继承并提交 custom=false', async () => {
    const inheritReadyRecord: OpenApiKeyItem = {
      ...record,
      resource_permissions: (record.resource_permissions ?? []).map((item) =>
        item.resource_type === 'knowledge_base'
          ? {
              ...item,
              permissions: ['knowledge.resource_read', 'document.write'],
              custom: true,
            }
          : item,
      ),
    };
    const { container, onSaved } = renderDrawer(vi.fn(), inheritReadyRecord);
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    await openKbNodePermissionModal(container, '知识库权限');

    fireEvent.click(screen.getByRole('radio', { name: '继承默认权限' }));
    expect(
      (screen.getByRole('radio', { name: '继承默认权限' }) as HTMLInputElement).checked,
    ).toBe(true);
    fireEvent.click(screen.getByRole('button', { name: /确\s*认/ }));
    await waitFor(() => expect(screen.queryByText('调整资源权限')).toBeNull());

    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    const payload = mockedReview.mock.calls[0][1];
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
    await waitFor(() => expect(onSaved).toHaveBeenCalledTimes(1));
  });

  it('复核提交失败时保持抽屉并展示错误，不触发已保存回调', async () => {
    const error = new Error('resource_permission_not_subset') as Error & {
      errorDetails?: Record<string, unknown>;
    };
    error.errorDetails = { reason: 'resource_permission_not_subset' };
    mockedReview.mockRejectedValueOnce(error);
    const { onSaved } = renderDrawer();
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    expect(
      (await screen.findAllByText('收窄的资源权限必须是当前资源权限的子集')).length,
    ).toBeGreaterThan(0);
    expect(onSaved).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: /提交复核/ })).toBeTruthy();
  });

  it('复核收窄展示未关联知识库分组，可取消其授权且不提供检索问答权限', async () => {
    const recordWithUnbound: OpenApiKeyItem = {
      ...record,
      permissions: ['knowledge.resource_read', 'document.write', 'knowledge.search_qa'],
      resource_permissions: [
        ...(record.resource_permissions ?? []),
        {
          resource_type: 'knowledge_base',
          service_id: null,
          knowledge_base_id: 'kb_unbound',
          permissions: ['document.write'],
          custom: true,
        },
      ],
    };
    mockedListKnowledgeBases.mockResolvedValue([
      { id: 'kb_1', name: '制度库', space_id: 'space_1' },
      { id: 'kb_unbound', name: '未关联库', space_id: 'space_1' },
    ]);
    const { container } = renderDrawer(vi.fn(), recordWithUnbound);
    fireEvent.click(screen.getByText('收窄授权'));
    expect(await screen.findByText('检索服务')).toBeTruthy();
    const resourcePanel = getResourcePanel(container);
    const unboundGroup = await waitFor(() => {
      const row = resourcePanel.querySelector('.open-api-key-editor-unbound-row') as HTMLElement | null;
      expect(row).toBeTruthy();
      return row!;
    });
    expect(unboundGroup.textContent).toContain('未关联知识库');
    const unboundChevron = unboundGroup.querySelector(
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
    const checkbox = unboundRow.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(checkbox.checked).toBe(true);
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole('button', { name: /提交复核/ }));
    await waitFor(() => expect(mockedReview).toHaveBeenCalledTimes(1));
    const payload = mockedReview.mock.calls[0][1];
    expect(
      payload.resource_permissions?.some(
        (item) => item.knowledge_base_id === 'kb_unbound',
      ),
    ).toBe(false);
  });
});
