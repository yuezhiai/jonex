import React, { useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Radio, Select, Switch, Table, Tag, Typography } from 'antd';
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
  onChange: (value: OpenApiGrantValue) => void;
  disabled?: boolean;
}

const PERMISSION_LEVELS: OpenApiPermissionLevel[] = ['call', 'view'];

/** 开放 API 授权区：服务档位 + 服务×知识库授权 + 知识写入 */
export default function OpenApiGrantFields({
  services,
  knowledgeBases,
  value,
  kbScopeMode,
  onKbScopeModeChange,
  onChange,
  disabled,
}: OpenApiGrantFieldsProps) {
  const { t } = useTranslation();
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
        if (kbNameMap.has(kbId)) keys.push(grantKey(serviceId, kbId));
      });
    });
    return Array.from(new Set(keys));
  };

  const allSelectedKeys = allKeysFor(value.selectedServices);
  const kbOptions = allSelectedKeys.map((key) => {
    const { serviceId, kbId } = parseGrantKey(key);
    return {
      value: key,
      label: `${kbNameMap.get(kbId) ?? kbId}（${serviceMap.get(serviceId)?.name ?? serviceId}）`,
    };
  });
  const writableKeys = allSelectedKeys.filter(
    (key) => value.selectedServices[parseGrantKey(key).serviceId] === 'call',
  );
  const writeOptions = writableKeys.map((key) => {
    const { serviceId, kbId } = parseGrantKey(key);
    return {
      value: key,
      label: `${kbNameMap.get(kbId) ?? kbId}（${serviceMap.get(serviceId)?.name ?? serviceId}）`,
    };
  });

  const applyServiceChange = (
    selectedServices: Record<string, OpenApiPermissionLevel>,
    allowedKeys: string[],
    writeKeys: string[],
  ) => {
    const allowed = kbScopeMode === 'all' ? allKeysFor(selectedServices) : allowedKeys;
    onChange({
      ...value,
      selectedServices,
      allowedKeys: allowed,
      writeKeys: writeKeys.filter((key) => allowed.includes(key)),
    });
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

  const changeLevel = (serviceId: string, level: OpenApiPermissionLevel) => {
    const selectedServices = { ...value.selectedServices, [serviceId]: level };
    const writeKeys =
      level === 'view'
        ? value.writeKeys.filter((key) => parseGrantKey(key).serviceId !== serviceId)
        : value.writeKeys;
    applyServiceChange(selectedServices, value.allowedKeys, writeKeys);
  };

  const changeScopeMode = (mode: KbScopeMode) => {
    onKbScopeModeChange(mode);
    if (mode === 'all') {
      onChange({
        ...value,
        allowedKeys: allSelectedKeys,
        writeKeys: value.writeKeys.filter((key) => allSelectedKeys.includes(key)),
      });
    }
  };

  const changeAllowedKeys = (keys: string[]) => {
    onChange({ ...value, allowedKeys: keys, writeKeys: value.writeKeys.filter((k) => keys.includes(k)) });
  };

  const changeWriteEnabled = (enabled: boolean) => {
    onChange({ ...value, writeEnabled: enabled, writeKeys: enabled ? value.writeKeys : [] });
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
    {
      title: t('openApiKeys.grant.permission'),
      key: 'permission',
      width: 130,
      render: (_: unknown, service) => (
        <Select
          size="small"
          style={{ width: 110 }}
          disabled={disabled || !value.selectedServices[service.id]}
          value={value.selectedServices[service.id]}
          onChange={(level: OpenApiPermissionLevel) => changeLevel(service.id, level)}
          options={PERMISSION_LEVELS.map((level) => ({
            value: level,
            label:
              level === 'call'
                ? t('openApiKeys.grant.permissionCall')
                : t('openApiKeys.grant.permissionView'),
          }))}
        />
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
            value={value.allowedKeys}
            onChange={changeAllowedKeys}
            options={kbOptions}
            placeholder={t('openApiKeys.grant.kbPlaceholder')}
            optionFilterProp="label"
            disabled={disabled}
          />
        ) : (
          <Typography.Text type="secondary">
            {t('openApiKeys.grant.kbAllHint', { count: allSelectedKeys.length })}
          </Typography.Text>
        )}
      </SectionCard>

      <SectionCard
        title={t('openApiKeys.grant.writeSection')}
        extra={
          <Switch
            checked={value.writeEnabled}
            disabled={disabled}
            onChange={changeWriteEnabled}
          />
        }
        description={t('openApiKeys.grant.writeHint')}
      >
        {value.writeEnabled && (
          <Select
            mode="multiple"
            allowClear
            style={{ width: '100%' }}
            value={value.writeKeys.filter((key) => writableKeys.includes(key))}
            onChange={(keys) => onChange({ ...value, writeKeys: keys })}
            options={writeOptions}
            placeholder={t('openApiKeys.grant.writePlaceholder')}
            optionFilterProp="label"
            disabled={disabled}
          />
        )}
      </SectionCard>
    </div>
  );
}
