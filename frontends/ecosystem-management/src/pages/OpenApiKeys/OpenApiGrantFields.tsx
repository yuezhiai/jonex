import React, { useEffect, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Button,
  Checkbox,
  Radio,
  Select,
  Table,
  Tag,
  Tooltip,
  Typography,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { SectionCard } from '@jonex/shared-lib';
import type { KnowledgeBaseBrief } from '@/api/spaces';
import type { OpenApiPermissionLevel } from '@/api/openApiKeys';
import type { CatalogService } from './useOpenApiCatalog';
import { grantKey, parseGrantKey, type KbScopeMode, type OpenApiGrantValue } from './types';
import './index.css';

interface OpenApiGrantFieldsProps {
  services: CatalogService[];
  knowledgeBases: KnowledgeBaseBrief[];
  value: OpenApiGrantValue;
  kbScopeMode: KbScopeMode;
  onKbScopeModeChange: (mode: KbScopeMode) => void;
  /** source 标记本次变更是否来自「全量授权」，供提交时写入审计字段 */
  onChange: (value: OpenApiGrantValue, source?: 'manual' | 'full') => void;
  disabled?: boolean;
  /** 是否展示「全量授权」入口；复核收窄场景不展示 */
  showFullGrant?: boolean;
  /** 是否展示「允许知识库」区域；编辑已有 Key 时不展示 */
  showKbSection?: boolean;
  /** 收窄上限：只允许保留这些服务×知识库组合，不能新增 */
  maxKeys?: string[];
}

/** 开放 API 授权区：服务档位 + 服务×知识库授权 + 知识写入 */
export default function OpenApiGrantFields({
  services,
  knowledgeBases,
  value,
  kbScopeMode,
  onKbScopeModeChange,
  onChange,
  disabled,
  showFullGrant = true,
  showKbSection = true,
  maxKeys,
}: OpenApiGrantFieldsProps) {
  const { t } = useTranslation();
  const maxKeySet = useMemo(() => (maxKeys ? new Set(maxKeys) : null), [maxKeys]);
  const isAllowedKey = (key: string) => !maxKeySet || maxKeySet.has(key);
  const kbNameMap = useMemo(
    () => new Map(knowledgeBases.map((kb) => [kb.id, kb.name])),
    [knowledgeBases],
  );
  const serviceMap = useMemo(
    () => new Map(services.map((service) => [service.id, service])),
    [services],
  );

  const allKeysFor = (selected: Record<string, OpenApiPermissionLevel>): string[] => {
    const keys: string[] = [];
    Object.keys(selected).forEach((serviceId) => {
      (serviceMap.get(serviceId)?.kb_ids ?? []).forEach((kbId) => {
        const key = grantKey(serviceId, kbId);
        if (kbNameMap.has(kbId) && isAllowedKey(key)) keys.push(key);
      });
    });
    return Array.from(new Set(keys));
  };

  /**
   * 已勾选服务中，每个知识库被哪些服务绑定。
   * 下拉按**知识库**去重展示；保存时再展开成服务 × 知识库授权。
   */
  const boundServicesByKb = useMemo(() => {
    const map = new Map<string, string[]>();
    Object.keys(value.selectedServices).forEach((serviceId) => {
      (serviceMap.get(serviceId)?.kb_ids ?? []).forEach((kbId) => {
        if (!kbNameMap.has(kbId)) return;
        if (maxKeySet && !maxKeySet.has(grantKey(serviceId, kbId))) return;
        const bound = map.get(kbId) ?? [];
        bound.push(serviceId);
        map.set(kbId, bound);
      });
    });
    return map;
  }, [value.selectedServices, serviceMap, kbNameMap, maxKeySet]);

  const allSelectedKeys = allKeysFor(value.selectedServices);
  const selectableServices = useMemo(
    () => services.filter((service) => service.selectable),
    [services],
  );

  /** 把知识库集合展开为「选中服务 × 知识库」的授权键（只展开实际绑定该库的服务） */
  const expandAllowedForKbIds = (
    kbIds: Iterable<string>,
    selectedServices: Record<string, OpenApiPermissionLevel>,
  ): string[] => {
    const keys: string[] = [];
    Array.from(kbIds).forEach((kbId) => {
      if (!kbNameMap.has(kbId)) return;
      Object.keys(selectedServices).forEach((serviceId) => {
        const key = grantKey(serviceId, kbId);
        if (
          (serviceMap.get(serviceId)?.kb_ids ?? []).includes(kbId) &&
          isAllowedKey(key)
        ) {
          keys.push(key);
        }
      });
    });
    return keys;
  };

  /** 编辑回显的一次性收敛：历史授权可能只落在部分绑定服务上，按 KB 级语义补齐 */
  const normalizedRef = useRef(false);
  useEffect(() => {
    if (normalizedRef.current || services.length === 0) return;
    normalizedRef.current = true;
    if (value.allowedKeys.length === 0) return;
    const kbIds = new Set(value.allowedKeys.map((key) => parseGrantKey(key).kbId));
    const normalized = expandAllowedForKbIds(kbIds, value.selectedServices);
    const same =
      normalized.length === value.allowedKeys.length &&
      normalized.every((key) => value.allowedKeys.includes(key));
    if (!same) {
      const writeKeys = value.writeKeys.filter((key) => normalized.includes(key));
      onChange({
        ...value,
        allowedKeys: normalized,
        writeKeys,
        writeEnabled: writeKeys.length > 0,
      });
    }
    // 仅依赖 catalog 就绪；value 由父组件持有，收敛后不再重跑
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [services.length]);

  /**
   * 单个知识库选项文案：只显示 KB 名；被多个服务绑定时附服务名，明确影响面。
   * 写入区传 level='call'：view 档不参与写入，不应计入写影响面。
   */
  const kbLabel = (kbId: string, level?: OpenApiPermissionLevel): string => {
    const kbName = kbNameMap.get(kbId) ?? kbId;
    const serviceNames = (boundServicesByKb.get(kbId) ?? [])
      .filter((serviceId) => !level || value.selectedServices[serviceId] === level)
      .map((serviceId) => serviceMap.get(serviceId)?.name ?? serviceId);
    return serviceNames.length > 1
      ? `${kbName}（${serviceNames.join('、')}）`
      : kbName;
  };

  const kbOptions = Array.from(boundServicesByKb.keys()).map((kbId) => ({
    value: kbId,
    label: kbLabel(kbId),
  }));
  const selectedKbIds = Array.from(
    new Set(value.allowedKeys.map((key) => parseGrantKey(key).kbId)),
  );

  const commit = (patch: Partial<OpenApiGrantValue>, source?: 'manual' | 'full') => {
    const next = { ...value, ...patch };
    onChange({ ...next, writeEnabled: next.writeKeys.length > 0 }, source);
  };

  const applyServiceChange = (
    selectedServices: Record<string, OpenApiPermissionLevel>,
    allowedKeys: string[],
    writeKeys: string[],
  ) => {
    // 指定模式下按 KB 级语义重新展开：新勾选的服务若也绑定已选 KB，自动一并授权
    const allowed =
      kbScopeMode === 'all'
        ? allKeysFor(selectedServices)
        : expandAllowedForKbIds(
            new Set(allowedKeys.map((key) => parseGrantKey(key).kbId)),
            selectedServices,
          );
    commit({
      selectedServices,
      allowedKeys: allowed,
      writeKeys: writeKeys.filter((key) => allowed.includes(key)),
    });
  };

  /**
   * 全量授权：勾选当前空间全部可用服务，并授权它们的全部关联知识库。
   * 知识库范围切到「全部知识库」，之后可直接切到「指定知识库」看明细、做收窄。
   * 已选的 view 档服务保持原档位（尊重此前的主动收敛）；写入默认关闭，落库 can_write=0。
   */
  const applyFullGrant = () => {
    const selectedServices = { ...value.selectedServices };
    selectableServices.forEach((service) => {
      if (!selectedServices[service.id]) selectedServices[service.id] = 'call';
    });
    onKbScopeModeChange('all');
    commit(
      {
        selectedServices,
        allowedKeys: allKeysFor(selectedServices),
        writeEnabled: false,
        writeKeys: [],
      },
      'full',
    );
  };

  const toggleService = (serviceId: string, checked: boolean) => {
    const selectedServices = { ...value.selectedServices };
    if (checked) selectedServices[serviceId] = 'call';
    else delete selectedServices[serviceId];
    const allowedKeys = value.allowedKeys.filter(
      (key) => parseGrantKey(key).serviceId !== serviceId,
    );
    const writeKeys = value.writeKeys.filter(
      (key) => parseGrantKey(key).serviceId !== serviceId,
    );
    applyServiceChange(selectedServices, allowedKeys, writeKeys);
  };

  const changeScopeMode = (mode: KbScopeMode) => {
    onKbScopeModeChange(mode);
    if (mode === 'all') {
      commit({
        allowedKeys: allSelectedKeys,
        writeKeys: value.writeKeys.filter((key) => allSelectedKeys.includes(key)),
      });
    }
  };

  /** 选中的知识库展开到所有绑定它的已勾选服务（服务 × 库授权在提交时由 toKbGrants 生成） */
  const changeAllowedKbIds = (kbIds: string[]) => {
    const keys = expandAllowedForKbIds(kbIds, value.selectedServices);
    commit({
      allowedKeys: keys,
      writeKeys: value.writeKeys.filter((key) => keys.includes(key)),
    });
  };

  const serviceColumns: ColumnsType<CatalogService> = [
    {
      title: t('openApiKeys.grant.select'),
      key: 'select',
      width: 56,
      render: (_: unknown, service) => {
        const selected = !!value.selectedServices[service.id];
        return (
          <Checkbox
            checked={selected}
            disabled={disabled || (!selected && !service.selectable)}
            onChange={(event) => toggleService(service.id, event.target.checked)}
          />
        );
      },
    },
    {
      title: t('openApiKeys.grant.serviceName'),
      key: 'name',
      render: (_: unknown, service) => (
        <span>
          {service.name}
          {!service.selectable && (
            <Tag style={{ marginInlineStart: 8 }}>{t('openApiKeys.grant.serviceUnavailable')}</Tag>
          )}
        </span>
      ),
    },
  ];

  return (
    <div className="open-api-key-grant-stack">
      <SectionCard
        title={t('openApiKeys.grant.serviceSection')}
        hint={t('openApiKeys.grant.selectedCount', {
          count: Object.keys(value.selectedServices).length,
        })}
        extra={
          showFullGrant ? (
            <Tooltip title={t('openApiKeys.grant.fullGrantHint')}>
              <Button
                size="small"
                disabled={disabled || selectableServices.length === 0}
                onClick={applyFullGrant}
              >
                {t('openApiKeys.grant.fullGrant')}
              </Button>
            </Tooltip>
          ) : undefined
        }
        description={t('openApiKeys.grant.serviceHint')}
      >
        <Table
          rowKey="id"
          columns={serviceColumns}
          dataSource={services}
          pagination={false}
          size="small"
          scroll={{ y: 260 }}
          locale={{ emptyText: t('openApiKeys.grant.emptyServices') }}
        />
      </SectionCard>

      {showKbSection && (
        <SectionCard title={t('openApiKeys.grant.kbSection')}>
          <Radio.Group
            value={kbScopeMode}
            onChange={(event) => changeScopeMode(event.target.value)}
            style={{ marginBottom: 12 }}
            disabled={disabled}
          >
            <Radio.Button value="specified">{t('openApiKeys.grant.kbSpecified')}</Radio.Button>
            <Radio.Button value="all">{t('openApiKeys.grant.kbAll')}</Radio.Button>
          </Radio.Group>
          {kbScopeMode === 'specified' ? (
            <Select
              mode="multiple"
              allowClear
              style={{ width: '100%' }}
              value={selectedKbIds}
              onChange={changeAllowedKbIds}
              options={kbOptions}
              placeholder={t('openApiKeys.grant.kbPlaceholder')}
              optionFilterProp="label"
              disabled={disabled}
            />
          ) : (
            <Typography.Text type="secondary">
              {t('openApiKeys.grant.kbAllHint', { count: boundServicesByKb.size })}
            </Typography.Text>
          )}
        </SectionCard>
      )}

    </div>
  );
}
