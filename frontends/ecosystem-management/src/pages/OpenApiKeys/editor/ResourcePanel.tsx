import React, { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Checkbox, Input, Modal, Radio, Tag, Tooltip, message } from 'antd';
import {
  CaretRightOutlined,
  DownOutlined,
  ReloadOutlined,
  SearchOutlined,
} from '@ant-design/icons';
import { SectionCard } from '@jonex/shared-lib';
import type { OpenApiResourceType } from '@/api/openApiKeys';
import type { CatalogKb, CatalogService } from '../useOpenApiCatalog';
import {
  boundKbIdsOfServices,
  canSwitchToInherited,
  defaultPermissionsForType,
  isPermissionApplicableToType,
  parseResourceNodeKey,
  resourceDraftSummary,
  resourceNodeKey,
  sortPermissionCodes,
  syncReviewNodesWithGlobal,
  toggleKbDraft,
  toggleServiceDraft,
  updateNodePermissions,
  type OpenApiResourceDraft,
  type PermissionMetaMap,
  type ResourcePermissionNode,
} from '../resourcePermissions';

interface ResourcePanelProps {
  services: CatalogService[];
  knowledgeBases: CatalogKb[];
  value: OpenApiResourceDraft;
  onChange: (next: OpenApiResourceDraft, source?: 'manual' | 'full') => void;
  disabled?: boolean;
  /** 目录缺少权威知识库配对：禁用全量授权，避免漏库 */
  incomplete?: boolean;
  onReload?: () => void;
  /** 只读展示：保留搜索、筛选、展开与刷新，不可修改授权 */
  readOnly?: boolean;
  /** 目录中已不存在的授权服务（已删除/迁移/不可见） */
  missingServiceIds?: string[];
  /** 左侧已选中的接口权限码：作为各资源的默认权限 */
  defaultPermissions?: string[];
  /** 权限码 → 展示名（来自接口权限目录） */
  permissionNames?: Map<string, string>;
  /** 权限码 → resource_scopes / risk_level 等元数据 */
  permissionMeta?: PermissionMetaMap;
  /** 复核收窄：只减不增；隐藏全量授权入口，权限弹窗只允许取消 */
  narrowMode?: boolean;
  /** 是否展示「全量授权」入口（默认展示；编辑页暂不展示） */
  showFullGrant?: boolean;
  /** 复核收窄的原始授权快照：取消后重新勾选时按原快照恢复 */
  baselineDraft?: OpenApiResourceDraft;
  /** 全量授权确认后的统一编排回调（由编辑器同步全选接口权限与资源授权） */
  onFullGrant?: () => void;
  /** 隐藏「继承默认权限」页签，权限弹窗仅保留自定义权限（新建/编辑页使用） */
  hideInheritMode?: boolean;
  /** 继承态权限胶囊只展示数量，不展示「继承 · 」前缀（复核收窄页使用） */
  hideInheritLabel?: boolean;
}

const EMPTY_META: PermissionMetaMap = new Map();
const UNBOUND_GROUP_KEY = '__unbound_knowledge_bases__';

type PermissionMode = 'inherit' | 'custom';

interface PermissionModalState {
  key: string;
  name: string;
  resourceType: OpenApiResourceType;
  mode: PermissionMode;
  selected: string[];
  /** 切到继承态时保留未保存的自定义勾选，再切回自定义时恢复 */
  customSelected: string[];
}

/** 资源授权：按领域服务 / 知识库两类规范节点维护接口权限 */
export default function ResourcePanel({
  services,
  knowledgeBases,
  value,
  onChange,
  disabled,
  incomplete,
  onReload,
  readOnly,
  missingServiceIds,
  defaultPermissions = [],
  permissionNames,
  permissionMeta = EMPTY_META,
  narrowMode,
  showFullGrant = true,
  baselineDraft,
  onFullGrant,
  hideInheritMode = false,
  hideInheritLabel = false,
}: ResourcePanelProps) {
  const { t } = useTranslation();
  const [search, setSearch] = useState('');
  const [onlySelected, setOnlySelected] = useState(false);
  const [expanded, setExpanded] = useState<string[]>([]);
  const [permissionModal, setPermissionModal] = useState<PermissionModalState | null>(
    null,
  );
  const [fullGrantOpen, setFullGrantOpen] = useState(false);
  const [fullGrantAck, setFullGrantAck] = useState(false);

  const nodes = value.nodes;
  const permissionLabel = (codes: string[]) =>
    codes
      .map((code) => permissionNames?.get(code) ?? code)
      .join('、');

  const kbNameMap = useMemo(
    () => new Map(knowledgeBases.map((kb) => [kb.id, kb.name])),
    [knowledgeBases],
  );
  const query = search.trim().toLowerCase();

  const selectedKbIds = useMemo(() => {
    const set = new Set<string>();
    Object.keys(nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.resourceType === 'knowledge_base' && parsed.knowledgeBaseId) {
        set.add(parsed.knowledgeBaseId);
      }
    });
    return set;
  }, [nodes]);

  const selectedServiceIds = useMemo(() => {
    const set = new Set<string>();
    Object.keys(nodes).forEach((key) => {
      const parsed = parseResourceNodeKey(key);
      if (parsed.resourceType === 'service' && parsed.serviceId) {
        set.add(parsed.serviceId);
      }
    });
    return set;
  }, [nodes]);

  const summary = useMemo(() => resourceDraftSummary(value), [value]);

  const kbLabel = (service: CatalogService, kbId: string) =>
    service.kb_pairs.find((kb) => kb.id === kbId)?.name || kbNameMap.get(kbId) || kbId;
  // 目录返回的关联库即权威来源，不能再按另一份知识库清单过滤，否则会静默漏掉授权
  const boundKbIds = (service: CatalogService) => service.kb_ids;
  const serviceSelectedKbCount = (service: CatalogService) =>
    boundKbIds(service).filter((kbId) => selectedKbIds.has(kbId)).length;

  const boundKbSet = useMemo(() => boundKbIdsOfServices(services), [services]);
  const unboundKbs = useMemo(
    () => knowledgeBases.filter((kb) => !boundKbSet.has(kb.id)),
    [knowledgeBases, boundKbSet],
  );
  const selectedUnboundKbCount = unboundKbs.filter((kb) =>
    selectedKbIds.has(kb.id),
  ).length;

  const emit = (next: OpenApiResourceDraft, source?: 'manual' | 'full') => {
    if (disabled || readOnly) return;
    onChange(next, source);
  };

  const missingSet = useMemo(() => new Set(missingServiceIds ?? []), [missingServiceIds]);

  const finalizeToggle = (next: OpenApiResourceDraft) =>
    narrowMode
      ? syncReviewNodesWithGlobal(next, defaultPermissions, permissionMeta)
      : next;

  const toggleService = (service: CatalogService, checked: boolean) => {
    emit(
      finalizeToggle(
        toggleServiceDraft(value, service, checked, defaultPermissions, permissionMeta, {
          baseline: narrowMode ? baselineDraft : undefined,
          allServices: services,
        }),
      ),
    );
  };

  const toggleKb = (kbId: string, checked: boolean) => {
    emit(
      finalizeToggle(
        toggleKbDraft(value, kbId, checked, defaultPermissions, permissionMeta, {
          baseline: narrowMode ? baselineDraft : undefined,
        }),
      ),
    );
  };

  const selectableServices = services.filter((service) => service.selectable);

  const fullGrantKbCount = useMemo(() => {
    const kbIds = new Set<string>();
    selectableServices.forEach((service) => {
      service.kb_ids.forEach((kbId) => kbIds.add(kbId));
    });
    unboundKbs.forEach((kb) => kbIds.add(kb.id));
    return kbIds.size;
  }, [selectableServices, unboundKbs]);

  const fullGrantPermissionCount = useMemo(
    () =>
      Array.from(permissionMeta.values()).filter(
        (meta) => meta.implemented && meta.grantable,
      ).length,
    [permissionMeta],
  );

  const confirmFullGrant = () => {
    if (
      !fullGrantAck ||
      incomplete ||
      disabled ||
      readOnly ||
      narrowMode ||
      (selectableServices.length === 0 && fullGrantKbCount === 0) ||
      !onFullGrant
    ) {
      return;
    }
    onFullGrant();
    setFullGrantOpen(false);
    setFullGrantAck(false);
  };

  const isExpanded = (key: string) => !!query || onlySelected || expanded.includes(key);
  const toggleExpanded = (key: string) => {
    setExpanded((prev) =>
      prev.includes(key) ? prev.filter((id) => id !== key) : [...prev, key],
    );
  };

  const unboundGroupLabel = t('openApiKeys.resource.unboundGroup');
  const visibleUnboundKbs = useMemo(() => {
    const groupMatched = !!query && unboundGroupLabel.toLowerCase().includes(query);
    return unboundKbs.filter((kb) => {
      if (onlySelected && !selectedKbIds.has(kb.id)) return false;
      if (!query || groupMatched) return true;
      return kb.name.toLowerCase().includes(query);
    });
  }, [onlySelected, query, selectedKbIds, unboundGroupLabel, unboundKbs]);
  const showUnboundGroup =
    unboundKbs.length > 0 &&
    (!query || unboundGroupLabel.toLowerCase().includes(query) ||
      unboundKbs.some((kb) => kb.name.toLowerCase().includes(query))) &&
    (!onlySelected || selectedUnboundKbCount > 0);

  const visibleKbIds = (service: CatalogService) => {
    const serviceSelected = selectedServiceIds.has(service.id);
    let ids = boundKbIds(service);
    if (onlySelected) {
      ids = ids.filter((kbId) => serviceSelected && selectedKbIds.has(kbId));
    }
    if (query && !service.name.toLowerCase().includes(query)) {
      ids = ids.filter((kbId) => kbLabel(service, kbId).toLowerCase().includes(query));
    }
    return ids;
  };

  const rows = services.filter((service) => {
    if (onlySelected && !selectedServiceIds.has(service.id)) return false;
    if (!query) return true;
    if (service.name.toLowerCase().includes(query)) return true;
    return boundKbIds(service).some((kbId) =>
      kbLabel(service, kbId).toLowerCase().includes(query),
    );
  });

  const openPermissionModal = (
    key: string,
    name: string,
    resourceType: OpenApiResourceType,
  ) => {
    if (readOnly || disabled) return;
    const node = nodes[key];
    if (!node) return;
    const defaultCodes = defaultPermissionsForType(
      resourceType,
      defaultPermissions,
      permissionMeta,
    );
    const mode: PermissionMode = hideInheritMode || node.custom ? 'custom' : 'inherit';
    const nodeCodes = node.permissions.filter((code) =>
      isPermissionApplicableToType(code, resourceType, permissionMeta),
    );
    const customSelected = mode === 'custom' ? [...nodeCodes] : [...defaultCodes];
    setPermissionModal({
      key,
      name,
      resourceType,
      mode,
      selected: mode === 'inherit' ? [...defaultCodes] : [...customSelected],
      customSelected,
    });
  };

  const modalDefaultCodes = (modal: { resourceType: OpenApiResourceType }) =>
    defaultPermissionsForType(modal.resourceType, defaultPermissions, permissionMeta);

  const isSelectablePermission = (code: string) => {
    const meta = permissionMeta.get(code);
    return !meta || (meta.implemented && meta.grantable);
  };

  const isApplicablePermission = (
    code: string,
    resourceType: OpenApiResourceType,
  ) => isPermissionApplicableToType(code, resourceType, permissionMeta);

  const modalOptions = (modal: PermissionModalState): string[] => {
    const defaultCodes = modalDefaultCodes(modal);
    if (modal.mode === 'inherit') {
      return sortPermissionCodes(
        defaultCodes.filter(
          (code) =>
            isSelectablePermission(code) &&
            isApplicablePermission(code, modal.resourceType),
        ),
        permissionMeta,
      );
    }
    const node = nodes[modal.key];
    if (narrowMode) {
      return sortPermissionCodes(
        (node?.permissions ?? []).filter(
          (code) =>
            isSelectablePermission(code) &&
            isApplicablePermission(code, modal.resourceType),
        ),
        permissionMeta,
      );
    }
    return sortPermissionCodes(
      [...defaultCodes, ...(node?.permissions ?? [])].filter(
        (code) =>
          isSelectablePermission(code) &&
          isApplicablePermission(code, modal.resourceType),
      ),
      permissionMeta,
    );
  };

  /** 收窄场景切回继承前确认默认集合仍是当前生效权限的子集 */
  const resolveInheritSelection = (modal: PermissionModalState): string[] | null => {
    const defaultCodes = modalDefaultCodes(modal);
    if (!narrowMode) return defaultCodes;
    const node = nodes[modal.key];
    if (defaultCodes.length === 0) {
      message.error(t('openApiKeys.errorReasons.resource_permission_empty'));
      return null;
    }
    if (!canSwitchToInherited(defaultCodes, node?.permissions ?? [])) {
      message.error(t('openApiKeys.errorReasons.inherit_permissions_mismatch'));
      return null;
    }
    return defaultCodes;
  };

  const switchPermissionMode = (mode: PermissionMode) => {
    if (!permissionModal || permissionModal.mode === mode) return;
    if (hideInheritMode && mode === 'inherit') return;
    if (mode === 'inherit') {
      const defaultCodes = resolveInheritSelection(permissionModal);
      if (!defaultCodes) return;
      setPermissionModal({
        ...permissionModal,
        mode,
        selected: defaultCodes,
        customSelected: [...permissionModal.selected],
      });
      return;
    }
    setPermissionModal({
      ...permissionModal,
      mode,
      selected: [...permissionModal.customSelected],
    });
  };

  const restoreDefaultPermissions = () => {
    if (!permissionModal) return;
    const defaultCodes = resolveInheritSelection(permissionModal);
    if (!defaultCodes) return;
    if (hideInheritMode) {
      setPermissionModal({
        ...permissionModal,
        mode: 'custom',
        selected: defaultCodes,
        customSelected: defaultCodes,
      });
      return;
    }
    setPermissionModal({
      ...permissionModal,
      mode: 'inherit',
      selected: defaultCodes,
      customSelected:
        permissionModal.mode === 'custom'
          ? [...permissionModal.selected]
          : permissionModal.customSelected,
    });
  };

  const toggleModalPermission = (code: string, checked: boolean) => {
    setPermissionModal((prev) => {
      if (!prev || prev.mode === 'inherit') return prev;
      if (checked && !isApplicablePermission(code, prev.resourceType)) return prev;
      if (checked && narrowMode) {
        const node = nodes[prev.key];
        if (!(node?.permissions ?? []).includes(code)) return prev;
      }
      if (checked && !narrowMode) {
        const defaultCodes = modalDefaultCodes(prev);
        if (!defaultCodes.includes(code)) return prev;
      }
      const nextSelected = checked
        ? Array.from(new Set([...prev.selected, code]))
        : prev.selected.filter((item) => item !== code);
      return {
        ...prev,
        selected: nextSelected,
        customSelected: nextSelected,
      };
    });
  };

  const confirmPermissionModal = () => {
    if (!permissionModal) return;
    const defaultCodes = modalDefaultCodes(permissionModal);
    if (permissionModal.mode === 'inherit') {
      if (defaultCodes.length === 0) {
        message.warning(t('openApiKeys.resource.permissionRequired'));
        return;
      }
      if (narrowMode) {
        const node = nodes[permissionModal.key];
        if (!canSwitchToInherited(defaultCodes, node?.permissions ?? [])) {
          message.error(t('openApiKeys.errorReasons.inherit_permissions_mismatch'));
          return;
        }
      }
      emit(
        updateNodePermissions(
          value,
          permissionModal.key,
          defaultCodes,
          defaultCodes,
          permissionMeta,
          false,
        ),
      );
      setPermissionModal(null);
      return;
    }
    const selectedCodes = permissionModal.selected.filter((code) =>
      isApplicablePermission(code, permissionModal.resourceType),
    );
    if (selectedCodes.length === 0) {
      message.warning(t('openApiKeys.resource.permissionRequired'));
      return;
    }
    if (narrowMode) {
      const node = nodes[permissionModal.key];
      const original = new Set(node?.permissions ?? []);
      const extra = selectedCodes.filter((code) => !original.has(code));
      if (extra.length > 0) {
        message.error(t('openApiKeys.errorReasons.resource_permission_not_subset'));
        return;
      }
    }
    emit(
      updateNodePermissions(
        value,
        permissionModal.key,
        selectedCodes,
        defaultCodes,
        permissionMeta,
        true,
      ),
    );
    setPermissionModal(null);
  };

  const renderNodePermission = (
    key: string,
    resourceType: OpenApiResourceType,
    label?: string,
    options?: { hideWhenEmpty?: boolean },
  ) => {
    const node: ResourcePermissionNode | undefined = nodes[key];
    if (!node) return null;
    const defaultCodes = defaultPermissionsForType(
      resourceType,
      defaultPermissions,
      permissionMeta,
    );
    const effective = node.permissions;
    if (options?.hideWhenEmpty && effective.length === 0) return null;
    const showManage = narrowMode
      ? effective.length > 0 || defaultCodes.length > 0
      : defaultCodes.length > 0;
    if (readOnly) {
      // 详情页左侧已勾选适用于该资源的接口权限时，继承态的权限文本与左侧重复，不再展示
      if (!node.custom && defaultCodes.length > 0) return null;
      const customTag = node.custom ? (
        <Tag color="blue" className="open-api-key-editor-tag">
          {t('openApiKeys.permissions.customTag')}
        </Tag>
      ) : (
        <Tag className="open-api-key-editor-tag">
          {t('openApiKeys.permissions.inheritTag')}
        </Tag>
      );
      const text = effective.length
        ? permissionLabel(effective)
        : t('openApiKeys.resource.noApplicablePermissions');
      return (
        <span className="open-api-key-editor-kb-actions">
          {customTag}
          <Tooltip title={text}>
            <span className="open-api-key-editor-permission-text">{text}</span>
          </Tooltip>
        </span>
      );
    }
    const isEmpty = effective.length === 0;
    const stateLabel = node.custom
      ? t('openApiKeys.permissions.customTag')
      : t('openApiKeys.permissions.inheritTag');
    const capsuleText = isEmpty
      ? t('openApiKeys.resource.noApplicablePermissions')
      : (hideInheritMode || hideInheritLabel) && !node.custom
        ? t('openApiKeys.resource.permissionCount', { count: effective.length })
        : t('openApiKeys.resource.permissionCapsule', {
            state: stateLabel,
            count: effective.length,
          });
    const capsule = (
      <Button
        type="text"
        size="small"
        className={`open-api-key-node-permission-capsule${node.custom ? ' is-custom' : ' is-inherit'}${isEmpty ? ' is-empty' : ''}`}
        disabled={disabled || !showManage}
        aria-label={`${t('openApiKeys.resource.managePermissions')}：${label ?? key}`}
        onClick={() => openPermissionModal(key, label ?? key, resourceType)}
      >
        <span>{capsuleText}</span>
        {showManage && <DownOutlined className="open-api-key-node-permission-capsule-icon" />}
      </Button>
    );
    return (
      <span className="open-api-key-editor-kb-actions">
        {showManage ? (
          <Tooltip title={t('openApiKeys.resource.permissionCapsuleTooltip')}>
            {capsule}
          </Tooltip>
        ) : (
          capsule
        )}
      </span>
    );
  };

  const renderKbPermissions = (kbId: string, kbName: string) => {
    const kbKey = resourceNodeKey('knowledge_base', null, kbId);
    const kbNode = nodes[kbKey];
    if (!kbNode) return null;
    // 详情页左侧已勾选适用于该资源的接口权限时，继承态的权限文本与左侧重复，整组隐藏
    const hideInheritedKb =
      readOnly &&
      !kbNode.custom &&
      defaultPermissionsForType('knowledge_base', defaultPermissions, permissionMeta).length > 0;
    if (hideInheritedKb) return null;
    return (
      <span className="open-api-key-editor-kb-permissions">
        <span className="open-api-key-editor-permission-group">
          <span className="open-api-key-editor-permission-label">
            {t('openApiKeys.resource.kbPermissionLabel')}
          </span>
          {renderNodePermission(
            kbKey,
            'knowledge_base',
            `${kbName} · ${t('openApiKeys.resource.kbPermissionLabel')}`,
          )}
        </span>
      </span>
    );
  };

  const renderKbRow = (kbId: string, kbName: string, extraDisabled = false) => {
    const kbKey = resourceNodeKey('knowledge_base', null, kbId);
    const granted = selectedKbIds.has(kbId);
    const originallySelected = narrowMode ? !!baselineDraft?.nodes[kbKey] : true;
    return (
      <div className="open-api-key-editor-kb-row" key={kbId}>
        <Checkbox
          checked={granted}
          disabled={
            disabled ||
            readOnly ||
            extraDisabled ||
            (narrowMode && !granted && !originallySelected)
          }
          onChange={(event) => toggleKb(kbId, event.target.checked)}
        >
          {kbName}
        </Checkbox>
        {renderKbPermissions(kbId, kbName)}
      </div>
    );
  };

  return (
    <>
      <SectionCard
        title={t('openApiKeys.resource.title')}
        className="open-api-key-editor-panel"
        extra={
          <span className="open-api-key-editor-actions">
            <span className="open-api-key-editor-count">
              {t('openApiKeys.resource.counts', {
                services: summary.services,
                kbs: summary.kbs,
              })}
            </span>
            {onReload && (
              <Button
                type="link"
                size="small"
                icon={<ReloadOutlined />}
                disabled={disabled}
                onClick={onReload}
              >
                {t('common.refresh')}
              </Button>
            )}
          </span>
        }
      >
        {incomplete && (
          <Alert
            type="warning"
            showIcon
            title={t('openApiKeys.catalogIncomplete')}
            style={{ marginBottom: 12 }}
            action={
              onReload ? (
                <Button size="small" onClick={onReload} disabled={disabled}>
                  {t('common.retry')}
                </Button>
              ) : undefined
            }
          />
        )}
        <div className="open-api-key-editor-toolbar">
          <Input
            allowClear
            prefix={<SearchOutlined />}
            placeholder={t('openApiKeys.resource.search')}
            value={search}
            onChange={(event) => setSearch(event.target.value)}
            disabled={disabled}
          />
          {showFullGrant && !readOnly && !narrowMode && (
            <Tooltip title={t('openApiKeys.resource.fullGrantHint')}>
              <Button
                size="small"
                disabled={
                  disabled ||
                  incomplete ||
                  (selectableServices.length === 0 && fullGrantKbCount === 0)
                }
                onClick={() => {
                  setFullGrantAck(false);
                  setFullGrantOpen(true);
                }}
              >
                {t('openApiKeys.resource.fullGrant')}
              </Button>
            </Tooltip>
          )}
          <Checkbox
            checked={onlySelected}
            onChange={(event) => setOnlySelected(event.target.checked)}
            disabled={disabled}
          >
            {t('openApiKeys.onlySelected')}
          </Checkbox>
        </div>

        <div className="open-api-key-editor-list">
          {rows.length === 0 && !showUnboundGroup ? (
            <div className="open-api-key-editor-empty">
              {t('openApiKeys.resource.empty')}
              {onReload && (
                <Button
                  type="link"
                  size="small"
                  icon={<ReloadOutlined />}
                  disabled={disabled}
                  onClick={onReload}
                >
                  {t('common.refresh')}
                </Button>
              )}
            </div>
          ) : (
            <>
              {rows.map((service) => {
              const selected = selectedServiceIds.has(service.id);
              const kbIds = visibleKbIds(service);
              const boundCount = boundKbIds(service).length;
              const serviceKey = resourceNodeKey('service', service.id, null);
              return (
                <div key={service.id}>
                  <div className="open-api-key-editor-row">
                    <Button
                      type="text"
                      size="small"
                      className="open-api-key-editor-chevron"
                      icon={
                        <CaretRightOutlined
                          rotate={isExpanded(service.id) ? 90 : 0}
                          style={{ transition: 'transform 0.15s' }}
                        />
                      }
                      onClick={() => toggleExpanded(service.id)}
                      disabled={disabled || boundCount === 0}
                    />
                    <Checkbox
                      checked={selected}
                      disabled={
                        disabled ||
                        readOnly ||
                        (narrowMode
                          ? !baselineDraft?.nodes[serviceKey] &&
                            !Object.keys(baselineDraft?.nodes ?? {}).some(
                              (key) =>
                                parseResourceNodeKey(key).serviceId === service.id,
                            )
                          : !selected && !service.selectable)
                      }
                      onChange={(event) => toggleService(service, event.target.checked)}
                    />
                    <span className="open-api-key-editor-row-name">
                      {service.name}
                      {missingSet.has(service.id) ? (
                        <Tag color="warning" className="open-api-key-editor-tag">
                          {t('openApiKeys.serviceNotFound')}
                        </Tag>
                      ) : (
                        !service.selectable && (
                          <Tag className="open-api-key-editor-tag">
                            {t('openApiKeys.grant.serviceUnavailable')}
                          </Tag>
                        )
                      )}
                    </span>
                    {renderNodePermission(
                      serviceKey,
                      'service',
                      service.name,
                      { hideWhenEmpty: true },
                    )}
                    <span className="open-api-key-editor-count">
                      {t('openApiKeys.resource.kbCount', {
                        selected: serviceSelectedKbCount(service),
                        total: boundCount,
                      })}
                    </span>
                  </div>
                  {isExpanded(service.id) && (
                    <div className="open-api-key-editor-kb-list">
                      {kbIds.length === 0 ? (
                        <div className="open-api-key-editor-empty">
                          {t('openApiKeys.resource.emptyKbs')}
                        </div>
                      ) : (
                        kbIds.map((kbId) =>
                          renderKbRow(kbId, kbLabel(service, kbId), !selected),
                        )
                      )}
                    </div>
                  )}
                </div>
              );
            })}
              {showUnboundGroup && (
                <div className="open-api-key-editor-unbound-group">
                  <div className="open-api-key-editor-row open-api-key-editor-unbound-row">
                    <Button
                      type="text"
                      size="small"
                      className="open-api-key-editor-chevron"
                      icon={
                        <CaretRightOutlined
                          rotate={isExpanded(UNBOUND_GROUP_KEY) ? 90 : 0}
                          style={{ transition: 'transform 0.15s' }}
                        />
                      }
                      onClick={() => toggleExpanded(UNBOUND_GROUP_KEY)}
                      disabled={disabled}
                    />
                    <Tooltip title={t('openApiKeys.resource.unboundHint')}>
                      <span className="open-api-key-editor-row-name">
                        {unboundGroupLabel}
                      </span>
                    </Tooltip>
                    <span className="open-api-key-editor-count">
                      {t('openApiKeys.resource.unboundCount', {
                        selected: selectedUnboundKbCount,
                        total: unboundKbs.length,
                      })}
                    </span>
                  </div>
                  {isExpanded(UNBOUND_GROUP_KEY) && (
                    <div className="open-api-key-editor-kb-list">
                      {visibleUnboundKbs.length === 0 ? (
                        <div className="open-api-key-editor-empty">
                          {t('openApiKeys.resource.unboundEmpty')}
                        </div>
                      ) : (
                        visibleUnboundKbs.map((kb) => renderKbRow(kb.id, kb.name))
                      )}
                    </div>
                  )}
                </div>
              )}
            </>
          )}
        </div>
      </SectionCard>
      <Modal
        open={!!permissionModal}
        title={t('openApiKeys.resource.permissionModalTitle')}
        onCancel={() => setPermissionModal(null)}
        destroyOnHidden
        footer={
          permissionModal ? (
            <div className="open-api-key-resource-permission-footer">
              <Button type="link" size="small" onClick={restoreDefaultPermissions}>
                {t('openApiKeys.resource.restoreDefault')}
              </Button>
              <div className="open-api-key-resource-permission-actions">
                <Button onClick={() => setPermissionModal(null)}>{t('common.cancel')}</Button>
                <Button type="primary" onClick={confirmPermissionModal}>
                  {t('common.confirm')}
                </Button>
              </div>
            </div>
          ) : null
        }
      >
        {permissionModal && (
          <div className="open-api-key-resource-permission-body">
            <div className="open-api-key-resource-permission-name">{permissionModal.name}</div>
            <div className="open-api-key-resource-permission-mode">
              <Radio.Group
                value={permissionModal.mode}
                onChange={(event) =>
                  switchPermissionMode(event.target.value as PermissionMode)
                }
              >
                {!hideInheritMode && (
                  <Radio.Button value="inherit">
                    {t('openApiKeys.resource.permissionModeInherit')}
                  </Radio.Button>
                )}
                <Radio.Button value="custom">
                  {t('openApiKeys.resource.permissionModeCustom')}
                </Radio.Button>
              </Radio.Group>
              <div className="open-api-key-editor-hint">
                {permissionModal.mode === 'inherit'
                  ? t('openApiKeys.resource.permissionModeInheritHint')
                  : t('openApiKeys.resource.permissionModeCustomHint')}
              </div>
            </div>
            {modalOptions(permissionModal).length === 0 ? (
              <div className="open-api-key-editor-empty">
                {t('openApiKeys.resource.noApplicablePermissions')}
              </div>
            ) : (
              <div className="open-api-key-resource-permission-list">
                {modalOptions(permissionModal).map((code) => {
                  const defaultCodes = modalDefaultCodes(permissionModal);
                  const checkable = narrowMode
                    ? (nodes[permissionModal.key]?.permissions ?? []).includes(code)
                    : defaultCodes.includes(code);
                  const checked =
                    permissionModal.mode === 'inherit'
                      ? defaultCodes.includes(code)
                      : permissionModal.selected.includes(code);
                  return (
                    <Checkbox
                      key={code}
                      checked={checked}
                      disabled={
                        permissionModal.mode === 'inherit' ||
                        (!checkable && !permissionModal.selected.includes(code))
                      }
                      onChange={(event) => toggleModalPermission(code, event.target.checked)}
                    >
                      {permissionNames?.get(code) ?? code}
                    </Checkbox>
                  );
                })}
              </div>
            )}
            {narrowMode && (
              <div className="open-api-key-editor-hint">
                {t('openApiKeys.permissions.narrowHint')}
              </div>
            )}
          </div>
        )}
      </Modal>
      <Modal
        open={fullGrantOpen}
        title={t('openApiKeys.resource.fullGrantTitle')}
        onCancel={() => {
          setFullGrantOpen(false);
          setFullGrantAck(false);
        }}
        okText={t('openApiKeys.resource.fullGrantConfirm')}
        cancelText={t('common.cancel')}
        okButtonProps={{ disabled: !fullGrantAck || !!incomplete, danger: true }}
        onOk={confirmFullGrant}
        destroyOnHidden
      >
        <div className="open-api-key-resource-full-grant">
          <p>
            {t('openApiKeys.resource.fullGrantDesc', {
              permissions: fullGrantPermissionCount,
              services: selectableServices.length,
              kbs: fullGrantKbCount,
            })}
          </p>
          <Alert type="warning" showIcon title={t('openApiKeys.resource.fullGrantRisk')} />
          <Checkbox
            checked={fullGrantAck}
            onChange={(event) => setFullGrantAck(event.target.checked)}
          >
            {t('openApiKeys.resource.fullGrantAck')}
          </Checkbox>
        </div>
      </Modal>
    </>
  );
}
