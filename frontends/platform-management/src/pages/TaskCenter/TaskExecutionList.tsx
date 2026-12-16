import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Button,
  DatePicker,
  Descriptions,
  Divider,
  Drawer,
  Form,
  Modal,
  Result,
  Row,
  Segmented,
  Space,
  Tag,
  Typography,
  message,
  theme,
} from 'antd';
import type { TableColumnsType } from 'antd';
import { CopyOutlined, ReloadOutlined } from '@ant-design/icons';
import copyToClipboard from 'copy-to-clipboard';
import dayjs from 'dayjs';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { CommonTable, PageContent, PageHeader, usePermission } from '@jonex/shared-lib';
import type { CommonTableRef, FilterConfig, FilterContext, TableQueryParams } from '@jonex/shared-lib';
import { onSpaceChanged, readPersistedSpaceId } from '@jonex/shell-sdk';
import {
  TASK_CENTER_READ_PERMISSION,
  TASK_CENTER_WRITE_PERMISSION,
  listTasks,
  retrySubtask,
  retryTask,
  stopSubtask,
  stopTask,
} from '../../api/taskCenter';
import type { TaskConsoleItem, TaskStatus, TaskWriteResult } from '../../api/taskCenter';
import TaskSubtasks from './TaskSubtasks';
import type { SubtaskActionHandler } from './TaskSubtasks';
import useSilentPolling from './useSilentPolling';
import useTaskDetailPolling from './useTaskDetailPolling';
import { fmtDateTime, fmtDuration, fmtTokenCount } from './format';
import {
  TASK_POLL_INTERVAL_MS,
  TASK_SOURCE_LABEL_KEY,
  TASK_SOURCE_VALUES,
  TASK_STATUS_COLORS,
  TASK_STATUS_LABEL_KEY,
  TASK_STATUS_ORDER,
  backoffPollInterval,
  isTaskTerminal,
  taskSourceLabel,
} from '../../constants/taskCenter';
import type { TaskFilters } from './types';
import { getDefinition } from '../../api/taskCenterDefinitions';
import type { TaskDefinitionItem } from '../../api/taskCenterDefinitions';
import RunTaskModal from './RunTaskModal';
import TaskRunRecords from './TaskRunRecords';
import TaskSettingsModal from './TaskSettingsModal';
import { TASK_CENTER_LIST_PATH, taskEditorPath } from './paths';

const { RangePicker } = DatePicker;

/** 「全部」在筛选值里的表示。空串让取数逻辑走「不传 status」分支。 */
const FILTER_ALL = '';

/**
 * 筛选区的 label 定宽、控件吃满其余空间。取值照抄 CommonTable 内部那对常量 ——
 * shared-lib 没导出它们，不照抄的话这个控件的 label 会按内容自适应，
 * 与同一行 keyword 的定宽 label 对不齐。
 */
const FILTER_LABEL_COL = { flex: '0 0 5.5em', style: { textAlign: 'right' as const } };
const FILTER_WRAPPER_COL = { flex: '1 1 0%', style: { minWidth: 0 } };

/** 复制按钮。任务编号与每个子任务编号共用，四处同一份交互。 */
function CopyButton({ text }: { text: string }) {
  const { t } = useTranslation();
  const onCopy = async (): Promise<void> => {
    // 线上是 http 非安全上下文，clipboard API 不可用，copy-to-clipboard 内部自带 execCommand 降级
    if (await copyToClipboard(text)) message.success(t('common.copySuccess'));
    else message.error(t('common.copyFailed'));
  };
  return <Button type="text" size="small" icon={<CopyOutlined />} onClick={onCopy} aria-label={t('common.copy')} />;
}

/**
 * 任务中心的二级页：执行记录。
 *
 * 原来是任务中心的落地页，一级任务列表拆出去之后整体下移到这里 —— 取数、
 * 筛选、轮询、四个写操作全部原样保留，只多了一个「我属于哪个任务」的入口参数。
 *
 * 两个进入形态（见 `./paths.ts`）：
 * - 一级列表点某一行 → `/:definitionId`，名字走 `location.state`，兜底查假数据；
 * - 平台监控的失败任务深链 → `/executions?status=failed&from=&to=`，没有具体任务。
 *
 * ⚠️ 列表**必须按任务定义查**（需求 9）：后端 `task.console_page` 的 `definition_id` 是
 * 必填，缺了当场拒。所以没有定义的全量视图已经不存在了——`/executions` 那条深链落到
 * 这里时给一个明确的出口（回任务列表挑一个任务），不再发一个注定被拒的请求。
 */
export default function TaskExecutionList() {
  const { t } = useTranslation();
  const { definitionId } = useParams<{ definitionId?: string }>();
  const location = useLocation();
  /**
   * 定义行本身也要一份：页头三个动作只在「这个定义真的存在」时才给，
   * 否则从过期链接进来会看到一个能点、点了却什么都不发生的「执行任务」。
   * 同时它带着状态与 scope —— 执行只对已发布的空间级定义开放。
   */
  const [definition, setDefinition] = useState<TaskDefinitionItem | null>(null);
  /** 路由 state 里的名字：点进来时一级页已经知道，接口回来前先用它，标题不闪 */
  const stateName = (location.state as { definitionName?: string } | null)?.definitionName;
  const titleName = definition?.name ?? stateName;
  const navigate = useNavigate();
  const [settingsOpen, setSettingsOpen] = useState(false);
  /** 执行弹窗：入参表单需要先拉已发布版本的编排，所以不在行上直接触发 */
  const [runOpen, setRunOpen] = useState(false);

  /**
   * 拉定义详情。写操作（改名、执行）之后也走这里重取 —— 页头标题、状态门禁
   * 都读这一份，两处各查一次迟早不一致。
   */
  const reloadDefinition = useCallback(async (): Promise<void> => {
    if (!definitionId) return;
    try {
      const detail = await getDefinition(definitionId);
      setDefinition(detail.definition);
    } catch {
      // 执行记录与定义详情是两个接口：定义查不到（被删了）不该把整页打成错误态，
      // 页头退回路由 state 的名字，记录照常展示
      setDefinition(null);
    }
  }, [definitionId]);

  useEffect(() => {
    void reloadDefinition();
  }, [reloadDefinition]);
  /**
   * 二级页头右上角三个动作（截图里只对「某个具体任务」有意义，`/task-center/executions`
   * 这种全量视图没有任务可设置/编辑/执行，所以下面统一按 definitionId 判断是否渲染）。
   */
  const openSettings = (): void => {
    if (!definitionId) return;
    setSettingsOpen(true);
  };

  const openEditor = (): void => {
    if (!definitionId) return;
    // 名字继续走 state：编辑页不必为一个标题再查一次
    navigate(taskEditorPath(definitionId), { state: { definitionName: titleName } });
  };


  // 权限来自 shell 下发的 permissions（hosted / standalone 两种形态都由 ShellContext 提供）
  const { hasPerm } = usePermission();
  const canRead = hasPerm(TASK_CENTER_READ_PERMISSION);
  // 一个码管四个写 action（停止任务 / 重跑任务 / 停止某步 / 重跑某步），所以叫 write 不叫 stop
  const canWrite = hasPerm(TASK_CENTER_WRITE_PERMISSION);
  const { token } = theme.useToken();
  const tableRef = useRef<CommonTableRef>(null);
  const [searchParams] = useSearchParams();
  /**
   * 从 URL 带来的初始筛选（平台监控的「更多前往任务中心」深链：`?status=failed&from=&to=`）。
   *
   * 用 useState 的惰性初值而不是 useMemo：CommonTable 只在挂载时读一次 `initialFilters`，
   * 之后 URL 再变也不该回写 —— 用户进来之后改的筛选才是准的。
   */
  const [initialFilters] = useState<TaskFilters>(() => {
    const filters: TaskFilters = {};
    const status = searchParams.get('status');
    if (status && (TASK_STATUS_ORDER as readonly string[]).includes(status)) {
      filters.status = status;
    }
    // dayjs(undefined) 是「现在」而不是「无效」，所以两个参数都拿到了才解析
    const fromRaw = searchParams.get('from');
    const toRaw = searchParams.get('to');
    if (fromRaw && toRaw) {
      const from = dayjs(fromRaw);
      const to = dayjs(toRaw);
      if (from.isValid() && to.isValid()) filters.range = [from, to];
    }
    return filters;
  });
  const [detail, setDetail] = useState<TaskConsoleItem | null>(null);
  /**
   * 抽屉里那条任务的最新状态。
   *
   * 写接口回的是内部契约 `TaskItemResponse`（**没有 `duration_seconds`**），与列表接口的
   * `TaskConsoleItem` 不是同一个形状，所以**不能整份塞进 `detail`**。这里只取 `status`：
   * 门禁要的就是它。
   *
   * ⚠️ 它也是**抽屉轮询**的落点（2026-11-27 补）：抽屉打开期间按 `detail.id` 每 5 秒
   * 拉一次任务详情（与列表行同一接口形状），任务终态即停 —— 在此之前抽屉里的状态
   * 停在点开那一刻，只有写操作的回执会改它。
   */
  const [detailStatus, setDetailStatus] = useState<TaskStatus | null>(null);
  /**
   * 写操作后的重取信号。`CommonTable.refresh()` 只重取表格行，**不会重新挂载展开行里的
   * 子节点**（`rowKey` 稳定），所以展开行与抽屉里的子任务列表得另有一个信号才刷得动。
   * 全局共用一个：任何一次写都可能改变任意行的状态。
   */
  const [subtaskReloadToken, setSubtaskReloadToken] = useState(0);
  /** 各状态数量由接口随列表一并返回；标签栏的角标读它。 */
  const [statusCounts, setStatusCounts] = useState<Record<string, number>>({});
  /**
   * 当前这一页还有没有没跑完的任务 —— 有才轮询，全终态就停。
   *
   * 判据由 `fetchRows` 每次取数后重算，取自刚拿到的那一页，比另发一次探活准，
   * 也不多花一次请求。
   */
  const [hasActiveTasks, setHasActiveTasks] = useState(false);
  /** 轮询间隔。失败后退避推远，取数通了拉回基准值。 */
  const [taskPollInterval, setTaskPollInterval] = useState(TASK_POLL_INTERVAL_MS);
  /**
   * 当前空间。**取自主应用（Shell）的空间切换器**，页面上不再有自己的空间下拉。
   *
   * 跨应用取值走 shell-sdk 的统一通道（localStorage + 事件），hosted 的 iframe 与
   * standalone 的跨标签页两种形态都覆盖 —— 这里是本页唯一的跨应用取值。
   */
  /**
   * 列表的 Token 消耗（2026-11-11 加，**按文档归集**）。
   *
   * 列表接口不带 Token（算一次要跨库扫计量表），所以首屏先出 `-`，再对当前页的任务
   * 轻量补值：`schedule` 每轮只查还没结论的那些，运行中的每轮刷新、终态拿到值即固定。
   * 抽屉读的是同一份 `usage`（打开详情的那行就在当前页里），不另发一次请求。
   */
  const [spaceId, setSpaceId] = useState<string | null>(() => readPersistedSpaceId());

  useEffect(() => onSpaceChanged(setSpaceId), []);

  /**
   * 空间切换后回到任务中心列表。**跳过首次**：挂载时不应因为已有空间就跳走。
   *
   * 当前页绑定的是某个任务定义，定义属于原空间；继续留在执行记录页会用新空间
   * 去查旧定义，列表数据与页头都不再对应。回列表后由列表按新空间重新取数。
   */
  const spaceReadyRef = useRef(false);
  useEffect(() => {
    if (!spaceReadyRef.current) {
      spaceReadyRef.current = true;
      return;
    }
    navigate(TASK_CENTER_LIST_PATH, { replace: true });
  }, [spaceId, navigate]);

  const fetchRows = useCallback(
    async ({ page, pageSize, keyword, range, status, task_source }: TableQueryParams<TaskFilters>) => {
      const res = await listTasks({
        page,
        page_size: pageSize,
        // 必填：任务记录按定义查（后端 `task.console_page` 缺它当场 1001）
        definition_id: definitionId ?? '',
        keyword: keyword || undefined,
        // 空间来自主应用（页面自己那份 state）
        space_id: spaceId || undefined,
        // 区间取「当天 00:00:00」到「当天 23:59:59.999」，与同子应用 OperationLog 的口径一致
        start_time: range?.[0]?.startOf('day').toISOString(),
        end_time: range?.[1]?.endOf('day').toISOString(),
        // 接口的 status 是多选；页面当前是单选，传单元素数组
        status: status ? [status as TaskStatus] : undefined,
        // 没选时是 undefined（antd Select 的 allowClear 回的就是它），换算成「不发这个参数」
        task_source: task_source || undefined,
      });
      setStatusCounts(res.status_counts ?? {});
      const items = res.items ?? [];
      const runningIds = new Set(items.filter((row) => !isTaskTerminal(row.status)).map((row) => row.id));
      setHasActiveTasks(runningIds.size > 0);
      // 请求通了，轮询节奏退回基准值（失败退避是它推远的）
      setTaskPollInterval(TASK_POLL_INTERVAL_MS);
      return { list: items, total: res.total ?? 0 };
    },
    [spaceId, definitionId],
  );

  /**
   * 取数失败的报警。CommonTable 只清空列表、不再自己渲染「加载失败」兜底，
   * 表格会照常显示成空态 —— 少了这条提示，「接口挂了」与「确实没有任务」在页面上就分不出来。
   *
   * 轮询赶上的失败（`silent`）反过来：不弹，只把下一拍推远。同一个错误按间隔反复弹，
   * 比「数据没动」更打扰 —— 页面还留着上一份数据，用户点「刷新」就能看到真实报错。
   */
  const handleListError = useCallback(
    (e: unknown, info: { silent: boolean }) => {
      if (info.silent) {
        setTaskPollInterval(backoffPollInterval);
        return;
      }
      message.error(e instanceof Error && e.message ? e.message : t('common.loadFailed'));
    },
    [t],
  );

  const filters = useMemo<FilterConfig[]>(
    () => [
      {
        key: 'keyword',
        label: t('taskCenter.filter.keyword'),
        type: 'input',
        placeholder: t('taskCenter.filter.keywordPlaceholder'),
      },
      {
        key: 'task_source',
        label: t('taskCenter.filter.source'),
        type: 'select',
        placeholder: t('taskCenter.filter.sourcePlaceholder'),
        // 码 → 文案复用详情那一份：两处各写一套，加了新来源迟早只补一处
        options: TASK_SOURCE_VALUES.map((code) => ({
          label: t(TASK_SOURCE_LABEL_KEY[code]),
          value: code,
        })),
      },
    ],
    [t],
  );

  /**
   * 时间区间。`RangePicker` 是配置项表达不了的控件，故走 filterExtra。
   *
   * 值写进 FilterContext 而不是页面自己的 state：CommonTable 的「重置」只清它，
   * 页面 state 不在它的视野里，用 state 会让控件漏在重置之外、点完重置还留着旧值。
   */
  const renderRange = useCallback(
    (ctx: FilterContext<TaskFilters>) => (
      <Form.Item
        label={t('taskCenter.filter.range')}
        labelCol={FILTER_LABEL_COL}
        wrapperCol={FILTER_WRAPPER_COL}
        style={{ marginBottom: 0 }}
      >
        <RangePicker
          value={ctx.get('range') ?? null}
          onChange={(v) => ctx.set('range', (v as [dayjs.Dayjs, dayjs.Dayjs] | null) ?? null)}
          allowClear
          style={{ width: '100%' }}
        />
      </Form.Item>
    ),
    [t],
  );

  /**
   * 「刷新」的统一出口：表格行 + 展开行/抽屉里的子任务列表。
   *
   * 光调 `tableRef.refresh()` 只重取表格行：`rowKey` 稳定，展开行的子节点不会重新挂载，
   * `TaskSubtasks` 的取数 effect 不重跑，展开着的行会一直停着展开那一刻的子任务数据。
   */
  const refreshAll = useCallback(() => {
    tableRef.current?.refresh();
    setSubtaskReloadToken((n) => n + 1);
  }, []);

  /**
   * 任务行的自动刷新。与子任务列表那条轮询各走各的节奏：任务收口后，已经派出去的子任务
   * 还在等上报或超时（那时任务行不动、子任务还在动），所以「有非终态任务」只决定这一条。
   *
   * 走静默路径：轮询是页面自己在追数据，不该每 5 秒给用户罩一次加载遮罩。
   */
  const pollRows = useCallback(() => {
    tableRef.current?.refresh({ silent: true });
  }, []);
  useSilentPolling(hasActiveTasks, pollRows, taskPollInterval);

  /**
   * 抽屉自己的轮询（2026-11-27 补）：任务在后台跑完时，列表行会刷新，但抽屉里的
   * 状态 Tag 以前停在「点开那一刻」——只有写操作的回执会改它，连带影响子任务上
   * 「停止 / 重试」的可用性判断。这里按详情接口追帧，任务终态即停。
   */
  const { reset: resetDetailPolling } = useTaskDetailPolling(
    detail?.id ?? null,
    detail !== null && !isTaskTerminal(detailStatus ?? detail.status),
    useCallback((row: TaskConsoleItem) => {
      setDetail(row);
      setDetailStatus(row.status);
    }, []),
  );

  /**
   * 状态标签栏。计数直接用接口给的 `status_counts` —— 它的口径就是「只受除 status 外的
   * 筛选条件影响」，与标签栏的语义逐字一致，页面不需要自己算。
   *
   * 这一行同时承载「刷新 / 重置」：分类靠左、按钮靠右。按钮因此不能再由 CommonTable
   * 渲染（内置那对固定在筛选行右侧），改成本页自己摆 —— 「刷新」走 `refreshAll`（表格行
   * 与展开行一起刷），「重置」走组件新开的 `ref.reset()`（它比 `ctx.set` 逐 key 清多一步：
   * 把输入框尚未落地的防抖值一并作废），所以要让 `actions` 关掉内置那对，免得两处并存。
   */
  const renderStatusBar = useCallback(
    (ctx: FilterContext<TaskFilters>) => {
      const countOf = (status: TaskStatus): number => statusCounts[status] ?? 0;
      const all = TASK_STATUS_ORDER.reduce((sum, s) => sum + countOf(s), 0);
      return (
        <Row justify="space-between" align="middle" wrap={false}>
          <Segmented
            value={ctx.get('status') ?? FILTER_ALL}
            onChange={(value) => ctx.set('status', value as string)}
            options={[
              { label: `${t('taskCenter.status.all')} ${all}`, value: FILTER_ALL },
              ...TASK_STATUS_ORDER.map((status) => ({
                label: `${t(TASK_STATUS_LABEL_KEY[status])} ${countOf(status)}`,
                value: status,
              })),
            ]}
          />
          <Space>
            <Button icon={<ReloadOutlined />} onClick={refreshAll}>
              {t('common.refresh')}
            </Button>
            <Button onClick={() => tableRef.current?.reset()}>{t('common.reset')}</Button>
          </Space>
        </Row>
      );
    },
    [statusCounts, t, refreshAll],
  );

  /** 打开详情：连状态一起重置，免得抽屉里残留上一条任务操作后的 status。 */
  const openDetail = useCallback((row: TaskConsoleItem) => {
    setDetail(row);
    setDetailStatus(null);
    resetDetailPolling();
  }, [resetDetailPolling]);

  const closeDetail = useCallback(() => {
    setDetail(null);
    setDetailStatus(null);
    resetDetailPolling();
  }, [resetDetailPolling]);

  /**
   * 抽屉里那条任务的 Token。
   *
   * 打开详情的那一行就在当前页里，直接读列表补值那一份 —— 抽屉不另发请求，
   * 数字与列表那一列必然一致（两处各查一次迟早不一致）。
   * `undefined` = 还没补到（2 秒后到位），不是「没有 Token」。
   */

  /**
   * 把写操作的返回值同步给抽屉 —— **只取 `status`**（理由见 `detailStatus` 的注释）。
   * 抽屉开着的可能是别的任务，按 id 对上才写。
   */
  const syncDetailStatus = useCallback(
    (res: TaskWriteResult) => {
      if (detail?.id === res.id) setDetailStatus(res.status);
    },
    [detail],
  );

  /**
   * 四个写操作的共同骨架：二次确认 → 调用 → 提示 → 刷新。
   *
   * `onOk` 里**必须自己吞掉异常**：抛出去会让 antd 的确认框卡在 loading 不关。
   * 失败也刷新 —— 拒绝往往意味着页面上的状态已经旧了，重取一次让用户看到真实状态。
   */
  const runWrite = useCallback(
    (title: string, run: () => Promise<TaskWriteResult>, successText: string, failedText: string) => {
      Modal.confirm({
        title,
        okText: t('common.confirm'),
        cancelText: t('common.cancel'),
        onOk: async () => {
          try {
            const res = await run();
            message.success(successText);
            syncDetailStatus(res);
          } catch (e: unknown) {
            // 后端的 message 已按 locale 译好（如「上游未全部成功」），直接展示，不自己区分码
            message.error(e instanceof Error && e.message ? e.message : failedText);
          } finally {
            refreshAll();
          }
        },
      });
    },
    [t, refreshAll, syncDetailStatus],
  );

  const handleStop = useCallback(
    (row: TaskConsoleItem) => {
      runWrite(
        t('taskCenter.action.stopConfirm'),
        () => stopTask(row.id),
        t('taskCenter.action.stopped'),
        t('taskCenter.action.stopFailed'),
      );
    },
    [t, runWrite],
  );

  const handleRetry = useCallback(
    (row: TaskConsoleItem) => {
      runWrite(
        t('taskCenter.action.retryConfirm'),
        () => retryTask(row.id),
        t('taskCenter.action.retried'),
        t('taskCenter.action.retryFailed'),
      );
    },
    [t, runWrite],
  );

  // 子任务的两个动作：nodeId 是**节点名**（写接口的寻址键），name 只用来指名道姓
  const handleStopSubtask = useCallback<SubtaskActionHandler>(
    (taskId, nodeId, name) => {
      runWrite(
        t('taskCenter.action.subtaskStopConfirm', { name }),
        () => stopSubtask(taskId, nodeId),
        t('taskCenter.action.subtaskStopped'),
        t('taskCenter.action.subtaskStopFailed'),
      );
    },
    [t, runWrite],
  );

  const handleRetrySubtask = useCallback<SubtaskActionHandler>(
    (taskId, nodeId, name) => {
      runWrite(
        t('taskCenter.action.subtaskRetryConfirm', { name }),
        () => retrySubtask(taskId, nodeId),
        t('taskCenter.action.subtaskRetried'),
        t('taskCenter.action.subtaskRetryFailed'),
      );
    },
    [t, runWrite],
  );

  const columns = useMemo<TableColumnsType<TaskConsoleItem>>(
    () => {
      const cols: TableColumnsType<TaskConsoleItem> = [
      {
        title: t('taskCenter.column.name'),
        key: 'name',
        // 任务名优先（控制台执行 = 上传的文件名）；id 放第二行，仍可一键复制
        render: (_, row) => (
          <>
            <div>{row.task_name || '-'}</div>
            <Typography.Text type="secondary" style={{ fontSize: 12 }} copyable={{ text: row.id }}>
              {row.id}
            </Typography.Text>
          </>
        ),
      },
      {
        title: t('taskCenter.column.version'),
        key: 'version',
        width: 100,
        // 这次跑的是哪一版编排（建任务时从已发布版本固化，重跑沿用）
        render: (_, row) => (row.definition_version_no ? `v${row.definition_version_no}` : '-'),
      },
      {
        title: t('taskCenter.column.source'),
        key: 'source',
        // 与详情抽屉共用一份映射：两边各写一套的话，后端加新来源时必然漏改一处
        render: (_, row) => taskSourceLabel(t, row.task_source ?? null),
      },
      {
        title: t('common.status'),
        key: 'status',
        render: (_, row) => <Tag color={TASK_STATUS_COLORS[row.status]}>{t(TASK_STATUS_LABEL_KEY[row.status])}</Tag>,
      },
      {
        title: t('taskCenter.column.createdAt'),
        key: 'createdAt',
        // 「YYYY-MM-DD HH:mm:ss」一行放得下即可，剩余宽度留给任务名称
        width: 175,
        render: (_, row) => fmtDateTime(row.created_at),
      },
      {
        // 「最近耗时」= 这条任务最新一次运行的耗时（重跑后是新那次）
        title: t('taskCenter.column.latestDuration'),
        key: 'duration',
        render: (_, row) => fmtDuration(row.duration_seconds, row.duration_ms),
      },
      {
        // 任务级 Token 合计（列表接口直给）
        title: t('taskCenter.column.latestTokens'),
        key: 'tokens',
        width: 130,
        render: (_, row) => fmtTokenCount(row.total_tokens),
      },
      {
        title: t('common.actions'),
        key: 'actions',
        render: (_, row) => (
          <Space size={8}>
            <a onClick={() => openDetail(row)}>{t('taskCenter.action.detail')}</a>
            {/* 只有还没结束的任务能停：接口对已在跑但没有 pending 子任务的任务会拒绝。
                写权限另外判：能进本页只说明有 read 码，写操作是 task_center:write */}
            {canWrite && (row.status === 'pending' || row.status === 'running') && (
              <a style={{ color: token.colorError }} onClick={() => handleStop(row)}>
                {t('taskCenter.action.stop')}
              </a>
            )}
            {/* 重跑整条任务：前置就是「任务已终态」，与后端 `_require_terminal` 逐字对应 */}
            {canWrite && isTaskTerminal(row.status) && (
              <a onClick={() => handleRetry(row)}>{t('taskCenter.action.retry')}</a>
            )}
          </Space>
        ),
      },
      ];
      // 系统级（平台预置）定义的任务不展示「版本」列：那个版本号对预置编排没有意义
      return definition?.scope === 'system' ? cols.filter((c) => c.key !== 'version') : cols;
    },
    [t, token, openDetail, handleStop, handleRetry, canWrite, definition?.scope],
  );

  // 路由守卫在两个壳里不等价（standalone 的 basename 带尾斜杠，拦不住），页面自己兜一道
  if (!canRead) return <Result status="403" title="403" subTitle={t('error.403')} />;

  /**
   * 没有定义就没有执行记录可看（后端必填 `definition_id`）。
   * 平台监控的失败任务深链走的是这条 —— 给一个明确出口，而不是空表格或一条报错。
   */
  if (!definitionId) {
    return (
      <Result
        status="info"
        title={t('taskCenter.executions.pickTaskTitle')}
        subTitle={t('taskCenter.executions.pickTaskDesc')}
        extra={
          <Button type="primary" onClick={() => navigate(TASK_CENTER_LIST_PATH)}>
            {t('taskCenter.executions.backToList')}
          </Button>
        }
      />
    );
  }

  return (
    <>
      <PageHeader
        // 标题用**定义名**（接口回来前先用路由 state 带过来的名字）；都不是才用通用标题
        title={titleName ?? t('taskCenter.executions.title')}
        // 行高钉死：中文回退到 PingFang（ascent+descent ≈1.4em）、英文走 SF Pro（≈1.17em），
        // line-height:normal 会让同一行的标题盒高差 5px 上下，基线随之偏移、看着一边高一边低
        style={{ lineHeight: '32px' }}
        backTo={TASK_CENTER_LIST_PATH}
        extra={
          definition && definition.scope !== 'system' ? (
            // marginLeft:auto 把按钮组推到页头行尾；alignSelf 覆盖页头行的 flex-end 底对齐，
            // 让按钮相对标题上下居中
            <Space style={{ marginLeft: 'auto', alignSelf: 'center' }}>
              {/* 改名称/描述是写操作，与另两个按钮同一个权限码 */}
              {canWrite && <Button onClick={openSettings}>{t('taskCenter.definition.settings.title')}</Button>}
              {canWrite && <Button onClick={openEditor}>{t('taskCenter.definition.header.edit')}</Button>}
              {/* 只有已发布的定义能执行（后端 `def.run` 同一道门禁） */}
              {canWrite && definition.status === 'published' && (
                <Button type="primary" onClick={() => setRunOpen(true)}>
                  {t('taskCenter.definition.header.run')}
                </Button>
              )}
            </Space>
          ) : undefined
        }
      />
      <PageContent>
        <CommonTable<TaskConsoleItem, TaskFilters>
          ref={tableRef}
          filters={filters}
          initialFilters={initialFilters}
          filterExtra={renderRange}
          filterExtraRow={renderStatusBar}
          // 刷新 / 重置跟着状态标签栏走（见 renderStatusBar），内置那对关掉
          actions={{ refresh: false, reset: false }}
          columns={columns}
          rowKey="id"
          size="middle"
          expandable={{
            expandedRowRender: (row) => (
              <TaskSubtasks
                taskId={row.id}
                taskStatus={row.status}
                canWrite={canWrite}
                reloadToken={subtaskReloadToken}
                onStopSubtask={handleStopSubtask}
                onRetrySubtask={handleRetrySubtask}
              />
            ),
          }}
          fetch={fetchRows}
          onError={handleListError}
        />
      </PageContent>
      <TaskSettingsModal
        open={settingsOpen}
        task={definition}
        onCancel={() => setSettingsOpen(false)}
        onSaved={() => {
          setSettingsOpen(false);
          // 设置弹窗里也能改名字：重取定义，页头标题跟着换
          void reloadDefinition();
        }}
      />
      <RunTaskModal
        open={runOpen}
        definitionId={definitionId ?? null}
        spaceId={definition?.space_id ?? null}
        onCancel={() => setRunOpen(false)}
        onDone={() => {
          setRunOpen(false);
          // 触发成功了就有一条新记录：表格与展开行一起刷新
          refreshAll();
          void reloadDefinition();
        }}
      />
      <Drawer open={Boolean(detail)} onClose={closeDetail} title={t('taskCenter.detail.title')} size={900}>
        {detail && (
          <Space direction="vertical" size={20} style={{ display: 'flex' }}>
            {/* 标签在上、值在下：两列网格里标签与值等宽排布，横排会看不出字段边界 */}
            <Descriptions column={2} layout="vertical" size="small" title={t('taskCenter.detail.basic')}>
              <Descriptions.Item label={t('taskCenter.column.name')}>{detail.task_name || '-'}</Descriptions.Item>
              <Descriptions.Item label={t('taskCenter.detail.taskId')}>
                <Space size={0}>
                  {detail.id}
                  <CopyButton text={detail.id} />
                </Space>
              </Descriptions.Item>
              {definition?.scope !== 'system' && (
                <Descriptions.Item label={t('taskCenter.column.version')}>
                  {detail.definition_version_no ? `v${detail.definition_version_no}` : '-'}
                </Descriptions.Item>
              )}
              <Descriptions.Item label={t('taskCenter.detail.createdAt')}>
                {fmtDateTime(detail.created_at)}
              </Descriptions.Item>
              <Descriptions.Item label={t('common.status')}>
                {/* 写操作刚回来的状态优先：停某一步会把整条任务收口成 failed */}
                <Tag color={TASK_STATUS_COLORS[detailStatus ?? detail.status]}>
                  {t(TASK_STATUS_LABEL_KEY[detailStatus ?? detail.status])}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label={t('taskCenter.detail.totalDuration')}>
                {fmtDuration(detail.duration_seconds, detail.duration_ms)}
              </Descriptions.Item>
              <Descriptions.Item label={t('taskCenter.detail.source')}>
                {taskSourceLabel(t, detail.task_source ?? null)}
              </Descriptions.Item>
            </Descriptions>

            <Divider style={{ margin: 0 }} />

            <div>
              <Typography.Title level={5} style={{ marginTop: 0 }}>
                {t('taskCenter.detail.runRecords')}
              </Typography.Title>
              <TaskRunRecords
                taskId={detail.id}
                taskStatus={detailStatus ?? detail.status}
                canWrite={canWrite}
                reloadToken={subtaskReloadToken}
                totalTokens={detail.total_tokens ?? null}
                onStopSubtask={handleStopSubtask}
                onRetrySubtask={handleRetrySubtask}
              />
            </div>
          </Space>
        )}
      </Drawer>
    </>
  );
}
