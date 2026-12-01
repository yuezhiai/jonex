import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Drawer, Radio, Spin, Typography, message } from 'antd';
import { SafetyOutlined } from '@ant-design/icons';
import { reviewOpenApiKey, type OpenApiKeyItem } from '@/api/openApiKeys';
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

interface OpenApiKeyReviewDrawerProps {
  open: boolean;
  record: OpenApiKeyItem | null;
  onClose: () => void;
  onSaved: () => void;
}

const EMPTY_GRANT: OpenApiGrantValue = {
  selectedServices: {},
  allowedKeys: [],
  writeEnabled: false,
  writeKeys: [],
};

/** 复核 needs_review Key：保留授权或收窄后重走保存校验 */
export default function OpenApiKeyReviewDrawer({
  open,
  record,
  onClose,
  onSaved,
}: OpenApiKeyReviewDrawerProps) {
  const { t } = useTranslation();
  const [decision, setDecision] = useState<'keep' | 'narrow'>('keep');
  const [grant, setGrant] = useState<OpenApiGrantValue>(EMPTY_GRANT);
  const [kbScopeMode, setKbScopeMode] = useState<KbScopeMode>('specified');
  const [saving, setSaving] = useState(false);
  const catalog = useOpenApiCatalog(record?.space_id ?? null);

  useEffect(() => {
    if (!open || !record) return;
    setDecision('keep');
    setGrant(fromGrants(record.service_permissions, record.kb_grants));
    setKbScopeMode('specified');
  }, [open, record]);

  const handleSubmit = async () => {
    if (!record) return;
    if (decision === 'narrow') {
      const cleanGrant = sanitizeGrant(grant);
      const services = toServiceGrants(cleanGrant.selectedServices);
      const kbs = toKbGrants(cleanGrant);
      if (services.length === 0 && kbs.length === 0) {
        message.error(t('openApiKeys.grant.atLeastOne'));
        return;
      }
      if (cleanGrant.writeEnabled && cleanGrant.writeKeys.length === 0) {
        message.error(t('openApiKeys.grant.writeRequired'));
        return;
      }
      setSaving(true);
      try {
        await reviewOpenApiKey(record.id, {
          decision: 'narrow',
          service_permissions: services,
          kb_grants: kbs,
        });
        message.success(t('openApiKeys.reviewSuccess'));
        onSaved();
      } catch (err: unknown) {
        message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
      } finally {
        setSaving(false);
      }
      return;
    }
    setSaving(true);
    try {
      await reviewOpenApiKey(record.id, { decision: 'keep' });
      message.success(t('openApiKeys.reviewSuccess'));
      onSaved();
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('openApiKeys.operationFailed'));
    } finally {
      setSaving(false);
    }
  };

  if (!record) return null;

  return (
    <Drawer
      className="open-api-key-drawer"
      title={
        <div className="open-api-key-drawer-title">
          <SafetyOutlined />
          <span>{t('openApiKeys.reviewTitle')}</span>
        </div>
      }
      placement="right"
      size={680}
      open={open}
      onClose={onClose}
      destroyOnHidden
      footer={
        <div className="open-api-key-drawer-footer">
          <Button onClick={onClose}>{t('common.cancel')}</Button>
          <Button type="primary" loading={saving} onClick={handleSubmit}>
            {t('openApiKeys.reviewSubmit')}
          </Button>
        </div>
      }
    >
      <Alert
        type="warning"
        showIcon
        title={t('openApiKeys.reviewHint', { name: record.name || record.key_prefix })}
        style={{ marginBottom: 16 }}
      />
      <Typography.Paragraph type="secondary">
        {t('openApiKeys.reviewReason')}
      </Typography.Paragraph>
      <Radio.Group
        value={decision}
        onChange={(event) => setDecision(event.target.value)}
        style={{ marginBottom: 16 }}
      >
        <Radio.Button value="keep">{t('openApiKeys.reviewKeep')}</Radio.Button>
        <Radio.Button value="narrow">{t('openApiKeys.reviewNarrow')}</Radio.Button>
      </Radio.Group>

      {decision === 'narrow' &&
        (catalog.loading ? (
          <div style={{ padding: 24, textAlign: 'center' }}>
            <Spin />
          </div>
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
        ))}
    </Drawer>
  );
}
