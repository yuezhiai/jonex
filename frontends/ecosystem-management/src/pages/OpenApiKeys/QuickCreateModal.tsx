import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Checkbox, Form, Modal, Space, Spin, Typography, message } from 'antd';
import { createOpenApiKey, type OpenApiKeyCreateResult } from '@/api/openApiKeys';
import { calcExpiry } from '@/components/KeyEditorDrawer/expiry';
import BasicInfoCard, { type EditorBasicValues } from './editor/BasicInfoCard';
import {
  buildPermissionMetaMap,
  buildFullGrantDraft,
  collectAddedRiskPermissions,
  resourceDraftSummary,
  serializeResourcePermissions,
  unboundKbIdsOfServices,
} from './resourcePermissions';
import { buildPermissionNameMap, grantablePermissionCodes } from './permissionUtils';
import { genClientRequestId } from './clientRequestId';
import { findQuotaBlock } from './quotaGuard';
import { translateOpenApiError } from './openApiError';
import useOpenApiCatalog from './useOpenApiCatalog';
import useExistingOpenApiKeys from './useExistingOpenApiKeys';
import useOpenApiPermissionCatalog from './useOpenApiPermissionCatalog';
import type { OpenApiKeyBasicDraft } from './types';
import './editor/editor.css';

interface QuickCreateModalProps {
  open: boolean;
  spaceId: string | null;
  onClose: () => void;
  onCreated: (result: OpenApiKeyCreateResult) => void;
  /** 点击「精细化授权」时带入整页的基础信息草稿 */
  onFineGrant: (draft: OpenApiKeyBasicDraft) => void;
}

const DEFAULT_BASIC: EditorBasicValues = {
  name: '',
  note: '',
  expiry_type: '12m',
  expiry_custom: undefined,
};

/**
 * 快速创建 API Key 弹窗（默认全量授权）。
 *
 * 默认授予当前目录中全部可授予接口权限与当前空间全部可选服务及其关联知识库；
 * 精细调整走整页编辑器。全量授权涉及高风险/写入权限时，必须先勾选知情确认，
 * 提交时携带 confirm_high_risk / confirm_write（后端强制校验）。
 */
export default function QuickCreateModal({
  open,
  spaceId,
  onClose,
  onCreated,
  onFineGrant,
}: QuickCreateModalProps) {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage || i18n.language;
  const [form] = Form.useForm<EditorBasicValues>();
  const [ack, setAck] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [clientRequestId, setClientRequestId] = useState(genClientRequestId);

  const catalog = useOpenApiCatalog(open ? spaceId : null, locale, { includeAllKbs: true });
  const permissionCatalog = useOpenApiPermissionCatalog(open, locale);
  const existingKeys = useExistingOpenApiKeys(open ? spaceId : null, open);

  useEffect(() => {
    if (!open) return;
    form.resetFields();
    form.setFieldsValue({ ...DEFAULT_BASIC });
    setAck(false);
    setSubmitError(null);
    setSubmitting(false);
    setClientRequestId(genClientRequestId());
  }, [open, form]);

  const permissionMetaMap = useMemo(
    () => buildPermissionMetaMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const permissionNameMap = useMemo(
    () => buildPermissionNameMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const allPermissions = useMemo(
    () => grantablePermissionCodes(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const selectableServices = useMemo(
    () => catalog.services.filter((service) => service.selectable),
    [catalog.services],
  );
  const unboundKbIds = useMemo(
    () => unboundKbIdsOfServices(catalog.services, catalog.knowledgeBases),
    [catalog.services, catalog.knowledgeBases],
  );
  const fullDraft = useMemo(
    () =>
      buildFullGrantDraft(
        selectableServices,
        allPermissions,
        permissionMetaMap,
        unboundKbIds,
      ),
    [selectableServices, allPermissions, permissionMetaMap, unboundKbIds],
  );
  const summary = useMemo(() => resourceDraftSummary(fullDraft), [fullDraft]);
  const serialized = useMemo(
    () => serializeResourcePermissions(fullDraft, permissionMetaMap),
    [fullDraft, permissionMetaMap],
  );
  const risk = useMemo(
    () => collectAddedRiskPermissions(fullDraft, null, permissionMetaMap, allPermissions),
    [allPermissions, fullDraft, permissionMetaMap],
  );

  const catalogLoading = catalog.loading || permissionCatalog.loading;
  const catalogFailed = !!catalog.error || !!permissionCatalog.error;
  const catalogsReady = !catalogLoading && !catalogFailed && !catalog.incomplete;
  const hasUsableDefaults =
    allPermissions.length > 0 &&
    (selectableServices.length > 0 || unboundKbIds.length > 0 || serialized.length === 0) &&
    serialized.every((node) => node.permissions.length > 0);
  const needsAck = risk.highRisk.length > 0 || risk.write.length > 0;
  const canSubmit =
    !!spaceId &&
    catalogsReady &&
    hasUsableDefaults &&
    (!needsAck || ack) &&
    !submitting;

  const permissionLabels = (codes: string[]) =>
    codes.map((code) => permissionNameMap.get(code) ?? code).join('、');
  const spaceName =
    catalog.spaces.find((space) => space.id === spaceId)?.name ||
    catalog.spaceName ||
    spaceId ||
    '-';

  const retryCatalogs = () => {
    if (catalog.error || catalog.incomplete) catalog.reload();
    if (permissionCatalog.error) permissionCatalog.reload();
  };

  const handleFineGrant = () => {
    const values = form.getFieldsValue();
    const customDate = values.expiry_custom;
    onFineGrant({
      name: values.name ?? '',
      note: values.note ?? '',
      expiry_type: values.expiry_type || '12m',
      expiry_custom:
        values.expiry_type === 'custom' && customDate
          ? customDate.endOf('day').toISOString()
          : null,
    });
  };

  const handleSubmit = async () => {
    if (!canSubmit) return;
    let values: EditorBasicValues;
    try {
      values = await form.validateFields();
    } catch {
      return;
    }
    if (values.expiry_type === 'custom' && !values.expiry_custom) {
      message.error(t('openApiKeys.expiryRequired'));
      return;
    }
    if (!spaceId) {
      message.warning(t('openApiKeys.noSpaceSelected'));
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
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
      const result = await createOpenApiKey({
        name: (values.name ?? '').trim(),
        note: (values.note ?? '').trim() || null,
        space_id: spaceId,
        expires_at: calcExpiry(values.expiry_type || '12m', values.expiry_custom),
        client_request_id: clientRequestId,
        grant_source: risk.write.length > 0 ? 'full_with_write_confirm' : 'full',
        permissions: allPermissions,
        resource_permissions: serialized,
        ...(risk.highRisk.length > 0 ? { confirm_high_risk: true } : {}),
        ...(risk.write.length > 0 ? { confirm_write: true } : {}),
      });
      onCreated(result);
    } catch (err: unknown) {
      const errorMessage = translateOpenApiError(
        t,
        err,
        t('openApiKeys.operationFailed'),
      );
      setSubmitError(errorMessage);
      message.error(errorMessage);
    } finally {
      setSubmitting(false);
    }
  };

  const emptyDefaultsMessage = !allPermissions.length
    ? t('openApiKeys.quickCreate.noPermissions')
    : selectableServices.length === 0 && unboundKbIds.length === 0
      ? t('openApiKeys.quickCreate.noResources')
      : t('openApiKeys.quickCreate.invalidDefaults');

  return (
    <Modal
      open={open}
      title={t('openApiKeys.quickCreate.title')}
      rootClassName="open-api-key-quick-modal"
      width={680}
      onCancel={() => {
        if (!submitting) onClose();
      }}
      destroyOnHidden
      footer={
        <div className="open-api-key-quick-footer">
          <Button type="link" onClick={handleFineGrant} disabled={submitting}>
            {t('openApiKeys.quickCreate.fineGrant')}
          </Button>
          <Space size={12}>
            <Button onClick={onClose} disabled={submitting}>
              {t('common.cancel')}
            </Button>
            <Button
              type="primary"
              loading={submitting}
              disabled={!canSubmit}
              onClick={() => void handleSubmit()}
            >
              {t('openApiKeys.quickCreate.submit')}
            </Button>
          </Space>
        </div>
      }
    >
      <Typography.Text type="secondary" className="open-api-key-quick-hint">
        {t('openApiKeys.quickCreate.hint')}
      </Typography.Text>

      <Form form={form} layout="vertical" disabled={submitting}>
        <BasicInfoCard
          form={form}
          disabled={submitting}
          existingKeys={existingKeys}
        />
      </Form>

      {submitError && (
        <Alert
          type="error"
          showIcon
          closable
          title={submitError}
          onClose={() => setSubmitError(null)}
          style={{ marginBottom: 12 }}
        />
      )}

      {catalogLoading ? (
        <div className="open-api-key-editor-loading">
          <Spin />
        </div>
      ) : catalogFailed ? (
        <Alert
          type="error"
          showIcon
          title={t('openApiKeys.quickCreate.catalogFailed')}
          description={catalog.error || permissionCatalog.error}
          style={{ marginBottom: 12 }}
          action={
            <Button size="small" onClick={retryCatalogs}>
              {t('common.retry')}
            </Button>
          }
        />
      ) : (
        <div className="open-api-key-quick-summary">
          <Typography.Text strong>
            {t('openApiKeys.quickCreate.summaryTitle')}
          </Typography.Text>
          <div className="open-api-key-quick-summary-lines">
            <div>
              {t('openApiKeys.quickCreate.spaceLine', { space: spaceName })}
            </div>
            <div>
              {t('openApiKeys.quickCreate.permissionsLine', {
                count: allPermissions.length,
              })}
            </div>
            <div>
              {t('openApiKeys.quickCreate.resourcesLine', {
                services: summary.services,
                kbs: summary.kbs,
              })}
            </div>
            <Typography.Text type="secondary">
              {t('openApiKeys.quickCreate.snapshotHint')}
            </Typography.Text>
          </div>

          {!hasUsableDefaults && (
            <Alert
              type="warning"
              showIcon
              title={emptyDefaultsMessage}
              style={{ marginTop: 12 }}
            />
          )}

          {needsAck && (
            <>
              <Alert
                type="warning"
                showIcon
                title={t('openApiKeys.quickCreate.riskTitle')}
                style={{ marginTop: 12 }}
                description={
                  <div>
                    <div>{t('openApiKeys.quickCreate.riskDesc')}</div>
                    {risk.highRisk.length > 0 && (
                      <div>
                        {t('openApiKeys.riskHighPermissions', {
                          permissions: permissionLabels(risk.highRisk),
                        })}
                      </div>
                    )}
                    {risk.write.length > 0 && (
                      <div>
                        {t('openApiKeys.riskWritePermissions', {
                          permissions: permissionLabels(risk.write),
                        })}
                      </div>
                    )}
                  </div>
                }
              />
              <Checkbox
                className="open-api-key-quick-ack"
                checked={ack}
                disabled={submitting || !hasUsableDefaults}
                onChange={(event) => setAck(event.target.checked)}
              >
                {t('openApiKeys.quickCreate.ack')}
              </Checkbox>
            </>
          )}
        </div>
      )}
    </Modal>
  );
}
