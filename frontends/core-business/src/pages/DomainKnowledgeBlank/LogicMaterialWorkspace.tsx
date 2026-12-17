import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert, Button, Empty, Input, List, Modal, Select, Space, Table, Tag, Tooltip, Typography, Upload,
  message,
} from 'antd';
import {
  ClockCircleOutlined, DeleteOutlined, EyeOutlined, FileSearchOutlined, PlayCircleOutlined,
  PlusOutlined, ReloadOutlined, UploadOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import { uploadManualDocument } from '@/api/domainKnowledge';
import {
  createLogicBatch,
  deleteLogicDocument,
  getLogicBatchReport,
  getLogicMaterialsSummary,
  recordLogicDecision,
  listLogicBatches,
  listLogicDocumentPlanStates,
  listLogicReviewJobs,
  listLogicSourceScopes,
  runLogicBatch,
  type LogicBatch,
  type LogicDocumentPlanRow,
  type LogicMaterialCounts,
  type LogicMaterialsSummary,
} from '@/api/logicEngine';
import LogicFileDetailTab from '@/pages/DomainKnowledgeDetail/logic/LogicFileDetailTab';
import LogicReviewTab from '@/pages/DomainKnowledgeDetail/logic/LogicReviewTab';

interface Props {
  kbId: string;
  canWrite: boolean;
  /** 父级刷新时递增（上传完成、点刷新），用于重拉批次与材料 */
  refreshToken?: number;
  onRefreshStats?: () => void;
}

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/** 源系统上传时会把 uuid 前缀拼进文件名（uuid_uuid.jpg）：展示去掉前缀，原文放 tooltip */
const UUID_PREFIX = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}[_-]/i;
const displayName = (name?: string | null): string => {
  const raw = name || '';
  const stripped = raw.replace(UUID_PREFIX, '');
  return stripped || raw || '-';
};


//: 还在跑的 job 状态（与后端状态机一致，少一个就会停在不会自更新的状态上）
const JOB_ACTIVE = new Set([
  'queued', 'capturing_inputs', 'materializing_evidence', 'planning', 'running',
]);

const JOB_STATUS_TEXT: Record<string, string> = {
  queued: 'queued',
  capturing_inputs: 'running',
  materializing_evidence: 'running',
  planning: 'running',
  running: 'running',
  succeeded: 'succeeded',
  failed: 'failed',
};

/**
 * 规则引擎知识库的「文档」页：左批次目录 + 右材料列表（替代通用文档库）。
 *
 * 为什么不是通用文档列表：审查是按批次的（一批次可含多份材料），材料的状态与结果
 * 只能从「批次的 job + 该材料的冻结计划/运行」派生 —— 后端 plan_state_of 是唯一出处，
 * 这里不自己算，避免与文件详情得出不同结论。
 */
export default function LogicMaterialWorkspace({
  kbId, canWrite, refreshToken = 0, onRefreshStats,
}: Props) {
  const { t } = useTranslation();
  const [batches, setBatches] = useState<LogicBatch[]>([]);
  const [activeBatchId, setActiveBatchId] = useState<string>('');
  const [rows, setRows] = useState<LogicDocumentPlanRow[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [jobStatus, setJobStatus] = useState<string>('');
  const [loading, setLoading] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [createOpen, setCreateOpen] = useState(false);
  const [newFolder, setNewFolder] = useState('');
  const [newName, setNewName] = useState('');
  const [newScope, setNewScope] = useState('');
  const [scopes, setScopes] = useState<string[]>([]);
  const [detailId, setDetailId] = useState<string | null>(null);
  const [reportBatchId, setReportBatchId] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [summary, setSummary] = useState<LogicMaterialsSummary | null>(null);
  // 材料表筛选：搜索 / 审核状态 / 审查分类
  const [keyword, setKeyword] = useState('');
  const [stateFilter, setStateFilter] = useState('all');
  const [categoryFilter, setCategoryFilter] = useState('all');
  // 人工改判：从「待复核」直接进来，只看这份材料里判不了的那些规则
  const [decisionRow, setDecisionRow] = useState<LogicDocumentPlanRow | null>(null);
  const [decisionItems, setDecisionItems] = useState<{ ruleId: string; reason: string }[]>([]);
  const [decisionBusy, setDecisionBusy] = useState(false);
  const [decisionReasons, setDecisionReasons] = useState<Record<string, string>>({});
  const [documentReason, setDocumentReason] = useState('');

  const activeBatch = useMemo(
    () => batches.find((item) => item.id === activeBatchId) ?? null,
    [batches, activeBatchId],
  );

  // 统计条与批次卡片共用这一份汇总：列表刷新后也要跟着刷，
  // 否则会出现"顶部 4 个任务、表里 3 条材料"这种自相矛盾
  const loadSummary = useCallback(async () => {
    try {
      setSummary(await getLogicMaterialsSummary(kbId));
    } catch {
      // 汇总失败不影响材料列表本身
    }
  }, [kbId]);

  const loadBatches = useCallback(async () => {
    try {
      const list = await listLogicBatches(kbId);
      setBatches(list);
      await loadSummary();
      setActiveBatchId((prev) => (prev && list.some((b) => b.id === prev) ? prev : list[0]?.id ?? ''));
    } catch (err) {
      setError(errorText(err));
    }
  }, [kbId, loadSummary]);

  const loadRows = useCallback(async () => {
    if (!activeBatch) {
      setRows([]);
      setCounts({});
      setJobStatus('');
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const data = await listLogicDocumentPlanStates(kbId, {
        scope: activeBatch.scope || '',
        folderId: activeBatch.folderId,
      });
      setRows(data.documents);
      setCounts(data.counts);
      void loadSummary();
      const jobs = await listLogicReviewJobs(activeBatch.id);
      setJobStatus(jobs[0]?.status ? JOB_STATUS_TEXT[jobs[0].status] ?? jobs[0].status : '');
    } catch (err) {
      setError(errorText(err));
      setRows([]);
    } finally {
      setLoading(false);
    }
  }, [kbId, activeBatch, loadSummary]);

  useEffect(() => {
    void loadBatches();
  }, [loadBatches, refreshToken]);

  useEffect(() => {
    void loadRows();
  }, [loadRows, refreshToken]);

  const openCreate = async () => {
    setCreateOpen(true);
    if (!scopes.length) {
      try {
        const scopeOptions = await listLogicSourceScopes(kbId);
        setScopes(scopeOptions.scopes);
        if (!newScope && scopeOptions.defaultScope) setNewScope(scopeOptions.defaultScope);
      } catch {
        setScopes([]);
      }
    }
  };

  const handleCreate = async () => {
    if (!newFolder.trim() || !newScope) {
      message.warning(t('logicMaterials.createRequired'));
      return;
    }
    try {
      const created = await createLogicBatch(kbId, newFolder.trim(), newName.trim() || newFolder.trim(), newScope);
      message.success(t('logicMaterials.created'));
      setCreateOpen(false);
      setNewFolder('');
      setNewName('');
      await loadBatches();
      setActiveBatchId(created.id);
    } catch (err) {
      setError(errorText(err));
    }
  };

  const handleUpload = async (file: File) => {
    if (!activeBatch) {
      message.warning(t('logicMaterials.selectBatchFirst'));
      return false;
    }
    setUploading(true);
    setError(null);
    try {
      const uploaded = await uploadManualDocument(kbId, file, activeBatch.folderId, t);
      const status = String((uploaded as { status?: string }).status ?? '');
      if (status === 'parse_failed') {
        message.warning(t('logicMaterials.uploadParseFailed'));
      } else {
        message.success(t('logicMaterials.uploaded'));
      }
      await loadRows();
      onRefreshStats?.();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setUploading(false);
    }
    return false;
  };

  /** 运行/重跑这一批：入队后轮询到 job 不再运行，再刷新材料状态（审查是批次级的） */
  const handleRunBatch = async () => {
    if (!activeBatch) return;
    setRunning(true);
    setError(null);
    try {
      await runLogicBatch(activeBatch.id);
      message.success(t('logicMaterials.reviewQueued'));
      await loadRows();
      // 轮询：job 还在跑就每 5 秒刷一次材料行，跑完停
      const deadline = Date.now() + 10 * 60 * 1000;
      while (Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 5000));
        await loadRows();
        const jobs = await listLogicReviewJobs(activeBatch.id);
        const status = jobs[0]?.status ?? '';
        if (!JOB_ACTIVE.has(status)) break;
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setRunning(false);
    }
  };

  /** 打开改判：拉这份材料所在 run 的报告，列出判不了的规则（缺事实的那些） */
  const openDecision = async (row: LogicDocumentPlanRow) => {
    const runId = row.lastRun?.runId || '';
    if (!runId) return;
    setDecisionRow(row);
    setDecisionItems([]);
    setDecisionReasons({});
    try {
      const report = activeBatch ? await getLogicBatchReport(activeBatch.id) : null;
      const target = (report?.documents ?? []).find(
        (item: { documentId?: string | null }) => item.documentId === row.documentId,
      );
      const pending = (target?.decisions ?? [])
        .filter((item: { decision: string }) => item.decision === 'manual_review')
        .map((item: { ruleId: string; reason?: string }) => ({
          ruleId: item.ruleId,
          reason: item.reason || '',
        }));
      setDecisionItems(pending);
    } catch (err) {
      setError(errorText(err));
    }
  };

  const submitDecision = async (ruleId: string, decision: 'pass' | 'reject') => {
    const runId = decisionRow?.lastRun?.runId || '';
    if (!runId) return;
    setDecisionBusy(true);
    try {
      await recordLogicDecision(runId, {
        targetType: 'rule',
        targetKey: ruleId,
        decision,
        reason: decisionReasons[ruleId] || '',
      });
      message.success(t('logicMaterials.decisionSaved'));
      setDecisionItems((prev) => prev.filter((item) => item.ruleId !== ruleId));
      await loadRows();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionBusy(false);
    }
  };

  /** 整份材料结论：apply_decisions 只认 document 级改判才会改 overall，单条改判只改那一行 */
  const submitDocumentDecision = async (decision: 'pass' | 'reject') => {
    const runId = decisionRow?.lastRun?.runId || '';
    const documentId = decisionRow?.documentId || '';
    if (!runId || !documentId) return;
    setDecisionBusy(true);
    try {
      await recordLogicDecision(runId, {
        targetType: 'document',
        targetKey: documentId,
        decision,
        reason: documentReason,
      });
      message.success(t('logicMaterials.decisionSaved'));
      setDocumentReason('');
      await loadRows();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDecisionBusy(false);
    }
  };

  const handleDelete = (row: LogicDocumentPlanRow) => {
    Modal.confirm({
      title: t('logicMaterials.deleteConfirmTitle'),
      content: t('logicMaterials.deleteConfirmBody', { name: row.fileName || row.documentId }),
      okButtonProps: { danger: true },
      onOk: async () => {
        try {
          await deleteLogicDocument(row.documentId);
          message.success(t('logicMaterials.deleted'));
          await loadRows();
          onRefreshStats?.();
        } catch (err) {
          setError(errorText(err));
        }
      },
    });
  };

  const stateTag = (row: LogicDocumentPlanRow) => {
    const tone = (color: string, label: string) => (
      <span style={{ whiteSpace: 'nowrap' }}>{dot(color)}{label}</span>
    );
    if (!row.planId && jobStatus === 'running') {
      return tone('#1677ff', t('logicMaterials.state.reviewing'));
    }
    if (!row.planId && jobStatus === 'failed') {
      return tone('#ff4d4f', t('logicMaterials.state.failed'));
    }
    if (row.planState === 'never_reviewed') {
      return tone('#8c8c8c', t('logicMaterials.state.pending'));
    }
    if (row.planState === 'stale') {
      return tone('#faad14', t('logicMaterials.state.reviewedStale'));
    }
    return tone('#52c41a', t('logicMaterials.state.reviewed'));
  };

  const resultTag = (row: LogicDocumentPlanRow) => {
    const overall = row.lastRun?.overall ?? '';
    if (!overall) return <Typography.Text type="secondary">—</Typography.Text>;
    const tone = (color: string, label: string) => (
      <span style={{ whiteSpace: 'nowrap' }}>{dot(color)}{label}</span>
    );
    if (overall === 'pass') return tone('#52c41a', t('logicMaterials.result.pass'));
    if (overall === 'reject') return tone('#ff4d4f', t('logicMaterials.result.reject'));
    if (overall === 'manual_review') {
      // 待复核 = 有规则判不了（缺事实）。直接在这里改判，别让人绕去报告页再翻。
      return (
        <Tooltip title={t('logicMaterials.manualHint')}>
          <span
            style={{ cursor: row.lastRun?.runId ? 'pointer' : undefined, whiteSpace: 'nowrap' }}
            onClick={() => row.lastRun?.runId && void openDecision(row)}
          >
            {dot('#faad14')}{t('logicMaterials.result.manual')}
          </span>
        </Tooltip>
      );
    }
    return tone('#8c8c8c', overall);
  };

  const columns = [
    {
      title: t('logicMaterials.column.file'),
      key: 'file',
      render: (_: unknown, row: LogicDocumentPlanRow) => (
        <Space direction="vertical" size={0}>
          <Typography.Link onClick={() => setDetailId(row.documentId)}>
            {displayName(row.fileName)}
          </Typography.Link>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {t('logicMaterials.singleMaterial')}
          </Typography.Text>
          {row.staleReasons.length ? (
            <Typography.Text type="warning">
              {t('logicMaterials.staleHint', { reasons: row.staleReasons.join(', ') })}
            </Typography.Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: t('logicMaterials.column.classification'),
      key: 'classification',
      render: (_: unknown, row: LogicDocumentPlanRow) =>
        row.classification.categoryCodes.length
          ? row.classification.categoryCodes.map((code) => <Tag key={code}>{code}</Tag>)
          : <Typography.Text type="secondary">{t('logicMaterials.classificationMissing')}</Typography.Text>,
    },
    {
      title: t('logicMaterials.column.state'),
      key: 'state',
      render: (_: unknown, row: LogicDocumentPlanRow) => stateTag(row),
    },
    {
      title: t('logicMaterials.column.result'),
      key: 'result',
      render: (_: unknown, row: LogicDocumentPlanRow) => resultTag(row),
    },
    {
      title: t('logicMaterials.column.actions'),
      key: 'actions',
      width: 160,
      render: (_: unknown, row: LogicDocumentPlanRow) => (
        <Space wrap={false} style={{ whiteSpace: 'nowrap' }}>
          <Typography.Link onClick={() => setDetailId(row.documentId)}>
            {t('logicMaterials.viewResult')}
          </Typography.Link>
          {canWrite ? (
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              onClick={() => handleDelete(row)}
            />
          ) : null}
        </Space>
      ),
    },
  ];

  const totals: LogicMaterialCounts = summary?.totals ?? {
    total: 0, pending: 0, reviewing: 0, manual_review: 0, completed: 0, failed: 0,
  };
  const statItems: { key: keyof LogicMaterialCounts; label: string; color?: string }[] = [
    { key: 'total', label: t('logicMaterials.stat.total') },
    { key: 'pending', label: t('logicMaterials.stat.pending') },
    { key: 'reviewing', label: t('logicMaterials.stat.reviewing') },
    { key: 'manual_review', label: t('logicMaterials.stat.manual'), color: '#d46b08' },
    { key: 'completed', label: t('logicMaterials.stat.completed'), color: '#389e0d' },
    { key: 'failed', label: t('logicMaterials.stat.failed'), color: '#cf1322' },
  ];

  // 材料表：搜索（文件名）/ 审核状态 / 审查分类 三个筛选 + 分页
  const stateOf = (row: LogicDocumentPlanRow): keyof LogicMaterialCounts => {
    const status = row.lastRun?.status ?? '';
    const overall = row.lastRun?.overall ?? '';
    if (status === 'running' || status === 'queued') return 'reviewing';
    if (status === 'failed' || status === 'cancelled') return 'failed';
    if (overall === 'pass' || overall === 'reject') return 'completed';
    if (overall === 'manual_review') return 'manual_review';
    return 'pending';
  };
  const categoryOptions = Array.from(
    new Set(rows.flatMap((row) => row.classification.categoryCodes)),
  ).sort();
  const filteredRows = rows.filter((row) => {
    if (stateFilter !== 'all' && stateOf(row) !== stateFilter) return false;
    if (categoryFilter !== 'all' && !row.classification.categoryCodes.includes(categoryFilter)) return false;
    const keywordNorm = keyword.trim().toLowerCase();
    if (keywordNorm && !(row.fileName || '').toLowerCase().includes(keywordNorm)) return false;
    return true;
  });

  const dot = (color: string) => (
    <span style={{
      display: 'inline-block', width: 6, height: 6, borderRadius: '50%',
      background: color, marginRight: 6, verticalAlign: 'middle',
    }} />
  );
  const stateTone: Record<string, string> = {
    pending: '#8c8c8c', reviewing: '#1677ff', completed: '#52c41a', failed: '#ff4d4f',
  };

  return (
    <div className="logic-material-workspace" style={{ display: 'flex', flexDirection: 'column', gap: 16 }}>
      {/* 统计条：大数字 + 单位，项间竖线分隔（对齐原型的六个计数） */}
      <div style={{
        display: 'flex', alignItems: 'flex-start', paddingBottom: 16,
        borderBottom: '1px solid rgba(0,0,0,0.06)',
      }}>
        {statItems.map((item, index) => (
          <div
            key={item.key}
            style={{
              display: 'flex', flexDirection: 'column', gap: 6,
              paddingInline: index === 0 ? 0 : 32,
              borderLeft: index === 0 ? undefined : '1px solid rgba(0,0,0,0.06)',
            }}
          >
            <span style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>{item.label}</span>
            <span>
              <b style={{ fontSize: 24, fontWeight: 600, color: item.color || 'var(--yx-brand-dark)' }}>
                {totals[item.key]}
              </b>
              <span style={{ fontSize: 12, color: 'var(--yx-text-muted)', marginLeft: 6 }}>
                {t('logicMaterials.statUnit')}
              </span>
            </span>
          </div>
        ))}
      </div>

      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
        {/* 批次目录：卡片式（标题 / 创建时间 / 任务数 / 待复核 / 查看批次报告） */}
        <div style={{ width: 250, flex: '0 0 250px' }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
            <Typography.Text strong>{t('logicMaterials.batchTitle')}</Typography.Text>
            <Tooltip title={t('logicMaterials.createBatch')}>
              <Button type="text" size="small" icon={<PlusOutlined />} disabled={!canWrite} onClick={openCreate} />
            </Tooltip>
          </div>
          {batches.length === 0 ? (
            <Empty description={t('logicMaterials.noBatch')} image={Empty.PRESENTED_IMAGE_SIMPLE} />
          ) : (
            batches.map((batch) => {
              const counts = summary?.batches.find((item) => item.id === batch.id)?.counts;
              const active = batch.id === activeBatchId;
              return (
                <div
                  key={batch.id}
                  onClick={() => setActiveBatchId(batch.id)}
                  style={{
                    border: active ? '1px solid var(--yx-accent)' : '1px solid rgba(0,0,0,0.08)',
                    borderRadius: 8,
                    padding: 12,
                    marginBottom: 12,
                    background: active ? '#f5f9ff' : '#fff',
                    cursor: 'pointer',
                  }}
                >
                  <Typography.Text strong style={{ display: 'block', marginBottom: 4 }}>
                    {batch.name || batch.folderId}
                  </Typography.Text>
                  <div style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>
                    <ClockCircleOutlined style={{ marginRight: 4 }} />
                    {t('logicMaterials.batchCreatedAt', {
                      time: (batch.createdAt || '').replace('T', ' ').slice(0, 16) || '-',
                    })}
                  </div>
                  <div style={{ display: 'flex', gap: 8, margin: '8px 0' }}>
                    <Tag bordered={false} style={{ background: '#f5f5f5', marginInlineEnd: 0 }}>
                      {t('logicMaterials.batchTaskCount', { count: counts?.total ?? 0 })}
                    </Tag>
                    <Tag
                      bordered={false}
                      style={{
                        marginInlineEnd: 0,
                        background: (counts?.manual_review ?? 0) ? '#fff7e6' : '#f5f5f5',
                        color: (counts?.manual_review ?? 0) ? '#d46b08' : undefined,
                      }}
                    >
                      {t('logicMaterials.batchManualTask', { count: counts?.manual_review ?? 0 })}
                    </Tag>
                  </div>
                  <Button
                    block
                    size="small"
                    style={{ background: '#eaf2ff', color: 'var(--yx-accent)', border: 'none' }}
                    onClick={(event) => {
                      event.stopPropagation();
                      setActiveBatchId(batch.id);
                      setReportBatchId(batch.id);
                    }}
                  >
                    {t('logicMaterials.batchReport')}
                  </Button>
                </div>
              );
            })
          )}
        </div>

        <div style={{ flex: 1, minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 12 }}>
            <Typography.Text strong style={{ fontSize: 16 }}>
              {activeBatch ? activeBatch.name || activeBatch.folderId : t('logicMaterials.noBatchSelected')}
            </Typography.Text>
            {activeBatch?.scope ? <Tag>{activeBatch.scope}</Tag> : null}
          </div>

          {/* 工具行：搜索 + 两个筛选在左，主操作在右（对齐原型） */}
          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', marginBottom: 12 }}>
            <Input
              allowClear
              style={{ width: 220 }}
              prefix={<FileSearchOutlined style={{ color: 'var(--yx-text-muted)' }} />}
              placeholder={t('logicMaterials.searchPlaceholder')}
              value={keyword}
              onChange={(event) => setKeyword(event.target.value)}
            />
            <Select
              style={{ width: 130 }}
              value={stateFilter}
              onChange={setStateFilter}
              options={[
                { value: 'all', label: t('logicMaterials.filterAllStates') },
                { value: 'pending', label: t('logicMaterials.stat.pending') },
                { value: 'reviewing', label: t('logicMaterials.stat.reviewing') },
                { value: 'manual_review', label: t('logicMaterials.stat.manual') },
                { value: 'completed', label: t('logicMaterials.stat.completed') },
                { value: 'failed', label: t('logicMaterials.stat.failed') },
              ]}
            />
            <Select
              style={{ width: 160 }}
              value={categoryFilter}
              onChange={setCategoryFilter}
              options={[
                { value: 'all', label: t('logicMaterials.filterAllCategories') },
                ...categoryOptions.map((code) => ({ value: code, label: code })),
              ]}
            />
            <div style={{ flex: 1 }} />
            <Space size={8}>
              <Tooltip title={t('logicMaterials.runReviewHint')}>
                <Button
                  type="primary"
                  icon={<PlayCircleOutlined />}
                  loading={running}
                  disabled={!activeBatch || !canWrite}
                  onClick={() => void handleRunBatch()}
                >
                  {t('logicMaterials.runReview')}
                </Button>
              </Tooltip>
              <Button
                icon={<FileSearchOutlined />}
                disabled={!activeBatch}
                onClick={() => setReportBatchId(activeBatch?.id ?? null)}
              >
                {t('logicMaterials.viewReport')}
              </Button>
              <Button icon={<ReloadOutlined />} onClick={() => void loadRows()}>
                {t('logicMaterials.refresh')}
              </Button>
              <Upload
                showUploadList={false}
                beforeUpload={(file) => { void handleUpload(file); return false; }}
                disabled={!activeBatch || !canWrite || uploading}
              >
                <Button icon={<UploadOutlined />} loading={uploading} disabled={!activeBatch || !canWrite}>
                  {t('logicMaterials.upload')}
                </Button>
              </Upload>
            </Space>
          </div>

          {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}

          <Table
            rowKey="documentId"
            loading={loading}
            columns={columns}
            dataSource={filteredRows}
            onHeaderRow={() => ({ style: { background: '#fafafa' } })}
            locale={{ emptyText: <Empty description={t('logicMaterials.noMaterial')} image={Empty.PRESENTED_IMAGE_SIMPLE} /> }}
            pagination={{
              pageSize: 20,
              showSizeChanger: false,
              showTotal: (total) => t('logicMaterials.totalCount', { count: total }),
            }}
          />
        </div>
      </div>
      <Modal
        open={createOpen}
        title={t('logicMaterials.createBatch')}
        onCancel={() => setCreateOpen(false)}
        onOk={() => void handleCreate()}
        okText={t('common.confirm')}
        cancelText={t('common.cancel')}
      >
        <Space direction="vertical" style={{ width: '100%' }}>
          <Input
            placeholder={t('logicMaterials.folderPlaceholder')}
            value={newFolder}
            onChange={(event) => setNewFolder(event.target.value)}
          />
          <Input
            placeholder={t('logicMaterials.namePlaceholder')}
            value={newName}
            onChange={(event) => setNewName(event.target.value)}
          />
          <Input
            placeholder={t('logicMaterials.scopePlaceholder')}
            value={newScope}
            onChange={(event) => setNewScope(event.target.value)}
          />
          {scopes.length ? (
            <Space wrap>
              {scopes.map((scope) => (
                <Tag key={scope} style={{ cursor: 'pointer' }} onClick={() => setNewScope(scope)}>
                  {scope}
                </Tag>
              ))}
            </Space>
          ) : null}
        </Space>
      </Modal>

      <Modal
        open={decisionRow !== null}
        onCancel={() => setDecisionRow(null)}
        footer={null}
        width={760}
        title={t('logicMaterials.decisionTitle', { name: decisionRow?.fileName || '' })}
      >
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Alert type="info" showIcon message={t('logicMaterials.decisionHint')} />
          {/* 整份材料结论：只有它能把「待复核」改掉 —— 单条改判只改那一行的记录 */}
          {decisionRow ? (
            <Space size={8} wrap>
              <Typography.Text strong>{t('logicMaterials.documentDecision')}</Typography.Text>
              <Input
                size="small"
                style={{ width: 180 }}
                placeholder={t('logicMaterials.decisionReasonPlaceholder')}
                value={documentReason}
                onChange={(event) => setDocumentReason(event.target.value)}
              />
              <Button size="small" type="primary" loading={decisionBusy} onClick={() => void submitDocumentDecision('pass')}>
                {t('logicMaterials.decisionPass')}
              </Button>
              <Button size="small" danger loading={decisionBusy} onClick={() => void submitDocumentDecision('reject')}>
                {t('logicMaterials.decisionReject')}
              </Button>
            </Space>
          ) : null}
          {decisionItems.length ? (
            <Table
              size="small"
              rowKey="ruleId"
              pagination={false}
              dataSource={decisionItems}
              columns={[
                { title: t('logicMaterials.decisionRule'), dataIndex: 'ruleId', key: 'ruleId', width: 200 },
                {
                  title: t('logicMaterials.decisionReason'),
                  dataIndex: 'reason',
                  key: 'reason',
                  render: (value: string) => (
                    <Typography.Text type="secondary" style={{ fontSize: 12 }}>{value || '-'}</Typography.Text>
                  ),
                },
                {
                  title: t('logicMaterials.decisionAction'),
                  key: 'action',
                  width: 260,
                  render: (_: unknown, item: { ruleId: string }) => (
                    <Space size={4}>
                      <Input
                        size="small"
                        style={{ width: 110 }}
                        placeholder={t('logicMaterials.decisionReasonPlaceholder')}
                        value={decisionReasons[item.ruleId] || ''}
                        onChange={(event) => setDecisionReasons((prev) => ({ ...prev, [item.ruleId]: event.target.value }))}
                      />
                      <Button size="small" type="primary" loading={decisionBusy} onClick={() => void submitDecision(item.ruleId, 'pass')}>
                        {t('logicMaterials.decisionPass')}
                      </Button>
                      <Button size="small" danger loading={decisionBusy} onClick={() => void submitDecision(item.ruleId, 'reject')}>
                        {t('logicMaterials.decisionReject')}
                      </Button>
                    </Space>
                  ),
                },
              ]}
            />
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicMaterials.decisionEmpty')} />
          )}
        </Space>
      </Modal>

      <Modal
        open={Boolean(reportBatchId)}
        onCancel={() => setReportBatchId(null)}
        footer={null}
        width={1100}
        title={t('logicMaterials.reportTitle')}
        destroyOnClose
      >
        {reportBatchId ? (
          <LogicReviewTab kbId={kbId} canWrite={canWrite} fixedBatchId={reportBatchId} />
        ) : null}
      </Modal>

      <Modal
        open={Boolean(detailId)}
        onCancel={() => setDetailId(null)}
        footer={null}
        width={980}
        title={t('logicMaterials.resultTitle')}
        destroyOnClose
      >
        {detailId && activeBatch ? (
          <LogicFileDetailTab
            kbId={kbId}
            scope={activeBatch.scope || ''}
            documentId={detailId}
            canWrite={canWrite}
          />
        ) : null}
      </Modal>
    </div>
  );
}
