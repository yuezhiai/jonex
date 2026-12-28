/**
 * 数据资产（阶段一）：semantic 发布列表 + 转换预览 → 确认发布 + 回滚。
 *
 * 流程（方案 §9.4 / §9.5）：
 * 1. 选择本文档上传的文件与表区域，生成**转换预览**
 *    （列、单位、样例、质量告警、spec_hash），预览不写任何表；
 *    `.xlsx` / `.csv` 直接读工作表；PDF / Word / PPT / Markdown 读解析产物
 *    `content.md` 里的 HTML `<table>`，没有表格的文档不会出现在候选里；
 * 2. 管理员确认后发布：后端建 shadow → 校验 → verified query 确定性回归
 *    → active / `__prev` 原子切换；回归或校验失败时旧 active 保持不变；
 * 3. 列表中的资产可通过 `__prev` 原子回滚到上一版。
 */
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  Alert, Button, Card, Descriptions, Drawer, Empty, Input, InputNumber,
  Popconfirm, Select, Space, Spin, Switch, Table, Tag, Tooltip, Typography,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  CloudUploadOutlined, EditOutlined, ReloadOutlined, RollbackOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { getManualDocList } from '@/api/domainKnowledge';
import type { ManualDocItem } from '@/types/domainKnowledge';
import {
  listDocumentTableRegions,
  listStructuredDataAssets,
  previewStructuredDataAsset,
  publishStructuredDataAsset,
  rollbackStructuredDataAsset,
  scanStructuredDataAssets,
  type DataAssetPreviewResult,
  type DataAssetPublishResult,
  type DataAssetTransform,
  type DataAssetTransformColumn,
  type PendingDataAsset,
  type RegressionFailure,
  type SemanticPublication,
  type TableRegionSheet,
} from '@/api/structuredDataAssets';
import { formatLocalDateTime } from '@/utils/dateTime';

import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
interface Props {
  kbId: string;
  canWrite?: boolean;
  /** KB 级自动发布开关（默认开） */
  autoPublish?: boolean;
  onAutoPublishChange?: (value: boolean) => void;
}

const SUPPORTED_FILE = /\.(xlsx|csv|tsv|pdf|docx?|pptx?|md|markdown)$/i;

function regressionFailures(result: DataAssetPublishResult | null): RegressionFailure[] {
  return (
    result?.details?.regression?.failed
    ?? result?.regression?.failed
    ?? []
  );
}

/** 转换编辑器里一行列配置（用户可改显示名 / 单位 / 类型 / 角色）。 */
interface EditorColumn {
  index: number;
  sourceName: string;
  name: string;
  unit: string;
  type: 'text' | 'numeric';
  role: 'dimension' | 'metric' | 'ignore';
  suggestedUnit: string;
  ratioHint: boolean;
}

function mergeEditorColumns(
  previous: EditorColumn[],
  incoming: DataAssetTransformColumn[],
): EditorColumn[] {
  return incoming.map((column) => {
    const existing = previous.find((item) => item.index === column.index);
    return {
      index: column.index,
      sourceName: column.source_name,
      suggestedUnit: column.suggested_unit,
      ratioHint: column.ratio_hint,
      name: existing?.name || column.source_name,
      // 同比/占比列后端默认是「空单位 + 待确认」；编辑器保持空，否则展示
      // 的「%」与实际首预览的 spec 不一致，直接发布会误导。
      unit: existing?.unit ?? (column.ratio_hint ? '' : column.suggested_unit),
      type: existing?.type || column.suggested_type,
      role: existing?.role
        || (column.suggested_type === 'numeric' ? 'metric' : 'dimension'),
    };
  });
}

const APPLIED_LABEL: Record<string, string> = {
  skip_preface_rows: '跳过起始说明行',
  flatten_header: '展平二级表头',
  drop_summary_rows: '剔除汇总行',
  normalize_ragged_rows: '行列归一',
  fill_merged_cells: '填充合并单元格',
  trim_top: '裁剪顶部行',
  trim_bottom: '裁剪底部行',
};

function appliedText(code: string): string {
  const [name, count] = code.split(':');
  const label = APPLIED_LABEL[name] || name;
  return count ? `${label} ${count}` : label;
}

export default function DataAssetsTab({
  kbId, canWrite = false, autoPublish = true, onAutoPublishChange,
}: Props) {
  const { t } = useTranslation();
  const [items, setItems] = useState<SemanticPublication[]>([]);
  const [pending, setPending] = useState<PendingDataAsset[]>([]);
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [error, setError] = useState('');

  const [drawerOpen, setDrawerOpen] = useState(false);
  const [docs, setDocs] = useState<ManualDocItem[]>([]);
  const [docsLoading, setDocsLoading] = useState(false);
  const [docId, setDocId] = useState<string>();
  const [sheetIndex, setSheetIndex] = useState(0);
  const [tableIndex, setTableIndex] = useState(0);
  const [tableRegions, setTableRegions] = useState<TableRegionSheet[]>([]);
  const [regionsLoading, setRegionsLoading] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [preview, setPreview] = useState<DataAssetPreviewResult | null>(null);
  const [previewError, setPreviewError] = useState<{
    message: string;
    fidelity?: string;
    reasons?: string[];
  } | null>(null);
  const [transform, setTransform] = useState<DataAssetTransform>({
    exclude_summary_rows: true,
  });
  /**
   * 转置是否启用：以转换参数为准；预览响应里明确带了 transpose 时也视为开启，
   * 避免状态回填与预览结果分叉（预览已转置、开关却仍显示关闭）。
   */
  const transposeEnabled = Boolean(transform.transpose)
    || Boolean(
      preview?.transform_meta?.transpose
      && Object.keys(preview.transform_meta.transpose).length > 0,
    );
  /** 横表建议已自动应用过一次；用户手动关掉后不再自动开。 */
  const autoTransposeAppliedRef = useRef(false);
  const transposeDismissedRef = useRef(false);
  const runPreviewRef = useRef<(
    payload?: DataAssetTransform,
    targetDocId?: string,
    targetSheetIndex?: number,
    targetTableIndex?: number,
  ) => void>(() => {});
  const [editorColumns, setEditorColumns] = useState<EditorColumn[]>([]);
  /** 产出当前预览的转换参数；发布必须原样带上它才能对上 spec_hash。 */
  const [previewPayload, setPreviewPayload] = useState<DataAssetTransform | undefined>();
  /** 预览后是否改过编辑器；改过就必须重新预览。 */
  const [editorDirty, setEditorDirty] = useState(false);
  const [publishing, setPublishing] = useState(false);
  const [publishResult, setPublishResult] = useState<DataAssetPublishResult | null>(null);
  const [publishError, setPublishError] = useState<DataAssetPublishResult | null>(null);
  const [rollingBackId, setRollingBackId] = useState<string>();

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      const res = await listStructuredDataAssets(kbId);
      setItems(res.items);
      setPending(res.pending);
    } catch (e) {
      setError(getErrorMessage(e, t('domainKnowledge.dataAssets.loadFailed')));
    } finally {
      setLoading(false);
    }
  }, [kbId, t]);

  useEffect(() => { void load(); }, [load]);

  const loadDocs = useCallback(async () => {
    setDocsLoading(true);
    try {
      // 后端 `/documents` 的 page_size 上限是 100（超出直接 422）。
      const res = await getManualDocList(
        { knowledgeBaseId: kbId, page: 1, pageSize: 100 },
        t,
      );
      setDocs((res.list || []).filter((d) => SUPPORTED_FILE.test(d.name)));
    } catch (e) {
      message.error(getErrorMessage(e, t('domainKnowledge.dataAssets.docLoadFailed')));
    } finally {
      setDocsLoading(false);
    }
  }, [kbId, t]);

  const openDrawer = useCallback(() => {
    setDrawerOpen(true);
    setPreview(null);
    setPreviewError(null);
    setPublishResult(null);
    setPublishError(null);
    if (docs.length === 0) void loadDocs();
  }, [docs.length, loadDocs]);

  const resetPreview = useCallback(() => {
    setPreview(null);
    setPreviewError(null);
    setPublishResult(null);
    setPublishError(null);
    setEditorColumns([]);
    setTransform({ exclude_summary_rows: true });
    setPreviewPayload(undefined);
    setEditorDirty(false);
    autoTransposeAppliedRef.current = false;
    transposeDismissedRef.current = false;
  }, []);

  /** 级联下拉：文件的 sheet → 每个 sheet 的表区域。 */
  const loadRegions = useCallback(async (
    targetDocId: string,
    preferredSheet = 0,
    preferredTable = 0,
  ) => {
    if (!targetDocId) {
      setTableRegions([]);
      setSheetIndex(0);
      setTableIndex(0);
      return;
    }
    setRegionsLoading(true);
    try {
      const result = await listDocumentTableRegions(kbId, targetDocId);
      const sheets = result.sheets || [];
      setTableRegions(sheets);
      const sheet = sheets.find((item) => item.sheet_index === preferredSheet)
        ?? sheets[0];
      setSheetIndex(sheet?.sheet_index ?? 0);
      const table = sheet?.tables.find(
        (item) => item.table_index === preferredTable,
      ) ?? sheet?.tables[0];
      setTableIndex(table?.table_index ?? 0);
    } catch (e) {
      message.error(
        e instanceof Error
          ? e.message
          : t('domainKnowledge.dataAssets.regionsLoadFailed'),
      );
      setTableRegions([]);
    } finally {
      setRegionsLoading(false);
    }
  }, [kbId, t]);

  const runPreview = useCallback(async (
    payload?: DataAssetTransform,
    targetDocId = docId,
    targetSheetIndex = sheetIndex,
    targetTableIndex = tableIndex,
  ) => {
    if (!targetDocId) return;
    setPreviewing(true);
    setPreviewError(null);
    setPublishResult(null);
    setPublishError(null);
    try {
      const result = await previewStructuredDataAsset(
        kbId, targetDocId, targetTableIndex, payload, targetSheetIndex,
      );
      setPreview(result);
      setPreviewPayload(payload);
      setEditorDirty(false);
      const meta = result.transform_meta;
      // 只要后端返回了 transform_meta 就回填：transform_required 只是
      // “是否发生过转换”的提示，不能作为回填前提，否则转置参数会遗漏。
      if (meta) {
        setTransform((previous) => ({
          ...previous,
          header_rows: previous.header_rows
            ?? meta.header_rows
            ?? meta.source_header_levels,
          preface_rows: previous.preface_rows ?? meta.preface_rows ?? 0,
          description: previous.description
            ?? meta.description
            ?? meta.notes
            ?? '',
          exclude_summary_rows: previous.exclude_summary_rows ?? true,
          trim_top: previous.trim_top ?? 0,
          trim_bottom: previous.trim_bottom ?? 0,
          // 以本次预览实际应用的转置为准（后端未转置时给的是空对象），
          // 否则会出现「预览已转置、开关却仍关闭」的分叉。
          transpose: meta.transpose && Object.keys(meta.transpose).length > 0
            ? meta.transpose
            : undefined,
        }));
        setEditorColumns((previous) => {
          const merged = mergeEditorColumns(
            previous, result.transform_columns || [],
          );
          if (!payload?.columns?.length) return merged;
          // 编辑已发布资产时，用上一版保存的列覆盖还原编辑器
          return merged.map((column) => {
            const saved = payload.columns?.find(
              (item) => item.index === column.index,
            );
            if (!saved) return column;
            return {
              ...column,
              name: saved.name ?? column.name,
              unit: saved.unit ?? column.unit,
              type: saved.type ?? column.type,
              role: saved.role ?? column.role,
            };
          });
        });
        // 待处理资产首次预览时没有已保存的转置参数；后端判定是横向表时
        // 直接按建议转置再预览一次，开关与表格保持一致。用户手动关掉后
        // （clearTranspose 置 dismissed）不再自动开启。
        const suggestion = result.transpose_suggestion;
        if (
          !meta.transpose
          && suggestion?.suggested
          && !transposeDismissedRef.current
          && !autoTransposeAppliedRef.current
        ) {
          autoTransposeAppliedRef.current = true;
          const transpose: DataAssetTransform['transpose'] = {
            index_column: suggestion.index_column ?? 0,
            start_column: suggestion.start_column ?? 1,
            end_column: suggestion.end_column,
            skip_rows: suggestion.skip_rows,
            column_names: suggestion.column_names,
            entity_name: suggestion.entity_name
              || t('domainKnowledge.dataAssets.transposeEntityName'),
          };
          setTransform((previous) => ({ ...previous, transpose }));
          // 转置前列索引整体变化，丢弃旧 columns，让后端返回转置后的列。
          runPreviewRef.current(
            { transpose, columns: undefined },
            targetDocId,
            targetSheetIndex,
            targetTableIndex,
          );
        }
      } else {
        setEditorColumns([]);
      }
    } catch (e) {
      const details = ((e as ApiError)?.errorDetails || {}) as {
        fidelity?: string;
        reasons?: string[];
      };
      setPreviewError({
        message: getErrorMessage(e, t('domainKnowledge.dataAssets.previewFailed')),
        fidelity: details.fidelity,
        reasons: Array.isArray(details.reasons) ? details.reasons : undefined,
      });
    } finally {
      setPreviewing(false);
    }
  }, [docId, kbId, sheetIndex, t, tableIndex]);

  // 自动应用横表建议时需要在 runPreview 内部再发起一次预览；
  // 用 ref 持有最新实现，避免 useCallback 自引用与依赖循环。
  useEffect(() => {
    runPreviewRef.current = runPreview;
  }, [runPreview]);

  const openPending = useCallback((item: PendingDataAsset) => {
    const targetDoc = item.source?.document_id || item.document_id;
    const targetSheet = item.source?.sheet_index ?? 0;
    const targetIndex = item.source?.table_index ?? 0;
    if (!targetDoc) return;
    setDrawerOpen(true);
    setDocId(targetDoc);
    setSheetIndex(targetSheet);
    setTableIndex(targetIndex);
    resetPreview();
    if (docs.length === 0) void loadDocs();
    void loadRegions(targetDoc, targetSheet, targetIndex);
    void runPreview(undefined, targetDoc, targetSheet, targetIndex);
  }, [docs.length, loadDocs, loadRegions, resetPreview, runPreview]);

  const openPublished = useCallback((record: SemanticPublication) => {
    const source = record.source;
    if (!source?.document_id) return;
    const targetSheet = source.sheet_index ?? 0;
    const targetIndex = source.table_index ?? 0;
    setDrawerOpen(true);
    setDocId(source.document_id);
    setSheetIndex(targetSheet);
    setTableIndex(targetIndex);
    resetPreview();
    if (docs.length === 0) void loadDocs();
    void loadRegions(source.document_id, targetSheet, targetIndex);
    // 用上一版保存的转换参数打开预览，编辑器还原为发布时的设置。
    setTransform(record.transform ?? { exclude_summary_rows: true });
    void runPreview(record.transform, source.document_id, targetSheet, targetIndex);
  }, [docs.length, loadDocs, loadRegions, resetPreview, runPreview]);

  const onScan = useCallback(async () => {
    setScanning(true);
    try {
      const result = await scanStructuredDataAssets(kbId);
      message.success(t('domainKnowledge.dataAssets.scanDone', {
        count: result.checked,
      }));
      void load();
    } catch (e) {
      message.error(
        getErrorMessage(e, t('domainKnowledge.dataAssets.scanFailed')),
      );
    } finally {
      setScanning(false);
    }
  }, [kbId, load, t]);

  const buildTransform = useCallback((): DataAssetTransform => ({
    header_rows: transform.header_rows,
    preface_rows: transform.preface_rows ?? 0,
    description: transform.description ?? '',
    exclude_summary_rows: transform.exclude_summary_rows ?? true,
    trim_top: transform.trim_top ?? 0,
    trim_bottom: transform.trim_bottom ?? 0,
    transpose: transform.transpose,
    columns: editorColumns.map((column) => ({
      index: column.index,
      name: column.name,
      unit: column.unit,
      type: column.type,
      role: column.role,
    })),
  }), [editorColumns, transform]);

  const updateEditorColumn = useCallback(
    (index: number, patch: Partial<EditorColumn>) => {
      setEditorColumns((previous) => previous.map(
        (column) => (column.index === index ? { ...column, ...patch } : column),
      ));
      setEditorDirty(true);
    },
    [],
  );

  const updateTransform = useCallback((patch: Partial<DataAssetTransform>) => {
    setTransform((previous) => ({ ...previous, ...patch }));
    setEditorDirty(true);
  }, []);

  /** 横向表一键转置：建议来自后端 `suggest_transpose`（只建议，需人确认）。 */
  const applyTranspose = useCallback(() => {
    const suggestion = preview?.transpose_suggestion;
    if (!suggestion?.suggested) return;
    const patch: DataAssetTransform = {
      transpose: {
        index_column: suggestion.index_column ?? 0,
        start_column: suggestion.start_column ?? 1,
        end_column: suggestion.end_column,
        skip_rows: suggestion.skip_rows,
        column_names: suggestion.column_names,
        entity_name: suggestion.entity_name
          || t('domainKnowledge.dataAssets.transposeEntityName'),
      },
    };
    setTransform((previous) => ({ ...previous, ...patch }));
    // 转置前列索引会整体变化，丢掉旧 columns，让预览返回转置后的新列。
    void runPreview({ ...buildTransform(), ...patch, columns: undefined });
  }, [buildTransform, preview, runPreview, t]);

  const clearTranspose = useCallback(() => {
    // 用户显式关掉转置后，本次会话不再自动应用横表建议。
    transposeDismissedRef.current = true;
    setTransform((previous) => ({ ...previous, transpose: undefined }));
    void runPreview({ ...buildTransform(), transpose: undefined, columns: undefined });
  }, [buildTransform, runPreview]);

  const onPublish = useCallback(async () => {
    if (!docId || !preview?.spec_hash) return;
    setPublishing(true);
    setPublishError(null);
    try {
      const result = await publishStructuredDataAsset({
        knowledge_base_id: kbId,
        document_id: docId,
        sheet_index: sheetIndex,
        table_index: tableIndex,
        expected_spec_hash: preview.spec_hash,
        // 必须原样带上产出这次预览的转换参数；未改过编辑器时就是首预览的
        // 自动参数（undefined = 后端自动识别），spec_hash 才对得上。
        ...(preview.transform_required && previewPayload
          ? { transform: previewPayload }
          : {}),
      });
      if (result.ok) {
        if (result.async) {
          message.info(t('domainKnowledge.dataAssets.publishQueued', {
            taskId: result.task_id || '',
          }));
          setPreview(null);
          setPublishError(null);
          void load();
        } else {
          setPublishResult(result);
          message.success(t('domainKnowledge.dataAssets.publishOk'));
          void load();
        }
      } else {
        setPublishError(result);
      }
    } catch (e) {
      setPublishError({
        ok: false,
        reason: getErrorMessage(e, t('domainKnowledge.dataAssets.publishFailed')),
      });
    } finally {
      setPublishing(false);
    }
  }, [docId, kbId, load, preview?.spec_hash,
      preview?.transform_required, previewPayload, sheetIndex, t, tableIndex]);

  const onRollback = useCallback(async (record: SemanticPublication) => {
    setRollingBackId(record.id);
    try {
      const result = await rollbackStructuredDataAsset(kbId, record.asset_id);
      if (result.ok) {
        message.success(t('domainKnowledge.dataAssets.rollbackOk'));
        if (result.catalog_ready === false) {
          message.warning(t('domainKnowledge.dataAssets.catalogStale'));
        }
        void load();
      } else {
        message.error(result.reason || result.reason_code
          || t('domainKnowledge.dataAssets.rollbackFailed'));
      }
    } catch (e) {
      message.error(getErrorMessage(e, t('domainKnowledge.dataAssets.rollbackFailed')));
    } finally {
      setRollingBackId(undefined);
    }
  }, [kbId, load, t]);

  const docOptions = useMemo(
    () => docs.map((d) => ({
      value: d.id,
      label: `${d.name} · ${d.docStatus || d.status}`,
    })),
    [docs],
  );

  const publicationColumns: ColumnsType<SemanticPublication> = useMemo(
    () => [
      {
        title: t('domainKnowledge.dataAssets.tableName'),
        key: 'table',
        render: (_: unknown, record: SemanticPublication) => (
          <Space direction="vertical" size={0}>
            {/* 可读名（文件名 / Sheet）在前，物理表名 t_... 保留可复制。 */}
            <span>{record.display_name || record.table_name}</span>
            {record.display_name && (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}
                copyable={{ text: record.table_name }}>
                <code>{record.table_name}</code>
              </Typography.Text>
            )}
          </Space>
        ),
      },
      {
        title: t('domainKnowledge.dataAssets.sourceTable'),
        key: 'source',
        render: (_: unknown, record) => {
          const source = record.source;
          const primary = source?.file_name
            ? [
                source.file_name,
                source.sheet,
                t('domainKnowledge.dataAssets.tableRegion', {
                  index: (source.table_index ?? 0) + 1,
                }),
              ].filter(Boolean).join(' · ')
            : record.asset_id;
          return (
            <Space direction="vertical" size={0}>
              <span>{primary}</span>
              <Typography.Text
                type="secondary"
                style={{ fontSize: 12 }}
                copyable={{ text: record.asset_id }}
              >
                {record.asset_id}
              </Typography.Text>
            </Space>
          );
        },
      },
      {
        title: t('domainKnowledge.dataAssets.tableDescription'),
        dataIndex: 'description',
        ellipsis: true,
        render: (value: string) => value || '—',
      },
      {
        title: t('domainKnowledge.dataAssets.rowsColumns'),
        key: 'sizes',
        render: (_: unknown, record) => (
          <span>{record.row_count} / {record.column_count}</span>
        ),
      },
      {
        title: t('domainKnowledge.dataAssets.version'),
        dataIndex: 'active_version',
        width: 90,
      },
      {
        title: t('domainKnowledge.dataAssets.specHash'),
        dataIndex: 'build_spec_hash',
        width: 120,
        render: (value: string) => (
          value
            ? <Typography.Text code title={value}>{value.slice(0, 8)}</Typography.Text>
            : '—'
        ),
      },
      {
        title: t('domainKnowledge.dataAssets.publishedAt'),
        dataIndex: 'published_at',
        width: 180,
        render: (value: string) => (value ? formatLocalDateTime(value) : '—'),
      },
      {
        title: t('domainKnowledge.dataAssets.actions'),
        key: 'actions',
        width: 230,
        render: (_: unknown, record) => (
          <Space size={4}>
            <Button
              size="small"
              icon={<EditOutlined />}
              disabled={!canWrite || !record.source?.document_id}
              onClick={() => openPublished(record)}
            >
              {t('domainKnowledge.dataAssets.editTransform')}
            </Button>
            <Popconfirm
              title={t('domainKnowledge.dataAssets.rollbackConfirm')}
              disabled={!canWrite}
              onConfirm={() => onRollback(record)}
            >
              <Button
                size="small"
                icon={<RollbackOutlined />}
                disabled={!canWrite}
                loading={rollingBackId === record.id}
              >
                {t('domainKnowledge.dataAssets.rollback')}
              </Button>
            </Popconfirm>
          </Space>
        ),
      },
    ],
    [canWrite, onRollback, openPublished, rollingBackId, t],
  );

  const pendingColumns: ColumnsType<PendingDataAsset> = useMemo(
    () => [
      {
        title: t('domainKnowledge.dataAssets.sourceTable'),
        key: 'source',
        render: (_: unknown, record) => {
          const source = record.source;
          if (!source?.file_name) return record.asset_id;
          return [
            source.file_name,
            source.sheet,
            t('domainKnowledge.dataAssets.tableRegion', {
              index: (source.table_index ?? 0) + 1,
            }),
          ].filter(Boolean).join(' · ');
        },
      },
      {
        title: t('domainKnowledge.dataAssets.status'),
        dataIndex: 'status',
        width: 140,
        render: (value: string, record: PendingDataAsset) => (
          <Tag color={
            record.publish_in_progress
              ? 'blue'
              : (value === 'failed' ? 'red' : 'orange')
          }>
            {record.publish_in_progress
              ? t('domainKnowledge.dataAssets.pendingStatusRunning')
              : value === 'failed'
                ? t('domainKnowledge.dataAssets.pendingStatusFailed')
                : t('domainKnowledge.dataAssets.pendingStatusReview')}
          </Tag>
        ),
      },
      {
        title: t('domainKnowledge.dataAssets.pendingReason'),
        key: 'reason',
        ellipsis: true,
        render: (_: unknown, record) => (
          record.publish_in_progress
            ? (record.task_id
              ? t('domainKnowledge.dataAssets.publishTaskId', {
                taskId: record.task_id,
              })
              : t('domainKnowledge.dataAssets.pendingStatusRunning'))
            : record.error_message
              || (record.reasons || []).join('、')
              || '—'
        ),
      },
      {
        title: t('domainKnowledge.dataAssets.actions'),
        key: 'actions',
        width: 140,
        render: (_: unknown, record) => (
          <Button
            size="small"
            type="primary"
            disabled={!canWrite || record.publish_in_progress}
            onClick={() => openPending(record)}
          >
            {record.publish_in_progress
              ? t('domainKnowledge.dataAssets.pendingStatusRunning')
              : t('domainKnowledge.dataAssets.pendingAction')}
          </Button>
        ),
      },
    ],
    [canWrite, openPending, t],
  );

  const previewColumnColumns: ColumnsType<DataAssetPreviewResult['preview']['columns'][number]> =
    useMemo(
      () => [
        {
          title: t('domainKnowledge.dataAssets.sourceName'),
          dataIndex: 'source_name',
        },
        { title: t('domainKnowledge.dataAssets.type'), dataIndex: 'type', width: 100 },
        {
          title: t('domainKnowledge.dataAssets.unit'),
          dataIndex: 'unit',
          width: 100,
          render: (value: string) => value || '—',
        },
        {
          title: t('domainKnowledge.dataAssets.nullable'),
          dataIndex: 'nullable',
          width: 90,
          render: (value: boolean) => (value ? '✓' : '—'),
        },
      ],
      [t],
    );

  const sampleColumns: ColumnsType<unknown[]> = useMemo(
    () => (preview?.preview.columns || []).map((column, index) => ({
      title: column.unit ? `${column.source_name}（${column.unit}）` : column.source_name,
      dataIndex: index,
      key: index,
      render: (value: unknown) => (value === null || value === undefined ? '—' : String(value)),
    })),
    [preview],
  );

  const failed = regressionFailures(publishError);
  const blocking = preview?.preview.blocking_errors || [];
  // 预览后改过转换参数（表头行数/单位/角色…）→ 必须先重新预览，
  // 否则 spec_hash 与发布请求里的 transform 对不上（后端会回 source_changed）。
  // 首预览的自动参数已经填进编辑器，此时不算「脏」；只有用户改过才要求
  // 重新预览，否则可以直接确认发布（发布的 transform 用 previewPayload）。
  const transformDirty = Boolean(preview && editorDirty);
  const warnings = preview?.preview.warnings || [];

  return (
    <Card
      title={t('domainKnowledge.dataAssets.title')}
      extra={(
        <Space>
          {onAutoPublishChange && (
            <Tooltip title={t('domainKnowledge.autoPublishVerifiedTablesDesc')}>
              <Space size={4}>
                <Typography.Text>
                  {t('domainKnowledge.autoPublishVerifiedTables')}
                </Typography.Text>
                <Switch
                  size="small"
                  checked={autoPublish}
                  disabled={!canWrite}
                  onChange={onAutoPublishChange}
                />
              </Space>
            </Tooltip>
          )}
          <Button
            onClick={() => void onScan()}
            loading={scanning}
            disabled={!canWrite}
          >
            {t('domainKnowledge.dataAssets.scanButton')}
          </Button>
          <Button icon={<ReloadOutlined />} onClick={() => void load()} loading={loading}>
            {t('domainKnowledge.dataAssets.refresh')}
          </Button>
          <Button
            type="primary"
            icon={<CloudUploadOutlined />}
            disabled={!canWrite}
            onClick={openDrawer}
          >
            {t('domainKnowledge.dataAssets.publishButton')}
          </Button>
        </Space>
      )}
    >
      {error && (
        <Alert
          type="error"
          showIcon
          message={error}
          action={<Button size="small" onClick={() => void load()}>{t('common.retry')}</Button>}
          style={{ marginBottom: 16 }}
        />
      )}

      <Spin spinning={loading}>
        <Table<SemanticPublication>
          rowKey="id"
          size="small"
          columns={publicationColumns}
          dataSource={items}
          pagination={false}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={t('domainKnowledge.dataAssets.empty')}
              />
            ),
          }}
        />
      </Spin>

      {pending.length > 0 && (
        <Card
          size="small"
          title={t('domainKnowledge.dataAssets.pendingTitle')}
          style={{ marginTop: 16 }}
        >
          <Table<PendingDataAsset>
            rowKey="id"
            size="small"
            pagination={false}
            dataSource={pending}
            columns={pendingColumns}
            locale={{ emptyText: '—' }}
          />
        </Card>
      )}

      <Drawer
        title={t('domainKnowledge.dataAssets.publishTitle')}
        open={drawerOpen}
        width={760}
        onClose={() => setDrawerOpen(false)}
        destroyOnClose
      >
        <Space direction="vertical" size="middle" style={{ width: '100%' }}>
          <Typography.Paragraph type="secondary" style={{ marginBottom: 0 }}>
            {t('domainKnowledge.dataAssets.docHint')}
          </Typography.Paragraph>

          <Select
            showSearch
            allowClear
            style={{ width: '100%' }}
            placeholder={t('domainKnowledge.dataAssets.documentPlaceholder')}
            loading={docsLoading}
            options={docOptions}
            optionFilterProp="label"
            value={docId}
            onChange={(value) => {
              setDocId(value);
              setSheetIndex(0);
              setTableIndex(0);
              resetPreview();
              if (value) void loadRegions(value, 0, 0);
              else setTableRegions([]);
            }}
          />

          <Space wrap>
            <Tooltip title={t('domainKnowledge.dataAssets.sheetHint')}>
              <span>{t('domainKnowledge.dataAssets.sheet')}</span>
            </Tooltip>
            <Select
              style={{ width: 220 }}
              loading={regionsLoading}
              value={sheetIndex}
              disabled={!docId || tableRegions.length === 0}
              options={tableRegions.map((sheet) => ({
                value: sheet.sheet_index,
                label: sheet.sheet_name || `Sheet ${sheet.sheet_index + 1}`,
              }))}
              onChange={(value) => {
                setSheetIndex(Number(value));
                const sheet = tableRegions.find(
                  (item) => item.sheet_index === Number(value),
                );
                setTableIndex(sheet?.tables[0]?.table_index ?? 0);
                resetPreview();
              }}
            />
            <Tooltip title={t('domainKnowledge.dataAssets.tableIndexHint')}>
              <span>{t('domainKnowledge.dataAssets.tableIndex')}</span>
            </Tooltip>
            <Select
              style={{ width: 260 }}
              loading={regionsLoading}
              value={tableIndex}
              disabled={!docId || tableRegions.length === 0}
              options={(tableRegions.find(
                (item) => item.sheet_index === sheetIndex,
              )?.tables ?? []).map((table) => ({
                value: table.table_index,
                label: t('domainKnowledge.dataAssets.tableRegionOption', {
                  index: table.table_index + 1,
                  rows: table.row_count,
                  columns: table.column_count,
                }),
              }))}
              onChange={(value) => {
                setTableIndex(Number(value));
                resetPreview();
              }}
            />
            <Button
              type="primary"
              // 预览必须带上当前编辑器状态，否则会把已开启的转置
              // （以及表头/说明等）当成「未应用」回填掉，开关随之变灰。
              onClick={() => void runPreview(buildTransform())}
              loading={previewing}
              disabled={!docId}
            >
              {previewing
                ? t('domainKnowledge.dataAssets.previewing')
                : t('domainKnowledge.dataAssets.preview')}
            </Button>
          </Space>

          {previewError && (
            <Alert
              type="error"
              showIcon
              message={previewError.message}
              description={(
                <Space direction="vertical" size={2}>
                  {previewError.fidelity && (
                    <span>
                      {t('domainKnowledge.dataAssets.fidelity')}：{previewError.fidelity}
                    </span>
                  )}
                  {(previewError.reasons?.length ?? 0) > 0 && (
                    <span>
                      {t('domainKnowledge.dataAssets.previewReasons')}：
                      {previewError.reasons?.join(', ')}
                    </span>
                  )}
                </Space>
              )}
            />
          )}

          {preview && (
            <>
              <Descriptions size="small" column={2} bordered>
                <Descriptions.Item label="asset_id" span={2}>
                  <Typography.Text code>{preview.asset_id}</Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label={t('domainKnowledge.dataAssets.tableName')} span={2}>
                  <Typography.Text code>
                    {preview.spec.table.schema}.{preview.spec.table.name}
                  </Typography.Text>
                </Descriptions.Item>
                <Descriptions.Item label={t('domainKnowledge.dataAssets.rowsColumns')}>
                  {preview.preview.row_count} / {preview.preview.columns.length}
                </Descriptions.Item>
                <Descriptions.Item label={t('domainKnowledge.dataAssets.fidelity')}>
                  <Tag color={preview.spec.source.fidelity === 'verified' ? 'green' : 'orange'}>
                    {preview.spec.source.fidelity}
                  </Tag>
                </Descriptions.Item>
                <Descriptions.Item label={t('domainKnowledge.dataAssets.specHash')} span={2}>
                  <Typography.Text code copyable>{preview.spec_hash}</Typography.Text>
                </Descriptions.Item>
              </Descriptions>

              <div>
                <div style={{ marginBottom: 4, fontWeight: 500 }}>
                  {t('domainKnowledge.dataAssets.tableDescription')}
                </div>
                <Input.TextArea
                  rows={2}
                  value={transform.description ?? ''}
                  placeholder={t('domainKnowledge.dataAssets.tableDescriptionPlaceholder')}
                  onChange={(event) => updateTransform({
                    description: event.target.value,
                  })}
                />
              </div>

              {blocking.length > 0 && (
                <Alert
                  type="error"
                  showIcon
                  message={t('domainKnowledge.dataAssets.blockingErrors')}
                  description={(
                    <ul style={{ margin: 0, paddingLeft: 18 }}>
                      {blocking.map((issue, index) => (
                        <li key={`${issue.code}-${index}`}>
                          {issue.code}{issue.column ? ` · ${issue.column}` : ''}
                          {issue.message ? `：${issue.message}` : ''}
                        </li>
                      ))}
                    </ul>
                  )}
                />
              )}
              {warnings.length > 0 && (
                <Alert
                  type="warning"
                  showIcon
                  message={t('domainKnowledge.dataAssets.warnings')}
                  description={(
                    <ul style={{ margin: 0, paddingLeft: 18 }}>
                      {warnings.map((issue, index) => (
                        <li key={`${issue.code}-${index}`}>
                          {issue.code}{issue.column ? ` · ${issue.column}` : ''}
                          {issue.message ? `：${issue.message}` : ''}
                        </li>
                      ))}
                    </ul>
                  )}
                />
              )}

              <Table
                size="small"
                rowKey="name"
                pagination={false}
                columns={previewColumnColumns}
                dataSource={preview.preview.columns}
              />

              {preview.transform_required && (
                <Card
                  size="small"
                  title={t('domainKnowledge.dataAssets.transformTitle')}
                >
                  <Space wrap size={12} style={{ marginBottom: 12 }}>
                    {/* 每组「标签 + 控件」必须包在一起：外层换行时标签和开关
                        不能被拆到两行，否则用户会把上一行末尾的开关认成下一行的。 */}
                    <Space size={4}>
                      <span>{t('domainKnowledge.dataAssets.prefaceRows')}</span>
                      <InputNumber
                        min={0}
                        value={transform.preface_rows ?? 0}
                        onChange={(value) => updateTransform({
                          preface_rows: Number(value ?? 0),
                        })}
                      />
                    </Space>
                    <Space size={4}>
                      <span>{t('domainKnowledge.dataAssets.headerRows')}</span>
                      <Select
                        style={{ width: 90 }}
                        value={transform.header_rows ?? 1}
                        options={[{ value: 1 }, { value: 2 }]}
                        onChange={(value) => updateTransform({
                          header_rows: value,
                        })}
                      />
                    </Space>
                    <Space size={4}>
                      <span>{t('domainKnowledge.dataAssets.excludeSummary')}</span>
                      <Switch
                        checked={transform.exclude_summary_rows !== false}
                        onChange={(checked) => updateTransform({
                          exclude_summary_rows: checked,
                        })}
                      />
                    </Space>
                    <Space size={4}>
                      <span
                        title={t('domainKnowledge.dataAssets.transposeSuggestedDesc')}
                      >
                        {t('domainKnowledge.dataAssets.transposeToggle')}
                      </span>
                      <Switch
                        checked={transposeEnabled}
                        title={t('domainKnowledge.dataAssets.transposeSuggestedDesc')}
                        onChange={(checked) => {
                          if (checked) void applyTranspose();
                          else void clearTranspose();
                        }}
                      />
                    </Space>
                    <Space size={4}>
                      <span>{t('domainKnowledge.dataAssets.trimTop')}</span>
                      <InputNumber
                        min={0}
                        value={transform.trim_top ?? 0}
                        onChange={(value) => updateTransform({
                          trim_top: Number(value ?? 0),
                        })}
                      />
                    </Space>
                    <Space size={4}>
                      <span>{t('domainKnowledge.dataAssets.trimBottom')}</span>
                      <InputNumber
                        min={0}
                        value={transform.trim_bottom ?? 0}
                        onChange={(value) => updateTransform({
                          trim_bottom: Number(value ?? 0),
                        })}
                      />
                    </Space>
                    <Button
                      size="small"
                      loading={previewing}
                      onClick={() => void runPreview(buildTransform())}
                    >
                      {t('domainKnowledge.dataAssets.repreview')}
                    </Button>
                  </Space>

                  {(preview.transform_meta?.applied?.length ?? 0) > 0 && (
                    <Alert
                      type="info"
                      showIcon
                      style={{ marginBottom: 12 }}
                      message={(preview.transform_meta?.applied || [])
                        .map(appliedText).join('；')}
                    />
                  )}

                  <Table<EditorColumn>
                    size="small"
                    rowKey="index"
                    pagination={false}
                    scroll={{ x: 'max-content' }}
                    dataSource={editorColumns}
                    columns={[
                      {
                        title: t('domainKnowledge.dataAssets.sourceName'),
                        dataIndex: 'sourceName',
                        width: 220,
                      },
                      {
                        title: t('domainKnowledge.dataAssets.displayName'),
                        key: 'name',
                        width: 220,
                        render: (_: unknown, record) => (
                          <Input
                            size="small"
                            value={record.name}
                            onChange={(event) => updateEditorColumn(
                              record.index, { name: event.target.value },
                            )}
                          />
                        ),
                      },
                      {
                        title: t('domainKnowledge.dataAssets.type'),
                        key: 'type',
                        width: 110,
                        render: (_: unknown, record) => (
                          <Select
                            size="small"
                            style={{ width: 90 }}
                            value={record.type}
                            options={[
                              { value: 'text', label: 'text' },
                              { value: 'numeric', label: 'numeric' },
                            ]}
                            onChange={(value: 'text' | 'numeric') => updateEditorColumn(
                              record.index, { type: value },
                            )}
                          />
                        ),
                      },
                      {
                        title: t('domainKnowledge.dataAssets.unit'),
                        key: 'unit',
                        width: 130,
                        render: (_: unknown, record) => (
                          <Input
                            size="small"
                            value={record.unit}
                            placeholder={record.suggestedUnit}
                            status={record.ratioHint && !record.unit
                              ? 'warning' : undefined}
                            onChange={(event) => updateEditorColumn(
                              record.index, { unit: event.target.value },
                            )}
                          />
                        ),
                      },
                      {
                        title: t('domainKnowledge.dataAssets.role'),
                        key: 'role',
                        width: 130,
                        render: (_: unknown, record) => (
                          <Select
                            size="small"
                            style={{ width: 110 }}
                            value={record.role}
                            options={[
                              { value: 'dimension', label: t('domainKnowledge.dataAssets.roleDimension') },
                              { value: 'metric', label: t('domainKnowledge.dataAssets.roleMetric') },
                              { value: 'ignore', label: t('domainKnowledge.dataAssets.roleIgnore') },
                            ]}
                            onChange={(value: 'dimension' | 'metric' | 'ignore') => updateEditorColumn(
                              record.index, { role: value },
                            )}
                          />
                        ),
                      },
                    ]}
                  />
                </Card>
              )}

              {preview.preview.sample_rows.length > 0 && (
                <Table<unknown[]>
                  size="small"
                  rowKey={(_, index) => String(index)}
                  pagination={false}
                  scroll={{ x: 'max-content' }}
                  columns={sampleColumns}
                  dataSource={preview.preview.sample_rows}
                />
              )}

              {publishResult?.ok && (
                <Alert
                  type="success"
                  showIcon
                  message={t('domainKnowledge.dataAssets.publishOk')}
                  description={(
                    <span>
                      {t('domainKnowledge.dataAssets.regressionSummary', {
                        checked: publishResult.regression?.checked ?? 0,
                        passed: publishResult.regression?.passed ?? 0,
                        skipped: publishResult.regression?.skipped?.length ?? 0,
                      })}
                      {publishResult.catalog_ready === false && (
                        <div style={{ marginTop: 4 }}>
                          {t('domainKnowledge.dataAssets.catalogStale')}
                        </div>
                      )}
                    </span>
                  )}
                />
              )}

              {publishError && (
                <Alert
                  type="error"
                  showIcon
                  message={publishError.reason || t('domainKnowledge.dataAssets.publishFailed')}
                  description={(
                    <Space direction="vertical" size="small" style={{ width: '100%' }}>
                      {publishError.stage && (
                        <span>
                          {t('domainKnowledge.dataAssets.stage')}：{publishError.stage}
                        </span>
                      )}
                      {(publishError.blocking_errors?.length ?? 0) > 0 && (
                        <ul style={{ margin: 0, paddingLeft: 18 }}>
                          {(publishError.blocking_errors || []).map((issue, index) => (
                            <li key={`${issue.code}-${index}`}>
                              {issue.code}{issue.column ? ` · ${issue.column}` : ''}
                              {issue.message ? `：${issue.message}` : ''}
                            </li>
                          ))}
                        </ul>
                      )}
                      {failed.length > 0 && (
                        <Table<RegressionFailure>
                          size="small"
                          rowKey="id"
                          pagination={false}
                          dataSource={failed}
                          columns={[
                            { title: t('domainKnowledge.dataAssets.question'), dataIndex: 'name' },
                            { title: t('domainKnowledge.dataAssets.reason'), dataIndex: 'reason', width: 160 },
                            {
                              title: t('domainKnowledge.dataAssets.expectedActual'),
                              key: 'diff',
                              render: (_: unknown, record) => (
                                <span>
                                  {record.diffs?.join(', ') || '—'}
                                  {record.expected && (
                                    <Typography.Text code style={{ marginLeft: 8 }}>
                                      {JSON.stringify(record.expected)}
                                    </Typography.Text>
                                  )}
                                  {record.actual && (
                                    <Typography.Text code style={{ marginLeft: 4 }}>
                                      → {JSON.stringify(record.actual)}
                                    </Typography.Text>
                                  )}
                                </span>
                              ),
                            },
                          ]}
                        />
                      )}
                    </Space>
                  )}
                />
              )}

              <Space>
                {transformDirty && (
                  <Typography.Text type="warning">
                    {t('domainKnowledge.dataAssets.transformDirty')}
                  </Typography.Text>
                )}
                <Popconfirm
                  title={t('domainKnowledge.dataAssets.publishConfirm')}
                  onConfirm={() => void onPublish()}
                  disabled={
                    blocking.length > 0 || transformDirty
                    || publishing || publishResult?.ok === true
                  }
                >
                  <Button
                    type="primary"
                    danger
                    loading={publishing}
                    disabled={
                      blocking.length > 0 || transformDirty
                      || publishResult?.ok === true
                    }
                  >
                    {publishing
                      ? t('domainKnowledge.dataAssets.publishing')
                      : t('domainKnowledge.dataAssets.confirmPublish')}
                  </Button>
                </Popconfirm>
              </Space>
            </>
          )}
        </Space>
      </Drawer>
    </Card>
  );
}
