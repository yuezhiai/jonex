import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Empty, Result, Tooltip } from 'antd';
import type { TableColumnsType } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { CommonTable, formatDateTime } from '@jonex/shared-lib';
import type { CommonTableRef, FilterConfig, TableQueryParams } from '@jonex/shared-lib';
import { onSpaceChanged, readPersistedSpaceId } from '@jonex/shell-sdk';
import { listMcpServices } from '@/api/mcpServices';
import type { McpServiceItem } from '@/api/mcpServices';
import McpServiceDetailDrawer, { type McpServiceDetailDrawerHandle } from './McpServiceDetailDrawer';
import { useFilledTableHeight } from './useFilledTableHeight';
import './index.css';

interface McpServicesTabProps {
  /** 点击「前往 MCP Key 管理」时切换到服务访问Key 视图 */
  onGoToKeys?: () => void;
}

/** 必须是 type 别名而不是 interface：CommonTable 的 F 要求隐式索引签名 */
type ServiceFilters = {
  keyword?: string;
};

/** MCP 服务目录 — 服务列表 Tab */
export default function McpServicesTab({ onGoToKeys }: McpServicesTabProps) {
  const { t } = useTranslation();
  const tableRef = useRef<CommonTableRef>(null);
  /** 当前领域空间：唯一来源是 Shell 顶部全局空间（页内不再提供空间下拉） */
  const [spaceId, setSpaceId] = useState<string | null>(() => readPersistedSpaceId());
  const [error, setError] = useState<string | null>(null);
  /** 接口 HTTP status（403=权限不足时错误态换用权限图标，而非报错图标） */
  const [errorStatus, setErrorStatus] = useState<number | undefined>(undefined);
  /** 接口返回的全量条数：区分「本来就没有服务」与「筛选没命中」两种空态 */
  const [totalCount, setTotalCount] = useState<number | null>(null);

  const detailDrawerRef = useRef<McpServiceDetailDrawerHandle>(null);
  /** 表体宿主：高度固定，20 条/页时只有表体滚动（表头、筛选区、分页都钉住） */
  const [tableHostRef, tableBodyHeight] = useFilledTableHeight();

  // 跟随 Shell 顶部全局空间切换（同窗口事件 + 跨窗口 storage 双通道）
  useEffect(() => onSpaceChanged(setSpaceId), []);

  /**
   * 取数 / 过滤 / 切片全在这里 —— CommonTable 只认这一个数据出口。
   * 未选空间时不发请求，直接返回空列表。
   */
  const fetchRows = useCallback(
    async ({ page, pageSize, keyword }: TableQueryParams<ServiceFilters>) => {
      if (!spaceId) {
        setTotalCount(0);
        setError(null);
        setErrorStatus(undefined);
        return { list: [], total: 0 };
      }
      const q = (keyword ?? '').trim().toLocaleLowerCase();
      try {
        // 服务目录只展示已发布（运行中）的服务：未发布与已停用不下发
        const result = await listMcpServices({ space_id: spaceId, status: 'published' });
        const all = result.items || [];
        setTotalCount(all.length);
        setError(null);
        setErrorStatus(undefined);
        const rows = all.filter((item) => {
          if (
            q &&
            !`${item.name || ''} ${item.tool || ''} ${item.tool_description || ''}`
              .toLocaleLowerCase()
              .includes(q)
          ) {
            return false;
          }
          return true;
        });
        const start = (page - 1) * pageSize;
        return { list: rows.slice(start, start + pageSize), total: rows.length };
      } catch (err: unknown) {
        // 接口报错：由下面的 Result 分支渲染错误态 + 重试按钮
        setError(err instanceof Error ? err.message : t('mcpServiceDirectory.loadFailed'));
        setErrorStatus(
          typeof (err as { status?: number } | null)?.status === 'number'
            ? (err as { status?: number }).status
            : undefined,
        );
        throw err;
      }
    },
    [spaceId, t],
  );

  // 空间切换后重取：spaceId 不在 CommonTable 的观测范围内，需页面显式 refresh。
  // 首次挂载跳过——CommonTable 自己会取一次。
  const spaceEffectMounted = useRef(false);
  useEffect(() => {
    if (!spaceEffectMounted.current) {
      spaceEffectMounted.current = true;
      return;
    }
    // 错误态下 CommonTable 已卸载（ref 为 null）：清掉 error 让它重挂载并自动取数
    setError(null);
    setErrorStatus(undefined);
    tableRef.current?.refresh({ resetPage: true });
  }, [spaceId]);

  const filters = useMemo<FilterConfig[]>(
    () => [
      {
        key: 'keyword',
        label: t('common.keyword'),
        type: 'input',
        placeholder: t('mcpServiceDirectory.searchServicePlaceholder'),
      },
    ],
    [t],
  );

  /** 默认资源范围：展示关联知识库数量 */
  const renderScope = (record: McpServiceItem) =>
    record.kb_count > 0 ? (
      <span className="mcp-cell-text">{t('mcpServiceDirectory.kbCount', { count: record.kb_count })}</span>
    ) : (
      <span className="mcp-cell-muted">-</span>
    );

  const columns: TableColumnsType<McpServiceItem> = [
    {
      title: t('mcpServiceDirectory.colName'),
      dataIndex: 'name',
      key: 'name',
      width: 200,
      // 列宽固定 200：按钮内套一层 span 才能做单行省略，完整名称走 Tooltip
      render: (name: string, record: McpServiceItem) => (
        <Tooltip
          title={name}
          mouseEnterDelay={0.3}
          // 放宽默认 250px 上限并允许长英文串折行，悬停气泡不溢出
          styles={{ root: { maxWidth: 360 }, container: { wordBreak: 'break-all' } }}
        >
          <Button type="text" className="mcp-cell-name" onClick={() => detailDrawerRef.current?.open(record)}>
            <span className="mcp-cell-name-text">{name || '-'}</span>
          </Button>
        </Tooltip>
      ),
    },
    {
      title: t('mcpServiceDirectory.colToolName'),
      key: 'tool_name',
      width: 170,
      render: (_: unknown, record: McpServiceItem) =>
        record.tool ? (
          <span className="mcp-cell-mono" title={record.tool}>
            {record.tool}
          </span>
        ) : (
          <span className="mcp-cell-muted">-</span>
        ),
    },
    {
      title: t('mcpServiceDirectory.colResourceScope'),
      key: 'resource_scope',
      width: 160,
      render: (_: unknown, record: McpServiceItem) => renderScope(record),
    },
    {
      title: t('mcpServiceDirectory.colToolDesc'),
      key: 'tool_description',
      width: 240,
      render: (_: unknown, record: McpServiceItem) =>
        record.tool_description ? (
          // 单行省略（.mcp-cell-text 自带 ellipsis）：完整描述走 Tooltip，不撑高行
          <Tooltip
            title={record.tool_description}
            styles={{ root: { maxWidth: 360 }, container: { wordBreak: 'break-all' } }}
          >
            <span className="mcp-cell-text">{record.tool_description}</span>
          </Tooltip>
        ) : (
          <span className="mcp-cell-muted">{t('mcpServiceDirectory.noDescription')}</span>
        ),
    },
    {
      title: t('mcpServiceDirectory.colLastCall'),
      dataIndex: 'last_call_at',
      key: 'last_call_at',
      width: 150,
      render: (v: string | null) =>
        v ? (
          <span className="mcp-cell-date">{formatDateTime(v)}</span>
        ) : (
          <span className="mcp-cell-muted">{t('mcpServiceDirectory.neverCalled')}</span>
        ),
    },
  ];

  // ── 错误态覆盖：接口失败时渲染 Result + 重试按钮 ──
  // 权限不足(403)时使用 antd 内置 403 权限图标，而非报错图标
  if (error) {
    const forbidden = errorStatus === 403;
    return (
      <Result
        status={forbidden ? '403' : 'error'}
        title={forbidden ? t('mcpServiceDirectory.forbiddenTitle') : t('mcpServiceDirectory.loadFailed')}
        subTitle={error}
        extra={
          // ⚠️ 这里不能调 tableRef.current.refresh()：错误态下 CommonTable 已被卸载、ref 为 null。
          // 清掉 error 让它重新挂载，挂载时取数 effect 会自己跑一次。
          <Button type="primary" icon={<ReloadOutlined />} onClick={() => setError(null)}>
            {t('common.retry')}
          </Button>
        }
      />
    );
  }

  return (
    <div className="mcp-tab-body" ref={tableHostRef}>
      <CommonTable<McpServiceItem, ServiceFilters>
        ref={tableRef}
        // .yx-table-fill 由 platform-theme 提供：表头/分页固定、表体 flex:1 滚动
        className="yx-table-fill"
        rowKey="id"
        filters={filters}
        columns={columns}
        fetch={fetchRows}
        size="middle"
        scroll={{ x: 920, y: tableBodyHeight }}
        emptyText={
          !spaceId ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={t('mcpServiceDirectory.selectSpaceFirst')}
            />
          ) : totalCount === 0 ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('mcpServiceDirectory.emptyText')} />
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('mcpServiceDirectory.emptySearchText')} />
          )
        }
      />

      <McpServiceDetailDrawer ref={detailDrawerRef} onGoToKeys={onGoToKeys} />
    </div>
  );
}
