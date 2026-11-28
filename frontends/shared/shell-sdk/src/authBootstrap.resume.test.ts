import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

interface Harness {
  store: Map<string, string>;
}

function installGlobals(initialHref: string): Harness {
  const store = new Map<string, string>();
  const storage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => void store.set(key, String(value)),
    removeItem: (key: string) => void store.delete(key),
  };
  const initial = new URL(initialHref);
  const location = {
    href: initial.toString(),
    origin: initial.origin,
    pathname: initial.pathname,
    search: initial.search,
    hash: initial.hash,
  };
  const go = (href: string) => {
    const next = new URL(href, location.origin);
    location.href = next.toString();
    location.pathname = next.pathname;
    location.search = next.search;
    location.hash = next.hash;
  };
  const fakeWindow = {
    localStorage: storage,
    sessionStorage: storage,
    location,
    history: {
      replaceState: (_state: unknown, _title: string, url: string) => go(url),
    },
  };
  vi.stubGlobal('window', fakeWindow);
  vi.stubGlobal('localStorage', storage);
  vi.stubGlobal('sessionStorage', storage);
  return { store };
}

function jsonResponse(payload: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: async () => payload,
  } as unknown as Response;
}

const TICKET_URL = 'http://localhost:5175/?ticket=t-1&state=s-1';
const LOGIN_URL = 'http://localhost:5173/login';
const EXCHANGE_URL = 'http://localhost:5173/api/v1/auth/login-ticket/exchange';
const AUTH_ME_URL = 'http://localhost:5173/api/v1/auth/me';

beforeEach(() => {
  vi.resetModules();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('bootstrapStandaloneAuth —— ticket 回跳', () => {
  it('ticket 交换成功后消费新用户自己的恢复点', async () => {
    installGlobals(TICKET_URL);
    const resume = await import('./resumeLocation');
    resume.configureResumeContext({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
    resume.saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/4441');

    const fetchImpl = vi.fn().mockResolvedValue(
      jsonResponse({
        success: true,
        data: {
          access_token: 'tok-ticket',
          user: { id: 'admin', username: 'admin', tenant_id: 'tenant_a' },
        },
      }),
    );

    const { bootstrapStandaloneAuth } = await import('./authBootstrap');
    const result = await bootstrapStandaloneAuth({
      appId: 'core-business',
      loginUrl: LOGIN_URL,
      exchangeTicketUrl: EXCHANGE_URL,
      currentUrl: TICKET_URL,
      fetchImpl,
    });

    expect(result.authenticated).toBe(true);
    expect(result.source).toBe('ticket');
    expect(result.resumePath).toBe('/domain-knowledge/4441');
  });

  it('跨租户 ticket 不消费别人的恢复点', async () => {
    installGlobals(TICKET_URL);
    const resume = await import('./resumeLocation');
    resume.configureResumeContext({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
    resume.saveResumeLocation('tenant_b', 'admin', '/domain-knowledge/9999');

    const fetchImpl = vi.fn().mockResolvedValue(
      jsonResponse({
        success: true,
        data: {
          access_token: 'tok-ticket',
          user: { id: 'admin', username: 'admin', tenant_id: 'tenant_a' },
        },
      }),
    );

    const { bootstrapStandaloneAuth } = await import('./authBootstrap');
    const result = await bootstrapStandaloneAuth({
      appId: 'core-business',
      loginUrl: LOGIN_URL,
      exchangeTicketUrl: EXCHANGE_URL,
      currentUrl: TICKET_URL,
      fetchImpl,
    });

    expect(result.resumePath).toBeNull();
    expect(resume.peekResumeLocation('tenant_b', 'admin')?.path).toBe('/domain-knowledge/9999');
  });
});

describe('bootstrapStandaloneAuth —— 同源 standalone 回到应用根', () => {
  it('应用根启动时消费恢复点', async () => {
    const harness = installGlobals('http://localhost:5175/');
    harness.store.set('jonex_access_token', 'local-token');
    const resume = await import('./resumeLocation');
    resume.configureResumeContext({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
    resume.saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/4441');

    const fetchImpl = vi.fn().mockResolvedValue(
      jsonResponse({
        success: true,
        data: { user: { id: 'admin', username: 'admin', tenant_id: 'tenant_a' } },
      }),
    );

    const { bootstrapStandaloneAuth } = await import('./authBootstrap');
    const result = await bootstrapStandaloneAuth({
      appId: 'core-business',
      loginUrl: LOGIN_URL,
      authMeUrl: AUTH_ME_URL,
      currentUrl: 'http://localhost:5175/',
      fetchImpl,
    });

    expect(result.source).toBe('local-token');
    expect(result.resumePath).toBe('/domain-knowledge/4441');
  });

  it('直接打开深链时不消费恢复点，并清掉陈旧条目', async () => {
    const harness = installGlobals('http://localhost:5175/domain-knowledge/4441');
    harness.store.set('jonex_access_token', 'local-token');
    const resume = await import('./resumeLocation');
    resume.configureResumeContext({
      appId: 'core-business',
      appRootUrl: 'http://localhost:5175/',
    });
    resume.saveResumeLocation('tenant_a', 'admin', '/domain-knowledge/4441');

    const fetchImpl = vi.fn().mockResolvedValue(
      jsonResponse({
        success: true,
        data: { user: { id: 'admin', username: 'admin', tenant_id: 'tenant_a' } },
      }),
    );

    const { bootstrapStandaloneAuth } = await import('./authBootstrap');
    const result = await bootstrapStandaloneAuth({
      appId: 'core-business',
      loginUrl: LOGIN_URL,
      authMeUrl: AUTH_ME_URL,
      currentUrl: 'http://localhost:5175/domain-knowledge/4441',
      fetchImpl,
    });

    expect(result.resumePath).toBeNull();
    expect(resume.peekResumeLocation('tenant_a', 'admin')).toBeNull();
  });
});
