import React from 'react';
import { useTranslation } from 'react-i18next';
import { Checkbox, Radio, Select, Switch, Table, Typography } from 'antd';
import type { ColumnsType } from 'antd/es/table';
import type {
  KeyEditorKnowledgeBase,
  KeyEditorService,
  ServicePermissionLevel,
} from './types';

interface AuthorizationFieldsProps {
  services: KeyEditorService[];
  knowledgeBases: KeyEditorKnowledgeBase[];
  selected: Record<string, ServicePermissionLevel>;
  onSelectedChange: (next: Record<string, ServicePermissionLevel>) => void;
  kbScopeMode: 'specified' | 'all';
  onKbScopeModeChange: (mode: 'specified' | 'all') => void;
  allowedKbIds: string[];
  onAllowedKbIdsChange: (ids: string[]) => void;
  writeEnabled: boolean;
  onWriteEnabledChange: (enabled: boolean) => void;
  writeKbIds: string[];
  onWriteKbIdsChange: (ids: string[]) => void;
}

const SERVICE_PERMISSIONS: ServicePermissionLevel[] = ['view', 'call'];

/** 授权区：领域服务 + 允许知识库 + 知识写入 */
export default function AuthorizationFields({
  services,
  knowledgeBases,
  selected,
  onSelectedChange,
  kbScopeMode,
  onKbScopeModeChange,
  allowedKbIds,
  onAllowedKbIdsChange,
  writeEnabled,
  onWriteEnabledChange,
  writeKbIds,
  onWriteKbIdsChange,
}: AuthorizationFieldsProps) {
  const { t } = useTranslation();
  const showToolColumn = services.some((service) => !!service.tool);
  const selectedCount = services.filter((service) => !!selected[service.id]).length;
  const kbOptions = knowledgeBases.map((kb) => ({ value: kb.id, label: kb.name }));

  const permissionLabel = (value: ServicePermissionLevel) =>
    value === 'call' ? t('keyEditor.permissionCall') : t('keyEditor.permissionView');

  const serviceColumns: ColumnsType<KeyEditorService> = [
    {
      title: t('keyEditor.selectColumn'),
      key: 'select',
      width: 60,
      render: (_: unknown, service) => (
        <Checkbox
          checked={!!selected[service.id]}
          onChange={(event) => {
            const next = { ...selected };
            if (event.target.checked) next[service.id] = 'view';
            else delete next[service.id];
            onSelectedChange(next);
          }}
        />
      ),
    },
    {
      title: t('keyEditor.serviceName'),
      dataIndex: 'name',
      key: 'name',
    },
    ...(showToolColumn
      ? [
          {
            title: t('keyEditor.toolColumn'),
            dataIndex: 'tool',
            key: 'tool',
            render: (value: string | null | undefined) => value || '-',
          } as ColumnsType<KeyEditorService>[number],
        ]
      : []),
    {
      title: t('keyEditor.permissionLabel'),
      key: 'permission',
      width: 130,
      render: (_: unknown, service) => (
        <Select
          size="small"
          style={{ width: 110 }}
          value={selected[service.id]}
          disabled={!selected[service.id]}
          onChange={(value: ServicePermissionLevel) =>
            onSelectedChange({ ...selected, [service.id]: value })
          }
          options={SERVICE_PERMISSIONS.map((value) => ({
            value,
            label: permissionLabel(value),
          }))}
        />
      ),
    },
  ];

  return (
    <>
      <section className="key-editor-card">
        <div className="key-editor-card-head">
          <span className="key-editor-card-title">{t('keyEditor.serviceSection')}</span>
          <span className="key-editor-count">{t('keyEditor.selectedCount', { count: selectedCount })}</span>
        </div>
        <Typography.Paragraph type="secondary" className="key-editor-hint">
          {t('keyEditor.serviceHint')}
        </Typography.Paragraph>
        <Table
          rowKey="id"
          columns={serviceColumns}
          dataSource={services}
          pagination={false}
          size="small"
          scroll={{ y: 280 }}
          locale={{ emptyText: t('keyEditor.emptyServices') }}
        />
      </section>

      <section className="key-editor-card">
        <div className="key-editor-card-title">{t('keyEditor.kbSection')}</div>
        <Radio.Group
          value={kbScopeMode}
          onChange={(event) => onKbScopeModeChange(event.target.value)}
          style={{ marginBottom: 12 }}
        >
          <Radio.Button value="specified">{t('keyEditor.kbSpecified')}</Radio.Button>
          <Radio.Button value="all">{t('keyEditor.kbAll')}</Radio.Button>
        </Radio.Group>
        {kbScopeMode === 'specified' ? (
          <Select
            mode="multiple"
            allowClear
            style={{ width: '100%' }}
            value={allowedKbIds}
            onChange={onAllowedKbIdsChange}
            options={kbOptions}
            placeholder={t('keyEditor.kbSelectPlaceholder')}
            optionFilterProp="label"
          />
        ) : (
          <Typography.Paragraph type="secondary" className="key-editor-hint">
            {t('keyEditor.kbAllHint')}
          </Typography.Paragraph>
        )}
      </section>

      <section className="key-editor-card">
        <div className="key-editor-card-head">
          <span className="key-editor-card-title">{t('keyEditor.writeSection')}</span>
          <Switch checked={writeEnabled} onChange={onWriteEnabledChange} />
        </div>
        <Typography.Paragraph type="secondary" className="key-editor-hint">
          {t('keyEditor.writeHint')}
        </Typography.Paragraph>
        {writeEnabled && (
          <Select
            mode="multiple"
            allowClear
            style={{ width: '100%' }}
            value={writeKbIds}
            onChange={onWriteKbIdsChange}
            options={kbOptions}
            placeholder={t('keyEditor.writeSelectPlaceholder')}
            optionFilterProp="label"
          />
        )}
      </section>
    </>
  );
}
