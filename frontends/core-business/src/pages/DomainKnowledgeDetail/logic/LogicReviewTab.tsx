import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Collapse, Descriptions, Drawer, Dropdown, Empty, Input, Modal, Select, Space, Spin, Table, Tag, Tooltip, Typography, message } from 'antd';
import { PlayCircleOutlined, PlusOutlined, ReloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import {
  createLogicBatch,
  listLogicSourceScopes,
  getLogicBatchReport,
  getLogicSnapshot,
  listLogicBatches,
  listLogicDecisions,
  listLogicReviewJobs,
  recordLogicDecision,
  replayLogicReviewRun,
  compareLogicGraphProjection,
  refreshLogicBatchFacts,
  type LogicGraphCompare,
  type LogicReplayResult,
  runLogicBatch,
  type LogicDecisionEvent,
  type LogicRuleDecision,
  type LogicBatch,
  type LogicReviewJob,
  type LogicReviewReport,
  type LogicSnapshotDetail,
} from '@/api/logicEngine';
import { buildZipBlob } from '@/utils/zipStore';
import { bboxPct } from '@/components/bboxOverlay';
import { buildAnnotationBoxes } from './annotationBoxes';
import { getLogicDocumentFile, getLogicDocumentSpans, type LogicDocumentChunkSpans } from '@/api/logicEngine';

interface Props {
  kbId: string;
  canWrite?: boolean;
  /** 父页签要求"看这个批次"（文件详情里的重新审查之后） */
  focusBatchId?: string | null;
  /**
   * 固定批次模式：嵌入文档页的报告抽屉时用 —— 只展示这一批的 job 与报告，
   * 不再给"新建批次/选批次"（那是文档页的职责）。
   */
  fixedBatchId?: string | null;
  /** 报告里点「查看结果」：交给调用方打开该材料的审核结果 */
  onOpenDocument?: (documentId: string) => void;
}

const JOB_COLOR: Record<string, string> = {
  queued: 'default',
  capturing_inputs: 'processing',
  materializing_evidence: 'processing',
  planning: 'processing',
  running: 'processing',
  succeeded: 'success',
  failed: 'error',
};

const OVERALL_COLOR: Record<string, string> = {
  pass: 'success',
  reject: 'error',
  manual_review: 'warning',
  empty: 'default',
};

// 与后端 job 状态机一致：queued + 四个执行阶段都算「还在跑」，
// 少一个就会在跑到那一段时停掉轮询，页面停在一个再也不会自己更新的状态上。
const ACTIVE_STATUSES = new Set([
  'queued',
  'capturing_inputs',
  'materializing_evidence',
  'planning',
  'running',
]);

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/** 状态串给人看：后端状态值是协议，显示要走 i18n；没登记的值退回原样，别把界面弄空。 */
const statusLabel = (t: (key: string) => string, value: string): string => {
  const key = `logicReview.status.${value}`;
  const label = t(key);
  return label === key ? value : label;
};

/** 报告内嵌标注图：展开文档行时加载原图 + span 坐标，按 decisions 的 sourceQuote 画框 */
function ReportDocAnnotation({
  documentId,
  decisions,
}: {
  documentId: string;
  decisions: LogicRuleDecision[];
}) {
  const { t } = useTranslation();
  const [dataUrl, setDataUrl] = useState('');
  const [spans, setSpans] = useState<LogicDocumentChunkSpans[]>([]);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let alive = true;
    setLoaded(false);
    void (async () => {
      try {
        const [file, spanList] = await Promise.all([
          getLogicDocumentFile(documentId).catch(() => null),
          getLogicDocumentSpans(documentId).catch(() => [] as LogicDocumentChunkSpans[]),
        ]);
        if (!alive) return;
        setDataUrl(file?.dataUrl || '');
        setSpans(spanList || []);
      } finally {
        if (alive) setLoaded(true);
      }
    })();
    return () => { alive = false; };
  }, [documentId]);

  if (!loaded || !dataUrl) return null;

  const boxes = buildAnnotationBoxes(
    spans,
    decisions
      .filter((item) => item.sourceQuote)
      .map((item) => ({
        quote: item.sourceQuote || '',
        ruleId: item.ruleId,
        title: item.ruleTitle || item.ruleId,
        decision: item.decision,
      })),
  );
  const located = new Set(boxes.flatMap((box) => box.rules.map((rule) => rule.ruleId)));
  const unlocated = decisions.filter((item) => !located.has(item.ruleId));

  return (
    <div>
      <Typography.Text strong style={{ display: 'block', marginBottom: 6 }}>
        {t('logicReview.annotationTitle')}
      </Typography.Text>
      <div
        style={{
          position: 'relative', display: 'inline-block', maxWidth: '100%',
          border: '1px solid var(--yx-border-light)', borderRadius: 4,
        }}
      >
        <img src={dataUrl} alt="" style={{ display: 'block', maxWidth: '100%', maxHeight: 420 }} />
        {boxes.map((box, index) => (
          <div
            key={index}
            style={{ ...bboxPct(box.bbox), border: '2px solid #ef4444', background: 'rgba(239,68,68,0.12)' }}
          >
            <span
              style={{
                position: 'absolute', left: -6, top: -6,
                minWidth: 16, height: 16, borderRadius: 8,
                background: '#ef4444', color: '#fff', fontSize: 10,
                lineHeight: '16px', textAlign: 'center', padding: '0 3px',
                boxSizing: 'border-box',
              }}
            >
              {index + 1}
            </span>
          </div>
        ))}
      </div>
      {boxes.length ? (
        <Space direction="vertical" size={2} style={{ width: '100%', marginTop: 6 }}>
          {boxes.map((box, index) => (
            <Typography.Text key={index} style={{ fontSize: 12 }}>
              <Tag color="red" style={{ marginInlineEnd: 6 }}>{index + 1}</Tag>
              {box.rules.map((rule) => `${rule.ruleId} ${rule.title}`).join(' / ')}
            </Typography.Text>
          ))}
        </Space>
      ) : null}
      {unlocated.length ? (
        <Typography.Text type="secondary" style={{ display: 'block', marginTop: 4, fontSize: 12 }}>
          {t('logicReview.unlocated', { count: unlocated.length })}：
          {unlocated.map((item) => `${item.ruleId} ${item.ruleTitle || ''}`.trim()).join('、')}
        </Typography.Text>
      ) : null}
    </div>
  );
}

export default function LogicReviewTab({
  kbId, canWrite = false, focusBatchId = null, fixedBatchId = null, onOpenDocument,
}: Props) {
  const { t } = useTranslation();
  const [batches, setBatches] = useState<LogicBatch[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);

  // 从文件详情的「重新审查」切过来时，直接选中刚入队的批次
  useEffect(() => {
    if (fixedBatchId) setSelectedId(fixedBatchId);
  }, [fixedBatchId]);

  useEffect(() => {
    if (focusBatchId) setSelectedId(focusBatchId);
  }, [focusBatchId]);
  const [jobs, setJobs] = useState<LogicReviewJob[]>([]);
  const [report, setReport] = useState<LogicReviewReport | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [folderId, setFolderId] = useState('');
  const [batchName, setBatchName] = useState('');
  const [scope, setScope] = useState('');
  const [scopes, setScopes] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const pollTimer = useRef<number | null>(null);
  const [snapshotOpen, setSnapshotOpen] = useState(false);
  const [snapshotDetail, setSnapshotDetail] = useState<LogicSnapshotDetail | null>(null);
  const [snapshotLoading, setSnapshotLoading] = useState(false);

  const [replay, setReplay] = useState<LogicReplayResult | null>(null);
  const [replaying, setReplaying] = useState(false);
  const [graph, setGraph] = useState<LogicGraphCompare | null>(null);
  const [graphing, setGraphing] = useState(false);
  // 报告里的「文档审核结果」：按名称搜索 + 按结论筛选
  const [docKeyword, setDocKeyword] = useState('');
  const [docOverall, setDocOverall] = useState('all');

  const handleGraph = async () => {
    if (!report) return;
    setGraphing(true);
    setGraph(null);
    try {
      setGraph(await compareLogicGraphProjection(report.id));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setGraphing(false);
    }
  };

  const handleReplay = async () => {
    if (!report) return;
    setReplaying(true);
    setReplay(null);
    try {
      const result = await replayLogicReviewRun(report.id);
      setReplay(result);
      if (result.match) {
        message.success(t('logicReview.replayMatch'));
      } else {
        message.warning(t('logicReview.replayDiff', { count: result.diffs.length }));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setReplaying(false);
    }
  };

  const [decisions, setDecisions] = useState<LogicDecisionEvent[]>([]);
  const [decisionOpen, setDecisionOpen] = useState(false);
  const [decisionTarget, setDecisionTarget] = useState<{ type: 'rule' | 'document' | 'document_rule'; key: string } | null>(null);
  const [decisionValue, setDecisionValue] = useState<string>('reject');
  const [decisionReason, setDecisionReason] = useState('');
  const [decisionSaving, setDecisionSaving] = useState(false);

  const loadDecisions = useCallback(async (runId: string) => {
    try {
      setDecisions(await listLogicDecisions(runId));
    } catch {
      setDecisions([]);
    }
  }, []);

  const openDecision = (type: 'rule' | 'document' | 'document_rule', key: string, current: string) => {
    setDecisionTarget({ type, key });
    setDecisionValue(current === 'pass' ? 'reject' : 'pass');
    setDecisionReason('');
    setDecisionOpen(true);
  };

  const saveDecision = async () => {
    if (!decisionTarget || !report) return;
    setDecisionSaving(true);
    try {
      await recordLogicDecision(report.id, {
        targetType: decisionTarget.type,
        targetKey: decisionTarget.key,
        decision: decisionValue,
        reason: decisionReason,
      });
      message.success(t('logicReview.decisionSaved'));
      setDecisionOpen(false);
      await loadDecisions(report.id);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionSaving(false);
    }
  };

  const openSnapshot = async (snapshotId: string) => {
    setSnapshotOpen(true);
    setSnapshotLoading(true);
    setSnapshotDetail(null);
    try {
      setSnapshotDetail(await getLogicSnapshot(snapshotId));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSnapshotLoading(false);
    }
  };

  const loadBatches = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const list = await listLogicBatches(kbId);
      setBatches(list);
      setSelectedId((current) => current ?? list[0]?.id ?? null);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [kbId]);

  const loadDetail = useCallback(async (batchId: string) => {
    setDetailLoading(true);
    try {
      const [jobList, latest] = await Promise.all([
        listLogicReviewJobs(batchId),
        getLogicBatchReport(batchId),
      ]);
      setJobs(jobList);
      setReport(latest);
      if (latest?.id) {
        void loadDecisions(latest.id);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDetailLoading(false);
    }
  }, [loadDecisions]);

  useEffect(() => {
    void loadBatches();
  }, [loadBatches]);

  useEffect(() => {
    if (selectedId) void loadDetail(selectedId);
  }, [selectedId, loadDetail]);

  // 有活跃 job 时轮询（queued 与四个执行阶段 → 终态）
  useEffect(() => {
    if (pollTimer.current) {
      window.clearTimeout(pollTimer.current);
      pollTimer.current = null;
    }
    const hasActive = jobs.some((job) => ACTIVE_STATUSES.has(job.status));
    if (!hasActive || !selectedId) return undefined;
    pollTimer.current = window.setTimeout(() => {
      void loadDetail(selectedId);
    }, 4000);
    return () => {
      if (pollTimer.current) window.clearTimeout(pollTimer.current);
    };
  }, [jobs, selectedId, loadDetail]);

  // 一个批次只属于一个 scope：单 scope 预填、多 scope 必选、无 scope 先发布规制
  const loadScopes = useCallback(async () => {
    try {
      const data = await listLogicSourceScopes(kbId);
      setScopes(data.scopes);
      setScope((prev) => prev || data.defaultScope);
    } catch {
      setScopes([]);
    }
  }, [kbId]);

  useEffect(() => {
    void loadScopes();
  }, [loadScopes]);

  const handleCreate = async () => {
    if (!folderId.trim()) {
      message.warning(t('logicReview.folderRequired'));
      return;
    }
    if (!scope) {
      message.warning(scopes.length ? t('logicReview.scopeRequired') : t('logicReview.scopeEmpty'));
      return;
    }
    setBusy(true);
    try {
      const created = await createLogicBatch(kbId, folderId.trim(), batchName.trim() || folderId.trim(), scope);
      message.success(t('logicReview.batchCreated'));
      setFolderId('');
      setBatchName('');
      setSelectedId(created.id);
      await loadBatches();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const handleRun = async () => {
    if (!selectedId) return;
    setBusy(true);
    try {
      await runLogicBatch(selectedId);
      message.success(t('logicReview.queued'));
      await loadDetail(selectedId);
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const batchColumns = [
    { title: t('logicReview.column.name'), dataIndex: 'name', key: 'name' },
    { title: t('logicReview.column.folder'), dataIndex: 'folderId', key: 'folderId' },
    {
      title: t('logicReview.column.status'),
      dataIndex: 'status',
      key: 'status',
      render: (value: string) => <Tag>{statusLabel(t, value)}</Tag>,
    },
  ];

  const jobColumns = [
    {
      title: t('logicReview.column.job'),
      key: 'id',
      render: (_: unknown, row: LogicReviewJob) => <Typography.Text code>{row.id.slice(0, 8)}</Typography.Text>,
    },
    {
      title: t('logicReview.column.status'),
      dataIndex: 'status',
      key: 'status',
      render: (value: string) => (
        <Tag color={JOB_COLOR[value] ?? 'default'}>{statusLabel(t, value)}</Tag>
      ),
    },
    {
      title: t('logicReview.column.attempts'),
      key: 'attempts',
      render: (_: unknown, row: LogicReviewJob) => row.attempts + '/' + row.maxAttempts,
    },
    {
      title: t('logicReview.column.generation'),
      key: 'generation',
      render: (_: unknown, row: LogicReviewJob) =>
        row.processedGeneration + '/' + row.requestedGeneration,
    },
    {
      title: t('logicReview.column.error'),
      dataIndex: 'errorMessage',
      key: 'errorMessage',
      render: (value: string | null) => value || '-',
    },
  ];

  const overallLabel = (value: string): string => {
    const key = `logicReview.verdict.${value}`;
    const label = t(key);
    return label === key ? value : label;
  };

  const escCell = (value: string) => '"' + value.replace(/"/g, '""') + '"';

  /** 汇总 CSV：文档 / 结论 / 项数 / 问题概览（导出汇总报告与打包下载共用） */
  const buildSummaryCsv = (): string => {
    if (!report) return '';
    const headers = ['document', 'overall', 'items', 'issues'];
    const rows = report.documents.map((doc) => [
      doc.fileName || '',
      overallLabel(doc.overall),
      String(doc.decisions.length),
      doc.decisions
        .filter((item) => item.decision !== 'pass')
        .map((item) => `${item.ruleId}:${item.decision}`)
        .join(' | '),
    ]);
    return [headers, ...rows].map((row) => row.map(escCell).join(',')).join('\n');
  };

  const triggerDownload = (blob: Blob, filename: string) => {
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = filename;
    link.click();
    URL.revokeObjectURL(url);
  };

  /** 导出汇总报告：前端直接生成 CSV */
  const exportSummary = () => {
    if (!report) return;
    triggerDownload(
      new Blob(['\ufeff' + buildSummaryCsv()], { type: 'text/csv;charset=utf-8' }),
      `logic-report-${report.batchId.slice(0, 8)}-${report.id.slice(0, 8)}.csv`,
    );
  };

  /** 打包下载任务报告：zip（汇总 CSV + 整份报告 JSON + 每份材料的结论 JSON） */
  const downloadTaskReports = () => {
    if (!report) return;
    const entries = [
      { name: 'summary.csv', content: '\ufeff' + buildSummaryCsv() },
      { name: 'report.json', content: JSON.stringify(report, null, 2) },
      ...report.documents.map((doc, index) => ({
        name: `documents/${String(index + 1).padStart(2, '0')}_${doc.documentId || 'doc'}.json`,
        content: JSON.stringify(doc, null, 2),
      })),
    ];
    triggerDownload(
      buildZipBlob(entries),
      `logic-reports-${report.batchId.slice(0, 8)}-${report.id.slice(0, 8)}.zip`,
    );
  };

  /** 导出 PDF：开一个可打印窗口（浏览器「另存为 PDF」） */
  const exportPdf = () => {
    if (!report) return;
    const escHtml = (value: string) => value
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
    const rows = report.documents.map((doc) => {
      const pending = doc.decisions.filter((item) => item.decision === 'manual_review').length;
      const rejected = doc.decisions.filter((item) => item.decision === 'reject').length;
      const parts: string[] = [];
      if (rejected) parts.push(`不通过 ${rejected} 项`);
      if (pending) parts.push(`待复核 ${pending} 项`);
      return '<tr><td>' + escHtml(doc.fileName || '') + '</td><td>' + escHtml(overallLabel(doc.overall))
        + '</td><td>' + doc.decisions.length + '</td><td>' + escHtml(parts.join('；') || '无异常') + '</td></tr>';
    }).join('');
    const html = '<!doctype html><html><head><meta charset="utf-8"><title>logic report</title>'
      + '<style>body{font-family:-apple-system,sans-serif;padding:24px}'
      + 'table{width:100%;border-collapse:collapse;font-size:12px}'
      + 'th,td{border:1px solid #ddd;padding:6px;text-align:left}th{background:#fafafa}</style></head><body>'
      + '<h2>批次审核报告</h2>'
      + '<p>批次 ' + escHtml(report.batchId.slice(0, 8)) + ' · 运行 ' + escHtml(report.id.slice(0, 8))
      + ' · 材料 ' + report.documents.length + '</p>'
      + '<table><thead><tr><th>材料</th><th>审核结论</th><th>审查项数量</th><th>问题概览</th></tr></thead><tbody>'
      + rows + '</tbody></table></body></html>';
    const win = window.open('', '_blank', 'width=900,height=700');
    if (!win) return;
    win.document.write(html);
    win.document.close();
    win.focus();
    win.print();
  };

  /** 强制刷新事实：清掉最近一次快照的观测缓存并重新入队 */
  const handleRefreshFacts = () => {
    if (!selectedId) return;
    Modal.confirm({
      title: t('logicReview.refreshFactsTitle'),
      content: t('logicReview.refreshFactsHint'),
      onOk: async () => {
        try {
          await refreshLogicBatchFacts(selectedId);
          message.success(t('logicReview.refreshFactsDone'));
          await loadDetail(selectedId);
        } catch (err) {
          setError(errorText(err));
        }
      },
    });
  };

  const documentColumns = [
    {
      title: t('logicReview.column.document'),
      dataIndex: 'fileName',
      key: 'fileName',
      render: (value: string | null, row: LogicReviewReport['documents'][number]) => (
        onOpenDocument && row.documentId
          ? (
            <Typography.Link onClick={() => onOpenDocument(row.documentId as string)}>
              {value || '-'}
            </Typography.Link>
          )
          : (value || '-')
      ),
    },
    {
      title: t('logicReview.column.overall'),
      dataIndex: 'overall',
      key: 'overall',
      width: 110,
      render: (value: string) => (
        <Tag color={OVERALL_COLOR[value] ?? 'default'}>{overallLabel(value)}</Tag>
      ),
    },
    {
      title: t('logicReview.column.processState'),
      key: 'processState',
      width: 110,
      render: () => <Typography.Text type="secondary">{t('logicReview.processDone')}</Typography.Text>,
    },
    {
      title: t('logicReview.column.itemCount'),
      key: 'itemCount',
      width: 120,
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => (
        t('logicReview.itemCount', { count: row.decisions.length })
      ),
    },
    {
      title: t('logicReview.column.issueOverview'),
      key: 'issueOverview',
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => {
        const pending = row.decisions.filter((item) => item.decision === 'manual_review').length;
        const rejected = row.decisions.filter((item) => item.decision === 'reject').length;
        const parts: string[] = [];
        if (rejected) parts.push(t('logicReview.issueReject', { count: rejected }));
        if (pending) parts.push(t('logicReview.issuePending', { count: pending }));
        return (
          <Space size={6} wrap>
            <Typography.Text>{parts.join('；') || t('logicReview.issueNone')}</Typography.Text>
          </Space>
        );
      },
    },
    {
      title: t('logicReview.column.category'),
      key: 'category',
      width: 130,
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => (
        row.categoryNames?.length
          ? <Space size={4} wrap>{row.categoryNames.map((name) => <Tag key={name}>{name}</Tag>)}</Space>
          : <Typography.Text type="secondary">{t('logicReview.unclassified')}</Typography.Text>
      ),
    },
    {
      title: t('logicReview.column.warnings'),
      key: 'warnings',
      width: 90,
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => {
        const list = row.warnings ?? [];
        if (!list.length) return '—';
        return (
          <Tooltip
            title={(
              <div style={{ maxWidth: 480, whiteSpace: 'pre-wrap' }}>
                {list.map((item) => item.message).join('\n')}
              </div>
            )}
          >
            <Tag color="orange" style={{ cursor: 'help' }}>{list.length}</Tag>
          </Tooltip>
        );
      },
    },
    {
      title: t('logicReview.column.actions'),
      key: 'actions',
      width: 100,
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => (
        onOpenDocument && row.documentId
          ? (
            <Button size="small" onClick={() => onOpenDocument(row.documentId as string)}>
              {t('logicReview.viewResult')}
            </Button>
          )
          : '-'
      ),
    },
  ];

  const filteredDocs = (report?.documents ?? []).filter((doc) => {
    if (docOverall !== 'all' && doc.overall !== docOverall) return false;
    const kw = docKeyword.trim().toLowerCase();
    if (kw && !(doc.fileName || '').toLowerCase().includes(kw)) return false;
    return true;
  });

  // 批次总耗时：jobs 的起止时间跨度（没有 job 或没有起止时间就显示 —）
  const jobsDurationText = (() => {
    const starts = jobs
      .map((job) => (job.startedAt ? Date.parse(job.startedAt) : NaN))
      .filter((value) => !Number.isNaN(value));
    const ends = jobs
      .map((job) => (job.finishedAt ? Date.parse(job.finishedAt) : NaN))
      .filter((value) => !Number.isNaN(value));
    if (!starts.length || !ends.length) return '—';
    const seconds = Math.max(0, Math.round((Math.max(...ends) - Math.min(...starts)) / 1000));
    if (seconds < 60) return `${seconds}s`;
    return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  })();

  if (error) {
    return (
      <Alert
        type="error"
        showIcon
        message={t('logicReview.loadFailed')}
        description={error}
        action={
          <Button size="small" icon={<ReloadOutlined />} onClick={() => void loadBatches()}>
            {t('common.retry')}
          </Button>
        }
      />
    );
  }

  const fixedMode = Boolean(fixedBatchId);

  return (
    <div className="yx-logic-review">
      {fixedMode ? null : (
      <>
      <Space style={{ marginBottom: 12 }} wrap>
        <Input
          placeholder={t('logicReview.folderPlaceholder')}
          value={folderId}
          onChange={(event) => setFolderId(event.target.value)}
          style={{ width: 180 }}
        />
        <Input
          placeholder={t('logicReview.namePlaceholder')}
          value={batchName}
          onChange={(event) => setBatchName(event.target.value)}
          style={{ width: 180 }}
        />
        {/* 一个批次只属于一个 scope：没有来源时不给选，先发布规制 */}
        <Select
          style={{ width: 180 }}
          placeholder={t('logicReview.scopePlaceholder')}
          value={scope || undefined}
          onChange={(value) => setScope(value as string)}
          disabled={!scopes.length}
          options={scopes.map((item) => ({ value: item, label: item }))}
        />
        <Button
          icon={<PlusOutlined />}
          onClick={() => void handleCreate()}
          loading={busy}
          disabled={!canWrite || !scopes.length}
        >
          {t('logicReview.createBatch')}
        </Button>
        <Button
          type="primary"
          icon={<PlayCircleOutlined />}
          onClick={() => void handleRun()}
          loading={busy}
          disabled={!canWrite || !selectedId}
        >
          {t('logicReview.runBatch')}
        </Button>
        <Button icon={<ReloadOutlined />} onClick={() => void loadBatches()} loading={loading}>
          {t('logicReview.refresh')}
        </Button>
      </Space>

      <Table<LogicBatch>
        size="small"
        rowKey="id"
        loading={loading}
        dataSource={batches}
        columns={batchColumns}
        pagination={false}
        locale={{ emptyText: t('logicReview.emptyBatches') }}
        onRow={(row) => ({ onClick: () => setSelectedId(row.id) })}
      />
      </>
      )}

      {!selectedId ? (
        <Empty style={{ marginTop: 24 }} description={t('logicReview.selectBatch')} />
      ) : (
        <div style={{ marginTop: 16 }}>
          <Collapse
            size="small"
            style={{ marginBottom: 12 }}
            items={[{
              key: 'jobs',
              label: (
                <Space size={8} wrap>
                  <Typography.Text strong>{t('logicReview.jobsTitle')}</Typography.Text>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {t('logicReview.jobsCount', { count: jobs.length })}
                  </Typography.Text>
                </Space>
              ),
              children: (
                <Table<LogicReviewJob>
                  size="small"
                  rowKey="id"
                  loading={detailLoading}
                  dataSource={jobs}
                  columns={jobColumns}
                  pagination={false}
                  locale={{ emptyText: t('logicReview.emptyJobs') }}
                />
              ),
            }]}
          />

          <Typography.Title level={5} style={{ marginTop: 16 }}>
            {t('logicReview.reportTitle')}
          </Typography.Title>
          {report ? (
            <>
              <Space style={{ marginBottom: 8 }} wrap>
                <span>{t('logicReview.overall')}</span>
                <Tag color={OVERALL_COLOR[report.overall] ?? 'default'}>{report.overall}</Tag>
                <Typography.Text type="secondary">
                  {t('logicReview.snapshot')}: {report.snapshotId.slice(0, 8)}
                </Typography.Text>
                <Button size="small" onClick={() => void openSnapshot(report.snapshotId)}>
                  {t('logicReview.snapshotView')}
                </Button>
                <Button size="small" onClick={exportSummary}>
                  {t('logicReview.exportSummary')}
                </Button>
                <Button size="small" onClick={downloadTaskReports}>
                  {t('logicReview.bundleDownload')}
                </Button>
                <Button size="small" onClick={exportPdf}>
                  {t('logicReview.exportPdf')}
                </Button>
                <Button size="small" loading={busy} onClick={() => void handleRun()}>
                  {t('logicReview.rerun')}
                </Button>
                <Dropdown
                  trigger={['click']}
                  menu={{
                    items: [{ key: 'refreshFacts', label: t('logicReview.refreshFacts') }],
                    onClick: ({ key }) => {
                      if (key === 'refreshFacts') handleRefreshFacts();
                    },
                  }}
                >
                  <Button size="small">{t('logicReview.more')}</Button>
                </Dropdown>
                <Tooltip title={t('logicReview.replayHint')}>
                  <Button
                    size="small"
                    loading={replaying}
                    data-testid="logic-replay"
                    onClick={() => void handleReplay()}
                  >
                    {t('logicReview.replay')}
                  </Button>
                </Tooltip>
                <Tooltip title={t('logicReview.graphCompareHint')}>
                  <Button
                    size="small"
                    loading={graphing}
                    data-testid="logic-graph-compare"
                    onClick={() => void handleGraph()}
                  >
                    {t('logicReview.graphCompare')}
                  </Button>
                </Tooltip>
              </Space>
              {graph ? (
                <Alert
                  style={{ marginBottom: 8 }}
                  type={graph.graphOnly.length ? 'warning' : 'info'}
                  showIcon
                  message={t('logicReview.graphCompareTitle', {
                    graph: graph.graphTotal,
                    observed: graph.observedTotal,
                  })}
                  description={
                    <Space direction="vertical" size={2}>
                      <Typography.Text style={{ fontSize: 12 }}>
                        matched: {graph.matched.map((item) => item.canonicalName || '-').join(', ') || '-'}
                      </Typography.Text>
                      <Typography.Text style={{ fontSize: 12 }}>
                        graph only: {graph.graphOnly.map((item) => item.canonicalName || item.path || '-').join(', ') || '-'}
                      </Typography.Text>
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        observed only: {graph.observedOnly.join(', ') || '-'}
                      </Typography.Text>
                    </Space>
                  }
                />
              ) : null}

              {replay ? (
                <Alert
                  style={{ marginBottom: 8 }}
                  type={replay.match ? 'success' : 'warning'}
                  showIcon
                  message={
                    replay.match
                      ? t('logicReview.replayMatch')
                      : t('logicReview.replayDiff', { count: replay.diffs.length })
                  }
                  description={
                    <Space direction="vertical" size={2}>
                      <Typography.Text type="secondary">replay run: {replay.replayRunId ?? '-'}</Typography.Text>
                      {replay.diffs.slice(0, 5).map((diff, index) => (
                        <Typography.Text key={index} style={{ fontSize: 12 }}>
                          <Tag>{diff.kind}</Tag>
                          {diff.ruleId ? diff.ruleId + ' · ' : ''}
                          {diff.documentId ?? ''}
                        </Typography.Text>
                      ))}
                      {replay.diffs.length > 5 ? (
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {t('logicReview.moreDecisions', { count: replay.diffs.length - 5 })}
                        </Typography.Text>
                      ) : null}
                    </Space>
                  }
                />
              ) : null}

              {(() => {
                const overallCounts = report.documents.reduce<Record<string, number>>((acc, doc) => {
                  acc[doc.overall] = (acc[doc.overall] ?? 0) + 1;
                  return acc;
                }, {});
                const failedJobs = jobs.filter((job) => job.status === 'failed').length;
                const activeJobs = jobs.some((job) => ACTIVE_STATUSES.has(job.status));
                const execState = activeJobs
                  ? t('logicReview.processRunning')
                  : jobs.length && jobs.every((job) => job.status === 'failed')
                    ? t('logicReview.processFailed')
                    : jobs.length
                      ? t('logicReview.processDone')
                      : '—';
                const statItems = [
                  { key: 'state', label: t('logicReview.stat.execState'), value: execState },
                  { key: 'total', label: t('logicReview.stat.materials'), value: report.documents.length },
                  { key: 'pass', label: overallLabel('pass'), value: overallCounts.pass ?? 0 },
                  { key: 'reject', label: overallLabel('reject'), value: overallCounts.reject ?? 0 },
                  { key: 'manual', label: overallLabel('manual_review'), value: overallCounts.manual_review ?? 0 },
                  {
                    key: 'na',
                    label: overallLabel('not_applicable'),
                    value: (overallCounts.not_applicable ?? 0) + (overallCounts.empty ?? 0),
                  },
                  { key: 'failed', label: t('logicReview.stat.failed'), value: failedJobs },
                ];
                return (
                  <div
                    style={{
                      display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '8px 24px',
                      padding: '8px 12px', marginBottom: 12,
                      border: '1px solid rgba(0,0,0,0.06)', borderRadius: 8, background: 'rgba(0,0,0,0.02)',
                    }}
                  >
                    {statItems.map((stat) => (
                      <span key={stat.key} style={{ display: 'inline-flex', alignItems: 'baseline', gap: 6 }}>
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{stat.label}</Typography.Text>
                        <Typography.Text strong>{stat.value}</Typography.Text>
                      </span>
                    ))}
                  </div>
                );
              })()}

              <Space style={{ marginBottom: 8 }} wrap>
                <Input
                  allowClear
                  size="small"
                  style={{ width: 220 }}
                  placeholder={t('logicReview.docSearchPlaceholder')}
                  value={docKeyword}
                  onChange={(event) => setDocKeyword(event.target.value)}
                />
                <Select
                  size="small"
                  style={{ width: 130 }}
                  value={docOverall}
                  onChange={setDocOverall}
                  options={[
                    { value: 'all', label: t('logicReview.docFilterAll') },
                    ...['pass', 'reject', 'manual_review', 'not_applicable'].map((value) => ({
                      value, label: overallLabel(value),
                    })),
                  ]}
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t('logicReview.docCount', { shown: filteredDocs.length, total: report.documents.length })}
                </Typography.Text>
              </Space>

              <Table
                size="small"
                rowKey={(row: LogicReviewReport['documents'][number]) =>
                  row.documentId ?? row.fileName ?? String(Math.random())
                }
                dataSource={filteredDocs}
                columns={documentColumns}
                pagination={false}
                locale={{ emptyText: t('logicReview.emptyDocuments') }}
                expandable={{
                  expandedRowRender: (row: LogicReviewReport['documents'][number]) => (
                    <Space direction="vertical" style={{ width: '100%' }} size={8}>
                      {row.warnings?.length ? (
                        <Alert
                          type="warning"
                          showIcon
                          message={t('logicReview.warningsTitle', { count: row.warnings.length })}
                          description={(
                            <ul style={{ margin: 0, paddingInlineStart: 18 }}>
                              {row.warnings.map((item, index) => (
                                <li key={index}>{item.message}</li>
                              ))}
                            </ul>
                          )}
                        />
                      ) : null}
                      {row.documentId ? (
                        <ReportDocAnnotation documentId={row.documentId} decisions={row.decisions} />
                      ) : null}
                      {row.ontologyExplanation?.enabled ? (
                        <Descriptions size="small" column={2} bordered title={t('logicReview.enhancementTitle')}>
                          <Descriptions.Item label={t('logicReview.enhancementNote')} span={2}>
                            {row.ontologyExplanation.note ?? '-'}
                          </Descriptions.Item>
                          <Descriptions.Item label="semantic">
                            <Typography.Text code>
                              {(row.ontologyExplanation.semanticFingerprint ?? '').slice(0, 12) || '-'}
                            </Typography.Text>
                          </Descriptions.Item>
                          <Descriptions.Item label="axiom">
                            <Typography.Text code>
                              {(row.ontologyExplanation.axiomFingerprint ?? '').slice(0, 12) || '-'}
                            </Typography.Text>
                          </Descriptions.Item>
                          <Descriptions.Item label="rule">
                            <Typography.Text code>
                              {(row.ontologyExplanation.ruleFingerprint ?? '').slice(0, 12) || '-'}
                            </Typography.Text>
                          </Descriptions.Item>
                          <Descriptions.Item label="fact_catalog">
                            <Typography.Text code>
                              {(row.ontologyExplanation.factCatalogHash ?? '').slice(0, 12) || '-'}
                            </Typography.Text>
                          </Descriptions.Item>
                          <Descriptions.Item label={t('logicReview.enhancementCounts')} span={2}>
                            {Object.entries(row.ontologyExplanation.counts ?? {})
                              .map(([key, value]) => key + ': ' + String(value))
                              .join(' · ') || '-'}
                          </Descriptions.Item>
                        </Descriptions>
                      ) : null}
                      {decisions.length ? (
                        <Descriptions size="small" column={1} bordered title={t('logicReview.decisionLog')}>
                          {decisions.slice(-5).map((event) => (
                            <Descriptions.Item
                              key={event.id}
                              label={event.targetType === 'document_rule'
                                ? 'rule: ' + event.targetKey.split(':').slice(1).join(':')
                                : event.targetType + ': ' + event.targetKey}
                            >
                              <Space size={6}>
                                <Tag color="orange">{event.decision}</Tag>
                                <Typography.Text type="secondary">{event.reason || '-'}</Typography.Text>
                                <Typography.Text type="secondary">by {event.decidedBy || '-'}</Typography.Text>
                              </Space>
                            </Descriptions.Item>
                          ))}
                        </Descriptions>
                      ) : null}
                      <Table
                      size="small"
                      rowKey="ruleId"
                      dataSource={row.decisions}
                      pagination={false}
                      columns={[
                        {
                          title: t('logicReview.column.rule'),
                          dataIndex: 'ruleId',
                          key: 'ruleId',
                          render: (value: string, decision: LogicRuleDecision) => (
                            <Space direction="vertical" size={0}>
                              <Typography.Text code>{value}</Typography.Text>
                              {decision.ruleTitle ? (
                                <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                  {decision.ruleTitle}
                                </Typography.Text>
                              ) : null}
                            </Space>
                          ),
                        },
                        {
                          title: t('logicReview.column.verdict'),
                          dataIndex: 'decision',
                          key: 'decision',
                          render: (value: string, row: LogicRuleDecision) => (
                            <Space size={4} wrap>
                              <Tag color={OVERALL_COLOR[value] ?? 'default'}>{value}</Tag>
                              {row.manualOverride ? (
                                <Tag color="orange">{t('logicFileDetail.manualOverride')}</Tag>
                              ) : null}
                              {row.manualOverride && row.autoDecision && row.autoDecision !== value ? (
                                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                                  {t('logicFileDetail.manualOverrideFrom', { value: row.autoDecision })}
                                </Typography.Text>
                              ) : null}
                            </Space>
                          ),
                        },
                        {
                          title: t('logicReview.column.reason'),
                          dataIndex: 'reason',
                          key: 'reason',
                          render: (value: string, row: LogicRuleDecision) => row.manualOverride?.reason || value,
                        },
                        {
                          title: t('logicReview.column.facts'),
                          dataIndex: 'usedFacts',
                          key: 'usedFacts',
                          render: (value: string[]) => (value ?? []).join(', ') || '-',
                        },
                        {
                          title: t('logicReview.column.sourceLocator'),
                          key: 'sourceLocator',
                          width: 150,
                          render: (_: unknown, decision: LogicRuleDecision) => (
                            (decision.sourceLocator || decision.sourceQuote) ? (
                              <Tooltip title={decision.sourceQuote || ''}>
                                <Typography.Text style={{ fontSize: 12 }}>
                                  {decision.sourceLocator || '—'}
                                </Typography.Text>
                              </Tooltip>
                            ) : '—'
                          ),
                        },
                        {
                          title: t('logicReview.column.ruleSource'),
                          key: 'ruleSource',
                          width: 220,
                          render: (_: unknown, decision: LogicRuleDecision) => {
                            const hasAny = decision.regulationName || decision.regulationFileName
                              || decision.ruleSourceQuote || decision.ruleContent;
                            if (!hasAny) return '—';
                            return (
                              <Space direction="vertical" size={0}>
                                <Typography.Text style={{ fontSize: 12 }}>
                                  {decision.regulationName || decision.regulationFileName || '—'}
                                </Typography.Text>
                                {decision.ruleSourceQuote ? (
                                  <Typography.Text type="secondary" style={{ fontSize: 11 }}>
                                    「{decision.ruleSourceQuote}」{decision.ruleSourceLocator ? ` ${decision.ruleSourceLocator}` : ''}
                                  </Typography.Text>
                                ) : null}
                                {decision.ruleContent ? (
                                  <Typography.Text type="secondary" code style={{ fontSize: 11 }}>
                                    {decision.ruleContent}
                                  </Typography.Text>
                                ) : null}
                              </Space>
                            );
                          },
                        },
                        {
                          title: t('logicReview.column.override'),
                          key: 'override',
                          render: (_: unknown, decision: LogicRuleDecision) => {
                            const docRuleKey = `${row.documentId || ''}:${decision.ruleId}`;
                            const event = decisions
                              .filter((item) => (
                                (item.targetType === 'document_rule' && item.targetKey === docRuleKey)
                                || (item.targetType === 'rule' && item.targetKey === decision.ruleId)
                              ))
                              .pop();
                            return (
                              <Space size={4}>
                                {event ? <Tag color="orange">{event.decision} · {event.decidedBy || '-'}</Tag> : null}
                                <Button
                                  size="small"
                                  disabled={!canWrite}
                                  data-testid={"logic-override-" + decision.ruleId}
                                  onClick={() => openDecision('document_rule', `${row.documentId || ''}:${decision.ruleId}`, decision.decision)}
                                >
                                  {t('logicReview.override')}
                                </Button>
                              </Space>
                            );
                          },
                        },
                      ]}
                      />
                    </Space>
                  ),
                }}
              />

              <Collapse
                size="small"
                style={{ marginTop: 12 }}
                items={[{
                  key: 'exec-info',
                  label: t('logicReview.execInfoTitle'),
                  children: (
                    <Descriptions size="small" column={1} bordered>
                      <Descriptions.Item label={t('logicReview.execCrossCheck')}>
                        {graph
                          ? t('logicReview.graphCompareTitle', {
                              graph: graph.graphTotal,
                              observed: graph.observedTotal,
                            })
                          : '—'}
                      </Descriptions.Item>
                      <Descriptions.Item label={t('logicReview.execDuration')}>
                        {jobsDurationText}
                      </Descriptions.Item>
                      <Descriptions.Item label={t('logicReview.execRuleset')}>
                        <Space size={6} wrap>
                          {String(report.stats.ruleset_hash ?? '')
                            ? <Typography.Text code>{String(report.stats.ruleset_hash).slice(0, 8)}</Typography.Text>
                            : '—'}
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            {t('logicReview.execRulesetDetail', {
                              evaluations: String(report.stats.evaluations ?? 0),
                              reader: String(report.stats.reader ?? '—'),
                            })}
                          </Typography.Text>
                        </Space>
                      </Descriptions.Item>
                    </Descriptions>
                  ),
                }]}
              />
            </>
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicReview.noReport')} />
          )}
        </div>
      )}

      <Modal
        open={decisionOpen}
        title={t('logicReview.decisionTitle')}
        onCancel={() => setDecisionOpen(false)}
        onOk={() => void saveDecision()}
        confirmLoading={decisionSaving}
        okText={t('logicReview.decisionSave')}
        width={480}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={8}>
          <Alert
            type="info"
            showIcon
            message={t('logicReview.decisionHint')}
            description={decisionTarget
              ? (decisionTarget.type === 'document_rule'
                ? 'rule: ' + decisionTarget.key.split(':').slice(1).join(':')
                : `${decisionTarget.type}: ${decisionTarget.key}`)
              : '-'}
          />
          <Select
            style={{ width: '100%' }}
            value={decisionValue}
            onChange={(value) => setDecisionValue(value)}
            options={['pass', 'reject', 'manual_review', 'not_applicable'].map((value) => ({ value, label: value }))}
          />
          <Input.TextArea
            rows={3}
            placeholder={t('logicReview.decisionReason')}
            value={decisionReason}
            onChange={(event) => setDecisionReason(event.target.value)}
          />
        </Space>
      </Modal>

      <Drawer
        open={snapshotOpen}
        onClose={() => setSnapshotOpen(false)}
        title={t('logicReview.snapshotTitle')}
        width={720}
      >
        {snapshotLoading ? (
          <Spin />
        ) : snapshotDetail ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Descriptions size="small" column={1} bordered title={t('logicReview.snapshotIdentity')}>
              <Descriptions.Item label="snapshot">
                <Typography.Text code>{snapshotDetail.id}</Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="manifest_sha256">
                <Typography.Text code>{snapshotDetail.manifestSha256.slice(0, 16)}</Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="domain_package">
                {snapshotDetail.domainPackage.packageId ?? '-'} · v
                {snapshotDetail.domainPackage.packageVersion ?? '-'} ·
                <Typography.Text code>
                  {(snapshotDetail.domainPackage.contentHash ?? '').slice(0, 12) || '-'}
                </Typography.Text>
              </Descriptions.Item>
              <Descriptions.Item label="ruleset">
                {snapshotDetail.ruleset.rulesetId ?? '-'} ·
                <Typography.Text code>
                  {(snapshotDetail.ruleset.rulesetHash ?? '').slice(0, 12) || '-'}
                </Typography.Text>
              </Descriptions.Item>
            </Descriptions>

            <Descriptions size="small" column={1} bordered title={t('logicReview.snapshotFingerprints')}>
              {Object.entries(snapshotDetail.semantic).map(([key, value]) => {
                // counts 这类字段是对象（不是字符串），直接 .slice 会炸；统一转成可读文本
                const text = typeof value === 'string'
                  ? value
                  : JSON.stringify(value ?? null);
                return (
                  <Descriptions.Item key={key} label={key}>
                    <Typography.Text code>
                      {text && text !== 'null' ? text.slice(0, 80) : '-'}
                    </Typography.Text>
                  </Descriptions.Item>
                );
              })}
              <Descriptions.Item label="review_profile_fingerprint">
                <Typography.Text code>
                  {snapshotDetail.reviewProfileFingerprint.slice(0, 16) || '-'}
                </Typography.Text>
              </Descriptions.Item>
            </Descriptions>

            <Table
              size="small"
              rowKey={(row) => row.documentId ?? row.fileName ?? String(Math.random())}
              dataSource={snapshotDetail.inputs}
              pagination={false}
              columns={[
                { title: 'document', dataIndex: 'fileName', key: 'fileName' },
                { title: 'backend', dataIndex: 'inputBackend', key: 'inputBackend' },
                {
                  title: 'sha256',
                  dataIndex: 'contentSha256',
                  key: 'contentSha256',
                  render: (value: string) => <Typography.Text code>{(value ?? '').slice(0, 12)}</Typography.Text>,
                },
              ]}
            />
          </Space>
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicReview.snapshotEmpty')} />
        )}
      </Drawer>
    </div>
  );
}
