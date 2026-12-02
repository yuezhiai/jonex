// @vitest-environment jsdom
/**
 * 详情抽屉的任务状态轮询（2026-11-27 加）。
 *
 * 背景：抽屉里的 `detail` 是点开那一刻的行快照，状态 Tag 只吃写操作的回执 ——
 * 任务在后台跑完时列表行已变、抽屉还写着「运行中」。这里钉四条不变量：
 *
 *  1. 非终态才轮询（enabled 由调用方给），终态一次都不发请求；
 *  2. 间隔 5s，取到新行会回调给调用方（调用方据此更新 detail / 状态 Tag）；
 *  3. 静默失败只退避（5s → 10s → 20s…封顶 60s），不抛错、不清数据；
 *  4. 切任务后迟到的响应作废 —— 不能把上一条任务的状态写进新任务的抽屉。
 */
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getTask } from '../../api/taskCenter';
import type { TaskConsoleItem } from '../../api/taskCenter';
import { TASK_POLL_INTERVAL_MS } from '../../constants/taskCenter';
import useTaskDetailPolling from './useTaskDetailPolling';

vi.mock('../../api/taskCenter', () => ({
  getTask: vi.fn(),
}));

const mockGetTask = vi.mocked(getTask);

const row = (id: string, status: 'running' | 'completed'): TaskConsoleItem =>
  ({ id, status } as TaskConsoleItem);

/** 推进假时钟并把微任务队列排空（mock 的 promise 需要 `await` 才会落 setState）。 */
async function tick(ms: number) {
  await act(async () => {
    vi.advanceTimersByTime(ms);
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

beforeEach(() => {
  vi.useFakeTimers();
  mockGetTask.mockReset();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('useTaskDetailPolling', () => {
  it('非终态每 5 秒拉一次详情，并把新行回调出去', async () => {
    mockGetTask.mockResolvedValue(row('t1', 'running'));
    const onRow = vi.fn();
    renderHook(() => useTaskDetailPolling('t1', true, onRow));

    expect(mockGetTask).not.toHaveBeenCalled(); // 首屏用列表行快照，不发请求
    await tick(TASK_POLL_INTERVAL_MS);
    expect(mockGetTask).toHaveBeenCalledWith('t1');
    expect(onRow).toHaveBeenCalledWith(expect.objectContaining({ id: 't1' }));
  });

  it('终态（enabled=false）一次都不请求', async () => {
    const onRow = vi.fn();
    renderHook(() => useTaskDetailPolling('t1', false, onRow));

    await tick(TASK_POLL_INTERVAL_MS * 3);
    expect(mockGetTask).not.toHaveBeenCalled();
    expect(onRow).not.toHaveBeenCalled();
  });

  it('静默失败退避：间隔翻倍，成功后回基准值', async () => {
    mockGetTask.mockRejectedValueOnce(new Error('boom')).mockResolvedValue(row('t1', 'running'));
    const { result } = renderHook(() => useTaskDetailPolling('t1', true, vi.fn()));

    await tick(TASK_POLL_INTERVAL_MS);
    expect(result.current.intervalMs).toBe(TASK_POLL_INTERVAL_MS * 2);

    await tick(TASK_POLL_INTERVAL_MS * 2);
    expect(result.current.intervalMs).toBe(TASK_POLL_INTERVAL_MS);
  });

  it('切任务后迟到的响应作废，不会写进新任务的抽屉', async () => {
    let resolveOld: (r: TaskConsoleItem) => void = () => {};
    mockGetTask.mockImplementationOnce(
      () => new Promise<TaskConsoleItem>((resolve) => { resolveOld = resolve; }),
    );
    const onRow = vi.fn();
    const { rerender } = renderHook(
      ({ id }) => useTaskDetailPolling(id, true, onRow),
      { initialProps: { id: 't1' } },
    );

    await act(async () => {
      vi.advanceTimersByTime(TASK_POLL_INTERVAL_MS); // 发出 t1 的请求（挂起）
    });

    rerender({ id: 't2' }); // 抽屉换到另一条任务
    await act(async () => {
      resolveOld(row('t1', 'completed')); // 旧响应迟到
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(onRow).not.toHaveBeenCalled(); // 旧任务的结果被丢弃
  });
});
