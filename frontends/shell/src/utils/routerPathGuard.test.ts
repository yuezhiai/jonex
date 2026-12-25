import { describe, expect, it } from 'vitest';
import { matchRoutes } from 'react-router-dom';
import { normalizeRouterPathname } from './routerPathGuard';

const SHELL_ROUTES = [
  {
    path: '/',
    children: [{ path: 'apps/:appId/*' }],
  },
];

const INVALID_KEY_ID_PATH =
  '/apps/ecosystem-management/open-api-keys/749cbccde42e430db6deba7de21e8698%0A';

describe('normalizeRouterPathname', () => {
  it('把编码换行符二次编码，路由通配符可以重新匹配', () => {
    const normalized = normalizeRouterPathname(INVALID_KEY_ID_PATH);
    expect(normalized).toBe(
      '/apps/ecosystem-management/open-api-keys/749cbccde42e430db6deba7de21e8698%250A',
    );
    // 原始路径解码成真换行后，shell 的 splat 路由匹配失败 —— 这正是白屏根因
    expect(matchRoutes(SHELL_ROUTES, INVALID_KEY_ID_PATH)).toBeNull();
    expect(matchRoutes(SHELL_ROUTES, normalized)?.length).toBeGreaterThan(0);
  });

  it('覆盖大小写十六进制与其余行终止符', () => {
    expect(normalizeRouterPathname('/x/%0a/y')).toBe('/x/%250a/y');
    expect(normalizeRouterPathname('/x/%0D/y')).toBe('/x/%250D/y');
    expect(normalizeRouterPathname('/x/%E2%80%A8/y')).toBe('/x/%25E2%80%A8/y');
    expect(normalizeRouterPathname('/x/%e2%80%a9/y')).toBe('/x/%25e2%80%a9/y');
  });

  it('普通路径与已规范化的路径保持不变（幂等）', () => {
    const normal = '/apps/ecosystem-management/open-api-keys/0123456789abcdef0123456789abcdef';
    expect(normalizeRouterPathname(normal)).toBe(normal);
    const once = normalizeRouterPathname(INVALID_KEY_ID_PATH);
    expect(normalizeRouterPathname(once)).toBe(once);
    expect(normalizeRouterPathname('/x/%2F/y?q=1')).toBe('/x/%2F/y?q=1');
    expect(normalizeRouterPathname('')).toBe('');
  });
});
