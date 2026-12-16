import React, { useEffect, useMemo, useState } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Descriptions, Result, Space, Spin, Tag } from 'antd';
import { FileTextOutlined, KeyOutlined } from '@ant-design/icons';
import dayjs from 'dayjs';
import { PageContent, PageHeader, SectionCard, usePermission } from '@jonex/shared-lib';
import {
  getOpenApiKey,
  type OpenApiKeyItem,
  type OpenApiKeyStatus,
  type OpenApiReviewStatus,
} from '@/api/openApiKeys';
import type { CatalogService } from '../useOpenApiCatalog';
import useOpenApiCatalog from '../useOpenApiCatalog';
import useOpenApiPermissionCatalog from '../useOpenApiPermissionCatalog';
import PermissionPanel from '../editor/PermissionPanel';
import ResourcePanel from '../editor/ResourcePanel';
import {
  buildPermissionMetaMap,
  draftFromKey,
  parseResourceNodeKey,
  type OpenApiResourceDraft,
} from '../resourcePermissions';
import { buildPermissionNameMap } from '../permissionUtils';
import { joinEndpoint } from '../endpointUtils';
import '../index.css';
import '../editor/editor.css';

const LIST_PATH = '/open-api-keys';

const EMPTY_DRAFT: OpenApiResourceDraft = { nodes: {} };

const STATUS_META: Record<OpenApiKeyStatus, { color: string; label: string }> = {
  active: { color: 'success', label: 'statusActive' },
  disabled: { color: 'default', label: 'statusDisabled' },
  expired: { color: 'warning', label: 'statusExpired' },
  revoked: { color: 'error', label: 'statusRevoked' },
};

const REVIEW_META: Record<OpenApiReviewStatus, { color: string; label: string }> = {
  normal: { color: 'default', label: 'reviewNormal' },
  needs_review: { color: 'warning', label: 'reviewNeeds' },
};

/** API Key 详情整页：基本信息 + 只读接口权限 / 资源授权（与创建页同构） */
export default function OpenApiKeyDetail() {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage || i18n.language;
  const navigate = useNavigate();
  const { keyId } = useParams<{ keyId: string }>();
  const { permissions } = usePermission();
  const canView = permissions.includes('openapi:key:view');

  const [record, setRecord] = useState<OpenApiKeyItem | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);

  useEffect(() => {
    if (!canView || !keyId) {
      setLoading(false);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    getOpenApiKey(keyId)
      .then((data) => {
        if (cancelled) return;
        setRecord(data);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setRecord(null);
        setError(err instanceof Error ? err.message : t('openApiKeys.loadFailed'));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [canView, keyId, reloadToken, t]);

  const catalog = useOpenApiCatalog(record?.space_id ?? null, locale);
  const permissionCatalog = useOpenApiPermissionCatalog(!!record, locale);
  const permissionNameMap = useMemo(
    () => buildPermissionNameMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const permissionMetaMap = useMemo(
    () => buildPermissionMetaMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const permissionCodes = useMemo(
    () => (Array.isArray(record?.permissions) ? record?.permissions ?? [] : []),
    [record],
  );
  const resourceDraft = useMemo(
    () => (record ? draftFromKey(record, permissionCodes, permissionMetaMap) : EMPTY_DRAFT),
    [record, permissionCodes, permissionMetaMap],
  );
  const kbNameMap = useMemo(
    () => new Map(catalog.knowledgeBases.map((kb) => [kb.id, kb.name])),
    [catalog.knowledgeBases],
  );
  const grantedKbByService = useMemo(() => {
    const map = new Map<string, string[]>();
    Object.keys(resourceDraft.nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.resourceType !== 'service_kb' || !parsed.serviceId || !parsed.knowledgeBaseId) {
        return;
      }
      const list = map.get(parsed.serviceId) ?? [];
      if (!list.includes(parsed.knowledgeBaseId)) list.push(parsed.knowledgeBaseId);
      map.set(parsed.serviceId, list);
    });
    return map;
  }, [resourceDraft]);
  const grantedServiceIds = useMemo(() => {
    const ids = new Set<string>();
    Object.keys(resourceDraft.nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.serviceId) ids.add(parsed.serviceId);
    });
    return ids;
  }, [resourceDraft]);
  const grantedKbIds = useMemo(() => {
    const ids = new Set<string>();
    Object.keys(resourceDraft.nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.knowledgeBaseId) ids.add(parsed.knowledgeBaseId);
    });
    return ids;
  }, [resourceDraft]);
  const knowledgeBases = useMemo(() => {
    const map = new Map(catalog.knowledgeBases.map((kb) => [kb.id, kb.name]));
    grantedKbIds.forEach((kbId) => {
      if (!map.has(kbId)) map.set(kbId, kbId);
    });
    return Array.from(map.entries()).map(([id, name]) => ({ id, name }));
  }, [catalog.knowledgeBases, grantedKbIds]);

  // 目录中的服务按实时绑定展示；历史授权里目录已缺失的服务/知识库也要保留，不能静默消失
  const { displayServices, missingServiceIds } = useMemo(() => {
    if (!record) return { displayServices: [] as CatalogService[], missingServiceIds: [] as string[] };
    const services = catalog.services.map((service) => {
      const granted = grantedKbByService.get(service.id) ?? [];
      const extra = granted.filter((kbId) => !service.kb_ids.includes(kbId));
      if (extra.length === 0) return service;
      const kbPairs = service.kb_pairs.slice();
      extra.forEach((kbId) => {
        kbPairs.push({ id: kbId, name: kbNameMap.get(kbId) ?? kbId });
      });
      return {
        ...service,
        kb_ids: [...service.kb_ids, ...extra],
        kb_pairs: kbPairs,
      };
    });
    const catalogIds = new Set(catalog.services.map((service) => service.id));
    const missing = Array.from(grantedServiceIds).filter((id) => !catalogIds.has(id));
    const placeholders: CatalogService[] = missing.map((id) => {
      const granted = grantedKbByService.get(id) ?? [];
      return {
        id,
        name: id,
        space_id: record.space_id ?? '',
        space_name: catalog.spaceName,
        service_status: 'inactive',
        enabled: 0,
        selectable: false,
        kb_ids: granted,
        kb_pairs: granted.map((kbId) => ({ id: kbId, name: kbNameMap.get(kbId) ?? kbId })),
        access: null,
        base_url: null,
      };
    });
    return {
      displayServices: [...services, ...placeholders],
      missingServiceIds: missing,
    };
  }, [
    catalog.services,
    catalog.spaceName,
    grantedKbByService,
    grantedServiceIds,
    kbNameMap,
    record,
  ]);

  if (!canView) {
    return (
      <>
        <PageHeader title={t('openApiKeys.detailTitle')} backTo={LIST_PATH} />
        <PageContent>
          <Result status="403" title={t('openApiKeys.forbidden')} />
        </PageContent>
      </>
    );
  }

  if (loading) {
    return (
      <>
        <PageHeader title={t('openApiKeys.detailTitle')} backTo={LIST_PATH} />
        <PageContent>
          <div className="open-api-key-editor-loading">
            <Spin />
          </div>
        </PageContent>
      </>
    );
  }

  if (error || !record) {
    return (
      <>
        <PageHeader title={t('openApiKeys.detailTitle')} backTo={LIST_PATH} />
        <PageContent>
          <Result
            status="error"
            title={error || t('openApiKeys.loadFailed')}
            extra={
              <Space>
                <Button onClick={() => setReloadToken((token) => token + 1)}>
                  {t('common.retry')}
                </Button>
                <Button type="primary" onClick={() => navigate(LIST_PATH)}>
                  {t('openApiKeys.backToList')}
                </Button>
              </Space>
            }
          />
        </PageContent>
      </>
    );
  }

  const statusMeta = STATUS_META[record.status] ?? STATUS_META.active;
  const reviewMeta = REVIEW_META[record.review_status] ?? REVIEW_META.normal;
  const spaceName = catalog.spaceName || record.space_id || '-';
  const endpointServices = displayServices.filter((service) => grantedServiceIds.has(service.id));
  const missingServiceSet = new Set(missingServiceIds);

  return (
    <>
      <PageHeader
        title={t('openApiKeys.detailTitle')}
        backTo={LIST_PATH}
        extra={
          <Button
            type="link"
            icon={<FileTextOutlined />}
            style={{ marginLeft: 'auto' }}
            disabled
            onClick={() => navigate(`${LIST_PATH}/api-docs`)}
          >
            {t('openApiKeys.apiDocLink')}
          </Button>
        }
      />
      <PageContent showCard={false} height="content" className="open-api-key-detail-page">
        <SectionCard title={t('openApiKeys.basicSection')}>
          <div className="open-api-key-detail-head">
            <div className="open-api-key-detail-head-row">
              <div className="open-api-key-detail-name-row">
                <KeyOutlined className="open-api-key-detail-name-icon" />
                <span className="open-api-key-detail-name">
                  {record.name || t('openApiKeys.unnamed')}
                </span>
              </div>
              <Space size={6} wrap>
                <Tag color={statusMeta.color}>{t(`openApiKeys.${statusMeta.label}`)}</Tag>
                <Tag color={reviewMeta.color}>{t(`openApiKeys.${reviewMeta.label}`)}</Tag>
              </Space>
            </div>
            <div className="open-api-key-detail-prefix-row">
              <span className="open-api-key-detail-prefix-label">
                {t('openApiKeys.colPrefix')}
              </span>
              <span className="open-api-key-detail-mono">{record.key_prefix}••••••••</span>
            </div>
          </div>
          <Descriptions
            column={2}
            size="small"
            colon={false}
            layout="vertical"
            className="open-api-key-detail-basic"
          >
            <Descriptions.Item label={t('openApiKeys.spaceLabel')}>{spaceName}</Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.expiryLabel')}>
              {record.expires_at ? record.expires_at.slice(0, 10) : t('openApiKeys.expiryForever')}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.colCreatedAt')}>
              {record.created_at ? record.created_at.slice(0, 10) : '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.createdBy')}>
              {record.created_by_name || record.created_by || '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.lastUsedAt')}>
              {record.last_used_at
                ? dayjs(record.last_used_at).format('YYYY-MM-DD HH:mm:ss')
                : '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.lastUsedIp')}>
              {record.last_used_ip || '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('openApiKeys.noteLabel')} span={2}>
              {record.note || '-'}
            </Descriptions.Item>
          </Descriptions>
        </SectionCard>

        {record.permissions_initialized === false && (
          <Alert type="info" showIcon title={t('openApiKeys.permissions.compatHint')} />
        )}

        <div className="open-api-key-editor-panels">
          <PermissionPanel
            categories={permissionCatalog.categories}
            total={permissionCatalog.total}
            value={permissionCodes}
            onChange={() => undefined}
            readOnly
            hint={t('openApiKeys.permissions.readonlyHint')}
            loading={permissionCatalog.loading}
            error={permissionCatalog.error}
            onReload={permissionCatalog.reload}
          />
          {catalog.loading ? (
            <SectionCard title={t('openApiKeys.resource.title')} className="open-api-key-editor-panel">
              <div className="open-api-key-editor-loading">
                <Spin />
              </div>
            </SectionCard>
          ) : catalog.error ? (
            <SectionCard title={t('openApiKeys.resource.title')} className="open-api-key-editor-panel">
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
            </SectionCard>
          ) : (
            <ResourcePanel
              services={displayServices}
              knowledgeBases={knowledgeBases}
              value={resourceDraft}
              onChange={() => undefined}
              readOnly
              incomplete={catalog.incomplete}
              onReload={catalog.reload}
              missingServiceIds={missingServiceIds}
              defaultPermissions={permissionCodes}
              permissionNames={permissionNameMap}
              permissionMeta={permissionMetaMap}
            />
          )}
        </div>

        {!catalog.loading && !catalog.error && (
          <SectionCard title={t('openApiKeys.detailEndpointsTitle')}>
            {endpointServices.length === 0 ? (
              <div className="open-api-key-detail-empty">
                {t('openApiKeys.detailEndpointsEmpty')}
              </div>
            ) : (
              <div className="open-api-key-detail-endpoint-services">
                {endpointServices.map((service) => (
                  <div className="open-api-key-detail-endpoint-service" key={service.id}>
                    <div className="open-api-key-detail-section-head">
                      <span className="open-api-key-detail-service-name">
                        {service.name}
                        {missingServiceSet.has(service.id) && (
                          <Tag color="warning" className="open-api-key-editor-tag">
                            {t('openApiKeys.serviceNotFound')}
                          </Tag>
                        )}
                      </span>
                      {service.access?.auth_header && (
                        <code className="open-api-key-detail-mono">
                          {service.access.auth_header}
                        </code>
                      )}
                    </div>
                    {(service.access?.endpoints ?? []).length === 0 ? (
                      <div className="open-api-key-detail-service-empty">
                        {t('openApiKeys.detailServiceNoEndpoints')}
                      </div>
                    ) : (
                      <div className="open-api-key-detail-endpoint-list">
                        {(service.access?.endpoints ?? []).map((endpoint) => (
                          <div
                            className="open-api-key-detail-endpoint-row"
                            key={`${endpoint.method}-${endpoint.path}-${endpoint.key}`}
                          >
                            <div className="open-api-key-detail-service-meta">
                              <span className="open-api-key-detail-service-meta-label">
                                {endpoint.title || endpoint.key}
                              </span>
                              <div className="open-api-key-detail-service-meta-value">
                                <span className="open-api-key-detail-method">
                                  {endpoint.method}
                                </span>
                                <span className="open-api-key-detail-mono">
                                  {joinEndpoint(service.base_url, endpoint.path)}
                                </span>
                              </div>
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </SectionCard>
        )}
      </PageContent>
    </>
  );
}
