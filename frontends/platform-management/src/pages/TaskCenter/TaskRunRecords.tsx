import { useEffect, useState } from 'react';
import { Table, Tag, Tooltip } from 'antd';
import type { TableColumnsType } from 'antd';
import { useTranslation } from 'react-i18next';
import { RightOutlined } from '@ant-design/icons';
import { listTaskAttempts } from '../../api/taskCenter';
import type { TaskAttemptItem, TaskStatus } from '../../api/taskCenter';
import { SUBTASK_STATUS_COLORS } from '../../constants/taskCenter';
import { TASK_STATUS_COLORS, TASK_STATUS_LABEL_KEY } from '../../constants/taskCenter';
import type { SubtaskActionHandler } from './TaskSubtasks';
import TaskSubtasks from './TaskSubtasks';
import { fmtDateTime, fmtDuration, fmtTokenCount } from './format';

/** 每次运行的耗时（`task_attempts` 没有 `duration_seconds`，由起止时间算）。 */
const attemptDuration = (row: TaskAttemptItem): number | null => {
  if (!row.started_at || !row.finished_at) return null;
  const ms = new Date(row.finished_at).getTime() - new Date(row.started_at).getTime();
  return Number.isFinite(ms) && ms >= 0 ? Math.round(ms / 1000) : null;
};

/** 运行来源的本地化（与历史抽屉同一套 key）。 */
const REASON_KEYS = ['initial', 'task_retry', 'subtask_retry', 'auto_retry'] as const;

/** 来源标签的配色：四种来源各一色，扫一眼就能区分。 */
const REASON_COLORS: Record<string, string> = {
  initial: 'blue',
  task_retry: 'purple',
  subtask_retry: 'cyan',
  auto_retry: 'orange',
};

interface Props {
  taskId: string;
  taskStatus: TaskStatus;
  canWrite: boolean;
  /** 父组件写操作后 +1，触发重取 */
  reloadToken: number;
  /** 任务级 Token 合计（接口直给，按文档归集、不区分运行）；只展示在最新一次运行那一行 */
  totalTokens?: number | null;
  onStopSubtask: SubtaskActionHandler;
  onRetrySubtask: SubtaskActionHandler;
}

/**
 * 详情抽屉里的「运行记录」：一个任务**每一次运行**一条，最新在前，可展开看该次的子任务。
 *
 * 取代原来的「子任务列表」+「查看历史」抽屉两处：现在只有这一处入口。
 * 历史运行的子任务只读；只有最新一次（当前运行）允许停止/重试子任务。
 *
 * ⚠️ Token 是按 **任务 / 文档** 归集的（`llm_usage_log` 只有 `doc_id` + `scene`），
 * **没有逐次运行的计量**，所以只在最新一次运行那一行展示任务合计，历史行显示 `-`。
 */
export default function TaskRunRecords({
  taskId,
  taskStatus,
  canWrite,
  reloadToken,
  totalTokens,
  onStopSubtask,
  onRetrySubtask,
}: Props) {
  const { t } = useTranslation();
  const [rows, setRows] = useState<TaskAttemptItem[]>([]);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    // 运行次数很少（首次 + 重试），一次取够；不必在抽屉里再做分页
    listTaskAttempts(taskId, { page: 1, page_size: 100 })
      .then((data) => {
        if (!cancelled) setRows(data.items ?? []);
      })
      .catch(() => {
        if (!cancelled) setRows([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [taskId, reloadToken, taskStatus]);

  const latestAttempt = rows.length > 0 ? rows[0].attempt : null;

  const columns: TableColumnsType<TaskAttemptItem> = [
    {
      title: t('taskCenter.history.attempt'),
      key: 'attempt',
      width: 120,
      render: (_, row) => (
        // 来源标签左对齐「第 N 次」，不要居中/缩进
        <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-start', gap: 2 }}>
          <span>{t('taskCenter.history.attemptNo', { n: row.attempt })}</span>
          <Tag
            // 背景左右贴住文字（上下内边距保持 antd 默认）
            style={{ marginInlineEnd: 0, paddingInline: 2 }}
            color={REASON_COLORS[row.start_reason ?? 'initial'] ?? 'default'}
          >
            {REASON_KEYS.includes(row.start_reason as (typeof REASON_KEYS)[number])
              ? t(`taskCenter.history.reasonValue.${row.start_reason}`)
              : row.start_reason ?? t('taskCenter.history.reasonValue.initial')}
          </Tag>
        </div>
      ),
    },
    {
      title: t('common.status'),
      key: 'status',
      width: 100,
      render: (_, row) => (
        <Tag color={TASK_STATUS_COLORS[row.status]}>{t(TASK_STATUS_LABEL_KEY[row.status])}</Tag>
      ),
    },
    {
      title: t('taskCenter.column.startedAt'),
      key: 'startedAt',
      width: 150,
      render: (_, row) => fmtDateTime(row.started_at),
    },
    {
      title: t('taskCenter.column.finishedAt'),
      key: 'finishedAt',
      width: 150,
      render: (_, row) => fmtDateTime(row.finished_at),
    },
    {
      title: t('taskCenter.column.duration'),
      key: 'duration',
      width: 90,
      render: (_, row) => fmtDuration(attemptDuration(row)),
    },
    {
      title: (
        <Tooltip title={t('taskCenter.detail.tokenPerRunHint')}>
          <span>{t('taskCenter.detail.tokens')}</span>
        </Tooltip>
      ),
      key: 'tokens',
      width: 110,
      // 只有最新一次运行展示任务合计；历史行没有逐次计量
      render: (_, row) =>
        row.attempt === latestAttempt ? fmtTokenCount(totalTokens) : '-',
    },
  ];

  return (
    <Table<TaskAttemptItem>
      rowKey="id"
      size="small"
      loading={loading}
      columns={columns}
      dataSource={rows}
      locale={{ emptyText: t('taskCenter.history.empty') }}
      pagination={false}
      expandable={{
        // 默认的 +/- 换成「>」：收起朝右、展开旋转朝下
        expandIcon: ({ expanded, onExpand, record }) => (
          <RightOutlined
            data-testid="run-record-expand"
            onClick={(event) => onExpand(record, event)}
            style={{
              fontSize: 10,
              cursor: 'pointer',
              transition: 'transform .2s',
              transform: expanded ? 'rotate(90deg)' : 'none',
            }}
          />
        ),
        expandedRowRender: (row) => {
          const isLatest = row.attempt === latestAttempt;
          return (
            <TaskSubtasks
              taskId={taskId}
              taskStatus={isLatest ? taskStatus : row.status}
              canWrite={canWrite && isLatest}
              reloadToken={reloadToken}
              attempt={row.attempt}
              onStopSubtask={onStopSubtask}
              onRetrySubtask={onRetrySubtask}
              indent={0}
            />
          );
        },
      }}
    />
  );
}
