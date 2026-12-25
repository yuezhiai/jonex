import React from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import dayjs from 'dayjs';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createI18nInstance } from '@jonex/i18n-resources';
import zhLocales from '@/locales/zh.json';
import enLocales from '@/locales/en.json';
import {
  getTenantSuperAdminKey,
  type TenantSuperKeyItem,
} from '@/api/openApiKeys';
import TenantSuperKeyPanel from '../TenantSuperKeyPanel';

vi.mock('@/api/openApiKeys', async () => {
  const actual = await vi.importActual<typeof import('@/api/openApiKeys')>(
    '@/api/openApiKeys',
  );
  return { ...actual, getTenantSuperAdminKey: vi.fn() };
});

const mockedGet = vi.mocked(getTenantSuperAdminKey);

const i18n = createI18nInstance({
  lng: 'zh',
  resources: {
    zh: { translation: zhLocales },
    en: { translation: enLocales },
  },
});

function makeKey(overrides: Partial<TenantSuperKeyItem> = {}): TenantSuperKeyItem {
  return {
    id: 'super_1',
    key_kind: 'tenant_super_admin',
    name: '超管 Key',
    note: null,
    key_prefix: 'yxs_abcd',
    status: 'disabled',
    purpose: null,
    owner: null,
    created_by: 'alice',
    created_at: '2026-12-24T02:00:00+00:00',
    updated_at: null,
    expires_at: null,
    disabled_at: '2026-12-24T08:00:00+00:00',
    disabled_reason: 'manual',
    revoked_at: null,
    revoked_by: null,
    last_used_at: null,
    secret_version: 1,
    retiring_until: null,
    can_manage: true,
    warnings: [],
    ...overrides,
  };
}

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
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function renderPanel() {
  return render(
    <I18nextProvider i18n={i18n}>
      <TenantSuperKeyPanel visible />
    </I18nextProvider>,
  );
}

describe('TenantSuperKeyPanel 停用原因展示', () => {
  it('no_tenant_admin 展示自动停用原因、恢复指引与停用时间', async () => {
    const key = makeKey({ disabled_reason: 'no_tenant_admin' });
    mockedGet.mockResolvedValue({ key });
    renderPanel();
    expect(
      await screen.findByText('租户暂无可用租户管理员，系统自动停用'),
    ).toBeTruthy();
    expect(
      screen.getByText('请先恢复可用的租户管理员，再重新启用该 Key'),
    ).toBeTruthy();
    expect(screen.getByText('停用时间')).toBeTruthy();
    expect(
      screen.getAllByText(dayjs(key.disabled_at).format('YYYY-MM-DD HH:mm'))
        .length,
    ).toBeGreaterThan(0);
  });

  it('manual 展示手动停用原因且不显示管理员恢复指引', async () => {
    mockedGet.mockResolvedValue({ key: makeKey({ disabled_reason: 'manual' }) });
    renderPanel();
    expect(await screen.findByText('管理员手动停用')).toBeTruthy();
    expect(
      screen.queryByText('请先恢复可用的租户管理员，再重新启用该 Key'),
    ).toBeNull();
  });

  it('未知停用原因回落到通用兜底文案', async () => {
    mockedGet.mockResolvedValue({
      key: makeKey({ disabled_reason: 'future_reason' as never }),
    });
    renderPanel();
    expect(await screen.findByText('未记录停用原因')).toBeTruthy();
  });
});
