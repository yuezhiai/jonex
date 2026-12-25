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
import {
  createOpenApiKey,
  getOpenApiKeyQuota,
  listOpenApiKeys,
  type OpenApiKeyCreateResult,
} from '@/api/openApiKeys';
import QuickCreateModal from '../QuickCreateModal';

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
    getOpenApiKeyQuota: vi.fn(),
    listOpenApiKeys: vi.fn(),
  };
});

const mockedCatalog = vi.mocked(getOpenApiCatalog);
const mockedPermissionCatalog = vi.mocked(getOpenApiPermissionCatalog);
const mockedListKnowledgeBases = vi.mocked(listKnowledgeBases);
const mockedCreate = vi.mocked(createOpenApiKey);
const mockedList = vi.mocked(listOpenApiKeys);
const mockedQuota = vi.mocked(getOpenApiKeyQuota);

const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

function permission(
  code: string,
  name: string,
  order: number,
  scopes: string[],
  risk: 'normal' | 'high',
  opts?: { implemented?: boolean; grantable?: boolean },
) {
  return {
    code,
    name,
    names: {},
    name_key: '',
    category_code: 'knowledge_resource',
    order,
    actions: [],
    selectable: true,
    resource_scopes: scopes,
    risk_level: risk,
    confirmation_flags: (risk === 'high' ? ['high_risk', 'write'] : []) as Array<
      'high_risk' | 'write' | 'destructive'
    >,
    implemented: opts?.implemented ?? true,
    grantable: opts?.grantable ?? true,
    runtime_actions: [],
  };
}

const createdResult: OpenApiKeyCreateResult = {
  id: 'key_new',
  name: '快速 Key',
  note: '批量创建',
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
            '知识资源读取',
            1,
            ['space', 'service', 'knowledge_base'],
            'normal',
          ),
          permission(
            'document.write',
            '文档写入',
            2,
            ['knowledge_base'],
            'high',
          ),
        ],
      },
      {
        code: 'knowledge_service',
        name: '知识服务',
        names: {},
        order: 2,
        count: 2,
        items: [
          permission(
            'knowledge.search_qa',
            '知识检索与问答',
            1,
            ['service'],
            'normal',
          ),
          permission(
            'knowledge.review',
            '智能审核',
            2,
            ['knowledge_base'],
            'normal',
            { implemented: false, grantable: false },
          ),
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
  mockedCreate.mockResolvedValue(createdResult);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderModal(overrides?: {
  onClose?: () => void;
  onCreated?: (result: OpenApiKeyCreateResult) => void;
  onFineGrant?: (draft: unknown) => void;
}) {
  const onClose = overrides?.onClose ?? vi.fn();
  const onCreated = overrides?.onCreated ?? vi.fn();
  const onFineGrant = overrides?.onFineGrant ?? vi.fn();
  render(
    <I18nextProvider i18n={i18n}>
      <QuickCreateModal
        open
        spaceId="space_1"
        onClose={onClose}
        onCreated={onCreated}
        onFineGrant={onFineGrant}
      />
    </I18nextProvider>,
  );
  return { onClose, onCreated, onFineGrant };
}

describe('QuickCreateModal', () => {
  it('默认全选已实现接口权限与当前空间全部资源，风险确认后提交全量载荷', async () => {
    const { onCreated } = renderModal();

    expect(await screen.findByText('默认授权范围')).toBeTruthy();
    expect(screen.getByText('所属领域空间：研发空间')).toBeTruthy();
    expect(screen.getByText('接口权限：全部 3 项（含高风险与写入权限）')).toBeTruthy();
    expect(
      screen.getByText('资源授权：1 个领域服务 / 1 个知识库（当前空间全部可用资源）'),
    ).toBeTruthy();

    const submitBtn = screen.getByRole('button', { name: /快速创建/ }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);

    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '快速 Key' },
    });
    fireEvent.change(screen.getByPlaceholderText('请输入备注（选填）'), {
      target: { value: '批量创建' },
    });
    fireEvent.click(screen.getByText('我已知晓上述授权范围与风险，确认继续'));
    await waitFor(() => expect(submitBtn.disabled).toBe(false));

    fireEvent.click(submitBtn);

    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    expect(payload.name).toBe('快速 Key');
    expect(payload.note).toBe('批量创建');
    expect(payload.space_id).toBe('space_1');
    expect(payload.expires_at).toBeTruthy();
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
    expect(payload.grant_source).toBe('full_with_write_confirm');
    expect(payload.confirm_high_risk).toBe(true);
    expect(payload.confirm_write).toBe(true);
    expect(payload).not.toHaveProperty('service_permissions');
    expect(payload).not.toHaveProperty('kb_grants');
    expect(onCreated).toHaveBeenCalledWith(createdResult);
  });

  it('精细化授权带入已填写的基础信息草稿', async () => {
    const { onFineGrant } = renderModal();
    await screen.findByText('默认授权范围');

    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '预填名称' },
    });
    fireEvent.change(screen.getByPlaceholderText('请输入备注（选填）'), {
      target: { value: '预填备注' },
    });
    fireEvent.click(screen.getByRole('button', { name: /精细化授权/ }));

    expect(onFineGrant).toHaveBeenCalledWith({
      name: '预填名称',
      note: '预填备注',
      expiry_type: '12m',
      expiry_custom: null,
    });
  });

  it('目录加载失败时展示错误并重试，且不能提交', async () => {
    mockedCatalog.mockRejectedValueOnce(new Error('目录加载失败'));
    renderModal();

    expect(await screen.findByText('授权目录加载失败，请重试')).toBeTruthy();
    const submitBtn = screen.getByRole('button', { name: /快速创建/ }) as HTMLButtonElement;
    expect(submitBtn.disabled).toBe(true);
  });

  it('纯空白名称与同空间重名名称在提交前被拦截', async () => {
    mockedList.mockResolvedValue({
      items: [
        {
          ...createdResult,
          id: 'key_existing',
          name: '已存在的 Key',
          status: 'active',
        },
      ],
      total: 1,
    });
    renderModal();
    await screen.findByText('默认授权范围');
    await waitFor(() => expect(mockedList).toHaveBeenCalledWith({ space_id: 'space_1' }));

    const submitBtn = screen.getByRole('button', { name: /快速创建/ }) as HTMLButtonElement;
    fireEvent.click(screen.getByText('我已知晓上述授权范围与风险，确认继续'));
    await waitFor(() => expect(submitBtn.disabled).toBe(false));

    const nameInput = screen.getByPlaceholderText('请输入 Key 名称');
    fireEvent.change(nameInput, { target: { value: '   ' } });
    fireEvent.click(submitBtn);
    expect(await screen.findByText('请输入 Key 名称')).toBeTruthy();
    expect(mockedCreate).not.toHaveBeenCalled();

    fireEvent.change(nameInput, { target: { value: '已存在的 Key' } });
    fireEvent.click(submitBtn);
    expect(await screen.findByText('当前空间已存在同名 Key')).toBeTruthy();
    expect(mockedCreate).not.toHaveBeenCalled();
  });

  it('默认全量授权纳入未关联知识库，仅授予知识库自身适用权限', async () => {
    mockedListKnowledgeBases.mockResolvedValue([
      { id: 'kb_1', name: '制度库', space_id: 'space_1' },
      { id: 'kb_unbound', name: '未关联库', space_id: 'space_1' },
    ]);
    renderModal();
    expect(await screen.findByText('默认授权范围')).toBeTruthy();
    expect(
      screen.getByText('资源授权：1 个领域服务 / 2 个知识库（当前空间全部可用资源）'),
    ).toBeTruthy();
    fireEvent.change(screen.getByPlaceholderText('请输入 Key 名称'), {
      target: { value: '含未关联库 Key' },
    });
    fireEvent.click(screen.getByText('我已知晓上述授权范围与风险，确认继续'));
    const submitBtn = screen.getByRole('button', { name: /快速创建/ }) as HTMLButtonElement;
    await waitFor(() => expect(submitBtn.disabled).toBe(false));
    fireEvent.click(submitBtn);
    await waitFor(() => expect(mockedCreate).toHaveBeenCalledTimes(1));
    const payload = mockedCreate.mock.calls[0][0];
    const unboundNode = payload.resource_permissions?.find(
      (item) => item.knowledge_base_id === 'kb_unbound',
    );
    expect(unboundNode).toEqual({
      resource_type: 'knowledge_base',
      service_id: null,
      knowledge_base_id: 'kb_unbound',
      permissions: ['knowledge.resource_read', 'document.write'],
      custom: false,
    });
    expect(unboundNode?.permissions).not.toContain('knowledge.search_qa');
  });
});
