import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Button,
  Checkbox,
  Divider,
  Drawer,
  Empty,
  Input,
  InputNumber,
  Space,
  Spin,
  Tag,
  Typography,
  message,
} from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import {
  archiveVirtualPublication,
  inferVirtualPublicationColumns,
  listVirtualPublications,
  previewVirtualPublication,
  publishVirtualPublication,
  type VirtualPublication,
  type VirtualPublicationJoin,
  type VirtualPublicationLimits,
  type VirtualPublicationPreview,
} from '@/api/dataSource';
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
  /** 自动推断置信度；人工填写/修改后清空。 */
  confidence?: 'high' | 'medium' | 'low';
}

interface TableState {
  selected: boolean;
  columns: Record<string, ColumnState>;
}

const DEFAULT_LIMITS: VirtualPublicationLimits = {
  statement_timeout_ms: 5000,
  max_rows: 200,
  max_concurrency: 2,
  max_tables: 5,
  max_joins: 3,
};

function joinKey(join: VirtualPublicationJoin): string {
  return [join.left_table, join.left_column, join.right_table, join.right_column].join('|');
}

export default function VirtualPublicationDrawer({
  open,
  kbId,
  dataSource,
  canWrite,
  onClose,
  onPublished,
}: Props) {
  const { t } = useTranslation();
  const [schemaName, setSchemaName] = useState('');
  const [preview, setPreview] = useState<VirtualPublicationPreview | null>(null);
  const [tables, setTables] = useState<Record<string, TableState>>({});
  const [selectedJoins, setSelectedJoins] = useState<Set<string>>(new Set());
  const [limits, setLimits] = useState<VirtualPublicationLimits>(DEFAULT_LIMITS);
  const [publications, setPublications] = useState<VirtualPublication[]>([]);
  const [loading, setLoading] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [inferring, setInferring] = useState(false);
  const dsId = dataSource?.id || '';

  const loadPublications = useCallback(async () => {
    if (!dsId) return;
    try {
      setPublications(await listVirtualPublications(dsId, kbId));
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    }
  }, [dsId, kbId]);

  useEffect(() => {
    if (!open || !dataSource) return;
    setPreview(null);
    setTables({});
    setSelectedJoins(new Set());
    setLimits(DEFAULT_LIMITS);
    const configured = dataSource.configJson?.schemas;
    const initialSchema = Array.isArray(configured)
      ? String(configured[0] || '')
      : typeof configured === 'string' ? configured : '';
    setSchemaName(initialSchema);
    void loadPublications();
    // 只按数据源 id 重置：发布后父列表刷新会换对象引用，不能因此清掉当前预览。
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, dsId, loadPublications]);

  const onReadSchema = useCallback(async () => {
    if (!dataSource) return;
    const schema = schemaName.trim();
    if (!schema) {
      message.warning(t('virtualPublication.schemaRequired'));
      return;
    }
    setLoading(true);
    try {
      const result = await previewVirtualPublication(dataSource.id, {
        knowledge_base_id: kbId,
        schema_name: schema,
      });
      setPreview(result);
      setLimits(result.default_limits || DEFAULT_LIMITS);
      // 黑名单语义：默认全部纳入，只应用上一版排除项 —— 人只维护例外。
      const exclusions = result.contract_exclusions || { tables: [], columns: {} };
      const deniedTables = new Set(exclusions.tables || []);
      const previousContract =
        result.previous_publication?.column_contract || {};
      const next: Record<string, TableState> = {};
      result.tables.forEach((table) => {
        const full = `${result.schema_name}.${table.name}`;
        const deniedColumns = new Set(exclusions.columns?.[full] || []);
        const prevEntries = [
          ...(previousContract[full] || []),
          ...(previousContract[table.name] || []),
        ];
        const metaByName = new Map(
          prevEntries.map((item) => [String(item?.name || ''), item]),
        );
        next[table.name] = {
          selected: !deniedTables.has(full),
          columns: Object.fromEntries(
            table.columns.map((column) => {
              const meta = metaByName.get(column.name) || {};
              return [
                column.name,
                {
                  selected: !deniedColumns.has(column.name),
                  display_name: String(
                    meta.display_name ?? (column.comment || ''),
                  ),
                  unit: String(meta.unit ?? ''),
                  precision: String(meta.precision ?? ''),
                  dimension: String(meta.dimension ?? ''),
                },
              ];
            }),
          ),
        };
      });
      setTables(next);
      // 声明外键是数据库真值：建议 Join 默认全选（两端都纳入的表才选）。
      const included = new Set(
        Object.entries(next)
          .filter(([, state]) => state.selected)
          .map(([name]) => name),
      );
      setSelectedJoins(new Set(
        result.suggested_joins
          .filter((join) => included.has(join.left_table)
            && included.has(join.right_table))
          .map(joinKey),
      ));
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, [dataSource, kbId, schemaName, t]);

  const selectedTableNames = useMemo(
    () => Object.entries(tables).filter(([, item]) => item.selected).map(([name]) => name),
    [tables],
  );

  /** 自动推断列语义：只填空字段，不覆盖人工已填内容；返回置信度供复核。 */
  const onInferColumns = useCallback(async () => {
    if (!dataSource || !preview) return;
    const names = selectedTableNames.map(
      (name) => `${preview.schema_name}.${name}`,
    );
    if (!names.length) {
      message.warning(t('virtualPublication.tableRequired'));
      return;
    }
    setInferring(true);
    try {
      const result = await inferVirtualPublicationColumns(dataSource.id, {
        knowledge_base_id: kbId,
        schema_name: preview.schema_name,
        tables: names,
      });
      const counts = { high: 0, medium: 0, low: 0 };
      result.columns.forEach((item) => { counts[item.confidence] += 1; });
      setTables((prev) => {
        const next = { ...prev };
        result.columns.forEach((item) => {
          const tableName = item.table.split('.').pop() || item.table;
          const state = next[tableName];
          const column = state?.columns[item.column];
          if (!state || !column) return;
          next[tableName] = {
            ...state,
            columns: {
              ...state.columns,
              [item.column]: {
                ...column,
                display_name: column.display_name || item.display_name,
                unit: column.unit || item.unit,
                precision: column.precision || item.precision,
                dimension: column.dimension || item.dimension,
                confidence: item.confidence,
              },
            },
          };
        });
        return next;
      });
      message.success(t('virtualPublication.inferOk', counts));
      (result.warnings || []).forEach((warning) => message.warning(warning));
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setInferring(false);
    }
  }, [dataSource, kbId, preview, selectedTableNames, t]);

  const onPublish = useCallback(async () => {
    if (!dataSource || !preview) return;
    if (!selectedTableNames.length) {
      message.warning(t('virtualPublication.tableRequired'));
      return;
    }
    if (!preview.readonly_ready) {
      message.warning(t('virtualPublication.readerRequired'));
      return;
    }
    const columnContract: Record<string, Array<Record<string, unknown>>> = {};
    const contractExclusions: {
      tables: string[];
      columns: Record<string, string[]>;
    } = { tables: [], columns: {} };
    Object.entries(tables).forEach(([tableName, state]) => {
      const full = `${preview.schema_name}.${tableName}`;
      if (!state.selected) {
        contractExclusions.tables.push(full);
        return;
      }
      const denied = Object.entries(state.columns)
        .filter(([, column]) => !column.selected)
        .map(([name]) => name);
      if (denied.length) contractExclusions.columns[full] = denied;
      columnContract[full] = Object.entries(state.columns)
        .filter(([, column]) => column.selected)
        .map(([name, column]) => ({
          name,
          display_name: column.display_name || undefined,
          unit: column.unit || undefined,
          precision: column.precision || undefined,
          dimension: column.dimension || undefined,
        }));
    });
    // Join 只保留两端表和列都仍在契约里的（黑名单排除后自动失效）。
    const includedTables = new Set(selectedTableNames);
    const includedColumn = (table: string, column: string) =>
      Boolean(tables[table]?.selected && tables[table]?.columns[column]?.selected);
    const joinAllowlist = preview.suggested_joins.filter((join) =>
      selectedJoins.has(joinKey(join))
      && includedTables.has(join.left_table)
      && includedTables.has(join.right_table)
      && includedColumn(join.left_table, join.left_column)
      && includedColumn(join.right_table, join.right_column),
    );
    setPublishing(true);
    try {
      await publishVirtualPublication(dataSource.id, {
        knowledge_base_id: kbId,
        schema_name: preview.schema_name,
        contract_exclusions: contractExclusions,
        column_contract: columnContract,
        join_allowlist: joinAllowlist,
        limits,
      });
      message.success(t('virtualPublication.publishOk'));
      await loadPublications();
      onPublished?.();
    } catch (err) {
      message.error(err instanceof Error ? err.message : String(err));
    } finally {
      setPublishing(false);
    }
  }, [
    dataSource, preview, selectedTableNames, tables, selectedJoins, kbId, limits,
    loadPublications, onPublished, t,
  ]);

  const onArchive = useCallback(
    async (item: VirtualPublication) => {
      try {
        await archiveVirtualPublication(item.id, kbId);
        message.success(t('virtualPublication.archiveOk'));
        await loadPublications();
        onPublished?.();
      } catch (err) {
        message.error(err instanceof Error ? err.message : String(err));
      }
    },
    [kbId, loadPublications, onPublished, t],
  );

  const toggleTable = (tableName: string, checked: boolean) => {
    setTables((prev) => ({
      ...prev,
      [tableName]: {
        selected: checked,
        columns: Object.fromEntries(
          Object.entries(prev[tableName]?.columns || {}).map(([name, column]) => [
            name,
            { ...column, selected: checked },
          ]),
        ),
      },
    }));
  };

  const toggleColumn = (tableName: string, columnName: string, checked: boolean) => {
    setTables((prev) => ({
      ...prev,
      [tableName]: {
        ...prev[tableName],
        columns: {
          ...prev[tableName].columns,
          [columnName]: {
            ...prev[tableName].columns[columnName],
            selected: checked,
          },
        },
      },
    }));
  };

  /** Join 两端表/列都仍在契约里才算有效；黑名单排除后自动置灰。 */
  const joinIncluded = (join: VirtualPublicationJoin) =>
    Boolean(
      tables[join.left_table]?.selected
      && tables[join.left_table]?.columns[join.left_column]?.selected
      && tables[join.right_table]?.selected
      && tables[join.right_table]?.columns[join.right_column]?.selected,
    );

  const updateColumn = (
    tableName: string,
    columnName: string,
    patch: Partial<ColumnState>,
  ) => {
    setTables((prev) => ({
      ...prev,
      [tableName]: {
        ...prev[tableName],
        columns: {
          ...prev[tableName].columns,
          [columnName]: {
            ...prev[tableName].columns[columnName],
            ...patch,
            // 人工改过即视为已复核，去掉推断置信度标记。
            confidence: undefined,
          },
        },
      },
    }));
  };

  return (
    <Drawer
      open={open}
      width={1080}
      destroyOnClose
      onClose={onClose}
      title={`${dataSource?.name || ''} · ${t('virtualPublication.title')}`}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message={t('virtualPublication.intro')}
      />
      {preview?.diff?.has_changes && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 16 }}
          message={t('virtualPublication.diffTitle', {
            added: preview.diff.added_tables.length + preview.diff.added_columns.length,
            removed: preview.diff.removed_tables.length + preview.diff.removed_columns.length,
          })}
          description={(
            <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
              {preview.diff.added_tables.length > 0 && (
                <Text>{t('virtualPublication.diffAddedTables')}{preview.diff.added_tables.join('、')}</Text>
              )}
              {preview.diff.removed_tables.length > 0 && (
                <Text>{t('virtualPublication.diffRemovedTables')}{preview.diff.removed_tables.join('、')}</Text>
              )}
              {preview.diff.added_columns.length > 0 && (
                <Text>
                  {t('virtualPublication.diffAddedColumns')}
                  {preview.diff.added_columns.map((item) => `${item.table}.${item.column}`).join('、')}
                </Text>
              )}
              {preview.diff.removed_columns.length > 0 && (
                <Text>
                  {t('virtualPublication.diffRemovedColumns')}
                  {preview.diff.removed_columns.map((item) => `${item.table}.${item.column}`).join('、')}
                </Text>
              )}
              {preview.diff.type_changed_columns.length > 0 && (
                <Text>
                  {t('virtualPublication.diffTypeChanged')}
                  {preview.diff.type_changed_columns
                    .map((item) => `${item.table}.${item.column}: ${item.from} → ${item.to}`)
                    .join('、')}
                </Text>
              )}
            </div>
          )}
        />
      )}
      <div style={{ display: 'flex', gap: 12, alignItems: 'center', marginBottom: 16 }}>
        <Text strong>{t('virtualPublication.schemaName')}</Text>
        <Input
          style={{ width: 280 }}
          value={schemaName}
          placeholder={t('virtualPublication.schemaPlaceholder')}
          onChange={(event) => setSchemaName(event.target.value)}
          disabled={!canWrite}
        />
        <Button
          type="primary"
          icon={<ReloadOutlined />}
          loading={loading}
          disabled={!canWrite}
          onClick={onReadSchema}
        >
          {t('virtualPublication.readSchema')}
        </Button>
        <Button
          loading={inferring}
          disabled={!canWrite || !preview}
          onClick={() => void onInferColumns()}
        >
          {t('virtualPublication.infer')}
        </Button>
        {preview && (
          <Text type={preview.readonly_ready ? 'secondary' : 'danger'}>
            {t('virtualPublication.readerRole')}：{preview.reader_role || '-'}
            {preview.readonly_ready ? '' : `（${t('virtualPublication.readerRequired')}）`}
          </Text>
        )}
      </div>

      <Divider>{t('virtualPublication.published')}</Divider>
      {publications.length ? (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginBottom: 16 }}>
          {publications.map((item) => (
            <div
              key={item.id}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 12,
                padding: '8px 12px',
                border: '1px solid var(--yx-border-light, #e5e7eb)',
                borderRadius: 8,
              }}
            >
              <Tag color={item.status === 'active' ? 'green' : 'default'}>
                {item.status}
              </Tag>
              <Text strong>v{item.version}</Text>
              <Text>{item.schema_name}</Text>
              <Text type="secondary">
                {t('virtualPublication.tableCount', { count: item.table_allowlist.length })}
              </Text>
              <Text type="secondary">{item.reader_role}</Text>
              {item.published_at && <Text type="secondary">{item.published_at}</Text>}
              {item.status === 'active' && canWrite && (
                <Button size="small" danger onClick={() => onArchive(item)}>
                  {t('virtualPublication.archive')}
                </Button>
              )}
            </div>
          ))}
        </div>
      ) : (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('virtualPublication.empty')} />
      )}

      <Divider>{t('virtualPublication.contract')}</Divider>
      {loading ? (
        <Spin />
      ) : !preview ? (
        <Text type="secondary">{t('virtualPublication.readFirst')}</Text>
      ) : (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          {preview.tables.map((table) => {
            const state = tables[table.name];
            if (!state) return null;
            return (
              <div
                key={table.name}
                style={{
                  border: '1px solid var(--yx-border-light, #e5e7eb)',
                  borderRadius: 8,
                  padding: 12,
                }}
              >
                <Checkbox
                  checked={state.selected}
                  onChange={(event) => toggleTable(table.name, event.target.checked)}
                >
                  <Text strong>{table.name}</Text>
                  {table.comment ? <Text type="secondary"> · {table.comment}</Text> : null}
                </Checkbox>
                <div style={{ marginTop: 8, overflowX: 'auto' }}>
                  <div
                    style={{
                      display: 'grid',
                      gridTemplateColumns: '200px 90px 180px 120px 100px 120px',
                      gap: 8,
                      alignItems: 'center',
                    }}
                  >
                    <Text type="secondary">{t('virtualPublication.column')}</Text>
                    <Text type="secondary">{t('virtualPublication.type')}</Text>
                    <Text type="secondary">{t('virtualPublication.displayName')}</Text>
                    <Text type="secondary">{t('virtualPublication.unit')}</Text>
                    <Text type="secondary">{t('virtualPublication.precision')}</Text>
                    <Text type="secondary">{t('virtualPublication.dimension')}</Text>
                    {table.columns.map((column) => {
                      const columnState = state.columns[column.name];
                      return (
                        <React.Fragment key={column.name}>
                          <Space size={4} wrap>
                            <Checkbox
                              checked={columnState?.selected}
                              disabled={!state.selected}
                              onChange={(event) =>
                                toggleColumn(table.name, column.name, event.target.checked)
                              }
                            >
                              <span
                                title={column.name}
                                style={{
                                  display: 'inline-block',
                                  maxWidth: 150,
                                  overflow: 'hidden',
                                  textOverflow: 'ellipsis',
                                  whiteSpace: 'nowrap',
                                  verticalAlign: 'bottom',
                                }}
                              >
                                {column.name}
                              </span>
                            </Checkbox>
                            {columnState?.confidence && (
                              <Tag
                                color={
                                  columnState.confidence === 'low'
                                    ? 'red'
                                    : columnState.confidence === 'medium'
                                      ? 'orange'
                                      : 'green'
                                }
                              >
                                {t(`virtualPublication.confidence.${columnState.confidence}`)}
                              </Tag>
                            )}
                          </Space>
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
                            value={columnState?.display_name}
                            disabled={!state.selected || !columnState?.selected}
                            onChange={(event) =>
                              updateColumn(table.name, column.name, {
                                display_name: event.target.value,
                              })
                            }
                          />
                          <Input
                            size="small"
                            value={columnState?.unit}
                            disabled={!state.selected || !columnState?.selected}
                            onChange={(event) =>
                              updateColumn(table.name, column.name, { unit: event.target.value })
                            }
                          />
                          <Input
                            size="small"
                            value={columnState?.precision}
                            disabled={!state.selected || !columnState?.selected}
                            onChange={(event) =>
                              updateColumn(table.name, column.name, {
                                precision: event.target.value,
                              })
                            }
                          />
                          <Input
                            size="small"
                            value={columnState?.dimension}
                            disabled={!state.selected || !columnState?.selected}
                            onChange={(event) =>
                              updateColumn(table.name, column.name, {
                                dimension: event.target.value,
                              })
                            }
                          />
                        </React.Fragment>
                      );
                    })}
                  </div>
                </div>
              </div>
            );
          })}

          <div>
            <Text strong>{t('virtualPublication.joins')}</Text>
            <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
              {preview.suggested_joins.length ? (
                preview.suggested_joins.map((join) => (
                  <Checkbox
                    key={joinKey(join)}
                    checked={joinIncluded(join) && selectedJoins.has(joinKey(join))}
                    disabled={!joinIncluded(join)}
                    onChange={(event) => {
                      const key = joinKey(join);
                      setSelectedJoins((prev) => {
                        const next = new Set(prev);
                        if (event.target.checked) next.add(key);
                        else next.delete(key);
                        return next;
                      });
                    }}
                  >
                    {join.left_table}.{join.left_column} ↔ {join.right_table}.
                    {join.right_column}
                  </Checkbox>
                ))
              ) : (
                <Text type="secondary">{t('virtualPublication.noJoin')}</Text>
              )}
            </div>
          </div>

          <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }}>
            {(
              [
                ['statement_timeout_ms', 'statementTimeout'],
                ['max_rows', 'maxRows'],
                ['max_concurrency', 'maxConcurrency'],
                ['max_tables', 'maxTables'],
                ['max_joins', 'maxJoins'],
              ] as const
            ).map(([key, label]) => (
              <div key={key}>
                <Text type="secondary">{t(`virtualPublication.limit.${label}`)}</Text>
                <div>
                  <InputNumber
                    min={0}
                    value={limits[key]}
                    onChange={(value) =>
                      setLimits((prev) => ({ ...prev, [key]: Number(value || 0) }))
                    }
                  />
                </div>
              </div>
            ))}
          </div>

          <Button
            type="primary"
            loading={publishing}
            disabled={!canWrite || !preview.readonly_ready}
            onClick={onPublish}
          >
            {t('virtualPublication.publish')}
          </Button>
        </div>
      )}
    </Drawer>
  );
}
