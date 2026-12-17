import { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Descriptions, Drawer, Empty, Input, Modal, Select, Space, Spin, Table, Tag, Typography, message } from 'antd';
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

export default function LogicReviewTab({
  kbId, canWrite = false, focusBatchId = null, fixedBatchId = null,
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
  const [decisionTarget, setDecisionTarget] = useState<{ type: 'rule' | 'document'; key: string } | null>(null);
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

  const openDecision = (type: 'rule' | 'document', key: string, current: string) => {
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

  const documentColumns = [
    {
      title: t('logicReview.column.document'),
      dataIndex: 'fileName',
      key: 'fileName',
      render: (value: string | null) => value || '-',
    },
    { title: t('logicReview.column.observations'), dataIndex: 'observations', key: 'observations' },
    {
      title: t('logicReview.column.overall'),
      dataIndex: 'overall',
      key: 'overall',
      render: (value: string) => <Tag color={OVERALL_COLOR[value] ?? 'default'}>{value}</Tag>,
    },
    {
      title: t('logicReview.column.decisions'),
      key: 'decisions',
      render: (_: unknown, row: LogicReviewReport['documents'][number]) => {
        const counts = row.decisions.reduce<Record<string, number>>((acc, decision) => {
          acc[decision.decision] = (acc[decision.decision] ?? 0) + 1;
          return acc;
        }, {});
        return (
          <Space size={4} wrap>
            {Object.entries(counts).map(([verdict, count]) => (
              <Tag key={verdict} color={OVERALL_COLOR[verdict] ?? 'default'}>
                {verdict} {count}
              </Tag>
            ))}
          </Space>
        );
      },
    },
  ];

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
          <Typography.Title level={5}>{t('logicReview.jobsTitle')}</Typography.Title>
          <Table<LogicReviewJob>
            size="small"
            rowKey="id"
            loading={detailLoading}
            dataSource={jobs}
            columns={jobColumns}
            pagination={false}
            locale={{ emptyText: t('logicReview.emptyJobs') }}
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
                <Button
                  size="small"
                  loading={replaying}
                  data-testid="logic-replay"
                  onClick={() => void handleReplay()}
                >
                  {t('logicReview.replay')}
                </Button>
                <Button
                  size="small"
                  loading={graphing}
                  data-testid="logic-graph-compare"
                  onClick={() => void handleGraph()}
                >
                  {t('logicReview.graphCompare')}
                </Button>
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

              <Table
                size="small"
                rowKey={(row: LogicReviewReport['documents'][number]) =>
                  row.documentId ?? row.fileName ?? String(Math.random())
                }
                dataSource={report.documents}
                columns={documentColumns}
                pagination={false}
                locale={{ emptyText: t('logicReview.emptyDocuments') }}
                expandable={{
                  expandedRowRender: (row: LogicReviewReport['documents'][number]) => (
                    <Space direction="vertical" style={{ width: '100%' }} size={8}>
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
                            <Descriptions.Item key={event.id} label={event.targetType + ': ' + event.targetKey}>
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
                        { title: t('logicReview.column.rule'), dataIndex: 'ruleId', key: 'ruleId' },
                        {
                          title: t('logicReview.column.verdict'),
                          dataIndex: 'decision',
                          key: 'decision',
                          render: (value: string) => (
                            <Tag color={OVERALL_COLOR[value] ?? 'default'}>{value}</Tag>
                          ),
                        },
                        { title: t('logicReview.column.reason'), dataIndex: 'reason', key: 'reason' },
                        {
                          title: t('logicReview.column.facts'),
                          dataIndex: 'usedFacts',
                          key: 'usedFacts',
                          render: (value: string[]) => (value ?? []).join(', ') || '-',
                        },
                        {
                          title: t('logicReview.column.override'),
                          key: 'override',
                          render: (_: unknown, decision: LogicRuleDecision) => {
                            const event = decisions
                              .filter((item) => item.targetType === 'rule' && item.targetKey === decision.ruleId)
                              .pop();
                            return (
                              <Space size={4}>
                                {event ? <Tag color="orange">{event.decision} · {event.decidedBy || '-'}</Tag> : null}
                                <Button
                                  size="small"
                                  disabled={!canWrite}
                                  data-testid={"logic-override-" + decision.ruleId}
                                  onClick={() => openDecision('rule', decision.ruleId, decision.decision)}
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
            description={decisionTarget ? `${decisionTarget.type}: ${decisionTarget.key}` : '-'}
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
              {Object.entries(snapshotDetail.semantic).map(([key, value]) => (
                <Descriptions.Item key={key} label={key}>
                  <Typography.Text code>{value ? value.slice(0, 16) : '-'}</Typography.Text>
                </Descriptions.Item>
              ))}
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
