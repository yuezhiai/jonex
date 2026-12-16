import React, { useMemo } from 'react';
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

  /** 已选服务关联知识库的并集：授权选项只能落在这批库里 */
  const scopedKbIds = useMemo(() => {
    const ids = new Set<string>();
    services.forEach((service) => {
      if (selected[service.id]) (service.kb_ids ?? []).forEach((id) => ids.add(id));
    });
    return ids;
  }, [services, selected]);

  const kbNameMap = useMemo(
    () => new Map(knowledgeBases.map((kb) => [kb.id, kb.name])),
    [knowledgeBases],
  );

  /**
   * 选项 = 已选服务关联库 + 已选但越界的值。
   * 越界值保留是给编辑历史 Key 用的：直接丢弃会让保存静默缩小授权范围，
   * 也会让 Select 把裸 ID 当标签显示。
   */
  const buildKbOptions = (picked: string[]) => {
    const options = knowledgeBases
      .filter((kb) => scopedKbIds.has(kb.id))
      .map((kb) => ({ value: kb.id, label: kb.name }));
    picked
      .filter((id) => !scopedKbIds.has(id))
      .forEach((id) => options.push({ value: id, label: kbNameMap.get(id) ?? id }));
    return options;
  };

  const allowedKbOptions = buildKbOptions(allowedKbIds);
  const writeKbOptions = buildKbOptions(writeKbIds);

  /** 取消服务时联动剔除它的关联库，避免提交一段运行时交集为空的授权 */
  const handleSelectedChange = (next: Record<string, ServicePermissionLevel>) => {
    onSelectedChange(next);
    const removed = services.filter((service) => selected[service.id] && !next[service.id]);
    if (removed.length === 0) return;
    const removedKbIds = new Set(removed.flatMap((service) => service.kb_ids ?? []));
    // 仍被其它已选服务关联的库要保留
    const stillLinked = new Set<string>();
    services.forEach((service) => {
      if (next[service.id]) (service.kb_ids ?? []).forEach((id) => stillLinked.add(id));
    });
    const prune = (ids: string[]) =>
      ids.filter((id) => !removedKbIds.has(id) || stillLinked.has(id));
    const nextAllowed = prune(allowedKbIds);
    if (nextAllowed.length !== allowedKbIds.length) onAllowedKbIdsChange(nextAllowed);
    const nextWrite = prune(writeKbIds);
    if (nextWrite.length !== writeKbIds.length) onWriteKbIdsChange(nextWrite);
  };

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
            handleSelectedChange(next);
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
            handleSelectedChange({ ...selected, [service.id]: value })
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
        <Typography.Paragraph type="secondary" className="key-editor-hint">
          {t('keyEditor.kbScopeHint')}
        </Typography.Paragraph>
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
            options={allowedKbOptions}
            placeholder={t('keyEditor.kbSelectPlaceholder')}
            optionFilterProp="label"
            // 仅在完全没有候选库时提示选服务；有候选时搜索无结果走 antd 默认文案
            notFoundContent={scopedKbIds.size === 0 ? t('keyEditor.kbNeedService') : undefined}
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
            options={writeKbOptions}
            placeholder={t('keyEditor.writeSelectPlaceholder')}
            optionFilterProp="label"
            notFoundContent={scopedKbIds.size === 0 ? t('keyEditor.kbNeedService') : undefined}
          />
        )}
      </section>
    </>
  );
}
