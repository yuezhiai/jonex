import {
  RESUME_LOCATION_AUTO_MS,
  clearResumeLocation,
  consumeResumeLocation,
  peekResumeLocation,
} from '@jonex/shell-sdk';
import type { ShellUser } from '@jonex/shell-sdk';

export type ResumeAfterAuthAction =
  | { kind: 'hard-navigate'; url: string }
  | { kind: 'navigate'; path: string }
  | { kind: 'none' };

/**
 * 认证成功后的自动恢复决策（SSO 落点、刷新恢复都走这里）。
 *
 * 只在根路径 `/` 上自动恢复：如果用户已经直接落在某个深链，说明这次是显式访问，
 * 不应该被上一次会话的恢复点覆盖；顺手清掉该用户的陈旧条目。
 *
 * 自动恢复只认 `RESUME_LOCATION_AUTO_MS` 内的恢复点，避免很久以前的意图
 * 在普通刷新时突然跳页。
 */
export function resolveResumeAfterAuth(
  user: ShellUser | null,
  pathname: string,
): ResumeAfterAuthAction {
  if (!user?.tenantId || !user.id) return { kind: 'none' };

  if (pathname !== '/') {
    clearResumeLocation(user.tenantId, user.id);
    return { kind: 'none' };
  }

  const pending = peekResumeLocation(user.tenantId, user.id, RESUME_LOCATION_AUTO_MS);
  if (pending?.appId && pending.appRootUrl) {
    return { kind: 'hard-navigate', url: pending.appRootUrl };
  }

  const resume = consumeResumeLocation(user.tenantId, user.id, RESUME_LOCATION_AUTO_MS);
  if (resume?.path) return { kind: 'navigate', path: resume.path };
  return { kind: 'none' };
}
