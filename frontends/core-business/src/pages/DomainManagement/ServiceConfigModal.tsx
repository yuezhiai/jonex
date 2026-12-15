import { useEffect, useState } from 'react';
import { Modal, Button, Tabs, Tag, Typography, Alert, Spin, Table, Tooltip, message } from 'antd';
import { ApiOutlined, CopyOutlined, KeyOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import copy from 'copy-to-clipboard';
import { usePermission } from '@jonex/shared-lib';
import { navigateCrossApp } from '@jonex/shell-sdk';
import type { ColumnsType } from 'antd/es/table';
import type { DomainServiceItem } from '../../types/domainService';
import {
  getAuthorizedKeySummary,
  getMcpServiceDetail,
  type ApiEndpointInfo,
  type AuthorizedKeySummary,
  type McpServiceDetail,
} from '../../api/mcpService';
import McpKeyTab from './McpKeyTab';
import './ServiceConfigModal.css';

interface ServiceConfigModalProps {
  open: boolean;
  /** 空间服务写权限（can_write_space）：MCP 接入 Tab 可见性 */
  canManage: boolean;
  srvConfigTarget: DomainServiceItem | null;
  onCancel: () => void;
}

/** 开放 API Key 管理页（ecosystem-management 子应用） */
const OPEN_API_KEYS_APP_PATH = '/apps/ecosystem-management/open-api-keys';

/** 服务状态 → 胶囊样式（active / testing / 其他） */
const statusTone = (status?: string): 'is-active' | 'is-testing' | 'is-idle' => {
  if (status === 'active') return 'is-active';
  if (status === 'testing') return 'is-testing';
  return 'is-idle';
};

/** 兜底错误文案：接口只透出后端 message，其余情况用通用文案 */
const toErrorMessage = (err: unknown, fallback: string): string =>
  err instanceof Error && err.message ? err.message : fallback;

/** 对外基址缺失时保留相对路径，不拼页面 origin */
const joinEndpoint = (baseUrl: string | null | undefined, path: string): string => {
  if (/^https?:\/\//i.test(path) || !baseUrl) return path;
  const origin = baseUrl.replace(/\/+$/, '');
  return `${origin}${path.startsWith('/') ? '' : '/'}${path}`;
};

export default function ServiceConfigModal({
  open,
  canManage,
  srvConfigTarget,
  onCancel,
}: ServiceConfigModalProps) {
  const { t } = useTranslation();
  // 按权限分级：
  // - mcp:service:view → 接口信息（详情 access.api）；
  // - openapi:key:view → 授权计数与「前往 API Key 管理」。
  // 缺失方隐藏并给说明，不用前端常量拼地址兜底（无权限时拼地址只会给出假的接入信息）。
  const { hasPerm } = usePermission();
  const canViewApiAccess = hasPerm('mcp:service:view');
  const canViewKeySummary = hasPerm('openapi:key:view');
  // 汇总接口同时要求两个权限码，缺一不请求，避免必然 403
  const canLoadSummary = canViewApiAccess && canViewKeySummary;

  // [jonex] 权限重构 B1：service:write 已删除。MCP 接入 Tab 改为跟随空间服务写权限
  // （can_write_space：owner / manager 成员 / 租户管理员），与页面服务管理按钮同源。
  const isAdmin = canManage;

  const serviceId = srvConfigTarget?.id ?? null;
  const [activeTab, setActiveTab] = useState<string>('api');

  const [detail, setDetail] = useState<McpServiceDetail | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  /** 重试触发器：变化时重新拉取详情 */
  const [detailSeq, setDetailSeq] = useState(0);

  const [summary, setSummary] = useState<AuthorizedKeySummary | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(false);
  const [summaryError, setSummaryError] = useState<string | null>(null);
  /** 重试触发器：变化时重新拉取授权计数 */
  const [summarySeq, setSummarySeq] = useState(0);

  useEffect(() => {
    if (!open || !serviceId || !canViewApiAccess) {
      setDetail(null);
      setDetailError(null);
      setDetailLoading(false);
      return;
    }
    let cancelled = false;
    setDetail(null);
    setDetailError(null);
    setDetailLoading(true);
    getMcpServiceDetail(serviceId, srvConfigTarget?.space_id ?? '')
      .then((data) => {
        if (!cancelled) setDetail(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setDetailError(toErrorMessage(err, t('domainManagement.apiAccessLoadFailed')));
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // t 不进依赖：文案只用于兜底错误信息，切换语言无需重新请求
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, serviceId, canViewApiAccess, detailSeq]);

  useEffect(() => {
    if (!open || !serviceId || !canLoadSummary) {
      setSummary(null);
      setSummaryError(null);
      setSummaryLoading(false);
      return;
    }
    let cancelled = false;
    setSummary(null);
    setSummaryError(null);
    setSummaryLoading(true);
    getAuthorizedKeySummary(serviceId)
      .then((data) => {
        if (!cancelled) setSummary(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setSummaryError(toErrorMessage(err, t('domainManagement.apiKeySummaryLoadFailed')));
      })
      .finally(() => {
        if (!cancelled) setSummaryLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, serviceId, canLoadSummary, summarySeq]);

  const apiStatusText =
    srvConfigTarget?.status === 'active'
      ? t('status.active')
      : srvConfigTarget?.status === 'testing'
        ? t('domainService.status.testing')
        : t('status.inactive');
  // 开放 API 是否可调用：服务本体 status='active' 且 enabled≠0。
  // MCP 的 is_published 不是开放 API 的开关，不参与判断。
  const serviceUnavailable = srvConfigTarget?.status !== 'active' || detail?.enabled === 0;

  const api = detail?.access?.api ?? null;
  // 尚未落定（首次打开、重试中）时按加载态处理，避免闪一帧「无接口信息」
  const showDetailLoading = detailLoading || (!detail && !detailError && !!serviceId);

  /** 复制到剪贴板：copy-to-clipboard 在 http 非安全上下文内有 execCommand 降级 */
  const copyText = async (text: string) => {
    const ok = await copy(text);
    if (ok) message.success(t('common.copySuccess'));
    else message.error(t('common.copyFailed'));
  };

  const openApiEndpointColumns: ColumnsType<ApiEndpointInfo> = [
    {
      title: t('domainManagement.openApiColumnName'),
      dataIndex: 'key',
      key: 'name',
      width: 132,
      render: (_: string, record) => (
        <span>{record.title || record.summary || record.key}</span>
      ),
    },
    {
      title: t('domainManagement.apiMethod'),
      dataIndex: 'method',
      key: 'method',
      width: 88,
      render: (v: string) => (
        <Tag color="blue" className="scm-tag">
          {v}
        </Tag>
      ),
    },
    {
      title: t('domainManagement.openApiColumnAddress'),
      dataIndex: 'path',
      key: 'address',
      ellipsis: { showTitle: false },
      render: (v: string, record) => {
        const url = joinEndpoint(api?.base_url, v);
        // 运行期产生的 operation_id 无法预填，悬浮提示说明来源
        const tip = record.path.includes('{operation_id}')
          ? t('domainManagement.openApiOperationIdHint')
          : url;
        return (
          <Tooltip title={tip} placement="topLeft">
            <Typography.Text code className="scm-endpoint scm-endpoint-url">
              {url}
            </Typography.Text>
          </Tooltip>
        );
      },
    },
    {
      title: t('domainManagement.openApiColumnCopy'),
      key: 'copy',
      width: 72,
      align: 'center',
      render: (_: unknown, record) => (
        <Button
          type="text"
          size="small"
          className="scm-copy-btn"
          icon={<CopyOutlined />}
          aria-label={t('common.copy')}
          onClick={() => copyText(joinEndpoint(api?.base_url, record.path))}
        />
      ),
    },
  ];

  /** 调用示例：地址取后端下发的 endpoint，认证头取后端常量，不自行拼路径 */
  const curlExample = api
    ? [
        `curl -X ${api.method} '${joinEndpoint(api.base_url, api.endpoint)}' \\`,
        `  -H '${api.auth_header || 'Authorization: Bearer yxa_...'}' \\`,
        "  -H 'Content-Type: application/json' \\",
        `  -d '${JSON.stringify(api.sample_payload ?? {})}'`,
      ].join('\n')
    : '';

  return (
    <Modal
      wrapClassName="yx-modal"
      title={
        <span className="scm-title">
          <span className="scm-title-ico">
            <ApiOutlined />
          </span>
          {t('domainManagement.srvConfigTitle')}
        </span>
      }
      open={open}
      onCancel={onCancel}
      footer={
        <Button autoInsertSpace={false} onClick={onCancel}>
          {t('common.close')}
        </Button>
      }
      width={880}
      destroyOnHidden
    >
      {/* 服务身份：名称 + 状态，配一句用途说明 */}
      <div className="scm-hero">
        <span className="scm-hero-ico">
          <KeyOutlined />
        </span>
        <div className="scm-hero-main">
          <div className="scm-hero-name">
            <span className="scm-hero-name-text">{srvConfigTarget?.name || '—'}</span>
            <span className={`scm-status ${statusTone(srvConfigTarget?.status)}`}>{apiStatusText}</span>
          </div>
          <div className="scm-hero-sub">{t('domainManagement.srvConfigIntro')}</div>
        </div>
      </div>

      {serviceUnavailable && (
        <Alert
          className="scm-alert"
          type="warning"
          showIcon
          title={t('domainManagement.serviceUnavailable')}
        />
      )}

      <Tabs
        className="scm-tabs"
        activeKey={activeTab}
        onChange={setActiveTab}
        items={[
          {
            key: 'api',
            label: t('domainManagement.apiAccessTitle'),
            children: (
              <div className="scm-section">
                {!canViewApiAccess ? (
                  <Alert type="info" showIcon title={t('domainManagement.apiAccessNoPerm')} />
                ) : showDetailLoading ? (
                  <div className="scm-loading">
                    <Spin size="small" />
                    <span>{t('common.loading')}</span>
                  </div>
                ) : detailError ? (
                  <Alert
                    type="error"
                    showIcon
                    title={t('domainManagement.apiAccessLoadFailed')}
                    description={detailError}
                    action={
                      <Button size="small" onClick={() => setDetailSeq((n) => n + 1)}>
                        {t('common.retry')}
                      </Button>
                    }
                  />
                ) : !api ? (
                  <Typography.Text type="secondary">
                    {t('domainManagement.apiAccessOnlyMcp')}
                  </Typography.Text>
                ) : (
                  <>
                    <h4 className="scm-sub-title">{t('domainManagement.openApiEndpointsTitle')}</h4>
                    <Table<ApiEndpointInfo>
                      className="scm-table"
                      columns={openApiEndpointColumns}
                      dataSource={api.endpoints ?? []}
                      rowKey="key"
                      pagination={false}
                      size="small"
                      tableLayout="fixed"
                    />

                    <div className="scm-sub-head">
                      <h4 className="scm-sub-title">{t('domainManagement.openApiCurlExample')}</h4>
                      <Button
                        size="small"
                        className="scm-copy-btn"
                        icon={<CopyOutlined />}
                        aria-label={t('common.copy')}
                        onClick={() => copyText(curlExample)}
                      >
                        {t('common.copy')}
                      </Button>
                    </div>
                    <pre className="scm-code">{curlExample}</pre>
                  </>
                )}

                {/* 授权计数 + 前往 Key 管理：只依赖 openapi:key:view，与接口信息权限解耦 */}
                <div className="scm-key-summary">
                  {!canViewKeySummary || !canViewApiAccess ? (
                    <Typography.Text type="secondary">
                      {t('domainManagement.apiKeySummaryNoPerm')}
                    </Typography.Text>
                  ) : summaryLoading ? (
                    <span className="scm-loading">
                      <Spin size="small" />
                      <span>{t('common.loading')}</span>
                    </span>
                  ) : summaryError ? (
                    <span className="scm-key-summary-error">
                      <Typography.Text type="danger">{summaryError}</Typography.Text>
                      <Button size="small" onClick={() => setSummarySeq((n) => n + 1)}>
                        {t('common.retry')}
                      </Button>
                    </span>
                  ) : summary ? (
                    <Typography.Text type="secondary">
                      {t('domainManagement.authorizedKeySummary', {
                        open: summary.open_api_key_count,
                        mcp: summary.mcp_key_count,
                        total: summary.total,
                      })}
                    </Typography.Text>
                  ) : null}
                  {canViewKeySummary && (
                    <Typography.Link onClick={() => navigateCrossApp(OPEN_API_KEYS_APP_PATH)}>
                      {t('domainManagement.goToOpenApiKeys')}
                    </Typography.Link>
                  )}
                </div>
              </div>
            ),
          },
          ...(isAdmin
            ? [
                {
                  key: 'mcp',
                  label: t('domainManagement.mcpAccessTitle'),
                  children: <McpKeyTab service={srvConfigTarget} visible={activeTab === 'mcp'} />,
                },
              ]
            : []),
        ]}
      />
    </Modal>
  );
}
