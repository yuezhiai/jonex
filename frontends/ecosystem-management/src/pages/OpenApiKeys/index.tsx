import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Button,
  Dropdown,
  Empty,
  Modal,
  Result,
  Space,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import type { MenuProps, TableProps } from 'antd';
import {
  EllipsisOutlined,
  FileTextOutlined,
  PlusOutlined,
  SafetyOutlined,
} from '@ant-design/icons';
import {
  CommonTable,
  PageContent,
  PageHeader,
  PermButton,
  usePermission,
} from '@jonex/shared-lib';
import type { CommonTableRef, FilterConfig, TableQueryParams } from '@jonex/shared-lib';
import { onSpaceChanged, readPersistedSpaceId } from '@jonex/shell-sdk';
import {
  listOpenApiKeys,
  recreateOpenApiKey,
  revokeOpenApiKey,
  toggleOpenApiKey,
  type OpenApiKeyCreateResult,
  type OpenApiKeyItem,
  type OpenApiKeyQuota,
  type OpenApiKeyStatus,
} from '@/api/openApiKeys';
import OpenApiKeyReviewDrawer from './OpenApiKeyReviewDrawer';
import OpenApiKeySuccessModal from './OpenApiKeySuccessModal';
import QuickCreateModal from './QuickCreateModal';
import TenantSuperKeyPanel from './TenantSuperKeyPanel';
import type { OpenApiKeyBasicDraft } from './types';
import { findQuotaBlock } from './quotaGuard';
import './index.css';

const STATUS_META: Record<OpenApiKeyStatus, { color: string; label: string }> = {
  active: { color: 'success', label: 'statusActive' },
  disabled: { color: 'default', label: 'statusDisabled' },
  expired: { color: 'warning', label: 'statusExpired' },
  revoked: { color: 'error', label: 'statusRevoked' },
};

type OpenApiKeyFilters = {
  keyword?: string;
  status?: string;
};

/** 服务授权按服务去重计数：统计 service 资源节点 */
const countDistinctServices = (key: OpenApiKeyItem) =>
  new Set(
    (key.resource_permissions ?? [])
      .map((item) => item.service_id)
      .filter((id): id is string => !!id),
  ).size;

/** 知识库授权按库去重计数：统计 knowledge_base 资源节点（含未关联知识库） */
const countDistinctKbs = (key: OpenApiKeyItem) =>
  new Set(
    (key.resource_permissions ?? [])
      .map((item) => item.knowledge_base_id)
      .filter((id): id is string => !!id),
  ).size;

export default function OpenApiKeys() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { permissions } = usePermission();
  const tableRef = useRef<CommonTableRef>(null);
  const canView = permissions.includes('openapi:key:view');
  const canManage = permissions.includes('openapi:key:manage');
  const canGrant = permissions.includes('openapi:key:grant');
  /** 超管 Key 仅本租户精确 tenant:admin 可见（不含 platform:admin） */
  const isExactTenantAdmin =
    permissions.includes('tenant:admin') && !permissions.includes('platform:admin');

  /** 当前领域空间：唯一来源是 Shell 顶部全局空间（列表随空间隔离） */
  const [spaceId, setSpaceId] = useState<string | null>(() => readPersistedSpaceId());
  const [quota, setQuota] = useState<OpenApiKeyQuota | null>(null);
  /** 点击创建时的实时配额校验中（防止重复点击） */
  const [checkingQuota, setCheckingQuota] = useState(false);
  const [quickOpen, setQuickOpen] = useState(false);
  const [totalCount, setTotalCount] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [review, setReview] = useState<OpenApiKeyItem | null>(null);
  const [success, setSuccess] = useState<{
    open: boolean;
    title: string;
    plaintext: string | null;
    idempotent: boolean;
  }>({ open: false, title: '', plaintext: null, idempotent: false });

  const refresh = () => tableRef.current?.refresh();

  const fetchRows = useCallback(
    async ({ keyword, status }: TableQueryParams<OpenApiKeyFilters>) => {
      if (!canView) return { list: [], total: 0 };
      // 未选空间不发请求：列表按当前空间强制隔离，避免闪现其他空间的 Key
      if (!spaceId) {
        setTotalCount(0);
        setError(null);
        return { list: [], total: 0 };
      }
      const query = (keyword ?? '').trim().toLowerCase();
      try {
        // space_id 只做交集收敛：后端再按调用方可见空间收一次，无法借此扩大范围
        const response = await listOpenApiKeys({ space_id: spaceId });
        const all = response.items || [];
        setQuota(response.quota ?? null);
        setTotalCount(all.length);
        setError(null);
        const rows = all.filter((key) => {
          if (query && !`${key.name} ${key.key_prefix}`.toLowerCase().includes(query)) {
            return false;
          }
          if (status && key.status !== status) return false;
          return true;
        });
        return { list: rows, total: rows.length };
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : t('openApiKeys.loadFailed'));
        throw err;
      }
    },
    [canView, spaceId, t],
  );

  const filters = useMemo<FilterConfig[]>(
    () => [
      {
        key: 'keyword',
        label: t('common.keyword'),
        type: 'input',
        placeholder: t('openApiKeys.searchPlaceholder'),
      },
      {
        key: 'status',
        label: t('openApiKeys.colStatus'),
        type: 'select',
        placeholder: t('openApiKeys.statusAll'),
        options: [
          { value: 'active', label: t('openApiKeys.statusActive') },
          { value: 'disabled', label: t('openApiKeys.statusDisabled') },
          { value: 'expired', label: t('openApiKeys.statusExpired') },
          { value: 'revoked', label: t('openApiKeys.statusRevoked') },
        ],
      },
    ],
    [t],
  );

  const quotaReached = !!quota && quota.limit > 0 && quota.used >= quota.limit;

  /** 跟随 Shell 顶部全局空间切换：列表按新空间重取 */
  useEffect(() => {
    return onSpaceChanged((next) => {
      setQuickOpen(false);
      setSpaceId(next ?? null);
    });
  }, []);

  // 空间切换后重取：spaceId 不在 CommonTable 的观测范围内，需页面显式 refresh。
  // 首次挂载跳过 —— CommonTable 自己会取一次。
  const spaceEffectMounted = useRef(false);
  useEffect(() => {
    if (!spaceEffectMounted.current) {
      spaceEffectMounted.current = true;
      return;
    }
    // 错误态下 CommonTable 已卸载（ref 为 null）：清掉 error 让它重挂载并自动取数
    setError(null);
    setTotalCount(null);
    tableRef.current?.refresh({ resetPage: true });
  }, [spaceId]);

  /**
   * 创建入口：归属全局当前空间（壳应用空间切换器），空间隔离由后端按身份收敛。
   * 点击时先实时校验租户与领域空间两级配额，任一超限则提示并阻止进入编辑页；
   * 后端创建接口仍会兜底校验，这里只是把失败提前到点击瞬间。
   */
  const openCreatePage = async () => {
    if (!spaceId) {
      message.warning(t('openApiKeys.noSpaceSelected'));
      return;
    }
    setCheckingQuota(true);
    try {
      const block = await findQuotaBlock(spaceId);
      if (block) {
        message.warning(
          block.scope === 'tenant'
            ? t('openApiKeys.quotaTenantReached', { used: block.used, limit: block.limit })
            : t('openApiKeys.quotaSpaceReached', { used: block.used, limit: block.limit }),
        );
        return;
      }
      setQuickOpen(true);
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
    } finally {
      setCheckingQuota(false);
    }
  };

  const handleQuickCreated = (result: OpenApiKeyCreateResult) => {
    setQuickOpen(false);
    setSuccess({
      open: true,
      title: t('openApiKeys.createSuccessTitle'),
      plaintext: result.plaintext,
      idempotent: result.idempotent,
    });
  };

  const handleFineGrant = (draft: OpenApiKeyBasicDraft) => {
    setQuickOpen(false);
    navigate('/open-api-keys/new', { state: { basicInfo: draft } });
  };

  const handleToggle = async (record: OpenApiKeyItem) => {
    try {
      await toggleOpenApiKey(record.id);
      message.success(t('openApiKeys.toggleSuccess'));
      refresh();
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
    }
  };

  const confirmDisable = (record: OpenApiKeyItem) => {
    Modal.confirm({
      title: t('openApiKeys.disableTitle'),
      content: t('openApiKeys.disableConfirm', { name: record.name || record.key_prefix }),
      okText: t('openApiKeys.disableBtn'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: () => handleToggle(record),
    });
  };

  const confirmRevoke = (record: OpenApiKeyItem) => {
    Modal.confirm({
      title: t('openApiKeys.revokeTitle'),
      content: t('openApiKeys.revokeConfirm', { name: record.name || record.key_prefix }),
      okText: t('openApiKeys.revokeBtn'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await revokeOpenApiKey(record.id);
          message.success(t('openApiKeys.revokeSuccess'));
          refresh();
        } catch (err: unknown) {
          message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
        }
      },
    });
  };

  const confirmRecreate = (record: OpenApiKeyItem) => {
    Modal.confirm({
      title: t('openApiKeys.recreateTitle'),
      content: t('openApiKeys.recreateConfirm', { name: record.name || record.key_prefix }),
      okText: t('openApiKeys.recreateBtn'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        try {
          const result = await recreateOpenApiKey(record.id);
          refresh();
          setSuccess({
            open: true,
            title: t('openApiKeys.recreateSuccessTitle'),
            plaintext: result.plaintext,
            idempotent: result.idempotent,
          });
        } catch (err: unknown) {
          message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
        }
      },
    });
  };

  const renderActions = (record: OpenApiKeyItem) => {
    const manageable = record.can_manage !== false;
    const items: MenuProps['items'] = [];
    if (record.status === 'expired' && manageable) {
      items.push({
        key: 'recreate',
        label: t('openApiKeys.recreateBtn'),
        onClick: () => confirmRecreate(record),
      });
    }
    if (
      record.review_status === 'needs_review' &&
      record.status !== 'revoked' &&
      canManage &&
      canGrant
    ) {
      items.push({
        key: 'review',
        label: t('openApiKeys.reviewAction'),
        icon: <SafetyOutlined />,
        onClick: () => setReview(record),
      });
    }
    // 过期 Key 只能重新生成：编辑有效期会被后端 409 拒绝
    if (
      (record.status === 'active' || record.status === 'disabled') &&
      manageable &&
      canManage &&
      canGrant
    ) {
      items.push({
        key: 'edit',
        label: t('openApiKeys.editBtn'),
        onClick: () => navigate(`/open-api-keys/${record.id}/edit`),
      });
    }
    if (record.status === 'active' && manageable && canManage) {
      items.push({
        key: 'disable',
        label: t('openApiKeys.disableBtn'),
        onClick: () => confirmDisable(record),
      });
    }
    if (record.status === 'disabled' && manageable && canManage) {
      items.push({
        key: 'enable',
        label: t('openApiKeys.enableBtn'),
        onClick: () => handleToggle(record),
      });
    }
    if (
      (record.status === 'active' || record.status === 'disabled') &&
      manageable &&
      canManage
    ) {
      items.push({
        key: 'revoke',
        label: t('openApiKeys.revokeBtn'),
        danger: true,
        onClick: () => confirmRevoke(record),
      });
    }
    return (
      <Space size={4}>
        <Button
          type="link"
          size="small"
          onClick={() => navigate(`/open-api-keys/${record.id}`)}
        >
          {t('openApiKeys.viewBtn')}
        </Button>
        {items.length > 0 && (
          <Dropdown menu={{ items }} trigger={['click']} placement="bottomRight">
            <Button type="text" size="small" icon={<EllipsisOutlined />} />
          </Dropdown>
        )}
      </Space>
    );
  };

  const columns: TableProps<OpenApiKeyItem>['columns'] = [
    {
      title: t('openApiKeys.colName'),
      dataIndex: 'name',
      key: 'name',
      width: 220,
      // 名称较长时截断，避免把后面的列挤变形；完整名称用 antd Tooltip 展示
      ellipsis: { showTitle: false },
      render: (value: string) => {
        const text = value || t('openApiKeys.unnamed');
        return (
          <Tooltip title={text} placement="topLeft">
            <span>{text}</span>
          </Tooltip>
        );
      },
    },
    {
      title: t('openApiKeys.colPrefix'),
      dataIndex: 'key_prefix',
      key: 'key_prefix',
      width: 150,
      render: (value: string) => <Typography.Text code>{value}••••••••</Typography.Text>,
    },
    {
      title: t('openApiKeys.colScope'),
      key: 'scope',
      width: 170,
      ellipsis: true,
      render: (_: unknown, record) =>
        `${t('openApiKeys.scopeServices', { count: countDistinctServices(record) })} / ${t(
          'openApiKeys.scopeKbs',
          { count: countDistinctKbs(record) },
        )}`,
    },
    {
      title: t('openApiKeys.colPermissions'),
      key: 'permissions',
      width: 150,
      render: (_: unknown, record) => (
        <Space size={4} wrap>
          <span>{t('openApiKeys.permissions.count', { count: record.permissions?.length ?? 0 })}</span>
          {record.permissions_initialized === false && (
            <Tag color="warning">{t('openApiKeys.permissions.compatTag')}</Tag>
          )}
        </Space>
      ),
    },
    {
      title: t('openApiKeys.colExpiry'),
      dataIndex: 'expires_at',
      key: 'expires_at',
      width: 110,
      render: (value: string | null) =>
        value ? value.slice(0, 10) : t('openApiKeys.expiryForever'),
    },
    {
      title: t('openApiKeys.colStatus'),
      key: 'status',
      width: 150,
      render: (_: unknown, record) => {
        const meta = STATUS_META[record.status];
        return (
          <Space size={4} wrap>
            <Tag color={meta.color}>{t(`openApiKeys.${meta.label}`)}</Tag>
            {record.review_status === 'needs_review' && (
              <Tag color="warning">{t('openApiKeys.reviewNeeds')}</Tag>
            )}
          </Space>
        );
      },
    },
    {
      title: t('openApiKeys.colCreatedAt'),
      dataIndex: 'created_at',
      key: 'created_at',
      width: 110,
      render: (value: string | null) => (value ? value.slice(0, 10) : '-'),
    },
    {
      title: t('openApiKeys.colActions'),
      key: 'actions',
      width: 120,
      render: (_: unknown, record) => renderActions(record),
    },
  ];

  if (!canView && !isExactTenantAdmin) {
    return (
      <>
        <PageHeader title={t('openApiKeys.pageTitle')} />
        <PageContent>
          <Result status="403" title={t('openApiKeys.forbidden')} />
        </PageContent>
      </>
    );
  }

  return (
    <>
      <PageHeader title={t('openApiKeys.pageTitle')} />
      <PageContent>
        <TenantSuperKeyPanel visible={isExactTenantAdmin} />
        {!canView ? (
          <Result status="403" title={t('openApiKeys.forbidden')} />
        ) : error ? (
          <Result
            status="error"
            title={t('openApiKeys.loadFailed')}
            subTitle={error}
            extra={
              <Button type="primary" onClick={() => setError(null)}>
                {t('common.retry')}
              </Button>
            }
          />
        ) : (
          <CommonTable<OpenApiKeyItem, OpenApiKeyFilters>
            ref={tableRef}
            rowKey="id"
            filters={filters}
            columns={columns}
            fetch={fetchRows}
            pagination={false}
            // 名称列固定宽度并省略；整表给定横向基准宽度，窄屏时横向滚动而不是挤压列
            scroll={{ x: 1170 }}
            // 保留内置刷新；重置按钮由页面筛选区自己处理
            actions={{ reset: false }}
            emptyText={
              !spaceId ? (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={t('openApiKeys.noSpaceSelected')}
                />
              ) : totalCount === 0 ? (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={t('openApiKeys.emptyText')}
                />
              ) : (
                <Empty
                  image={Empty.PRESENTED_IMAGE_SIMPLE}
                  description={t('openApiKeys.emptyFilteredText')}
                />
              )
            }
            toolbar={
              <Space size={12}>
                <Button
                  icon={<FileTextOutlined />}
                  onClick={() => navigate('/open-api-keys/api-docs')}
                >
                  {t('openApiKeys.apiDocLink')}
                </Button>
                <Tooltip title={quotaReached ? t('openApiKeys.quotaReached') : undefined}>
                  <PermButton
                    type="primary"
                    icon={<PlusOutlined />}
                    permissions={permissions}
                    requiredPerm="openapi:key:manage"
                    loading={checkingQuota}
                    disabled={!canGrant}
                    onClick={openCreatePage}
                  >
                    {t('openApiKeys.createBtn')}
                  </PermButton>
                </Tooltip>
              </Space>
            }
          />
        )}
      </PageContent>

      <OpenApiKeyReviewDrawer
        open={!!review}
        record={review}
        onClose={() => setReview(null)}
        onSaved={() => {
          setReview(null);
          refresh();
        }}
      />
      <QuickCreateModal
        open={quickOpen}
        spaceId={spaceId}
        onClose={() => setQuickOpen(false)}
        onCreated={handleQuickCreated}
        onFineGrant={handleFineGrant}
      />
      <OpenApiKeySuccessModal
        open={success.open}
        title={success.title}
        plaintext={success.plaintext}
        idempotent={success.idempotent}
        onClose={() => {
          setSuccess({ open: false, title: '', plaintext: null, idempotent: false });
          refresh();
        }}
      />
    </>
  );
}
