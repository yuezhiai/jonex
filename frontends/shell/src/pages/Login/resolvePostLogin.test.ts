import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configureResumeContext, peekResumeLocation, saveResumeLocation } from '@jonex/shell-sdk';
import type { ShellUser } from '@jonex/shell-sdk';
import { resolvePostLoginAction } from './resolvePostLogin';

function makeUser(tenantId: string, id = 'admin'): ShellUser {
  return {
    id,
    username: id,
    tenantId,
    roles: [],
    isPlatformAdmin: false,
    isTenantAdmin: false,
    permissions: [],
  };
}

beforeEach(() => {
  const store = new Map<string, string>();
  const storage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, String(value)),
    removeItem: (key: string) => void store.delete(key),
  };
  vi.stubGlobal('window', {
    sessionStorage: storage,
    localStorage: storage,
    location: { pathname: '/login', search: '', hash: '', origin: 'http://localhost' },
  });
  vi.stubGlobal('sessionStorage', storage);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('resolvePostLoginAction', () => {
  it('显式 redirect 优先于恢复点', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(
      resolvePostLoginAction('http://localhost/apps/core-business/domain-knowledge/2', makeUser('tenant_a')),
    ).toEqual({
      kind: 'redirect',
      url: 'http://localhost/apps/core-business/domain-knowledge/2',
    });
  });

  it('没有 redirect 也没有恢复点时回首页', () => {
    expect(resolvePostLoginAction(null, makeUser('tenant_a'))).toEqual({ kind: 'home' });
    expect(resolvePostLoginAction(null, null)).toEqual({ kind: 'home' });
  });

  it('同租户同用户：消费恢复点并 navigate', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(resolvePostLoginAction(null, makeUser('tenant_a'))).toEqual({
      kind: 'navigate',
      path: '/apps/core-business/domain-knowledge/1',
    });
    // 一次性：第二次回首页
    expect(resolvePostLoginAction(null, makeUser('tenant_a'))).toEqual({ kind: 'home' });
  });

  it('跨租户/跨账号读不到别人的恢复点', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(resolvePostLoginAction(null, makeUser('tenant_b'))).toEqual({ kind: 'home' });
    expect(resolvePostLoginAction(null, makeUser('tenant_a', 'coco'))).toEqual({ kind: 'home' });
    // 原主人的恢复点仍在
    expect(peekResumeLocation('tenant_a', 'admin')?.path).toBe(
      '/apps/core-business/domain-knowledge/1',
    );
  });

  it('子应用恢复点只 peek：回应用根，留给子应用消费', () => {
    configureResumeContext({ appId: 'core-business', appRootUrl: 'http://localhost:5175/' });
    saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/1');

    expect(resolvePostLoginAction(null, makeUser('tenant_a'))).toEqual({
      kind: 'redirect',
      url: 'http://localhost:5175/',
    });
    // 没有被登录页消费掉
    expect(peekResumeLocation('tenant_a', 'admin')?.path).toBe('/domain-knowledge/1');
  });
});
