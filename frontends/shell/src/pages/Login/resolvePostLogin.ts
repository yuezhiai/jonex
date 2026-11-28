import { consumeResumeLocation, peekResumeLocation } from '@jonex/shell-sdk';
import type { ShellUser } from '@jonex/shell-sdk';

export type PostLoginAction =
  | { kind: 'redirect'; url: string }
  | { kind: 'navigate'; path: string }
  | { kind: 'home' };

/**
 * 登录成功后的落点决策。
 *
 * 优先级：
 * 1. 显式 redirect：用户这次自己打开/被引导打开的地址（含跨源应用的根）；
 * 2. 当前登录用户自己的恢复点：只有 (tenantId, userId) 完全一致才会命中；
 * 3. 首页。
 *
 * 子应用恢复点（带 appId/appRootUrl）只 peek 不消费：先把地址交还给子应用，
 * 由子应用启动后消费自己的那一份。
 */
export function resolvePostLoginAction(
  redirectTo: string | null,
  user: ShellUser | null,
): PostLoginAction {
  if (redirectTo) return { kind: 'redirect', url: redirectTo };
  if (!user?.tenantId || !user.id) return { kind: 'home' };

  const pending = peekResumeLocation(user.tenantId, user.id);
  if (pending?.appId && pending.appRootUrl) {
    return { kind: 'redirect', url: pending.appRootUrl };
  }

  const resume = consumeResumeLocation(user.tenantId, user.id);
  if (resume?.path) return { kind: 'navigate', path: resume.path };
  return { kind: 'home' };
}
