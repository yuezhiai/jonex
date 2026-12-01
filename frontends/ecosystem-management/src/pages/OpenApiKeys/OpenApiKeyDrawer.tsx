import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Drawer, Form, Spin, Steps, message } from 'antd';
import { KeyOutlined } from '@ant-design/icons';
import dayjs from 'dayjs';
import {
  createOpenApiKey,
  updateOpenApiKey,
  type OpenApiKeyCreateResult,
  type OpenApiKeyItem,
} from '@/api/openApiKeys';
import { calcExpiry } from '@/components/KeyEditorDrawer/expiry';
import OpenApiBasicFields, { type OpenApiBasicFormValues } from './OpenApiBasicFields';
import OpenApiGrantFields from './OpenApiGrantFields';
import useOpenApiCatalog from './useOpenApiCatalog';
import {
  fromGrants,
  sanitizeGrant,
  toKbGrants,
  toServiceGrants,
  type KbScopeMode,
  type OpenApiGrantValue,
} from './types';
import './index.css';

interface OpenApiKeyDrawerProps {
  open: boolean;
  mode: 'create' | 'edit';
  record: OpenApiKeyItem | null;
  /**
   * 创建时的归属领域空间（跟随壳应用的全局当前空间，与 MCP Key 抽屉同规则）。
   * 编辑时忽略，沿用记录自身的 space_id。
   */
  spaceId?: string;
  onClose: () => void;
  onSaved: (result?: OpenApiKeyCreateResult) => void;
}

const EMPTY_GRANT: OpenApiGrantValue = {
  selectedServices: {},
  allowedKeys: [],
  writeEnabled: false,
  writeKeys: [],
};

const genClientRequestId = () => {
  try {
    return crypto.randomUUID();
  } catch {
    return `oak-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }
};

/** 开放 API Key 创建/编辑：基础信息 → 授权配置 */
export default function OpenApiKeyDrawer({
  open,
  mode,
  record,
  spaceId,
  onClose,
  onSaved,
}: OpenApiKeyDrawerProps) {
  const { t } = useTranslation();
  const [form] = Form.useForm<OpenApiBasicFormValues>();
  const [step, setStep] = useState(0);
  const [grant, setGrant] = useState<OpenApiGrantValue>(EMPTY_GRANT);
  const [kbScopeMode, setKbScopeMode] = useState<KbScopeMode>('specified');
  const [saving, setSaving] = useState(false);
  const [clientRequestId, setClientRequestId] = useState<string | null>(null);
  const isEdit = mode === 'edit' && !!record;
  // 编辑沿用记录空间；创建使用列表页自动决定的空间
  const effectiveSpaceId = isEdit ? (record?.space_id ?? null) : (spaceId ?? null);
  const catalog = useOpenApiCatalog(effectiveSpaceId);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    if (isEdit && record) {
      form.setFieldsValue({
        name: record.name,
        note: record.note ?? '',
        expiry_type: record.expires_at ? 'custom' : 'forever',
        expiry_custom: record.expires_at ? dayjs(record.expires_at) : undefined,
      });
      setGrant(fromGrants(record.service_permissions, record.kb_grants));
      setKbScopeMode('specified');
      setClientRequestId(null);
    } else {
      form.setFieldsValue({ name: '', note: '', expiry_type: '12m', expiry_custom: undefined });
      setGrant(EMPTY_GRANT);
      setKbScopeMode('specified');
      setClientRequestId(genClientRequestId());
    }
    setStep(0);
  }, [open, isEdit, record, form]);

  const nextStep = async () => {
    try {
      await form.validateFields();
    } catch {
      return;
    }
    const values = form.getFieldsValue();
    if (values.expiry_type === 'custom' && !values.expiry_custom) {
      message.error(t('openApiKeys.expiryRequired'));
      return;
    }
    setStep(1);
  };

  const handleSubmit = async () => {
    const values = form.getFieldsValue();
    const cleanGrant = sanitizeGrant(grant);
    const servicePermissions = toServiceGrants(cleanGrant.selectedServices);
    const kbGrants = toKbGrants(cleanGrant);
    if (servicePermissions.length === 0 && kbGrants.length === 0) {
      message.error(t('openApiKeys.grant.atLeastOne'));
      return;
    }
    if (cleanGrant.writeEnabled && cleanGrant.writeKeys.length === 0) {
      message.error(t('openApiKeys.grant.writeRequired'));
      return;
    }
    const expiresAt = calcExpiry(values.expiry_type || '12m', values.expiry_custom);
    setSaving(true);
    try {
      if (isEdit && record) {
        await updateOpenApiKey(record.id, {
          name: (values.name ?? '').trim(),
          note: (values.note ?? '').trim() || null,
          expires_at: expiresAt,
          service_permissions: servicePermissions,
          kb_grants: kbGrants,
        });
        message.success(t('openApiKeys.updateSuccess'));
        onSaved();
      } else {
        if (!spaceId) {
          message.error(t('openApiKeys.noSpaceSelected'));
          return;
        }
        const result = await createOpenApiKey({
          name: (values.name ?? '').trim(),
          note: (values.note ?? '').trim() || null,
          space_id: spaceId,
          service_permissions: servicePermissions,
          kb_grants: kbGrants,
          expires_at: expiresAt,
          client_request_id: clientRequestId ?? genClientRequestId(),
        });
        onSaved(result);
      }
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Drawer
      className="open-api-key-drawer"
      title={
        <div className="open-api-key-drawer-title">
          <KeyOutlined />
          <div>
            <div className="open-api-key-drawer-title-main">
              {isEdit ? t('openApiKeys.editTitle') : t('openApiKeys.createTitle')}
            </div>
            <div className="open-api-key-drawer-title-sub">
              {isEdit ? t('openApiKeys.editSubtitle') : t('openApiKeys.createSubtitle')}
            </div>
          </div>
        </div>
      }
      placement="right"
      size={720}
      open={open}
      onClose={onClose}
      destroyOnHidden
      footer={
        <div className="open-api-key-drawer-footer">
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          {step === 0 ? (
            <Button type="primary" onClick={nextStep}>
              {t('openApiKeys.nextStep')}
            </Button>
          ) : (
            <span style={{ display: 'inline-flex', gap: 12 }}>
              <Button onClick={() => setStep(0)}>{t('openApiKeys.prevStep')}</Button>
              <Button type="primary" loading={saving} onClick={handleSubmit}>
                {isEdit ? t('common.save') : t('openApiKeys.submitCreate')}
              </Button>
            </span>
          )}
        </div>
      }
    >
      <Steps
        size="small"
        current={step}
        items={[
          { title: t('openApiKeys.stepBasic') },
          { title: t('openApiKeys.stepGrant') },
        ]}
        style={{ marginBottom: 20 }}
      />

      <div style={{ display: step === 0 ? undefined : 'none' }}>
        <Form form={form} layout="vertical">
          <OpenApiBasicFields form={form} />
        </Form>
      </div>

      {step === 1 && (
        <>
          {catalog.loading ? (
            <div style={{ padding: 32, textAlign: 'center' }}>
              <Spin />
            </div>
          ) : catalog.error ? (
            <Alert type="error" showIcon title={catalog.error} style={{ marginBottom: 16 }} />
          ) : (
            <OpenApiGrantFields
              services={catalog.services}
              knowledgeBases={catalog.knowledgeBases}
              value={grant}
              onChange={setGrant}
              kbScopeMode={kbScopeMode}
              onKbScopeModeChange={setKbScopeMode}
              disabled={saving}
            />
          )}
          <div className="open-api-key-hint">
            {t('openApiKeys.grant.serviceSummary', {
              services: Object.keys(grant.selectedServices).length,
              kbs: grant.allowedKeys.length,
            })}
          </div>
        </>
      )}
    </Drawer>
  );
}
