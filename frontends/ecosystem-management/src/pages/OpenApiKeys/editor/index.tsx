import React, { useEffect, useMemo, useState } from 'react';
import { useLocation, useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Form, Modal, Result, Space, Spin, Typography, message } from 'antd';
import { FileTextOutlined } from '@ant-design/icons';
import dayjs from 'dayjs';
import { PageContent, PageHeader, SectionCard, usePermission } from '@jonex/shared-lib';
import { readPersistedSpaceId } from '@jonex/shell-sdk';
import {
  createOpenApiKey,
  getOpenApiKey,
  isValidOpenApiKeyId,
  updateOpenApiKey,
  type OpenApiKeyCreateInput,
  type OpenApiKeyItem,
  type OpenApiPermissionModel,
  type OpenApiResourcePermissionInput,
  type OpenApiServiceGrant,
  type OpenApiKbGrant,
} from '@/api/openApiKeys';
import { calcExpiry } from '@/components/KeyEditorDrawer/expiry';
import OpenApiKeySuccessModal from '../OpenApiKeySuccessModal';
import { genClientRequestId } from '../clientRequestId';
import { findQuotaBlock } from '../quotaGuard';
import useOpenApiCatalog from '../useOpenApiCatalog';
import useExistingOpenApiKeys from '../useExistingOpenApiKeys';
import useOpenApiPermissionCatalog from '../useOpenApiPermissionCatalog';
import {
  buildPermissionNameMap,
  grantablePermissionCodes,
  samePermissionSet,
} from '../permissionUtils';
import {
  fromGrants,
  parseGrantKey,
  sanitizeGrant,
  toKbGrants,
  toServiceGrants,
  type KbScopeMode,
  type OpenApiGrantValue,
  type OpenApiKeyBasicDraft,
} from '../types';
import {
  buildFullGrantDraft,
  buildPermissionMetaMap,
  collectAddedRiskFromCodes,
  collectAddedRiskPermissions,
  confirmationCodesForFlag,
  draftFromKey,
  parseResourceNodeKey,
  resourceDraftSummary,
  sameResourceDraft,
  serializeResourcePermissions,
  sortPermissionCodes,
  syncInheritedNodes,
  type OpenApiResourceDraft,
} from '../resourcePermissions';
import {
  getApiErrorPendingPermissions,
  getApiErrorReason,
  translateOpenApiError,
} from '../openApiError';
import BasicInfoCard, { type EditorBasicValues } from './BasicInfoCard';
import OpenApiGrantFields from '../OpenApiGrantFields';
import PermissionPanel from './PermissionPanel';
import ResourcePanel from './ResourcePanel';
import './editor.css';

const EMPTY_GRANT: OpenApiGrantValue = {
  selectedServices: {},
  allowedKeys: [],
  writeEnabled: false,
  writeKeys: [],
};

const EMPTY_RESOURCE_DRAFT: OpenApiResourceDraft = { nodes: {} };

const LIST_PATH = '/open-api-keys';
/** 产品决策：编辑页暂不展示文档入口，统一收口到列表页工具栏 */
const SHOW_EDITOR_DOC_LINK = false;

interface PendingSubmit {
  values: EditorBasicValues;
  mode: 'legacy' | 'resource';
  isEdit: boolean;
  servicePermissions?: OpenApiServiceGrant[];
  kbGrants?: OpenApiKbGrant[];
  resourcePermissions?: OpenApiResourcePermissionInput[];
  /** resource 模式是否提交 permissions / resource_permissions */
  includePermissions: boolean;
  includeResourcePermissions: boolean;
  permissions: string[];
  /** 模态框展示用 */
  counts: { services: number; kbs: number };
  added: { services: number; kbs: number } | null;
  risk: { highRisk: string[]; write: string[] };
}

const unionCodes = (a: string[], b: string[]) => Array.from(new Set([...a, ...b]));

/** 开放 API Key 创建 / 编辑整页：基础信息 + 接口权限 + 资源授权 */
export default function OpenApiKeyEditor() {
  const { t, i18n } = useTranslation();
  const locale = i18n.resolvedLanguage || i18n.language;
  const navigate = useNavigate();
  const location = useLocation();
  const { keyId } = useParams<{ keyId: string }>();
  const isEdit = !!keyId;
  /** 快速创建弹窗点击「精细化授权」时带入的基础信息草稿 */
  const basicDraft = !isEdit
    ? ((location.state as { basicInfo?: OpenApiKeyBasicDraft } | null)?.basicInfo ?? null)
    : null;
  const { permissions } = usePermission();
  const canManage = permissions.includes('openapi:key:manage');
  const canGrant = permissions.includes('openapi:key:grant');

  const [form] = Form.useForm<EditorBasicValues>();
  const [createSpaceId] = useState(() => readPersistedSpaceId());
  const [record, setRecord] = useState<OpenApiKeyItem | null>(null);
  const [model, setModel] = useState<OpenApiPermissionModel>('resource');
  const [loading, setLoading] = useState(isEdit);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [grant, setGrant] = useState<OpenApiGrantValue>(EMPTY_GRANT);
  const [kbScopeMode, setKbScopeMode] = useState<KbScopeMode>('specified');
  const [resourceGrant, setResourceGrant] =
    useState<OpenApiResourceDraft>(EMPTY_RESOURCE_DRAFT);
  const [resourceBaseline, setResourceBaseline] =
    useState<OpenApiResourceDraft | null>(null);
  const [grantSource, setGrantSource] = useState<
    NonNullable<OpenApiKeyCreateInput['grant_source']>
  >('manual');
  const [permissionCodes, setPermissionCodes] = useState<string[]>([]);
  /** 加载时的权限基线：编辑时未改动就不提交 permissions，避免误初始化历史 Key */
  const [permissionBaseline, setPermissionBaseline] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [pending, setPending] = useState<PendingSubmit | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [clientRequestId] = useState(genClientRequestId);
  const [success, setSuccess] = useState<{
    open: boolean;
    plaintext: string | null;
    idempotent: boolean;
  }>({ open: false, plaintext: null, idempotent: false });

  const spaceId = isEdit ? (record?.space_id ?? null) : createSpaceId;
  const catalog = useOpenApiCatalog(spaceId, locale);
  const permissionCatalog = useOpenApiPermissionCatalog(true, locale);
  const existingKeys = useExistingOpenApiKeys(spaceId);
  const permissionNameMap = useMemo(
    () => buildPermissionNameMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const permissionMetaMap = useMemo(
    () => buildPermissionMetaMap(permissionCatalog.categories),
    [permissionCatalog.categories],
  );
  const isResourceModel = !isEdit || model === 'resource';

  useEffect(() => {
    if (!isResourceModel || permissionMetaMap.size === 0) return;
    setResourceGrant((prev) =>
      syncInheritedNodes(prev, permissionCodes, permissionMetaMap),
    );
  }, [isResourceModel, permissionCodes, permissionMetaMap]);

  useEffect(() => {
    if (!keyId) {
      const allowedExpiryTypes = new Set(['3m', '6m', '12m', 'forever', 'custom']);
      const expiryType =
        basicDraft?.expiry_type && allowedExpiryTypes.has(basicDraft.expiry_type)
          ? basicDraft.expiry_type
          : '12m';
      const expiryCustom = basicDraft?.expiry_custom
        ? dayjs(basicDraft.expiry_custom)
        : undefined;
      form.setFieldsValue({
        name: basicDraft?.name ?? '',
        note: basicDraft?.note ?? '',
        expiry_type: expiryType,
        expiry_custom: expiryCustom,
      });
      setModel('resource');
      setPermissionCodes([]);
      setPermissionBaseline([]);
      setGrant(EMPTY_GRANT);
      setResourceGrant(EMPTY_RESOURCE_DRAFT);
      setResourceBaseline(null);
      return;
    }
    if (!isValidOpenApiKeyId(keyId)) {
      setLoading(false);
      setLoadError(t('openApiKeys.invalidKeyId'));
      return;
    }
    let cancelled = false;
    setLoading(true);
    setLoadError(null);
    setSubmitError(null);
    getOpenApiKey(keyId)
      .then((data) => {
        if (cancelled) return;
        setRecord(data);
        const nextModel: OpenApiPermissionModel =
          data.permission_model === 'legacy' ? 'legacy' : 'resource';
        setModel(nextModel);
        setGrant(fromGrants(data.service_permissions ?? [], data.kb_grants ?? []));
        setKbScopeMode('specified');
        setGrantSource('manual');
        const savedPermissions = Array.isArray(data.permissions) ? data.permissions : [];
        setPermissionCodes(savedPermissions);
        setPermissionBaseline(savedPermissions);
        if (nextModel === 'resource') {
          const initial = draftFromKey(data, savedPermissions, new Map());
          setResourceGrant(initial);
          setResourceBaseline(initial);
        } else {
          setResourceGrant(EMPTY_RESOURCE_DRAFT);
          setResourceBaseline(null);
        }
        form.setFieldsValue({
          name: data.name,
          note: data.note ?? '',
          expiry_type: data.expires_at ? 'custom' : 'forever',
          expiry_custom: data.expires_at ? dayjs(data.expires_at) : undefined,
        });
      })
      .catch((err: unknown) => {
        if (!cancelled) {
          setLoadError(err instanceof Error ? err.message : t('openApiKeys.loadFailed'));
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [keyId, form, t, basicDraft]);

  const resourceSummary = useMemo(
    () => resourceDraftSummary(resourceGrant),
    [resourceGrant],
  );
  const serviceCount = isResourceModel
    ? resourceSummary.services
    : Object.keys(grant.selectedServices).length;
  const kbCount = useMemo(
    () =>
      isResourceModel
        ? resourceSummary.kbs
        : new Set(grant.allowedKeys.map((key) => parseGrantKey(key).kbId)).size,
    [grant.allowedKeys, isResourceModel, resourceSummary.kbs],
  );

  const handleGrantChange = (next: OpenApiGrantValue) => {
    setGrant(next);
    setGrantSource('manual');
    setSubmitError(null);
  };

  const handleResourceGrantChange = (
    next: OpenApiResourceDraft,
    source?: 'manual' | 'full',
  ) => {
    setResourceGrant(next);
    setGrantSource(source ?? 'manual');
    setSubmitError(null);
  };

  /** 全量授权：同时全选左侧全部可授予接口权限与右侧全部可用资源（继承默认权限） */
  const handleFullGrant = () => {
    const allPermissions = grantablePermissionCodes(permissionCatalog.categories);
    if (allPermissions.length === 0) {
      message.error(t('openApiKeys.quickCreate.noPermissions'));
      return;
    }
    const selectableServices = catalog.services.filter((service) => service.selectable);
    if (selectableServices.length === 0) {
      message.error(t('openApiKeys.resource.empty'));
      return;
    }
    const fullDraft = buildFullGrantDraft(
      selectableServices,
      allPermissions,
      permissionMetaMap,
    );
    if (Object.keys(fullDraft.nodes).length === 0) {
      message.error(t('openApiKeys.resource.empty'));
      return;
    }
    const risk = collectAddedRiskPermissions(
      fullDraft,
      isEdit ? record : null,
      permissionMetaMap,
    );
    setPermissionCodes(allPermissions);
    setResourceGrant(fullDraft);
    setGrantSource(risk.write.length > 0 ? 'full_with_write_confirm' : 'full');
    setSubmitError(null);
  };

  const executeSubmit = async (
    payload: PendingSubmit,
    confirmFlags: { highRisk: boolean; write: boolean },
  ): Promise<boolean> => {
    const expiresAt = calcExpiry(
      payload.values.expiry_type || '12m',
      payload.values.expiry_custom,
    );
    setSaving(true);
    setSubmitError(null);
    const confirmFields = {
      ...(confirmFlags.highRisk ? { confirm_high_risk: true } : {}),
      ...(confirmFlags.write ? { confirm_write: true } : {}),
    };
    try {
      if (payload.mode === 'resource') {
        if (payload.isEdit && record) {
          const authChanged = payload.includeResourcePermissions;
          await updateOpenApiKey(record.id, {
            name: (payload.values.name ?? '').trim() || undefined,
            note: (payload.values.note ?? '').trim() || null,
            expires_at: expiresAt,
            grant_source: grantSource,
            ...(payload.includePermissions ? { permissions: payload.permissions } : {}),
            ...(authChanged
              ? { resource_permissions: payload.resourcePermissions ?? [] }
              : {}),
            ...confirmFields,
          });
        } else {
          if (!createSpaceId) {
            message.error(t('openApiKeys.noSpaceSelected'));
            return false;
          }
          const block = await findQuotaBlock(createSpaceId);
          if (block) {
            message.warning(
              block.scope === 'tenant'
                ? t('openApiKeys.quotaTenantReached', { used: block.used, limit: block.limit })
                : t('openApiKeys.quotaSpaceReached', { used: block.used, limit: block.limit }),
            );
            return false;
          }
          const result = await createOpenApiKey({
            name: (payload.values.name ?? '').trim(),
            note: (payload.values.note ?? '').trim() || null,
            space_id: createSpaceId,
            expires_at: expiresAt,
            client_request_id: clientRequestId,
            grant_source: grantSource,
            permissions: payload.permissions,
            resource_permissions: payload.resourcePermissions ?? [],
            ...confirmFields,
          });
          setSuccess({ open: true, plaintext: result.plaintext, idempotent: result.idempotent });
        }
        return true;
      }

      if (payload.isEdit && record) {
        const permissionsChanged = payload.includePermissions;
        await updateOpenApiKey(record.id, {
          name: (payload.values.name ?? '').trim() || undefined,
          note: (payload.values.note ?? '').trim() || null,
          expires_at: expiresAt,
          service_permissions: payload.servicePermissions ?? [],
          kb_grants: payload.kbGrants ?? [],
          grant_source: grantSource,
          ...(permissionsChanged ? { permissions: payload.permissions } : {}),
          ...confirmFields,
        });
      } else {
        if (!createSpaceId) {
          message.error(t('openApiKeys.noSpaceSelected'));
          return false;
        }
        const block = await findQuotaBlock(createSpaceId);
        if (block) {
          message.warning(
            block.scope === 'tenant'
              ? t('openApiKeys.quotaTenantReached', { used: block.used, limit: block.limit })
              : t('openApiKeys.quotaSpaceReached', { used: block.used, limit: block.limit }),
          );
          return false;
        }
        const result = await createOpenApiKey({
          name: (payload.values.name ?? '').trim(),
          note: (payload.values.note ?? '').trim() || null,
          space_id: createSpaceId,
          service_permissions: payload.servicePermissions ?? [],
          kb_grants: payload.kbGrants ?? [],
          expires_at: expiresAt,
          client_request_id: clientRequestId,
          grant_source: grantSource,
          permissions: payload.permissions,
          ...confirmFields,
        });
        setSuccess({ open: true, plaintext: result.plaintext, idempotent: result.idempotent });
      }
      return true;
    } catch (err: unknown) {
      const errorMessage = translateOpenApiError(
        t,
        err,
        t('openApiKeys.operationFailed'),
      );
      setSubmitError(errorMessage);
      message.error(errorMessage);
      const reason = getApiErrorReason(err);
      if (
        reason === 'high_risk_confirmation_required' ||
        reason === 'write_confirmation_required'
      ) {
        const serverRisk = getApiErrorPendingPermissions(err);
        setPending((prev) =>
          prev
            ? {
                ...prev,
                risk: {
                  highRisk: unionCodes(prev.risk.highRisk, serverRisk.highRisk),
                  write: unionCodes(prev.risk.write, serverRisk.write),
                },
              }
            : prev,
        );
        return false;
      }
      setPending(null);
      return false;
    } finally {
      setSaving(false);
    }
  };

  const buildResourcePending = (
    values: EditorBasicValues,
    permissionList: string[],
  ): PendingSubmit => {
    const serialized = serializeResourcePermissions(resourceGrant, permissionMetaMap);
    const permissionsChanged = !samePermissionSet(permissionList, permissionBaseline);
    const resourceDirty =
      !resourceBaseline || !sameResourceDraft(resourceGrant, resourceBaseline);
    const includeResourcePermissions = !isEdit || resourceDirty || permissionsChanged;
    const includePermissions = !isEdit || permissionsChanged;
    const risk = collectAddedRiskPermissions(
      resourceGrant,
      isEdit ? record : null,
      permissionMetaMap,
    );
    const currentServiceIds = new Set<string>();
    const currentKbIds = new Set<string>();
    Object.keys(resourceGrant.nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.serviceId) currentServiceIds.add(parsed.serviceId);
      if (parsed.knowledgeBaseId) currentKbIds.add(parsed.knowledgeBaseId);
    });
    let added: { services: number; kbs: number } | null = null;
    if (isEdit && record) {
      const originalServiceIds = new Set<string>();
      const originalKbIds = new Set<string>();
      Object.keys(resourceBaseline?.nodes ?? {}).forEach((key) => {
        const parsed = parseResourceNodeKey(key);
        if (parsed.serviceId) originalServiceIds.add(parsed.serviceId);
        if (parsed.knowledgeBaseId) originalKbIds.add(parsed.knowledgeBaseId);
      });
      added = {
        services: Array.from(currentServiceIds).filter((id) => !originalServiceIds.has(id))
          .length,
        kbs: Array.from(currentKbIds).filter((id) => !originalKbIds.has(id)).length,
      };
    }
    return {
      values,
      mode: 'resource',
      isEdit,
      resourcePermissions: serialized,
      includePermissions,
      includeResourcePermissions,
      permissions: permissionList,
      counts: {
        services: currentServiceIds.size,
        kbs: currentKbIds.size,
      },
      added,
      risk,
    };
  };

  const handleSubmit = async () => {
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
    setSubmitError(null);

    if (isResourceModel) {
      if (Object.keys(resourceGrant.nodes).length === 0) {
        message.error(t('openApiKeys.grant.atLeastOne'));
        return;
      }
      if (permissionCatalog.loading || permissionCatalog.error) {
        message.error(t('openApiKeys.permissions.loadFailed'));
        return;
      }
      setPending(buildResourcePending(values, permissionCodes));
      return;
    }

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
    let added: { services: number; kbs: number } | null = null;
    if (isEdit && record) {
      const originalServices = new Set(
        (record.service_permissions ?? []).map((item) => item.service_id),
      );
      const originalKbIds = new Set(
        (record.kb_grants ?? []).map((item) => item.knowledge_base_id),
      );
      const addedServices = servicePermissions.filter(
        (item) => !originalServices.has(item.service_id),
      ).length;
      const addedKbs = new Set(
        kbGrants
          .map((item) => item.knowledge_base_id)
          .filter((kbId) => !originalKbIds.has(kbId)),
      ).size;
      added = { services: addedServices, kbs: addedKbs };
    }
    const legacyRisk = collectAddedRiskFromCodes(
      permissionCodes,
      isEdit ? permissionBaseline : [],
      permissionMetaMap,
    );
    const legacyHighRisk = new Set(legacyRisk.highRisk);
    const legacyWrite = new Set(legacyRisk.write);
    if (permissionCodes.includes('document.write')) {
      const previousWriteKeys = new Set(
        (record?.kb_grants ?? [])
          .filter((item) => item.can_write === 1)
          .map((item) => `${item.service_id}::${item.knowledge_base_id}`),
      );
      const addedWriteGrant = kbGrants.some(
        (item) =>
          item.can_write === 1 &&
          !previousWriteKeys.has(`${item.service_id}::${item.knowledge_base_id}`),
      );
      if (addedWriteGrant) {
        if (confirmationCodesForFlag('document.write', 'high_risk', permissionMetaMap)) {
          legacyHighRisk.add('document.write');
        }
        if (confirmationCodesForFlag('document.write', 'write', permissionMetaMap)) {
          legacyWrite.add('document.write');
        }
      }
    }
    setPending({
      values,
      mode: 'legacy',
      isEdit,
      servicePermissions,
      kbGrants,
      includePermissions: !samePermissionSet(permissionCodes, permissionBaseline),
      includeResourcePermissions: false,
      permissions: permissionCodes,
      counts: {
        services: servicePermissions.length,
        kbs: new Set(kbGrants.map((item) => item.knowledge_base_id)).size,
      },
      added,
      risk: {
        highRisk: sortPermissionCodes(Array.from(legacyHighRisk), permissionMetaMap),
        write: sortPermissionCodes(Array.from(legacyWrite), permissionMetaMap),
      },
    });
  };

  const handleConfirmSubmit = async () => {
    if (!pending) return;
    const flags = {
      highRisk: pending.risk.highRisk.length > 0,
      write: pending.risk.write.length > 0,
    };
    const ok = await executeSubmit(pending, flags);
    if (ok) {
      setPending(null);
      if (pending.mode === 'legacy') {
        message.success(t('openApiKeys.updateSuccess'));
        navigate(LIST_PATH);
      } else if (pending.isEdit) {
        message.success(t('openApiKeys.updateSuccess'));
        navigate(LIST_PATH);
      }
    }
  };

  const backToList = () => navigate(LIST_PATH);

  if (!canManage || !canGrant) {
    return (
      <>
        <PageHeader title={t('openApiKeys.pageTitle')} backTo={LIST_PATH} />
        <PageContent>
          <Result status="403" title={t('openApiKeys.forbidden')} />
        </PageContent>
      </>
    );
  }

  if (isEdit && loading) {
    return (
      <>
        <PageHeader title={t('openApiKeys.editorTitleEdit')} backTo={LIST_PATH} />
        <PageContent>
          <div className="open-api-key-editor-loading">
            <Spin />
          </div>
        </PageContent>
      </>
    );
  }

  if (isEdit && (loadError || record?.can_manage === false)) {
    return (
      <>
        <PageHeader title={t('openApiKeys.editorTitleEdit')} backTo={LIST_PATH} />
        <PageContent>
          <Result
            status={loadError ? 'error' : '403'}
            title={loadError || t('openApiKeys.forbidden')}
            extra={
              <Button type="primary" onClick={backToList}>
                {t('openApiKeys.backToList')}
              </Button>
            }
          />
        </PageContent>
      </>
    );
  }

  if (!isEdit && !createSpaceId) {
    return (
      <>
        <PageHeader title={t('openApiKeys.editorTitleCreate')} backTo={LIST_PATH} />
        <PageContent>
          <Result
            status="warning"
            title={t('openApiKeys.noSpaceSelected')}
            extra={
              <Button type="primary" onClick={backToList}>
                {t('openApiKeys.backToList')}
              </Button>
            }
          />
        </PageContent>
      </>
    );
  }

  return (
    <>
      <PageHeader
        title={isEdit ? t('openApiKeys.editorTitleEdit') : t('openApiKeys.editorTitleCreate')}
        backTo={LIST_PATH}
        extra={
          isEdit && SHOW_EDITOR_DOC_LINK ? (
            <Button
              type="link"
              icon={<FileTextOutlined />}
              style={{ marginLeft: 'auto' }}
              onClick={() => navigate(`${LIST_PATH}/api-docs`)}
            >
              {t('openApiKeys.apiDocLink')}
            </Button>
          ) : undefined
        }
      />
      <PageContent showCard={false} height="content" className="open-api-key-editor">
        <Form form={form} layout="vertical" disabled={saving}>
          <BasicInfoCard
            form={form}
            disabled={saving}
            existingKeys={existingKeys}
            excludeKeyId={isEdit ? record?.id : undefined}
          />
        </Form>

        {catalog.incomplete && (
          <Alert
            type="warning"
            showIcon
            title={t('openApiKeys.catalogIncomplete')}
            action={
              <Button size="small" onClick={catalog.reload}>
                {t('common.retry')}
              </Button>
            }
          />
        )}

        {isEdit && record?.permissions_initialized === false && (
          <Alert
            type="info"
            showIcon
            title={t('openApiKeys.permissions.compatHint')}
          />
        )}

        {submitError && (
          <Alert
            type="error"
            showIcon
            closable
            title={submitError}
            onClose={() => setSubmitError(null)}
          />
        )}

        <div className="open-api-key-editor-panels">
          <PermissionPanel
            categories={permissionCatalog.categories}
            total={permissionCatalog.total}
            value={permissionCodes}
            onChange={(next) => {
              setPermissionCodes(next);
              setSubmitError(null);
            }}
            disabled={saving}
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
          ) : isResourceModel ? (
            <ResourcePanel
              services={catalog.services}
              knowledgeBases={catalog.knowledgeBases}
              value={resourceGrant}
              onChange={handleResourceGrantChange}
              disabled={
                saving ||
                permissionCatalog.loading ||
                !!permissionCatalog.error
              }
              incomplete={catalog.incomplete}
              onReload={catalog.reload}
              defaultPermissions={permissionCodes}
              permissionNames={permissionNameMap}
              permissionMeta={permissionMetaMap}
              showFullGrant={false}
              onFullGrant={handleFullGrant}
            />
          ) : (
            <OpenApiGrantFields
              services={catalog.services}
              knowledgeBases={catalog.knowledgeBases}
              value={grant}
              onChange={handleGrantChange}
              kbScopeMode={kbScopeMode}
              onKbScopeModeChange={setKbScopeMode}
              disabled={saving}
              showKbSection={false}
            />
          )}
        </div>

        <div className="open-api-key-editor-footer">
          <span className="open-api-key-editor-summary">
            {t('openApiKeys.editorSummary', {
              permissions: permissionCodes.length,
              services: serviceCount,
              kbs: kbCount,
            })}
          </span>
          <Space size={12}>
            <Button onClick={backToList} disabled={saving}>
              {t('common.cancel')}
            </Button>
            <Button type="primary" loading={saving} onClick={() => void handleSubmit()}>
              {isEdit ? t('common.save') : t('openApiKeys.submitCreate')}
            </Button>
          </Space>
        </div>
      </PageContent>

      <Modal
        open={!!pending}
        title={t('openApiKeys.confirmTitle')}
        okText={t('openApiKeys.confirmOk')}
        cancelText={t('common.cancel')}
        confirmLoading={saving}
        onOk={() => void handleConfirmSubmit()}
        onCancel={() => {
          if (!saving) setPending(null);
        }}
        destroyOnHidden
      >
        {pending && (
          <div className="open-api-key-confirm-body">
            <Typography.Paragraph>
              {t('openApiKeys.confirmContent', {
                services: pending.counts.services,
                kbs: pending.counts.kbs,
              })}
            </Typography.Paragraph>
            {pending.added && (
              <Typography.Paragraph type="secondary">
                {t('openApiKeys.confirmEditAdded', {
                  services: pending.added.services,
                  kbs: pending.added.kbs,
                })}
              </Typography.Paragraph>
            )}
            {(pending.risk.highRisk.length > 0 || pending.risk.write.length > 0) && (
              <Alert
                type="warning"
                showIcon
                title={t('openApiKeys.riskConfirmTitle')}
                description={
                  <div>
                    {pending.risk.highRisk.length > 0 && (
                      <div>
                        {t('openApiKeys.riskHighPermissions', {
                          permissions: pending.risk.highRisk
                            .map((code) => permissionNameMap.get(code) ?? code)
                            .join('、'),
                        })}
                      </div>
                    )}
                    {pending.risk.write.length > 0 && (
                      <div>
                        {t('openApiKeys.riskWritePermissions', {
                          permissions: pending.risk.write
                            .map((code) => permissionNameMap.get(code) ?? code)
                            .join('、'),
                        })}
                      </div>
                    )}
                  </div>
                }
              />
            )}
          </div>
        )}
      </Modal>

      <OpenApiKeySuccessModal
        open={success.open}
        title={t('openApiKeys.createSuccessTitle')}
        plaintext={success.plaintext}
        idempotent={success.idempotent}
        onClose={() => {
          setSuccess({ open: false, plaintext: null, idempotent: false });
          backToList();
        }}
      />
    </>
  );
}
