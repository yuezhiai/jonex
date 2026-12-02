// @vitest-environment jsdom
/**
 * 详情抽屉的「运行记录」：一个任务每一次运行一条，最新在前；可展开看该次的子任务。
 * Token 只有最新一次运行展示任务合计（计量按任务/文档归集，没有逐次数据）。
 */
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

const listTaskAttempts = vi.fn();
const listSubtasks = vi.fn();

const t = (key: string, params?: Record<string, unknown>): string => {
  if (params && 'n' in params) return `${key}:${String(params.n)}`;
  if (params && 'total' in params) return `${key}:${String(params.total)}`;
  return key;
};

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t, i18n: { language: 'zh-CN' } }),
}));

vi.mock('../../api/taskCenter', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    listTaskAttempts: (...args: unknown[]) => listTaskAttempts(...args),
    listSubtasks: (...args: unknown[]) => listSubtasks(...args),
  };
});

import TaskRunRecords from './TaskRunRecords';


const ATTEMPTS = {
  items: [
    {
      id: 'a2',
      task_id: 'task-1',
      attempt: 2,
      start_reason: 'auto_retry',
      status: 'completed',
      started_at: '2026-11-30T10:00:00',
      finished_at: '2026-11-30T10:00:30',
    },
    {
      id: 'a1',
      task_id: 'task-1',
      attempt: 1,
      start_reason: 'initial',
      status: 'failed',
      started_at: '2026-11-30T09:00:00',
      finished_at: '2026-11-30T09:00:10',
    },
  ],
  page: 1,
  page_size: 100,
  total: 2,
};

beforeAll(() => {
  Object.defineProperty(window, 'matchMedia', {
    writable: true,
    value: (query: string) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    }),
  });
  class ResizeObserverStub {
    observe() {}
    unobserve() {}
    disconnect() {}
  }
  vi.stubGlobal('ResizeObserver', ResizeObserverStub);
});

beforeEach(() => {
  listTaskAttempts.mockReset().mockResolvedValue(ATTEMPTS);
  listSubtasks.mockReset().mockResolvedValue([]);
});

afterEach(() => cleanup());

describe('TaskRunRecords', () => {
  it('渲染每次运行的次数/来源/状态/起止/耗时，Token 只出现在最新一行', async () => {
    render(
      <TaskRunRecords
        taskId="task-1"
        taskStatus="completed"
        canWrite={false}
        reloadToken={0}
        totalTokens={1234}
        onStopSubtask={() => {}}
        onRetrySubtask={() => {}}
      />,
    );

    await waitFor(() => expect(screen.getByText('taskCenter.history.attemptNo:2')).toBeTruthy());
    expect(listTaskAttempts).toHaveBeenCalledWith('task-1', { page: 1, page_size: 100 });
    expect(screen.getByText('taskCenter.history.attemptNo:1')).toBeTruthy();
    // 运行来源（次数下面那枚小标签）
    expect(screen.getByText('taskCenter.history.reasonValue.auto_retry')).toBeTruthy();
    expect(screen.getByText('taskCenter.history.reasonValue.initial')).toBeTruthy();
    // 来源标签按来源配色（auto_retry=orange、initial=blue）
    expect(document.querySelectorAll('.ant-tag-orange').length).toBeGreaterThan(0);
    expect(document.querySelectorAll('.ant-tag-blue').length).toBeGreaterThan(0);
    expect(screen.getByText('taskCenter.status.completed')).toBeTruthy();
    expect(screen.getByText('taskCenter.status.failed')).toBeTruthy();
    // 耗时由起止时间算
    expect(screen.getByText('30s')).toBeTruthy();
    expect(screen.getByText('10s')).toBeTruthy();
    // Token：只有最新一行是任务合计，历史行是 '-'
    expect(screen.getByText('1,234')).toBeTruthy();
    expect(screen.getAllByText('-').length).toBeGreaterThanOrEqual(1);
  });

  it('展开某次运行，按 attempt 拉那一次的整套子任务', async () => {
    render(
      <TaskRunRecords
        taskId="task-1"
        taskStatus="completed"
        canWrite={false}
        reloadToken={0}
        totalTokens={1234}
        onStopSubtask={() => {}}
        onRetrySubtask={() => {}}
      />,
    );
    await waitFor(() => expect(screen.getByText('taskCenter.history.attemptNo:2')).toBeTruthy());

    const expander = screen.getAllByTestId('run-record-expand')[0];
    fireEvent.click(expander);

    await waitFor(() => expect(listSubtasks).toHaveBeenCalledWith('task-1', 2));
  });
});
