import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Drawer, Radio, Spin, Typography, message } from 'antd';
import { SafetyOutlined } from '@ant-design/icons';
import { reviewOpenApiKey, type OpenApiKeyItem } from '@/api/openApiKeys';
import OpenApiGrantFields from './OpenApiGrantFields';
import PermissionPanel from './editor/PermissionPanel';
import ResourcePanel from './editor/ResourcePanel';
import useOpenApiCatalog, { type CatalogService } from './useOpenApiCatalog';
import useOpenApiPermissionCatalog from './useOpenApiPermissionCatalog';
import { buildPermissionNameMap, samePermissionSet } from './permissionUtils';
import {
  buildPermissionMetaMap,
  draftFromKey,
  parseResourceNodeKey,
  serializeResourcePermissions,
  syncReviewNodesWithGlobal,
  type OpenApiResourceDraft,
} from './resourcePermissions';
import { translateOpenApiError } from './openApiError';
import {
  fromGrants,
  grantKey,
  sanitizeGrant,
  toKbGrants,
  toServiceGrants,
  type KbScopeMode,
  type OpenApiGrantValue,
} from './types';
import './index.css';
import './editor/editor.css';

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

const EMPTY_RESOURCE_DRAFT: OpenApiResourceDraft = { nodes: {} };

/** 复核 needs_review Key：保留授权或收窄后重走保存校验 */
export default function OpenApiKeyReviewDrawer({
  open,
  record,
  onClose,
  onSaved,
}: OpenApiKeyReviewDrawerProps) {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage || i18n.language;
  const [decision, setDecision] = useState<'keep' | 'narrow'>('keep');
  const [grant, setGrant] = useState<OpenApiGrantValue>(EMPTY_GRANT);
  const [resourceGrant, setResourceGrant] =
    useState<OpenApiResourceDraft>(EMPTY_RESOURCE_DRAFT);
  const [resourceBaseline, setResourceBaseline] =
    useState<OpenApiResourceDraft | null>(null);
  const [narrowPermissions, setNarrowPermissions] = useState<string[]>([]);
  const [kbScopeMode, setKbScopeMode] = useState<KbScopeMode>('specified');
  const [saving, setSaving] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const catalog = useOpenApiCatalog(record?.space_id ?? null, locale);
  const permissionCatalog = useOpenApiPermissionCatalog(open, locale);
  const permissionMetaMap = useMemo(
    () => buildPermissionMetaMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const permissionNameMap = useMemo(
    () => buildPermissionNameMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const isResourceModel = record?.permission_model === 'resource';

  const snapshotPairs = useMemo(() => {
    const pairs: Array<{ service_id: string; knowledge_base_id: string }> = [];
    (record?.resource_permissions ?? []).forEach((item) => {
      if (
        item.resource_type === 'service_kb' &&
        item.service_id &&
        item.knowledge_base_id
      ) {
        pairs.push({
          service_id: item.service_id,
          knowledge_base_id: item.knowledge_base_id,
        });
      }
    });
    return pairs;
  }, [record]);

  const originalServiceIds = useMemo(() => {
    const ids = new Set((record?.service_permissions ?? []).map((item) => item.service_id));
    (record?.resource_permissions ?? []).forEach((item) => {
      if (item.service_id) ids.add(item.service_id);
    });
    return ids;
  }, [record]);

  const originalKbKeys = useMemo(() => {
    const keys = new Set(
      (record?.kb_grants ?? []).map((item) =>
        grantKey(item.service_id, item.knowledge_base_id),
      ),
    );
    snapshotPairs.forEach((pair) =>
      keys.add(grantKey(pair.service_id, pair.knowledge_base_id)),
    );
    return keys;
  }, [record, snapshotPairs]);

  // 收窄只能从当前授权范围里做减法：服务列表只保留原授权服务，缺失服务用占位保留可取消
  const reviewServices = useMemo<CatalogService[]>(() => {
    if (!record) return [];
    const fromCatalog = catalog.services.filter((service) => originalServiceIds.has(service.id));
    const catalogIds = new Set(fromCatalog.map((service) => service.id));
    const placeholders: CatalogService[] = Array.from(originalServiceIds)
      .filter((serviceId) => !catalogIds.has(serviceId))
      .map((serviceId) => {
        const grantedKbIds = Array.from(
          new Set(
            [...snapshotPairs, ...(record.kb_grants ?? [])]
              .filter((item) => item.service_id === serviceId)
              .map((item) => item.knowledge_base_id),
          ),
        );
        return {
          id: serviceId,
          name: serviceId,
          space_id: record.space_id ?? '',
          space_name: catalog.spaceName,
          service_status: 'inactive',
          enabled: 0,
          selectable: false,
          kb_ids: grantedKbIds,
          kb_pairs: grantedKbIds.map((kbId) => ({ id: kbId, name: kbId })),
          access: null,
          base_url: null,
        };
      });
    return [...fromCatalog, ...placeholders];
  }, [catalog.services, catalog.spaceName, originalServiceIds, record, snapshotPairs]);

  const reviewKnowledgeBases = useMemo(() => {
    const map = new Map(catalog.knowledgeBases.map((kb) => [kb.id, kb.name]));
    (record?.kb_grants ?? []).forEach((item) => {
      if (!map.has(item.knowledge_base_id)) {
        map.set(item.knowledge_base_id, item.knowledge_base_id);
      }
    });
    Object.keys(resourceBaseline?.nodes ?? {}).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.knowledgeBaseId && !map.has(parsed.knowledgeBaseId)) {
        map.set(parsed.knowledgeBaseId, parsed.knowledgeBaseId);
      }
    });
    return Array.from(map.entries()).map(([id, name]) => ({ id, name }));
  }, [catalog.knowledgeBases, record, resourceBaseline]);

  useEffect(() => {
    if (!open || !record) return;
    setDecision('keep');
    setSubmitError(null);
    setGrant(fromGrants(record.service_permissions ?? [], record.kb_grants ?? []));
    setNarrowPermissions(Array.isArray(record.permissions) ? record.permissions : []);
    setKbScopeMode('specified');
    if (record.permission_model === 'resource') {
      const initial = draftFromKey(
        record,
        Array.isArray(record.permissions) ? record.permissions : [],
        new Map(),
      );
      setResourceGrant(initial);
      setResourceBaseline(initial);
    } else {
      setResourceGrant(EMPTY_RESOURCE_DRAFT);
      setResourceBaseline(null);
    }
  }, [open, record]);

  useEffect(() => {
    if (!isResourceModel || permissionMetaMap.size === 0) return;
    setResourceGrant((prev) =>
      syncReviewNodesWithGlobal(prev, narrowPermissions, permissionMetaMap),
    );
  }, [isResourceModel, narrowPermissions, permissionMetaMap]);

  // 收窄只能从当前已有权限里取消，不能新增
  const currentPermissionSet = useMemo(
    () => new Set(record?.permissions ?? []),
    [record],
  );
  const permittedCategories = useMemo(
    () =>
      permissionCatalog.categories
        .map((category) => ({
          ...category,
          items: category.items.filter((item) => currentPermissionSet.has(item.code)),
        }))
        .filter((category) => category.items.length > 0),
    [permissionCatalog.categories, currentPermissionSet],
  );
  const permittedTotal = useMemo(
    () => permittedCategories.reduce((total, category) => total + category.items.length, 0),
    [permittedCategories],
  );

  const narrowBlocked =
    decision === 'narrow' &&
    (catalog.loading ||
      !!catalog.error ||
      catalog.incomplete ||
      permissionCatalog.loading ||
      !!permissionCatalog.error);

  const submitLegacyNarrow = async (current: OpenApiKeyItem) => {
    const cleanGrant = sanitizeGrant(grant);
    // 视图已限制在原授权集合内；提交前再按原始授权收口一次，确保任何路径都不会扩权
    const services = toServiceGrants(cleanGrant.selectedServices).filter((item) =>
      originalServiceIds.has(item.service_id),
    );
    const kbs = toKbGrants(cleanGrant).filter((item) =>
      originalKbKeys.has(grantKey(item.service_id, item.knowledge_base_id)),
    );
    if (services.length === 0 && kbs.length === 0) {
      message.error(t('openApiKeys.grant.atLeastOne'));
      return;
    }
    if (cleanGrant.writeEnabled && cleanGrant.writeKeys.length === 0) {
      message.error(t('openApiKeys.grant.writeRequired'));
      return;
    }
    const originalPermissions = Array.isArray(current.permissions) ? current.permissions : [];
    const nextPermissions = narrowPermissions.filter((code) => currentPermissionSet.has(code));
    const permissionsChanged = !samePermissionSet(nextPermissions, originalPermissions);
    setSaving(true);
    setSubmitError(null);
    try {
      await reviewOpenApiKey(current.id, {
        decision: 'narrow',
        service_permissions: services,
        kb_grants: kbs,
        ...(permissionsChanged ? { permissions: nextPermissions } : {}),
      });
      message.success(t('openApiKeys.reviewSuccess'));
      onSaved();
    } catch (err: unknown) {
      const errorMessage = translateOpenApiError(
        t,
        err,
        t('openApiKeys.operationFailed'),
      );
      setSubmitError(errorMessage);
      message.error(errorMessage);
    } finally {
      setSaving(false);
    }
  };

  const submitResourceNarrow = async (current: OpenApiKeyItem) => {
    if (Object.keys(resourceGrant.nodes).length === 0) {
      message.error(t('openApiKeys.grant.atLeastOne'));
      return;
    }
    const originalPermissions = Array.isArray(current.permissions) ? current.permissions : [];
    const nextPermissions = narrowPermissions.filter((code) => currentPermissionSet.has(code));
    const permissionsChanged = !samePermissionSet(nextPermissions, originalPermissions);
    const serialized = serializeResourcePermissions(resourceGrant, permissionMetaMap);
    setSaving(true);
    setSubmitError(null);
    try {
      await reviewOpenApiKey(current.id, {
        decision: 'narrow',
        resource_permissions: serialized,
        ...(permissionsChanged ? { permissions: nextPermissions } : {}),
      });
      message.success(t('openApiKeys.reviewSuccess'));
      onSaved();
    } catch (err: unknown) {
      const errorMessage = translateOpenApiError(
        t,
        err,
        t('openApiKeys.operationFailed'),
      );
      setSubmitError(errorMessage);
      message.error(errorMessage);
    } finally {
      setSaving(false);
    }
  };

  const handleSubmit = async () => {
    if (!record) return;
    if (decision === 'narrow') {
      if (narrowBlocked) return;
      if (isResourceModel) {
        await submitResourceNarrow(record);
      } else {
        await submitLegacyNarrow(record);
      }
      return;
    }
    setSaving(true);
    setSubmitError(null);
    try {
      await reviewOpenApiKey(record.id, { decision: 'keep' });
      message.success(t('openApiKeys.reviewSuccess'));
      onSaved();
    } catch (err: unknown) {
      const errorMessage = translateOpenApiError(
        t,
        err,
        t('openApiKeys.operationFailed'),
      );
      setSubmitError(errorMessage);
      message.error(errorMessage);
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
          <Button
            type="primary"
            loading={saving}
            disabled={narrowBlocked}
            onClick={handleSubmit}
          >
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
      {record.permissions_initialized === false && (
        <Alert
          type="info"
          showIcon
          title={t('openApiKeys.permissions.compatHint')}
          style={{ marginBottom: 16 }}
        />
      )}
      {submitError && (
        <Alert
          type="error"
          showIcon
          closable
          title={submitError}
          style={{ marginBottom: 16 }}
          onClose={() => setSubmitError(null)}
        />
      )}
      <Radio.Group
        value={decision}
        onChange={(event) => {
          setDecision(event.target.value);
          setSubmitError(null);
        }}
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
        ) : catalog.error ? (
          <Alert
            type="error"
            showIcon
            title={catalog.error}
            action={
              <Button size="small" onClick={catalog.reload}>
                {t('common.retry')}
              </Button>
            }
          />
        ) : (
          <>
            {catalog.incomplete && (
              <Alert
                type="warning"
                showIcon
                title={t('openApiKeys.catalogIncomplete')}
                style={{ marginBottom: 16 }}
                action={
                  <Button size="small" onClick={catalog.reload}>
                    {t('common.retry')}
                  </Button>
                }
              />
            )}
            {isResourceModel ? (
              <ResourcePanel
                key={record.id}
                services={reviewServices}
                knowledgeBases={reviewKnowledgeBases}
                value={resourceGrant}
                onChange={(next) => {
                  setResourceGrant(next);
                  setSubmitError(null);
                }}
                disabled={
                  saving ||
                  permissionCatalog.loading ||
                  !!permissionCatalog.error
                }
                defaultPermissions={narrowPermissions}
                permissionNames={permissionNameMap}
                permissionMeta={permissionMetaMap}
                narrowMode
                baselineDraft={resourceBaseline ?? undefined}
              />
            ) : (
              <OpenApiGrantFields
                key={record.id}
                services={reviewServices}
                knowledgeBases={reviewKnowledgeBases}
                value={grant}
                onChange={(next) => {
                  setGrant(next);
                  setSubmitError(null);
                }}
                kbScopeMode={kbScopeMode}
                onKbScopeModeChange={setKbScopeMode}
                disabled={saving}
                showFullGrant={false}
                maxKeys={Array.from(originalKbKeys)}
              />
            )}
            <div style={{ marginTop: 16 }}>
              <PermissionPanel
                categories={permittedCategories}
                total={permittedTotal}
                value={narrowPermissions}
                onChange={(next) => {
                  setNarrowPermissions(next);
                  setSubmitError(null);
                }}
                disabled={saving}
                loading={permissionCatalog.loading}
                error={permissionCatalog.error}
                onReload={permissionCatalog.reload}
                hint={t('openApiKeys.permissions.narrowHint')}
              />
            </div>
          </>
        ))}
    </Drawer>
  );
}
