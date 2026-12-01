import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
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
import { EllipsisOutlined, PlusOutlined, SafetyOutlined } from '@ant-design/icons';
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
import { listSpaces } from '@/api/spaces';
import OpenApiKeyDrawer from './OpenApiKeyDrawer';
import OpenApiKeyDetailDrawer from './OpenApiKeyDetailDrawer';
import OpenApiKeyReviewDrawer from './OpenApiKeyReviewDrawer';
import OpenApiKeySuccessModal from './OpenApiKeySuccessModal';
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
  space_id?: string;
};

type DrawerState = {
  open: boolean;
  mode: 'create' | 'edit';
  record: OpenApiKeyItem | null;
  /** 创建时的归属领域空间（自动决定，不在抽屉里展示） */
  spaceId?: string;
};

const CLOSED_DRAWER: DrawerState = { open: false, mode: 'create', record: null };

export default function OpenApiKeys() {
  const { t } = useTranslation();
  const { permissions } = usePermission();
  const tableRef = useRef<CommonTableRef>(null);
  const canView = permissions.includes('openapi:key:view');
  const canManage = permissions.includes('openapi:key:manage');
  const canGrant = permissions.includes('openapi:key:grant');

  const [quota, setQuota] = useState<OpenApiKeyQuota | null>(null);
  /** 领域空间筛选选项与 id→名称映射（本地筛选，接口来源 /knowledge-base/spaces） */
  const [spaceOptions, setSpaceOptions] = useState<{ label: string; value: string }[]>([]);
  const [spaceNameById, setSpaceNameById] = useState<Record<string, string>>({});
  /** CommonTable 把 fetch 存在 ref 里、闭包不随重渲染更新，滤镜里只能读 ref */
  const spaceNameRef = useRef<Record<string, string>>({});
  const [totalCount, setTotalCount] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [drawer, setDrawer] = useState<DrawerState>(CLOSED_DRAWER);
  const [detail, setDetail] = useState<OpenApiKeyItem | null>(null);
  const [review, setReview] = useState<OpenApiKeyItem | null>(null);
  const [success, setSuccess] = useState<{
    open: boolean;
    title: string;
    plaintext: string | null;
    idempotent: boolean;
  }>({ open: false, title: '', plaintext: null, idempotent: false });

  const refresh = () => tableRef.current?.refresh();

  /** 空间下拉选项：失败静默，仅剩「全部空间」 */
  useEffect(() => {
    listSpaces()
      .then((list) => {
        const nameById = Object.fromEntries(list.map((s) => [s.id, s.name ?? s.id]));
        spaceNameRef.current = nameById;
        setSpaceNameById(nameById);
        setSpaceOptions(list.map((s) => ({ label: s.name ?? s.id, value: s.id })));
      })
      .catch(() => {
        spaceNameRef.current = {};
        setSpaceOptions([]);
        setSpaceNameById({});
      });
  }, []);

  const fetchRows = useCallback(
    async ({ keyword, status, space_id }: TableQueryParams<OpenApiKeyFilters>) => {
      if (!canView) return { list: [], total: 0 };
      const query = (keyword ?? '').trim().toLowerCase();
      try {
        const response = await listOpenApiKeys();
        const all = response.items || [];
        setQuota(response.quota ?? null);
        setTotalCount(all.length);
        setError(null);
        // 空间收敛由后端按身份完成；这里只做本地「领域空间」筛选（接口无空间参数）
        const rows = all.filter((key) => {
          const spaceName = key.space_id ? (spaceNameRef.current[key.space_id] ?? '') : '';
          if (
            query &&
            !`${key.name} ${key.key_prefix} ${spaceName}`.toLowerCase().includes(query)
          ) {
            return false;
          }
          if (status && key.status !== status) return false;
          if (space_id && key.space_id !== space_id) return false;
          return true;
        });
        return { list: rows, total: rows.length };
      } catch (err: unknown) {
        setError(err instanceof Error ? err.message : t('openApiKeys.loadFailed'));
        throw err;
      }
    },
    [canView, t],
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
      {
        key: 'space_id',
        label: t('openApiKeys.colSpace'),
        type: 'select',
        placeholder: t('openApiKeys.allSpaces'),
        options: spaceOptions,
      },
    ],
    [t, spaceOptions],
  );

  const quotaReached = !!quota && quota.limit > 0 && quota.used >= quota.limit;

  /** 创建态跟随全局空间切换（与 MCP Key 抽屉同一规则），编辑态不跟随 */
  useEffect(() => {
    return onSpaceChanged((spaceId) => {
      setDrawer((prev) =>
        prev.open && prev.mode === 'create' ? { ...prev, spaceId: spaceId ?? undefined } : prev,
      );
    });
  }, []);

  /** 创建 Key 归属全局当前空间（壳应用空间切换器），空间隔离由后端按身份收敛 */
  const openCreateDrawer = () => {
    const spaceId = readPersistedSpaceId();
    if (!spaceId) {
      message.warning(t('openApiKeys.noSpaceSelected'));
      return;
    }
    setDrawer({ open: true, mode: 'create', record: null, spaceId });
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

  const handleSaved = (result?: OpenApiKeyCreateResult) => {
    setDrawer(CLOSED_DRAWER);
    refresh();
    if (result) {
      setSuccess({
        open: true,
        title: t('openApiKeys.createSuccessTitle'),
        plaintext: result.plaintext,
        idempotent: result.idempotent,
      });
    }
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
        onClick: () => setDrawer({ open: true, mode: 'edit', record }),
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
        <Button type="link" size="small" onClick={() => setDetail(record)}>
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
      render: (value: string) => value || t('openApiKeys.unnamed'),
    },
    {
      title: t('openApiKeys.colPrefix'),
      dataIndex: 'key_prefix',
      key: 'key_prefix',
      render: (value: string) => <Typography.Text code>{value}••••••••</Typography.Text>,
    },
    {
      title: t('openApiKeys.colSpace'),
      dataIndex: 'space_id',
      key: 'space_id',
      // 后端 Key 只带 space_id；名称取空间列表映射，空间已删/不可见时回落 id
      render: (value: string | null) =>
        value ? (spaceNameById[value] ?? value) : '-',
    },
    {
      title: t('openApiKeys.colScope'),
      key: 'scope',
      render: (_: unknown, record) =>
        `${t('openApiKeys.scopeServices', { count: record.service_permissions.length })} / ${t(
          'openApiKeys.scopeKbs',
          { count: record.kb_grants.length },
        )}`,
    },
    {
      title: t('openApiKeys.colExpiry'),
      dataIndex: 'expires_at',
      key: 'expires_at',
      render: (value: string | null) =>
        value ? value.slice(0, 10) : t('openApiKeys.expiryForever'),
    },
    {
      title: t('openApiKeys.colStatus'),
      key: 'status',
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
      render: (value: string | null) => (value ? value.slice(0, 10) : '-'),
    },
    {
      title: t('openApiKeys.colActions'),
      key: 'actions',
      width: 120,
      render: (_: unknown, record) => renderActions(record),
    },
  ];

  if (!canView) {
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
        {error ? (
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
            actions={{ refresh: false, reset: false }}
            emptyText={
              totalCount === 0 ? (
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
                {quota && (
                  <Typography.Text type="secondary">
                    {quota.limit > 0
                      ? t('openApiKeys.quotaUsed', { used: quota.used, limit: quota.limit })
                      : t('openApiKeys.quotaUnlimited')}
                  </Typography.Text>
                )}
                <Tooltip title={quotaReached ? t('openApiKeys.quotaReached') : undefined}>
                  <PermButton
                    type="primary"
                    icon={<PlusOutlined />}
                    permissions={permissions}
                    requiredPerm="openapi:key:manage"
                    disabled={!canGrant || quotaReached}
                    onClick={openCreateDrawer}
                  >
                    {t('openApiKeys.createBtn')}
                  </PermButton>
                </Tooltip>
              </Space>
            }
          />
        )}
      </PageContent>

      <OpenApiKeyDrawer
        open={drawer.open}
        mode={drawer.mode}
        record={drawer.record}
        spaceId={drawer.spaceId}
        onClose={() => setDrawer(CLOSED_DRAWER)}
        onSaved={handleSaved}
      />
      <OpenApiKeyDetailDrawer open={!!detail} record={detail} onClose={() => setDetail(null)} />
      <OpenApiKeyReviewDrawer
        open={!!review}
        record={review}
        onClose={() => setReview(null)}
        onSaved={() => {
          setReview(null);
          refresh();
        }}
      />
      <OpenApiKeySuccessModal
        open={success.open}
        title={success.title}
        plaintext={success.plaintext}
        idempotent={success.idempotent}
        onClose={() => setSuccess({ open: false, title: '', plaintext: null, idempotent: false })}
      />
    </>
  );
}
