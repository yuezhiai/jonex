/**
 * 「登录后回到哪里」的会话恢复点。
 *
 * 与 authRedirect 的 `redirect` 参数分工：
 * - `redirect` 只表示「用户这次显式打开的 URL」（显式深链入口）；
 * - 恢复点表示「上一次已登录会话所在的位置」，按 (tenantId, userId) 隔离。
 *
 * 为什么按 (租户, 用户) 隔离：多租户平台在登录时可以换租户，而 URL 本身不带租户，
 * 前端无法从路径判断资源归属。把恢复点放进带租户/用户维度的键，跨租户登录时
 * 自然读不到，从结构上避免把上一租户的详情页带回新会话。
 *
 * 介质是 sessionStorage：按 origin + 标签页隔离，能跨 `/login` 整页导航存活，
 * 又不会像 localStorage 那样长期残留。跨源 standalone 各自在自己的 origin 存，
 * 登录后先回应用根，再由子应用消费自己的恢复点。
 *
 * 本模块刻意不依赖 React / 路由：写入发生在清 storage 之前（此时还在业务页面），
 * 消费发生在登录成功或子应用启动之后。
 */

export interface ResumeLocationMeta {
  /** 子应用 id；shell 宿主恢复点不带此字段 */
  appId?: string;
  /** 子应用根地址（同源或跨源）；带 appId 时用于登录后先回应用根 */
  appRootUrl?: string;
}

export interface ResumeLocation extends ResumeLocationMeta {
  /** 同源完整路径：pathname + search + hash */
  path: string;
  /** 写入时间戳（ms） */
  at: number;
}

export interface LatestResumeMeta extends ResumeLocationMeta {
  /** 对应恢复点的 storage key */
  key: string;
  at: number;
}

/** 恢复点默认有效期：30 分钟。超过后视为过期，不再自动恢复。 */
export const RESUME_LOCATION_TTL_MS = 30 * 60 * 1000;

/**
 * 自动恢复窗口：刷新页面 / SSO 落点这类「没有显式登录动作」的引导，
 * 只在这个窗口内自动消费恢复点，避免几天前的陈旧意图突然把人跳走。
 */
export const RESUME_LOCATION_AUTO_MS = 2 * 60 * 1000;

const KEY_PREFIX = '__JONEX_RESUME__:';
const LATEST_KEY = '__JONEX_RESUME_LATEST__';

/**
 * 当前运行时的恢复点上下文：standalone 子应用启动时配置 appId / appRootUrl，
 * 之后 `emitSessionExpired()` 等通用代码就不必层层传参。shell 宿主不配置，
 * 保持「只有路径、没有应用根」的语义。
 */
let resumeContext: ResumeLocationMeta = {};

export function configureResumeContext(meta: ResumeLocationMeta): void {
  resumeContext = { ...resumeContext, ...meta };
}

export function getResumeContext(): ResumeLocationMeta {
  return { ...resumeContext };
}

/** 取 sessionStorage；不可用一律返回 null（浏览器可能中途禁用 storage）。 */
function getSessionStorage(): Storage | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.sessionStorage || null;
  } catch {
    return null;
  }
}

function readRaw(key: string): string | null {
  const storage = getSessionStorage();
  if (!storage) return null;
  try {
    return storage.getItem(key);
  } catch {
    return null;
  }
}

function writeRaw(key: string, value: string): void {
  const storage = getSessionStorage();
  if (!storage) return;
  try {
    storage.setItem(key, value);
  } catch {
    /* 静默：写不进只退化为「不恢复」，绝不能阻断登录/登出 */
  }
}

function removeRaw(key: string): void {
  const storage = getSessionStorage();
  if (!storage) return;
  try {
    storage.removeItem(key);
  } catch {
    /* 静默 */
  }
}

function currentPath(): string {
  if (typeof window === 'undefined' || !window.location) return '';
  const { pathname = '', search = '', hash = '' } = window.location;
  return `${pathname}${search}${hash}`;
}

/**
 * 恢复点的 storage key：tenant 与 user 两个维度都必填。
 *
 * 缺一不可 —— 任意一个为空都退化成「全局键」，跨租户/跨账号就会互相读到，
 * 那正是本模块要消灭的问题。
 */
export function resumeStorageKey(
  tenantId?: string | null,
  userId?: string | null,
): string | null {
  const tenant = typeof tenantId === 'string' ? tenantId.trim() : '';
  const user = typeof userId === 'string' ? userId.trim() : '';
  if (!tenant || !user) return null;
  return `${KEY_PREFIX}${tenant}:${user}`;
}

/**
 * 只接受同源相对路径：
 * - 必须以 `/` 开头，且不能是协议相对地址 `//host`；
 * - 不把登录页自身当作恢复目标（否则登录后原地打转）；
 * - 不把 SSO 错误页当作恢复目标。
 */
export function isSafeResumePath(path: string): boolean {
  if (typeof path !== 'string' || !path.startsWith('/') || path.startsWith('//')) return false;
  const pathname = path.split('?')[0].split('#')[0].toLowerCase();
  if (pathname === '/login' || pathname.startsWith('/login/')) return false;
  if (pathname === '/sso-error' || pathname.startsWith('/sso-error/')) return false;
  return true;
}

function parseEntry(raw: string | null): ResumeLocation | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw) as Partial<ResumeLocation>;
    if (!parsed || typeof parsed.path !== 'string' || typeof parsed.at !== 'number') return null;
    return {
      path: parsed.path,
      at: parsed.at,
      ...(typeof parsed.appId === 'string' ? { appId: parsed.appId } : {}),
      ...(typeof parsed.appRootUrl === 'string' ? { appRootUrl: parsed.appRootUrl } : {}),
    };
  } catch {
    return null;
  }
}

/**
 * 写入恢复点。
 *
 * @param path 不传时取当前页面地址；传给 `emitSessionExpired()` 这类
 *             尚未清 storage 的调用方最方便。
 * @param meta 显式覆盖运行时上下文（一般不需要传）。
 */
export function saveResumeLocation(
  tenantId?: string | null,
  userId?: string | null,
  path?: string,
  meta?: ResumeLocationMeta,
): void {
  const key = resumeStorageKey(tenantId, userId);
  if (!key) return;
  const target = path ?? currentPath();
  if (!isSafeResumePath(target)) return;

  const merged: ResumeLocationMeta = { ...resumeContext, ...meta };
  const at = Date.now();
  const entry: ResumeLocation = {
    path: target,
    at,
    ...(merged.appId ? { appId: merged.appId } : {}),
    ...(merged.appRootUrl ? { appRootUrl: merged.appRootUrl } : {}),
  };
  writeRaw(key, JSON.stringify(entry));
  writeRaw(
    LATEST_KEY,
    JSON.stringify({
      key,
      at,
      ...(merged.appId ? { appId: merged.appId } : {}),
      ...(merged.appRootUrl ? { appRootUrl: merged.appRootUrl } : {}),
    }),
  );
}

/**
 * 读「最近一次写入」的元信息，用于登录跳转时决定落点：
 * - 有 appRootUrl：先回子应用根，由子应用消费自己的恢复点；
 * - 没有：同源登录页，登录成功后由登录页消费。
 *
 * 过期即删除（指针 + 对应恢复点），避免陈旧意图长期残留。
 */
export function readLatestResumeMeta(
  maxAgeMs: number = RESUME_LOCATION_TTL_MS,
): LatestResumeMeta | null {
  const raw = readRaw(LATEST_KEY);
  if (!raw) return null;
  let parsed: Partial<LatestResumeMeta>;
  try {
    parsed = JSON.parse(raw) as Partial<LatestResumeMeta>;
  } catch {
    removeRaw(LATEST_KEY);
    return null;
  }
  if (!parsed || typeof parsed.key !== 'string' || typeof parsed.at !== 'number') {
    removeRaw(LATEST_KEY);
    return null;
  }
  const age = Date.now() - parsed.at;
  if (age < 0 || age >= maxAgeMs) {
    removeRaw(LATEST_KEY);
    removeRaw(parsed.key);
    return null;
  }
  return {
    key: parsed.key,
    at: parsed.at,
    ...(typeof parsed.appId === 'string' ? { appId: parsed.appId } : {}),
    ...(typeof parsed.appRootUrl === 'string' ? { appRootUrl: parsed.appRootUrl } : {}),
  };
}

/** 是否有仍在有效期内的恢复点（用于决定「带不带深链 redirect」）。 */
export function hasPendingResume(): boolean {
  return readLatestResumeMeta() !== null;
}

/** 读取恢复点但不消费；过期/非法条目会被清掉。 */
export function peekResumeLocation(
  tenantId?: string | null,
  userId?: string | null,
  maxAgeMs: number = RESUME_LOCATION_TTL_MS,
): ResumeLocation | null {
  const key = resumeStorageKey(tenantId, userId);
  if (!key) return null;
  const entry = parseEntry(readRaw(key));
  if (!entry) {
    removeRaw(key);
    return null;
  }
  const age = Date.now() - entry.at;
  if (age < 0 || age >= maxAgeMs || !isSafeResumePath(entry.path)) {
    removeRaw(key);
    return null;
  }
  return entry;
}

/**
 * 读取并消费恢复点（一次性）。
 *
 * 无论是否命中都删除条目：过期条目、非法条目也一并清掉，避免同一 key
 * 在后续登录里被误用。`LATEST` 指针只在指向本 key 时才清，避免抹掉
 * 另一个账号尚未消费的意图。
 */
export function consumeResumeLocation(
  tenantId?: string | null,
  userId?: string | null,
  maxAgeMs: number = RESUME_LOCATION_TTL_MS,
): ResumeLocation | null {
  const key = resumeStorageKey(tenantId, userId);
  if (!key) return null;

  const entry = peekResumeLocation(tenantId, userId, maxAgeMs);
  removeRaw(key);

  const latest = readLatestResumeMeta();
  if (!latest || latest.key === key) removeRaw(LATEST_KEY);
  return entry;
}

/** 显式清除某个 (tenant, user) 的恢复点；用于「用户已经不在原页面」的清理。 */
export function clearResumeLocation(tenantId?: string | null, userId?: string | null): void {
  const key = resumeStorageKey(tenantId, userId);
  if (!key) return;
  removeRaw(key);
  const latest = readLatestResumeMeta();
  if (!latest || latest.key === key) removeRaw(LATEST_KEY);
}
