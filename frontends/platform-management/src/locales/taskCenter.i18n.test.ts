/**
 * 任务中心 i18n 防漂移测试。
 *
 * 1. zh/en 两侧 taskCenter 叶子键集合一致；
 * 2. 任务中心页面与常量里引用的 taskCenter.* key 在 zh/en 都能解析（不会显示裸 key）。
 */
import { describe, expect, it } from 'vitest';
import zh from './zh.json';
import en from './en.json';

type Json = Record<string, unknown>;

const sources = import.meta.glob(
  [
    '../pages/TaskCenter/**/*.{ts,tsx}',
    '../constants/taskCenter.ts',
    '!../pages/TaskCenter/**/*.test.*',
  ],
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

const zhTaskCenter = zh.taskCenter as Json;
const enTaskCenter = en.taskCenter as Json;

/** 运行时由数据拼出来的 key（不是以字面量出现在源码里），在这里显式列出。 */
const DYNAMIC_KEYS = [
  'taskCenter.history.reasonValue.initial',
  'taskCenter.history.reasonValue.task_retry',
  'taskCenter.history.reasonValue.subtask_retry',
  'taskCenter.history.reasonValue.auto_retry',
];

describe('taskCenter i18n', () => {
  it('zh 与 en 的 taskCenter 叶子键完全一致', () => {
    expect(new Set(leaves(zhTaskCenter))).toEqual(new Set(leaves(enTaskCenter)));
  });

  it('任务中心引用的 taskCenter.* key 在 zh/en 都有值', () => {
    const keys = new Set<string>(DYNAMIC_KEYS);
    Object.values(sources).forEach((src) => {
      for (const m of src.matchAll(/['"](taskCenter\.[A-Za-z0-9_.]+)['"]/g)) keys.add(m[1]);
    });
    expect(keys.size).toBeGreaterThan(50);
    for (const key of keys) {
      for (const [loc, root] of [
        ['zh', zh],
        ['en', en],
      ] as const) {
        const value = resolveKey(root, key);
        expect(typeof value, loc + ' 缺 ' + key).toBe('string');
        expect((value as string).length, loc + ' 空串 ' + key).toBeGreaterThan(0);
      }
    }
  });
});
