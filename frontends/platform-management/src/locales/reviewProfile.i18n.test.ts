/**
 * 审查方案（Review Profiles）页面 i18n 防漂移测试。
 *
 * 1. zh/en 两侧 reviewProfile 叶子键集合一致；
 * 2. 页面源码里引用的 reviewProfile.* key 在 zh/en 都能解析（不会显示裸 key）。
 */
import { describe, expect, it } from 'vitest';
import zh from './zh.json';
import en from './en.json';

type Json = Record<string, unknown>;

const pageSources = import.meta.glob(
  ['../pages/LogicDomainPackages/**/*.{ts,tsx}', '!../pages/LogicDomainPackages/**/*.test.*'],
  { query: '?raw', import: 'default', eager: true },
) as Record<string, string>;

function leaves(node: unknown, prefix = ''): string[] {
  if (node === null || typeof node !== 'object' || Array.isArray(node)) return [prefix];
  return Object.entries(node as Json).flatMap(([k, v]) => leaves(v, prefix ? prefix + '.' + k : k));
}

function resolveKey(root: unknown, path: string): unknown {
  return path.split('.').reduce<unknown>((acc, part) => {
    if (acc === null || typeof acc !== 'object' || Array.isArray(acc)) return undefined;
    return (acc as Json)[part];
  }, root);
}

const zhProfile = zh.reviewProfile as Json;
const enProfile = en.reviewProfile as Json;

describe('reviewProfile i18n', () => {
  it('zh 与 en 的 reviewProfile 叶子键完全一致', () => {
    expect(new Set(leaves(zhProfile))).toEqual(new Set(leaves(enProfile)));
  });

  it('页面引用的 reviewProfile.* key 在 zh/en 都有值', () => {
    const keys = new Set<string>();
    Object.values(pageSources).forEach((src) => {
      for (const m of src.matchAll(/['\"](reviewProfile\.[A-Za-z0-9_]+)['\"]/g)) keys.add(m[1]);
    });
    expect(keys.size).toBeGreaterThan(50);
    for (const key of keys) {
      for (const [loc, root] of [['zh', zh], ['en', en]] as const) {
        const v = resolveKey(root, key);
        expect(typeof v, loc + ' 缺 ' + key).toBe('string');
        expect((v as string).length, loc + ' 空串 ' + key).toBeGreaterThan(0);
      }
    }
  });
});
