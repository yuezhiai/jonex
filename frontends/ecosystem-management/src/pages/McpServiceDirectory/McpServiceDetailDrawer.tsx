import React, { useState, useImperativeHandle, forwardRef } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Drawer,
  Descriptions,
  Tag,
  Space,
  Spin,
  Divider,
  Table,
  Empty,
  Button,
  Typography,
} from 'antd';
import type { TableProps } from 'antd';
import { getAuthorizedKeys } from '@/api/mcpServices';
import type { McpServiceItem, AuthorizedKeyItem } from '@/api/mcpServices';
import { formatDateTime } from '@jonex/shared-lib';
import './index.css';

/** 服务详情抽屉对外暴露的句柄 */
export type McpServiceDetailDrawerHandle = {
  /** 打开抽屉并渲染指定服务的详情 */
  open: (record: McpServiceItem) => void;
};

interface McpServiceDetailDrawerProps {
  /** 点击「前往 MCP Key 管理」时回调（切换到服务访问Key 视图） */
  onGoToKeys?: () => void;
}

const McpServiceDetailDrawer = forwardRef<McpServiceDetailDrawerHandle, McpServiceDetailDrawerProps>(
  ({ onGoToKeys }, ref) => {
    const { t } = useTranslation();
    const [open, setOpen] = useState(false);
    const [record, setRecord] = useState<McpServiceItem | null>(null);
    const [keys, setKeys] = useState<AuthorizedKeyItem[]>([]);
    const [loadingKeys, setLoadingKeys] = useState(false);
    /** 当前服务不可调用原因（disabled / stopped / unpublished；null 表示可调用） */
    const [serviceBlockReason, setServiceBlockReason] = useState<string | null>(null);

    /** 加载指定服务的授权 Key 列表（失败静默降级为空，不阻塞抽屉） */
    const loadAuthorizedKeys = async (serviceId: string) => {
      setLoadingKeys(true);
      try {
        const result = await getAuthorizedKeys(serviceId);
        setKeys(result.items ?? []);
        setServiceBlockReason(result.service_block_reason ?? null);
      } catch (err: unknown) {
        console.warn('[McpServiceDetailDrawer] 加载授权 Key 失败', err);
        setKeys([]);
        setServiceBlockReason(null);
      } finally {
        setLoadingKeys(false);
      }
    };

    // 对外暴露打开方法：立即渲染列表数据，并异步拉取授权 Key
    useImperativeHandle(
      ref,
      () => ({
        open(rec) {
          setRecord(rec);
          setKeys([]);
          setServiceBlockReason(null);
          setOpen(true);
          loadAuthorizedKeys(rec.id);
        },
      }),
      [],
    );

    // 服务不可调用原因文案（null 表示可调用）
    const serviceBlockLabelMap: Record<string, string> = {
      disabled: t('mcpServiceDirectory.serviceUnavailableDisabled'),
      stopped: t('mcpServiceDirectory.serviceUnavailableStopped'),
      unpublished: t('mcpServiceDirectory.serviceUnavailableUnpublished'),
    };

    // 访问授权表格：Key 名称 / 前缀 / 状态 / 有效期（纯展示）
    const keyColumns: TableProps<AuthorizedKeyItem>['columns'] = [
      {
        title: t('mcpServiceDirectory.keyColumnName'),
        dataIndex: 'key_name',
        key: 'key_name',
        render: (v: string) => v || '-',
      },
      {
        title: t('mcpServiceDirectory.keyColumnPrefix'),
        dataIndex: 'key_prefix',
        key: 'key_prefix',
        // 统一 Key 前缀是 yxm_（mcp_key_service.py: plaintext[4:12]），
        // 这里补前缀只为可读，不能写成 mcp_ 以免与真实 Key 对不上。
        render: (v: string) => (v ? <Typography.Text code>yxm_{v}</Typography.Text> : '-'),
      },
      {
        title: t('mcpServiceDirectory.keyColumnStatus'),
        dataIndex: 'key_status',
        key: 'key_status',
        render: (v: string) => {
          const statusMeta: Record<string, { color: string; label: string }> = {
            active: { color: 'success', label: t('mcpServiceDirectory.keyStatusActive') },
            revoked: { color: 'error', label: t('mcpServiceDirectory.keyStatusRevoked') },
            expired: { color: 'warning', label: t('mcpServiceDirectory.keyStatusExpired') },
            disabled: { color: 'default', label: t('mcpServiceDirectory.keyStatusDisabled') },
          };
          const meta = statusMeta[v] ?? { color: 'default', label: v };
          // 副行只对有效 Key 展示服务可用性；撤销/过期/停用的 Key 本身已不可用，无需重复提示
          const subLine =
            v === 'active' ? (
              serviceBlockReason ? (
                <Typography.Text
                  type="warning"
                  style={{ display: 'block', marginTop: 2, fontSize: 12 }}
                >
                  {serviceBlockLabelMap[serviceBlockReason] ?? serviceBlockReason}
                </Typography.Text>
              ) : (
                <Typography.Text
                  type="secondary"
                  style={{ display: 'block', marginTop: 2, fontSize: 12 }}
                >
                  {t('mcpServiceDirectory.serviceCallable')}
                </Typography.Text>
              )
            ) : null;
          return (
            <div>
              <Tag color={meta.color}>{meta.label}</Tag>
              {subLine}
            </div>
          );
        },
      },
      {
        title: t('mcpServiceDirectory.keyColumnExpiry'),
        dataIndex: 'expires_at',
        key: 'expires_at',
        render: (_: unknown, item: AuthorizedKeyItem) =>
          item.expires_at ? formatDateTime(item.expires_at) : t('mcpServiceDirectory.expiryForever'),
      },
    ];

    return (
      <Drawer
        className="mcp-svc-detail"
        title={t('mcpServiceDirectory.detailTitle')}
        placement="right"
        width={680}
        open={open}
        onClose={() => setOpen(false)}
        footer={
          <div style={{ textAlign: 'right' }}>
            <Button onClick={() => setOpen(false)}>{t('mcpServiceDirectory.detailClose')}</Button>
          </div>
        }
      >
        {record && (
          <>
            {/* 服务信息 */}
            <h3 className="mcp-svc-detail-section">{t('mcpServiceDirectory.detailSectionBasic')}</h3>
            <Descriptions column={2} size="small" colon={false} layout="vertical">
              <Descriptions.Item label={t('mcpServiceDirectory.colName')}>{record.name}</Descriptions.Item>
              <Descriptions.Item label={t('mcpServiceDirectory.colToolName')}>
                {record.tool || <span style={{ color: 'var(--yx-text-muted)' }}>-</span>}
              </Descriptions.Item>
              <Descriptions.Item label={t('mcpServiceDirectory.colToolDesc')} span={2}>
                {record.tool_description || t('mcpServiceDirectory.noDescription')}
              </Descriptions.Item>
              <Descriptions.Item label={t('mcpServiceDirectory.detailKbNames')} span={2}>
                {record.kb_names && record.kb_names.length > 0 ? (
                  <Space size={8} wrap>
                    {record.kb_names.map((n) => (
                      <Tag key={n} className="mcp-svc-kb-tag">
                        {n}
                      </Tag>
                    ))}
                  </Space>
                ) : (
                  t('mcpServiceDirectory.noKb')
                )}
              </Descriptions.Item>
            </Descriptions>

            {/* 访问授权 */}
            <Divider />
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                marginBottom: 12,
              }}
            >
              <h3 className="mcp-svc-detail-section" style={{ margin: 0 }}>
                {t('mcpServiceDirectory.detailSectionAuth')}
              </h3>
              <Typography.Link
                onClick={() => {
                  setOpen(false);
                  onGoToKeys?.();
                }}
              >
                {t('mcpServiceDirectory.goToKeyManagement')}
              </Typography.Link>
            </div>

            <Spin spinning={loadingKeys}>
              <Table
                rowKey="key_id"
                columns={keyColumns}
                dataSource={keys}
                bordered
                pagination={{
                  pageSize: 5,
                  total: keys.length,
                  showTotal: (total) => t('mcpServiceDirectory.totalCount', { count: total }),
                }}
                locale={{
                  emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('mcpServiceDirectory.noAuthorizedKeysHint')} />,
                }}
              />
            </Spin>
          </>
        )}
      </Drawer>
    );
  },
);

McpServiceDetailDrawer.displayName = 'McpServiceDetailDrawer';

export default McpServiceDetailDrawer;
