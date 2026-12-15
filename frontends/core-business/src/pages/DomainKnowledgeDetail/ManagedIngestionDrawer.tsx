import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Checkbox, Divider, Drawer, Empty, Input, Select, Table,
  Tag, Typography, message,
} from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import {
  createManagedPublication,
  listManagedIngestionBatches,
  previewManagedPublication,
  readDataSourceCatalog,
  refreshManagedPublication,
  type ManagedIngestionBatch,
  type ManagedIngestionPreview,
} from '@/api/dataSource';
import { listStructuredDataAssets } from '@/api/structuredDataAssets';
import type { SemanticPublication } from '@/api/structuredDataAssets';
import type { DataSourceConfig } from '@/types/domainKnowledge';

const { Text } = Typography;

interface Props {
  open: boolean;
  kbId: string;
  dataSource: DataSourceConfig | null;
  canWrite: boolean;
  onClose: () => void;
  onPublished?: () => void;
}

interface ColumnState {
  selected: boolean;
  display_name: string;
  unit: string;
  precision: string;
  dimension: string;
}

export default function ManagedIngestionDrawer({
  open, kbId, dataSource, canWrite, onClose, onPublished,
}: Props) {
  const { t } = useTranslation();
  const [schemaName, setSchemaName] = useState('');
  const [tableName, setTableName] = useState('');
  const [preview, setPreview] = useState<ManagedIngestionPreview | null>(null);
  const [columns, setColumns] = useState<Record<string, ColumnState>>({});
  const [manualPrimaryKey, setManualPrimaryKey] = useState<string[]>([]);
  const [tableOptions, setTableOptions] = useState<Array<{ name: string; comment?: string | null }>>([]);
  const [loadingTables, setLoadingTables] = useState(false);
  const [batches, setBatches] = useState<ManagedIngestionBatch[]>([]);
  const [publications, setPublications] = useState<SemanticPublication[]>([]);
  const [loading, setLoading] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const dsId = dataSource?.id || '';

  const loadBatches = useCallback(async () => {
    if (!dsId) return;
    try {
      setBatches(await listManagedIngestionBatches(kbId, dsId));
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    }
  }, [kbId, dsId]);

  const loadPublications = useCallback(async () => {
    try {
      const result = await listStructuredDataAssets(kbId);
      setPublications(
        (result.items || []).filter(
          (item) => item.source_kind === 'db_table'
            && (!dsId || item.data_source_id === dsId),
        ),
      );
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    }
  }, [kbId, dsId]);

  const loadTables = useCallback(async (schema = schemaName) => {
    const target = schema.trim();
    if (!dsId || !target) return;
    setLoadingTables(true);
    try {
      const catalog = await readDataSourceCatalog(dsId, target);
      const tables = (catalog.tables || []).map((table) => ({
        name: table.name,
        comment: table.comment,
      }));
      setTableOptions(tables);
      setTableName((current) => (
        tables.some((table) => table.name === current) ? current : ''
      ));
    } catch (err) {
      setTableOptions([]);
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setLoadingTables(false);
    }
  }, [dsId, schemaName]);

  useEffect(() => {
    if (!open || !dataSource) return;
    setPreview(null);
    setColumns({});
    const configured = dataSource.configJson?.schemas ?? dataSource.configJson?.schema;
    const initialSchema = Array.isArray(configured)
      ? String(configured[0] || '')
      : typeof configured === 'string' ? configured : '';
    setSchemaName(initialSchema);
    setTableName('');
    setTableOptions([]);
    void loadBatches();
    void loadPublications();
    if (initialSchema) void loadTables(initialSchema);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, dsId, loadBatches, loadPublications]);

  const onPreview = useCallback(async () => {
    if (!dsId) return;
    if (!schemaName.trim() || !tableName.trim()) {
      message.warning(t('managedIngestion.sourceRequired'));
      return;
    }
    setLoading(true);
    try {
      const result = await previewManagedPublication(dsId, {
        knowledge_base_id: kbId,
        schema_name: schemaName.trim(),
        table_name: tableName.trim(),
      });
      setPreview(result);
      setManualPrimaryKey([]);
      setColumns(Object.fromEntries(
        result.source_columns.map((column) => [
          column.name,
          {
            selected: true,
            display_name: column.comment || '',
            unit: '',
            precision: '',
            dimension: '',
          },
        ]),
      ));
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [dsId, kbId, schemaName, tableName, t]);

  const selectedNames = useMemo(
    () => Object.entries(columns).filter(([, value]) => value.selected).map(([name]) => name),
    [columns],
  );

  const onCreate = useCallback(async () => {
    if (!dsId || !preview) return;
    if (!selectedNames.length) {
      message.warning(t('managedIngestion.columnRequired'));
      return;
    }
    const contract: Record<string, Record<string, unknown>> = {};
    selectedNames.forEach((name) => {
      const state = columns[name];
      contract[name] = {
        display_name: state.display_name || undefined,
        unit: state.unit || undefined,
        precision: state.precision || undefined,
        dimension: state.dimension || undefined,
      };
    });
    setSubmitting(true);
    try {
      const result = await createManagedPublication(dsId, {
        knowledge_base_id: kbId,
        schema_name: preview.source_schema,
        table_name: preview.source_table,
        columns: selectedNames,
        primary_key: preview.source_primary_key.length
          ? preview.source_primary_key
          : (manualPrimaryKey.length ? manualPrimaryKey : undefined),
        column_contract: contract,
      });
      message.success(t('managedIngestion.submitOk', { task: result.task_id }));
      setPreview(null);
      await loadBatches();
      await loadPublications();
      onPublished?.();
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setSubmitting(false);
    }
  }, [
    dsId, preview, selectedNames, columns, kbId, loadBatches,
    loadPublications, onPublished, t,
  ]);

  const onRefresh = useCallback(async (publication: SemanticPublication) => {
    try {
      const result = await refreshManagedPublication(publication.id, kbId);
      message.success(t('managedIngestion.submitOk', { task: result.task_id }));
      await loadBatches();
      onPublished?.();
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    }
  }, [kbId, loadBatches, onPublished, t]);

  const batchColumns = useMemo(() => [
    { title: t('managedIngestion.batch.status'), dataIndex: 'status', width: 110 },
    { title: t('managedIngestion.batch.stage'), dataIndex: 'stage', width: 110 },
    { title: t('managedIngestion.batch.rows'), dataIndex: 'row_count', width: 100 },
    {
      title: t('managedIngestion.batch.observed'),
      dataIndex: 'source_observed_at',
      width: 180,
    },
    {
      title: t('managedIngestion.batch.task'),
      dataIndex: 'task_center_task_id',
      ellipsis: true,
    },
    {
      title: t('managedIngestion.batch.error'),
      dataIndex: 'error_message',
      ellipsis: true,
    },
  ], [t]);

  return (
    <Drawer
      open={open}
      width={1080}
      destroyOnClose
      onClose={onClose}
      title={`${dataSource?.name || ''} · ${t('managedIngestion.title')}`}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message={t('managedIngestion.intro')}
      />
      <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', marginBottom: 16 }}>
        <Input
          style={{ width: 220 }}
          value={schemaName}
          placeholder={t('managedIngestion.schemaPlaceholder')}
          disabled={!canWrite}
          onChange={(event) => {
            setSchemaName(event.target.value);
            setTableName('');
            setTableOptions([]);
            setPreview(null);
          }}
          onBlur={() => void loadTables()}
          onPressEnter={() => void loadTables()}
        />
        <Select
          style={{ width: 280 }}
          value={tableName || undefined}
          placeholder={t('managedIngestion.tablePlaceholder')}
          disabled={!canWrite}
          loading={loadingTables}
          showSearch
          optionFilterProp="label"
          options={tableOptions.map((table) => ({
            value: table.name,
            label: table.comment ? `${table.name} · ${table.comment}` : table.name,
          }))}
          onChange={(value) => {
            setTableName(value || '');
            setPreview(null);
          }}
          notFoundContent={t('managedIngestion.noTables')}
        />
        <Button
          icon={<ReloadOutlined />}
          loading={loadingTables}
          disabled={!canWrite || !schemaName.trim()}
          onClick={() => void loadTables()}
        >
          {t('managedIngestion.loadTables')}
        </Button>
        <Button
          type="primary"
          icon={<ReloadOutlined />}
          loading={loading}
          disabled={!canWrite || !tableName}
          onClick={onPreview}
        >
          {t('managedIngestion.readTable')}
        </Button>
      </div>

      {preview && (
        <div style={{ marginBottom: 16 }}>
          <Text strong>{preview.target_schema}.{preview.target_table}</Text>
          {preview.source_primary_key.length ? (
            <Text type="secondary" style={{ marginLeft: 12 }}>
              {t('managedIngestion.pkSource', {
                columns: preview.source_primary_key.join(', '),
              })}
            </Text>
          ) : (
            <span style={{ marginLeft: 12, display: 'inline-flex', gap: 8, alignItems: 'center' }}>
              <Text type="secondary">{t('managedIngestion.primaryKey')}</Text>
              <Select
                mode="multiple"
                style={{ minWidth: 280 }}
                value={manualPrimaryKey}
                disabled={!canWrite}
                placeholder={t('managedIngestion.pkManualPlaceholder')}
                options={selectedNames.map((name) => ({ value: name, label: name }))}
                onChange={(value) => setManualPrimaryKey(value || [])}
              />
              <Text type="secondary">
                {manualPrimaryKey.length
                  ? t('managedIngestion.pkManual')
                  : t('managedIngestion.pkRowId')}
              </Text>
            </span>
          )}
          <div style={{ marginTop: 8, overflowX: 'auto' }}>
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: '140px 100px 180px 120px 110px 120px',
                gap: 8,
                alignItems: 'center',
              }}
            >
              <Text type="secondary">{t('managedIngestion.column')}</Text>
              <Text type="secondary">{t('managedIngestion.type')}</Text>
              <Text type="secondary">{t('managedIngestion.displayName')}</Text>
              <Text type="secondary">{t('managedIngestion.unit')}</Text>
              <Text type="secondary">{t('managedIngestion.precision')}</Text>
              <Text type="secondary">{t('managedIngestion.dimension')}</Text>
              {preview.source_columns.map((column) => {
                const state = columns[column.name];
                if (!state) return null;
                const update = (patch: Partial<ColumnState>) => setColumns((prev) => ({
                  ...prev,
                  [column.name]: { ...prev[column.name], ...patch },
                }));
                return (
                  <React.Fragment key={column.name}>
                    <Checkbox
                      checked={state.selected}
                      onChange={(event) => {
                        const checked = event.target.checked;
                        update({ selected: checked });
                        if (!checked) {
                          setManualPrimaryKey((prev) => (
                            prev.filter((name) => name !== column.name)
                          ));
                        }
                      }}
                    >
                      {/* 长列名不能溢出到「类型」列：截断 + title 看全名。 */}
                      <span
                        title={column.name}
                        style={{
                          display: 'inline-block',
                          maxWidth: 108,
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                          verticalAlign: 'bottom',
                        }}
                      >
                        {column.name}
                      </span>
                    </Checkbox>
                    <Text
                      type="secondary"
                      title={column.type || '-'}
                      style={{
                        display: 'block',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {column.type || '-'}
                    </Text>
                    <Input
                      size="small"
                      value={state.display_name}
                      disabled={!state.selected}
                      onChange={(event) => update({ display_name: event.target.value })}
                    />
                    <Input
                      size="small"
                      value={state.unit}
                      disabled={!state.selected}
                      onChange={(event) => update({ unit: event.target.value })}
                    />
                    <Input
                      size="small"
                      value={state.precision}
                      disabled={!state.selected}
                      onChange={(event) => update({ precision: event.target.value })}
                    />
                    <Input
                      size="small"
                      value={state.dimension}
                      disabled={!state.selected}
                      onChange={(event) => update({ dimension: event.target.value })}
                    />
                  </React.Fragment>
                );
              })}
            </div>
          </div>
          <Button
            type="primary"
            style={{ marginTop: 12 }}
            loading={submitting}
            disabled={!canWrite}
            onClick={onCreate}
          >
            {t('managedIngestion.create')}
          </Button>
        </div>
      )}

      <Divider>{t('managedIngestion.published')}</Divider>
      {publications.length ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {publications.map((item) => (
            <div
              key={item.id}
              style={{
                display: 'flex', gap: 12, alignItems: 'center',
                padding: '8px 12px', border: '1px solid var(--yx-border-light, #e5e7eb)',
                borderRadius: 8,
              }}
            >
              <Tag color="blue">{item.source_kind}</Tag>
              <Text strong>{item.table_name}</Text>
              <Text type="secondary">{item.source_schema}.{item.source_table}</Text>
              <Text type="secondary">{t('managedIngestion.batch.rows')}: {item.row_count}</Text>
              <Text type="secondary">{item.source_observed_at}</Text>
              <Button size="small" onClick={() => onRefresh(item)} disabled={!canWrite}>
                {t('managedIngestion.refresh')}
              </Button>
            </div>
          ))}
        </div>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('managedIngestion.empty')} />
      )}

      <Divider>{t('managedIngestion.batches')}</Divider>
      <Table
        rowKey="id"
        size="small"
        columns={batchColumns}
        dataSource={batches}
        pagination={{ pageSize: 10 }}
        locale={{ emptyText: t('managedIngestion.emptyBatch') }}
      />
    </Drawer>
  );
}
