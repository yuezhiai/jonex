import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Descriptions, Empty, Input, Modal, Select, Space, Spin, Table, Tag, Typography,
  message,
} from 'antd';
import { ReloadOutlined, ThunderboltOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import {
  getLogicDocumentPlanState,
  previewLogicDocumentRulePlan,
  listLogicOntologyEnrichments,
  getLogicOntologyEnrichmentConfig,
  type LogicDocumentPlanDetail,
  type LogicOntologyEnrichment,
  type LogicOntologyEnrichmentConfig,
  type LogicPlanDecision,
  type LogicPlanEntry,
  type LogicPlanPreview,
  type LogicPlanStaleReason,
} from '@/api/logicEngine';

interface Props {
  kbId: string;
  scope: string;
  documentId: string | null;
  canWrite?: boolean;
  /** 同文件页：切回本子页时重新拉一次，别停在上一轮的状态上 */
  refreshToken?: number;
  /** 已废弃：重跑走批次的「Run review」，单份材料不再有重审入口 */
}

const STATE_COLOR: Record<string, string> = {
  fresh: 'success',
  stale: 'warning',
  never_reviewed: 'default',
};

const short = (value?: string | null) => (value ? value.slice(0, 8) : '-');
const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

function decisionColor(decision: string): string {
  if (decision === 'pass') return 'success';
  if (decision === 'reject') return 'error';
  if (decision === 'manual_review') return 'warning';
  return 'default';
}

/**
 * 文件详情：把"最近一次冻结的计划"和"现在生效的配置"并排摆出来。
 *
 * 变化提示直接读后端 stale_reasons —— 前端不自己比，避免与文件页得出不同结论。
 */
/** 计划状态 / 条目状态是后端枚举：本地化后仍以原值兜底（新增取值不会显示成空） */
const PLAN_STATUS_TONE: Record<string, string> = {
  ready: 'success',
  attention_required: 'warning',
  no_applicable_rules: 'default',
};

const ENTRY_STATUS_TONE: Record<string, string> = {
  executed: 'success',
  not_applicable: 'default',
  blocked_by_missing_classification: 'warning',
};
export default function LogicFileDetailTab({
  kbId, scope, documentId, canWrite = false, refreshToken = 0,
}: Props) {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<LogicDocumentPlanDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [preview, setPreview] = useState<LogicPlanPreview | null>(null);
  const [enrichments, setEnrichments] = useState<LogicOntologyEnrichment[]>([]);
  const [ontologyConfig, setOntologyConfig] = useState<LogicOntologyEnrichmentConfig | null>(null);

  const load = useCallback(async () => {
    if (!scope || !documentId) {
      setDetail(null);
      setEnrichments([]);
      setOntologyConfig(null);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const next = await getLogicDocumentPlanState(kbId, { scope, documentId });
      setDetail(next);
      const config = await getLogicOntologyEnrichmentConfig(kbId, scope);
      setOntologyConfig(config);
      if (next.frozen?.snapshotId) {
        setEnrichments(await listLogicOntologyEnrichments(next.frozen.snapshotId));
      } else {
        setEnrichments([]);
      }
    } catch (err) {
      setError(errorText(err));
      setDetail(null);
    } finally {
      setLoading(false);
    }
  }, [kbId, scope, documentId, refreshToken]);

  useEffect(() => {
    void load();
  }, [load]);

  const handlePreview = async () => {
    if (!detail) return;
    setPreviewLoading(true);
    setPreviewOpen(true);
    setPreview(null);
    try {
      setPreview(await previewLogicDocumentRulePlan(kbId, {
        scope,
        documentIds: [detail.document.documentId],
      }));
    } catch (err) {
      setError(errorText(err));
      setPreviewOpen(false);
    } finally {
      setPreviewLoading(false);
    }
  };

  if (!documentId) {
    return (
      <Empty
        image={Empty.PRESENTED_IMAGE_SIMPLE}
        description={t('logicFileDetail.pickDocument')}
      />
    );
  }

  if (loading && !detail) {
    return <Spin />;
  }

  const reasonText = (reason: LogicPlanStaleReason) => t(`logicCenter.reason.${reason}`);

  const entryColumns = [
    { title: t('logicFileDetail.column.ruleId'), dataIndex: 'ruleId', key: 'ruleId', width: 200 },
    { title: t('logicFileDetail.column.ruleTitle'), dataIndex: 'title', key: 'title' },
    {
      title: t('logicFileDetail.column.planStatus'),
      key: 'status',
      width: 180,
      render: (_: unknown, row: LogicPlanEntry) => (
        <Tag color={ENTRY_STATUS_TONE[row.status] ?? 'default'}>
          {t('logicFileDetail.entryStatus.' + row.status, { defaultValue: row.status })}
        </Tag>
      ),
    },
    {
      title: t('logicFileDetail.column.planReason'),
      dataIndex: 'reason',
      key: 'reason',
      width: 200,
      render: (value: string) => (
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {value ? t('logicFileDetail.entryReason.' + value, { defaultValue: value }) : '-'}
        </Typography.Text>
      ),
    },
  ];

  const decisionColumns = [
    { title: t('logicFileDetail.column.ruleId'), dataIndex: 'ruleId', key: 'ruleId', width: 200 },
    {
      title: t('logicFileDetail.column.decision'),
      key: 'decision',
      width: 140,
      render: (_: unknown, row: LogicPlanDecision) => (
        <Tag color={decisionColor(row.decision)}>
          {t('logicFileDetail.decision.' + row.decision, { defaultValue: row.decision })}
        </Tag>
      ),
    },
    { title: t('logicFileDetail.column.decisionReason'), dataIndex: 'reason', key: 'reason', width: 240 },
    {
      title: t('logicFileDetail.column.evidence'),
      key: 'evidence',
      render: (_: unknown, row: LogicPlanDecision) => (
        row.evidence.length
          ? (
            <Space direction="vertical" size={2}>
              {row.evidence.map((item) => (
                <span key={item.factPath}>
                  <Typography.Text code>{item.factPath}</Typography.Text>{' '}
                  {item.quote
                    ? <Typography.Text>「{item.quote}」</Typography.Text>
                    : <Typography.Text type="secondary">{t('logicFileDetail.noEvidence')}</Typography.Text>}
                  {item.eligibility === 'unqualified'
                    ? <Tag color="orange" style={{ marginLeft: 6 }}>{t('logicFileDetail.unqualified')}</Tag>
                    : null}
                </span>
              ))}
            </Space>
          )
          : <Typography.Text type="secondary">{t('logicFileDetail.noEvidence')}</Typography.Text>
      ),
    },
  ];

  const documentEnrichment = enrichments.find(
    (item) => item.documentId === detail?.document.documentId,
  );

  return (
    <div>
      <Space style={{ marginBottom: 12 }} wrap>
        <Typography.Title level={5} style={{ margin: 0 }}>
          {detail?.document.fileName || detail?.document.documentId}
        </Typography.Title>
        {detail?.document.versionNo !== null && detail?.document.versionNo !== undefined
          ? <Tag>{t('logicFileDetail.version', { version: detail.document.versionNo })}</Tag>
          : null}
        <Tag color={STATE_COLOR[detail?.planState ?? 'never_reviewed']}>
          {t(`logicCenter.planState.${detail?.planState ?? 'never_reviewed'}`)}
        </Tag>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
          {t('logicCenter.refresh')}
        </Button>
        <Button icon={<ThunderboltOutlined />} onClick={() => void handlePreview()}>
          {t('logicFileDetail.preview')}
        </Button>
        {/* 重跑是批次级的（快照一次性冻结整个批次），单份材料没有独立重跑入口：
            重新审查请到工作台顶部「Run review」，那里会写明影响范围 */}
        {/* 配置入口已移到「规则审查」页顶部：这条配置是 (KB, scope) 一条，
            在单份材料的抽屉里改会让人误以为是给这份材料配的 */}
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t('logicCenter.enrichmentReadonly', { mode: ontologyConfig?.mode || 'off' })}
        </Typography.Text>
      </Space>

      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}

      {detail?.planStale ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('logicFileDetail.changedTitle')}
          description={(
            <ul style={{ margin: 0, paddingInlineStart: 18 }}>
              {detail.staleReasons.map((reason) => (
                <li key={reason}>
                  {reasonText(reason)}
                  {/* 方向统一成"最近冻结 → 现在"，读起来就是"审查用的是旧的，现在变了" */}
                  {reason === 'classification'
                    ? `：${detail.frozen?.classification?.status ?? '-'} → ${detail.current.classification.status}`
                    : null}
                  {reason === 'resolved_release'
                    ? `：${short(detail.frozen?.resolvedRulesetReleaseId)} → ${short(detail.current.resolvedRulesetReleaseId)}`
                    : null}
                  {reason === 'applicability'
                    ? `：${short(detail.frozen?.applicabilityRevisionId)} → ${short(detail.current.applicabilityRevisionId)}`
                    : null}
                  {reason === 'version'
                    ? `：${detail.frozen?.documentVersionNo ?? '-'} → ${detail.current.versionNo ?? '-'}`
                    : null}
                </li>
              ))}
            </ul>
          )}
        />
      ) : null}

      {detail?.planState === 'never_reviewed' ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('logicFileDetail.neverReviewed')}
        />
      ) : null}

      <Descriptions
        bordered
        size="small"
        column={2}
        style={{ marginBottom: 12 }}
        title={t('logicFileDetail.currentTitle')}
      >
        <Descriptions.Item label={t('logicFileDetail.field.classification')}>
          {detail?.current.classification.status || '-'}
          {detail?.current.classification.categoryCodes.length
            ? ` / ${detail.current.classification.categoryCodes.join(', ')}`
            : ''}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.version')}>
          {detail?.current.versionNo ?? '-'}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.release')}>
          {short(detail?.current.resolvedRulesetReleaseId)}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.revision')}>
          {short(detail?.current.applicabilityRevisionId)}
        </Descriptions.Item>
      </Descriptions>

      <Descriptions
        bordered
        size="small"
        column={2}
        style={{ marginBottom: 16 }}
        title={t('logicFileDetail.frozenTitle')}
      >
        <Descriptions.Item label={t('logicFileDetail.field.classification')}>
          {detail?.frozen?.classification?.status ?? '-'}
          {detail?.frozen?.classification?.categoryCodes?.length
            ? ` / ${detail.frozen.classification.categoryCodes.join(', ')}`
            : ''}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.version')}>
          {detail?.frozen?.documentVersionNo ?? '-'}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.release')}>
          {short(detail?.frozen?.resolvedRulesetReleaseId)}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.revision')}>
          {short(detail?.frozen?.applicabilityRevisionId)}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.planStatus')}>
          {detail?.frozen?.planStatus
            ? t('logicFileDetail.planStatus.' + detail.frozen.planStatus, { defaultValue: detail.frozen.planStatus })
            : '-'}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicFileDetail.field.planHash')}>
          <Typography.Text code>{short(detail?.frozen?.planHash)}</Typography.Text>
        </Descriptions.Item>
      </Descriptions>

      <Typography.Title level={5}>{t('logicFileDetail.entriesTitle')}</Typography.Title>
      <Table<LogicPlanEntry>
        size="small"
        rowKey="ruleId"
        loading={loading}
        dataSource={detail?.entries ?? []}
        columns={entryColumns}
        pagination={false}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicFileDetail.noPlan')} /> }}
      />

      <Typography.Title level={5} style={{ marginTop: 16 }}>
        {t('logicFileDetail.decisionsTitle')}
      </Typography.Title>
      <Table<LogicPlanDecision>
        size="small"
        rowKey="ruleId"
        loading={loading}
        dataSource={detail?.decisions ?? []}
        columns={decisionColumns}
        pagination={false}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicFileDetail.noRun')} /> }}
      />

      {/* 两段式抽取口径：确定性档读到什么、为缺口调了几次模型、补出几条。
          没有这块，用户看到「事实缺失」没法判断是漏抽还是材料本身没有 */}
      {detail?.lastRun?.readers?.deterministic || detail?.lastRun?.readers?.llmDocuments ? (
        <>
          <Typography.Title level={5} style={{ marginTop: 16 }}>
            {t('logicFileDetail.readersTitle')}
          </Typography.Title>
          <Descriptions bordered size="small" column={2} style={{ marginBottom: 16 }}>
            <Descriptions.Item label={t('logicFileDetail.readersDeterministic')}>
              <Tag>{detail.lastRun.readers.deterministic || detail.lastRun.reader || '-'}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicFileDetail.readersLlmDocuments')}>
              {detail.lastRun.readers.llmDocuments ?? 0}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicFileDetail.readersGapPaths')}>
              {detail.lastRun.readers.gapPathsAsked ?? 0}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicFileDetail.readersLlmAdded')}>
              {detail.lastRun.readers.llmAddedObservations ?? 0}
            </Descriptions.Item>
          </Descriptions>
          {detail.lastRun.readers.llmBudgetExhausted ? (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 16 }}
              message={t('logicFileDetail.readersBudgetExhausted', {
                budget: detail.lastRun.readers.llmDocumentBudget ?? 0,
              })}
            />
          ) : null}
        </>
      ) : null}
      <Typography.Title level={5} style={{ marginTop: 16 }}>
        {t('logicFileDetail.ontologyTitle')}
      </Typography.Title>
      {documentEnrichment ? (
        <Descriptions bordered size="small" column={2} style={{ marginBottom: 16 }}>
          <Descriptions.Item label={t('logicFileDetail.ontologyMode')}>
            <Tag>{documentEnrichment.mode}</Tag>
          </Descriptions.Item>
          <Descriptions.Item label={t('logicFileDetail.ontologyStatus')}>
            <Tag color={documentEnrichment.status === 'succeeded' ? 'success' : 'default'}>
              {documentEnrichment.status}
            </Tag>
          </Descriptions.Item>
          <Descriptions.Item label={t('logicFileDetail.ontologyEngine')}>
            {documentEnrichment.reasonerEngine || 'reasoner-api'} {documentEnrichment.reasonerVersion || ''}
          </Descriptions.Item>
          <Descriptions.Item label={t('logicFileDetail.ontologyConflicts')}>
            {documentEnrichment.conflicts.length}
          </Descriptions.Item>
          <Descriptions.Item label={t('logicFileDetail.ontologyExplanation')} span={2}>
            {documentEnrichment.explanations.length
              ? documentEnrichment.explanations.map((item, index) => (
                <div key={index}>{String(item.message ?? item.kind ?? '')}</div>
              ))
              : <Typography.Text type="secondary">{documentEnrichment.errorMessage || t('logicFileDetail.ontologyNone')}</Typography.Text>}
          </Descriptions.Item>
        </Descriptions>
      ) : (
        <Alert type="info" showIcon style={{ marginBottom: 16 }} message={t('logicFileDetail.ontologyNone')} />
      )}

      <Modal
        open={previewOpen}
        onCancel={() => setPreviewOpen(false)}
        footer={null}
        width={760}
        title={t('logicFileDetail.previewTitle')}
      >
        {previewLoading ? <Spin /> : null}
        {preview ? (
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message={t('logicFileDetail.previewAssumed', {
                codes: preview.assumedCategoryCodes.join(', ') || '-',
              })}
            />
            <Typography.Text type="secondary">
              {t('logicFileDetail.previewMeta', {
                release: short(preview.resolvedRulesetReleaseId),
                revision: preview.applicabilityRevisionPersisted
                  ? short(preview.applicabilityRevisionId)
                  : t('logicFileDetail.revisionNotPersisted'),
              })}
            </Typography.Text>
            <Alert
              type="warning"
              showIcon
              message={t('logicFileDetail.previewReadonly')}
            />
            {(preview.documents ?? []).map((doc) => (
              <div key={doc.documentId}>
                <Space size={6} wrap style={{ marginBottom: 6 }}>
                  <Typography.Text strong>{doc.fileName || doc.documentId.slice(0, 8)}</Typography.Text>
                  <Tag color={PLAN_STATUS_TONE[doc.planStatus] ?? 'default'}>
                    {t('logicFileDetail.planStatus.' + doc.planStatus, { defaultValue: doc.planStatus })}
                  </Tag>
                  <Tag>{t('logicFileDetail.entryCount', { count: doc.entries.length })}</Tag>
                  <Typography.Text code>{short(doc.planHash)}</Typography.Text>
                </Space>
                {/* 预览的价值就在这张表：哪些规则会执行、哪些不适用、为什么 */}
                <Table<LogicPlanEntry>
                  size="small"
                  rowKey={(row) => `${doc.documentId}:${row.ruleId}`}
                  pagination={false}
                  dataSource={doc.entries}
                  locale={{ emptyText: t('logicFileDetail.noEntries') }}
                  columns={[
                    {
                      title: t('logicFileDetail.column.ruleId'),
                      dataIndex: 'ruleId',
                      key: 'ruleId',
                      width: 160,
                    },
                    {
                      title: t('logicFileDetail.column.ruleTitle'),
                      dataIndex: 'title',
                      key: 'title',
                    },
                    {
                      title: t('logicFileDetail.column.planStatus'),
                      dataIndex: 'status',
                      key: 'status',
                      width: 200,
                      render: (value: string) => (
                        <Tag color={ENTRY_STATUS_TONE[value] ?? 'default'}>
                          {t('logicFileDetail.entryStatus.' + value, { defaultValue: value })}
                        </Tag>
                      ),
                    },
                    {
                      title: t('logicFileDetail.column.planReason'),
                      dataIndex: 'reason',
                      key: 'reason',
                      render: (value: string) => (
                        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                          {value ? t('logicFileDetail.entryReason.' + value, { defaultValue: value }) : '-'}
                        </Typography.Text>
                      ),
                    },
                  ]}
                />
              </div>
            ))}
          </Space>
        ) : null}
      </Modal>
    </div>
  );
}
