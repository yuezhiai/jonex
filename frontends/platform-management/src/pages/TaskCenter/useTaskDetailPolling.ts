import { useCallback, useRef, useState } from 'react';
import { getTask } from '../../api/taskCenter';
import type { TaskConsoleItem } from '../../api/taskCenter';
import { TASK_POLL_INTERVAL_MS, backoffPollInterval } from '../../constants/taskCenter';
import useSilentPolling from './useSilentPolling';

interface Result {
  /** 当前轮询间隔（仅供测试/调试观察）。 */
  intervalMs: number;
  /** 切到另一条任务时把节奏拉回基准值。 */
  reset: () => void;
}

/**
 * 详情抽屉里那条任务的静默轮询（2026-11-27 加）。
 *
 * 背景：抽屉的 `detail` 是点开那一刻的行快照，状态 Tag 只吃写操作的回执 ——
 * 任务在后台跑完时，列表行已经变了、抽屉还停在「运行中」，连带影响子任务上
 * 「停止 / 重试」的可用性判断。
 *
 * 口径与列表行 / 子任务两条轮询一致：
 *   · `enabled` 由调用方按「任务非终态」判（含写操作回执覆盖后的状态）；
 *   · 静默取数（不闪遮罩），失败退避、成功回基准值；
 *   · 页面在后台时不跑（`useSilentPolling` 内部处理）；
 *   · 切任务时迟到的响应按 id 丢弃，不写进新任务的抽屉。
 *
 * 首屏数据仍由列表行快照给（不发请求）；这里只负责「打开期间的追帧」。
 */
export default function useTaskDetailPolling(
  detailId: string | null,
  enabled: boolean,
  onRow: (row: TaskConsoleItem) => void,
): Result {
  const [intervalMs, setIntervalMs] = useState(TASK_POLL_INTERVAL_MS);

  // 回调里读最新值：`reload` 被 useSilentPolling 用 ref 持有，不会因渲染重建
  const idRef = useRef<string | null>(null);
  idRef.current = detailId;
  const onRowRef = useRef(onRow);
  onRowRef.current = onRow;

  const load = useCallback(() => {
    const id = idRef.current;
    if (!id) return;
    getTask(id)
      .then((row) => {
        // 抽屉已关 / 已换成另一条任务：这次响应作废
        if (idRef.current !== id) return;
        onRowRef.current(row);
        setIntervalMs(TASK_POLL_INTERVAL_MS);
      })
      .catch(() => {
        if (idRef.current !== id) return;
        // 静默失败：保留手上这份数据，只把下一拍推远
        setIntervalMs(backoffPollInterval);
      });
  }, []);

  useSilentPolling(enabled, load, intervalMs);

  const reset = useCallback(() => setIntervalMs(TASK_POLL_INTERVAL_MS), []);
  return { intervalMs, reset };
}
