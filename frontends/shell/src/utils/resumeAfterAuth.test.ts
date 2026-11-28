import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  RESUME_LOCATION_AUTO_MS,
  configureResumeContext,
  peekResumeLocation,
  saveResumeLocation,
} from '@jonex/shell-sdk';
import type { ShellUser } from '@jonex/shell-sdk';
import { resolveResumeAfterAuth } from './resumeAfterAuth';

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
    location: { pathname: '/', search: '', hash: '', origin: 'http://localhost' },
  });
  vi.stubGlobal('sessionStorage', storage);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('resolveResumeAfterAuth', () => {
  it('没有用户时不动', () => {
    expect(resolveResumeAfterAuth(null, '/')).toEqual({ kind: 'none' });
  });

  it('已经在深链上：不自动恢复，并清掉陈旧条目', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(resolveResumeAfterAuth(makeUser('tenant_a'), '/apps/core-business/domain-knowledge/1')).toEqual({
      kind: 'none',
    });
    expect(peekResumeLocation('tenant_a', 'admin')).toBeNull();
  });

  it('根路径：同租户同用户恢复并消费', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(resolveResumeAfterAuth(makeUser('tenant_a'), '/')).toEqual({
      kind: 'navigate',
      path: '/apps/core-business/domain-knowledge/1',
    });
    expect(resolveResumeAfterAuth(makeUser('tenant_a'), '/')).toEqual({ kind: 'none' });
  });

  it('根路径：跨租户/跨账号不恢复', () => {
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    expect(resolveResumeAfterAuth(makeUser('tenant_b'), '/')).toEqual({ kind: 'none' });
    expect(resolveResumeAfterAuth(makeUser('tenant_a', 'coco'), '/')).toEqual({ kind: 'none' });
  });

  it('子应用恢复点：硬跳到应用根，留给子应用消费', () => {
    configureResumeContext({ appId: 'core-business', appRootUrl: 'http://localhost:5175/' });
    saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/1');

    expect(resolveResumeAfterAuth(makeUser('tenant_a'), '/')).toEqual({
      kind: 'hard-navigate',
      url: 'http://localhost:5175/',
    });
    expect(peekResumeLocation('tenant_a', 'admin')?.path).toBe('/domain-knowledge/1');
  });

  it('超过自动恢复窗口的恢复点不再自动跳转', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/1');

    vi.setSystemTime(Date.now() + RESUME_LOCATION_AUTO_MS + 1);

    expect(resolveResumeAfterAuth(makeUser('tenant_a'), '/')).toEqual({ kind: 'none' });
  });
});
