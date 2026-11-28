import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

interface Harness {
  store: Map<string, string>;
}

function installGlobals(
  pathname = '/apps/core-business/domain-knowledge/4441',
  search = '?with_stats=false',
  hash = '#section',
): Harness {
  const store = new Map<string, string>();
  const storage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, String(value)),
    removeItem: (key: string) => void store.delete(key),
  } as unknown as Storage;
  const fakeWindow: Record<string, unknown> = {
    sessionStorage: storage,
    location: { pathname, search, hash },
  };
  vi.stubGlobal('window', fakeWindow);
  return { store };
}

beforeEach(() => {
  vi.resetModules();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe('resumeStorageKey', () => {
  it('租户与用户两个维度都必填', async () => {
    installGlobals();
    const { resumeStorageKey } = await import('./resumeLocation');

    expect(resumeStorageKey('tenant_a', 'admin')).toBe('__JONEX_RESUME__:tenant_a:admin');
    expect(resumeStorageKey('', 'admin')).toBeNull();
    expect(resumeStorageKey('tenant_a', '')).toBeNull();
    expect(resumeStorageKey(undefined, 'admin')).toBeNull();
    expect(resumeStorageKey('tenant_a', undefined)).toBeNull();
  });

  it('不同租户/用户得到不同键', async () => {
    installGlobals();
    const { resumeStorageKey } = await import('./resumeLocation');

    expect(resumeStorageKey('tenant_a', 'admin')).not.toBe(resumeStorageKey('tenant_b', 'admin'));
    expect(resumeStorageKey('tenant_a', 'admin')).not.toBe(resumeStorageKey('tenant_a', 'coco'));
  });
});

describe('save / peek / consume', () => {
  it('不传 path 时记录当前页面完整地址', async () => {
    installGlobals('/apps/core-business/domain-knowledge/4441', '?with_stats=false', '#section');
    const mod = await import('./resumeLocation');

    mod.saveResumeLocation('tenant_a', 'admin');

    expect(mod.peekResumeLocation('tenant_a', 'admin')?.path).toBe(
      '/apps/core-business/domain-knowledge/4441?with_stats=false#section',
    );
  });

  it('恢复点只能消费一次', async () => {
    installGlobals();
    const mod = await import('./resumeLocation');

    mod.saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/4441');

    expect(mod.peekResumeLocation('tenant_a', 'admin')?.path).toBe(
      '/apps/core-business/domain-knowledge/4441',
    );
    expect(mod.consumeResumeLocation('tenant_a', 'admin')?.path).toBe(
      '/apps/core-business/domain-knowledge/4441',
    );
    expect(mod.consumeResumeLocation('tenant_a', 'admin')).toBeNull();
  });

  it('跨租户、跨账号读不到别人的恢复点', async () => {
    installGlobals();
    const mod = await import('./resumeLocation');

    mod.saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/4441');

    expect(mod.consumeResumeLocation('tenant_b', 'admin')).toBeNull();
    expect(mod.consumeResumeLocation('tenant_a', 'coco')).toBeNull();
    // 别人消费失败后，原主人的恢复点仍在
    expect(mod.consumeResumeLocation('tenant_a', 'admin')).not.toBeNull();
  });

  it('non-safe 路径一律拒绝写入', async () => {
    installGlobals();
    const mod = await import('./resumeLocation');

    for (const path of [
      '//evil.example.com/x',
      'https://evil.example.com/x',
      '/login',
      '/login?redirect=x',
      '/sso-error',
      'relative/path',
      '',
    ]) {
      mod.saveResumeLocation('tenant_a', 'admin', path);
      expect(mod.peekResumeLocation('tenant_a', 'admin')).toBeNull();
    }
  });

  it('过期条目读取时被清掉', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    installGlobals();
    const mod = await import('./resumeLocation');

    mod.saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/4441');
    expect(mod.hasPendingResume()).toBe(true);

    vi.setSystemTime(Date.now() + mod.RESUME_LOCATION_TTL_MS);

    expect(mod.peekResumeLocation('tenant_a', 'admin')).toBeNull();
    expect(mod.hasPendingResume()).toBe(false);
  });

  it('手动 clear 后读到 null', async () => {
    installGlobals();
    const mod = await import('./resumeLocation');

    mod.saveResumeLocation('tenant_a', 'admin', '/apps/core-business/domain-knowledge/4441');
    mod.clearResumeLocation('tenant_a', 'admin');

    expect(mod.peekResumeLocation('tenant_a', 'admin')).toBeNull();
    expect(mod.hasPendingResume()).toBe(false);
  });
});

describe('latest meta / app root', () => {
  it('记录 appId 与 appRootUrl，消费后指针一并清掉', async () => {
    installGlobals('/domain-knowledge/4441', '', '');
    const mod = await import('./resumeLocation');

    mod.configureResumeContext({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
    mod.saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/4441');

    const latest = mod.readLatestResumeMeta();
    expect(latest?.appId).toBe('core-business');
    expect(latest?.appRootUrl).toBe('http://localhost:5175/');
    expect(mod.hasPendingResume()).toBe(true);

    mod.consumeResumeLocation('tenant_a', 'admin');

    expect(mod.hasPendingResume()).toBe(false);
  });

  it('configureResumeContext 是合并而不是覆盖', async () => {
    installGlobals();
    const mod = await import('./resumeLocation');

    mod.configureResumeContext({ appId: 'core-business' });
    mod.configureResumeContext({ appRootUrl: 'http://localhost:5175/' });

    expect(mod.getResumeContext()).toEqual({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
  });
});

describe('storage 不可用', () => {
  it('没有 sessionStorage 时不抛异常，也不假装有恢复点', async () => {
    vi.stubGlobal('window', { location: { pathname: '/apps/a', search: '', hash: '' } });
    const mod = await import('./resumeLocation');

    expect(() => mod.saveResumeLocation('tenant_a', 'admin', '/apps/a')).not.toThrow();
    expect(mod.peekResumeLocation('tenant_a', 'admin')).toBeNull();
    expect(mod.hasPendingResume()).toBe(false);
  });
});
