import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Alert,
  Button,
  Checkbox,
  DatePicker,
  Descriptions,
  Empty,
  Form,
  Input,
  Modal,
  Radio,
  Space,
  Spin,
  Tag,
  Typography,
  message,
} from 'antd';
import dayjs, { type Dayjs } from 'dayjs';
import {
  createTenantSuperAdminKey,
  getTenantSuperAdminKey,
  requestStepUp,
  resetTenantSuperAdminKey,
  revokeTenantSuperAdminKey,
  toggleTenantSuperAdminKey,
  updateTenantSuperAdminKey,
  type TenantSuperKeyItem,
  type TenantSuperKeyStatus,
} from '@/api/openApiKeys';
import OpenApiKeySuccessModal from './OpenApiKeySuccessModal';
import {
  disabledReasonI18nKey,
  isNoTenantAdminDisabled,
} from './tenantSuperKeyStatus';

const STATUS_COLORS: Record<TenantSuperKeyStatus, string> = {
  active: 'success',
  disabled: 'default',
  expired: 'warning',
  revoked: 'error',
};

type ExpiryMode = '12m' | 'forever' | 'custom';

interface SuperKeyFormValues {
  name?: string;
  note?: string;
  purpose?: string;
  owner?: string;
  expiry: ExpiryMode;
  customExpiry?: Dayjs;
  confirmNeverExpire?: boolean;
}

interface TenantSuperKeyPanelProps {
  /** 仅精确租户管理员可见（持有 tenant:admin 且不持有 platform:admin） */
  visible: boolean;
}

function formatTime(value: string | null | undefined): string {
  return value ? dayjs(value).format('YYYY-MM-DD HH:mm') : '-';
}

function formatExpiry(value: string | null | undefined): string {
  return value ? dayjs(value).format('YYYY-MM-DD HH:mm') : '';
}

/** 租户级超管 API Key 管理：每租户唯一一张，所有领域空间共用同一张。 */
export default function TenantSuperKeyPanel({ visible }: TenantSuperKeyPanelProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm<SuperKeyFormValues>();
  const [keyItem, setKeyItem] = useState<TenantSuperKeyItem | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [modalMode, setModalMode] = useState<'create' | 'edit'>('create');
  const [submitting, setSubmitting] = useState(false);
  const [success, setSuccess] = useState<{
    open: boolean;
    title: string;
    plaintext: string | null;
  }>({ open: false, title: '', plaintext: null });
  const [stepUpOpen, setStepUpOpen] = useState(false);
  const [stepUpPassword, setStepUpPassword] = useState('');
  const [stepUpSubmitting, setStepUpSubmitting] = useState(false);
  const [stepUpError, setStepUpError] = useState<string | null>(null);
  const stepUpTokenRef = useRef<string | null>(null);
  const pendingActionRef = useRef<((token?: string | null) => Promise<void>) | null>(null);

  const expiryMode = Form.useWatch('expiry', form);

  const load = useCallback(async () => {
    if (!visible) return;
    setLoading(true);
    setError(null);
    try {
      const response = await getTenantSuperAdminKey();
      setKeyItem(response.key ?? null);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t('openApiKeys.super.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [visible, t]);

  useEffect(() => {
    if (!visible) return;
    void load();
  }, [visible, load]);

  if (!visible) return null;

  const openCreateModal = () => {
    setModalMode('create');
    form.resetFields();
    form.setFieldsValue({
      expiry: '12m',
      confirmNeverExpire: false,
    });
    setModalOpen(true);
  };

  const openEditModal = () => {
    if (!keyItem) return;
    setModalMode('edit');
    form.resetFields();
    form.setFieldsValue({
      name: keyItem.name || '',
      note: keyItem.note || '',
      purpose: keyItem.purpose || '',
      owner: keyItem.owner || '',
      expiry: keyItem.expires_at ? 'custom' : 'forever',
      customExpiry: keyItem.expires_at ? dayjs(keyItem.expires_at) : undefined,
      confirmNeverExpire: !keyItem.expires_at,
    });
    setModalOpen(true);
  };

  const buildPayload = (values: SuperKeyFormValues) => {
    const payload: Record<string, unknown> = {
      name: values.name?.trim() || undefined,
      note: values.note?.trim() || null,
      purpose: values.purpose?.trim() || undefined,
      owner: values.owner?.trim() || undefined,
    };
    if (values.expiry === 'forever') {
      payload.expires_at = null;
      payload.confirm_never_expire = true;
    } else if (values.expiry === 'custom') {
      payload.expires_at = values.customExpiry!.endOf('day').toISOString();
    } else {
      payload.expires_at = dayjs().add(12, 'month').endOf('day').toISOString();
    }
    return payload;
  };

  const executeWithStepUp = async (
    action: (token?: string | null) => Promise<void>,
  ) => {
    try {
      await action(stepUpTokenRef.current);
    } catch (err: unknown) {
      const details = (err as { errorDetails?: Record<string, unknown> })?.errorDetails;
      if (details?.reason === 'step_up_required') {
        pendingActionRef.current = action;
        setStepUpPassword('');
        setStepUpError(null);
        setStepUpOpen(true);
        return;
      }
      message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
    }
  };

  const submitStepUp = async () => {
    if (!stepUpPassword) {
      setStepUpError(t('openApiKeys.super.stepUpPasswordRequired'));
      return;
    }
    setStepUpSubmitting(true);
    setStepUpError(null);
    try {
      const token = await requestStepUp(stepUpPassword);
      stepUpTokenRef.current = token;
      setStepUpOpen(false);
      const pending = pendingActionRef.current;
      pendingActionRef.current = null;
      if (pending) {
        await executeWithStepUp(pending);
      }
    } catch (err: unknown) {
      setStepUpError(err instanceof Error ? err.message : t('openApiKeys.super.stepUpFailed'));
    } finally {
      setStepUpSubmitting(false);
    }
  };

  const submitForm = async () => {
    let values: SuperKeyFormValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    setSubmitting(true);
    try {
      const payload = buildPayload(values);
      await executeWithStepUp(async (token) => {
        if (modalMode === 'create') {
          const result = await createTenantSuperAdminKey(payload, token);
          setKeyItem(result.key);
          setModalOpen(false);
          setSuccess({
            open: true,
            title: t('openApiKeys.super.createSuccessTitle'),
            plaintext: result.secret,
          });
        } else {
          const updated = await updateTenantSuperAdminKey(payload, token);
          setKeyItem(updated);
          setModalOpen(false);
          message.success(t('openApiKeys.updateSuccess'));
        }
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleReset = () => {
    if (!keyItem) return;
    Modal.confirm({
      title: t('openApiKeys.super.resetTitle'),
      content: t('openApiKeys.super.resetConfirm', {
        name: keyItem.name || keyItem.key_prefix,
      }),
      okText: t('openApiKeys.super.resetBtn'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        await executeWithStepUp(async (token) => {
          const result = await resetTenantSuperAdminKey(false, token);
          setKeyItem(result.key);
          setSuccess({
            open: true,
            title: t('openApiKeys.super.resetSuccessTitle'),
            plaintext: result.secret,
          });
          if (result.retiring_until) {
            message.warning(
              t('openApiKeys.super.retiringHint', {
                time: formatTime(result.retiring_until),
              }),
            );
          }
        });
      },
    });
  };

  const handleToggle = async (enabled: boolean) => {
    if (!keyItem) return;
    await executeWithStepUp(async (token) => {
      const updated = await toggleTenantSuperAdminKey(enabled, token);
      setKeyItem(updated);
      message.success(t('openApiKeys.toggleSuccess'));
    });
  };

  const confirmToggle = (enabled: boolean) => {
    if (!keyItem) return;
    if (enabled) {
      void handleToggle(true);
      return;
    }
    Modal.confirm({
      title: t('openApiKeys.super.disableTitle'),
      content: t('openApiKeys.super.disableConfirm', {
        name: keyItem.name || keyItem.key_prefix,
      }),
      okText: t('openApiKeys.disableBtn'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: () => handleToggle(false),
    });
  };

  const confirmRevoke = () => {
    if (!keyItem) return;
    Modal.confirm({
      title: t('openApiKeys.super.revokeTitle'),
      content: t('openApiKeys.super.revokeConfirm', {
        name: keyItem.name || keyItem.key_prefix,
      }),
      okText: t('openApiKeys.revokeBtn'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        await executeWithStepUp(async (token) => {
          await revokeTenantSuperAdminKey(token);
          setKeyItem(null);
          message.success(t('openApiKeys.revokeSuccess'));
          await load();
        });
      },
    });
  };

  const statusLabel = keyItem
    ? t(`openApiKeys.${keyItem.status === 'active'
      ? 'statusActive'
      : keyItem.status === 'disabled'
        ? 'statusDisabled'
        : keyItem.status === 'expired'
          ? 'statusExpired'
          : 'statusRevoked'}`)
    : '';

  const renderHeaderActions = () => {
    if (!keyItem) {
      return (
        <Button type="primary" onClick={openCreateModal}>
          {t('openApiKeys.super.createBtn')}
        </Button>
      );
    }
    const manageable = keyItem.can_manage !== false;
    return (
      <Space size={8} wrap>
        <Button onClick={openEditModal} disabled={!manageable}>
          {t('openApiKeys.editBtn')}
        </Button>
        <Button onClick={handleReset} disabled={!manageable}>
          {t('openApiKeys.super.resetBtn')}
        </Button>
        {keyItem.status === 'active' ? (
          <Button danger onClick={() => confirmToggle(false)} disabled={!manageable}>
            {t('openApiKeys.disableBtn')}
          </Button>
        ) : keyItem.status === 'disabled' ? (
          <Button onClick={() => confirmToggle(true)} disabled={!manageable}>
            {t('openApiKeys.enableBtn')}
          </Button>
        ) : null}
        {keyItem.status !== 'revoked' ? (
          <Button danger type="text" onClick={confirmRevoke} disabled={!manageable}>
            {t('openApiKeys.revokeBtn')}
          </Button>
        ) : null}
      </Space>
    );
  };

  return (
    <div className="open-api-super-key-panel">
      <div className="open-api-super-key-head">
        <Space size={8}>
          <Typography.Title level={5} style={{ margin: 0 }}>
            {t('openApiKeys.super.title')}
          </Typography.Title>
          <Tag color="purple">{t('openApiKeys.super.tenantScopeTag')}</Tag>
        </Space>
        {renderHeaderActions()}
      </div>
      <Typography.Paragraph type="secondary" className="open-api-super-key-desc">
        {t('openApiKeys.super.description')}
      </Typography.Paragraph>

      {loading ? (
        <div className="open-api-super-key-state">
          <Spin />
        </div>
      ) : error ? (
        <Alert
          type="error"
          showIcon
          title={t('openApiKeys.super.loadFailed')}
          description={error}
          action={
            <Button size="small" onClick={() => void load()}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : !keyItem ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={t('openApiKeys.super.emptyText')}
        >
          <Button type="primary" onClick={openCreateModal}>
            {t('openApiKeys.super.createBtn')}
          </Button>
        </Empty>
      ) : (
        <>
          {keyItem.warnings?.length > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              title={keyItem.warnings.map((item) => item.message).join('；')}
            />
          )}
          {isNoTenantAdminDisabled(keyItem) && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              title={t('openApiKeys.super.disabledNoTenantAdminHint')}
            />
          )}
          <Descriptions size="small" column={{ xs: 1, sm: 2, lg: 3 }}>
            <Descriptions.Item label={t('openApiKeys.colName')}>
              {keyItem.name || t('openApiKeys.unnamed')}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.colPrefix')}>
              <Typography.Text code>{keyItem.key_prefix}••••••••</Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.colStatus')}>
              <Tag color={STATUS_COLORS[keyItem.status] || 'default'}>{statusLabel}</Tag>
            </Descriptions.Item>
            {keyItem.status === 'disabled' && (
              <Descriptions.Item label={t('openApiKeys.super.disabledReasonLabel')}>
                {t(disabledReasonI18nKey(keyItem.disabled_reason))}
              </Descriptions.Item>
            )}
            {keyItem.disabled_at && (
              <Descriptions.Item label={t('openApiKeys.super.disabledAtLabel')}>
                {formatTime(keyItem.disabled_at)}
              </Descriptions.Item>
            )}
            <Descriptions.Item label={t('openApiKeys.colExpiry')}>
              {keyItem.expires_at
                ? formatExpiry(keyItem.expires_at)
                : t('openApiKeys.super.expiryForever')}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.scopeLabel')}>
              {t('openApiKeys.super.scopeValue')}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.colCreatedAt')}>
              {formatTime(keyItem.created_at)}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.ownerLabel')}>
              {keyItem.owner || '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.purposeLabel')}>
              {keyItem.purpose || '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.lastUsedLabel')}>
              {formatTime(keyItem.last_used_at)}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.secretVersionLabel')}>
              {`V${keyItem.secret_version}.0`}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.retiringUntilLabel')}>
              {formatTime(keyItem.retiring_until)}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.super.createdByLabel')}>
              {keyItem.created_by || '-'}
            </Descriptions.Item>
            {keyItem.note ? (
              <Descriptions.Item label={t('openApiKeys.noteLabel')} span={3}>
                {keyItem.note}
              </Descriptions.Item>
            ) : null}
          </Descriptions>
        </>
      )}

      <Modal
        open={modalOpen}
        title={
          modalMode === 'create'
            ? t('openApiKeys.super.createBtn')
            : t('openApiKeys.super.editTitle')
        }
        width={560}
        onCancel={() => setModalOpen(false)}
        onOk={() => void submitForm()}
        okText={
          modalMode === 'create' ? t('openApiKeys.submitCreate') : t('openApiKeys.confirmOk')
        }
        cancelText={t('common.cancel')}
        confirmLoading={submitting}
        destroyOnHidden
      >
        <Form form={form} layout="vertical" preserve={false}>
          <Form.Item label={t('openApiKeys.nameLabel')} name="name">
            <Input
              maxLength={255}
              placeholder={t('openApiKeys.super.namePlaceholder')}
              allowClear
            />
          </Form.Item>
          <Form.Item label={t('openApiKeys.noteLabel')} name="note">
            <Input.TextArea
              rows={2}
              maxLength={512}
              showCount
              placeholder={t('openApiKeys.notePlaceholder')}
            />
          </Form.Item>
          <Form.Item label={t('openApiKeys.expiryLabel')} name="expiry">
            <Radio.Group>
              <Radio value="12m">{t('openApiKeys.super.expiryDefault')}</Radio>
              <Radio value="forever">{t('openApiKeys.super.expiryForever')}</Radio>
              <Radio value="custom">{t('openApiKeys.expiryCustom')}</Radio>
            </Radio.Group>
          </Form.Item>
          {expiryMode === 'custom' && (
            <Form.Item
              label={t('openApiKeys.super.expiryDateLabel')}
              name="customExpiry"
              rules={[{ required: true, message: t('openApiKeys.expiryRequired') }]}
            >
              <DatePicker
                style={{ width: '100%' }}
                disabledDate={(current) => !!current && current.endOf('day').isBefore(dayjs())}
              />
            </Form.Item>
          )}
          {expiryMode === 'forever' && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              title={t('openApiKeys.super.foreverWarning')}
            />
          )}
          <Form.Item
            label={t('openApiKeys.super.purposeLabel')}
            name="purpose"
            rules={[
              {
                required: expiryMode === 'forever',
                message: t('openApiKeys.super.purposeRequired'),
              },
            ]}
          >
            <Input maxLength={255} placeholder={t('openApiKeys.super.purposePlaceholder')} />
          </Form.Item>
          <Form.Item
            label={t('openApiKeys.super.ownerLabel')}
            name="owner"
            rules={[
              {
                required: expiryMode === 'forever',
                message: t('openApiKeys.super.ownerRequired'),
              },
            ]}
          >
            <Input maxLength={128} placeholder={t('openApiKeys.super.ownerPlaceholder')} />
          </Form.Item>
          {expiryMode === 'forever' && (
            <Form.Item
              name="confirmNeverExpire"
              valuePropName="checked"
              rules={[
                {
                  validator: (_, checked) =>
                    checked
                      ? Promise.resolve()
                      : Promise.reject(new Error(t('openApiKeys.super.foreverConfirmRequired'))),
                },
              ]}
            >
              <Checkbox>{t('openApiKeys.super.foreverConfirm')}</Checkbox>
            </Form.Item>
          )}
        </Form>
      </Modal>

      <Modal
        open={stepUpOpen}
        title={t('openApiKeys.super.stepUpTitle')}
        width={420}
        onCancel={() => {
          pendingActionRef.current = null;
          setStepUpOpen(false);
        }}
        onOk={() => void submitStepUp()}
        okText={t('openApiKeys.super.stepUpConfirm')}
        cancelText={t('common.cancel')}
        confirmLoading={stepUpSubmitting}
        destroyOnHidden
      >
        <Typography.Paragraph type="secondary">
          {t('openApiKeys.super.stepUpHint')}
        </Typography.Paragraph>
        {stepUpError && (
          <Alert type="error" showIcon title={stepUpError} style={{ marginBottom: 12 }} />
        )}
        <Input.Password
          autoFocus
          value={stepUpPassword}
          onChange={(event) => setStepUpPassword(event.target.value)}
          onPressEnter={() => void submitStepUp()}
          placeholder={t('openApiKeys.super.stepUpPasswordPlaceholder')}
          autoComplete="current-password"
        />
      </Modal>

      <OpenApiKeySuccessModal
        open={success.open}
        title={success.title}
        plaintext={success.plaintext}
        idempotent={false}
        onClose={() => setSuccess({ open: false, title: '', plaintext: null })}
      />
    </div>
  );
}
