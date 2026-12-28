import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Collapse, Descriptions, Drawer, Empty, Input, Modal, Select, Space, Spin, Switch, Table, Tag, Typography,
  message,
} from 'antd';
import {
  DownloadOutlined, FileTextOutlined, FullscreenOutlined, ReloadOutlined, ThunderboltOutlined,
} from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';
import { bboxPct } from '@/components/bboxOverlay';
import { buildAnnotatedImage, downloadDataUrl } from './annotationImage';
import { buildAnnotationBoxes } from './annotationBoxes';

import {
  getLogicDocumentPlanState,
  recordLogicDecision,
  previewLogicDocumentRulePlan,
  listLogicOntologyEnrichments,
  getLogicOntologyEnrichmentConfig,
  listLogicReviewRuns,
  getLogicRunReport,
  getLogicDocumentText,
  getLogicDocumentFile,
  getLogicDocumentSpans,
  listLogicDecisions,
  type LogicDocumentChunkSpans,
  runLogicBatch,
  type LogicDecisionEvent,
  type LogicReviewRunRow,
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
  /** 所属批次：审核次数历史 / 重新审核（批次级）用 */
  batchId?: string;
}

const STATE_COLOR: Record<string, string> = {
  fresh: 'success',
  stale: 'warning',
  never_reviewed: 'default',
};

const short = (value?: string | null) => (value ? value.slice(0, 8) : '-');
const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/** 原文高亮用：把引文当字面量拼进正则 */
const escapeRegExp = (value: string): string => value.replace(/[.*+?^${}()|[\]\\]/g, '\\const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));');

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
  kbId, scope, documentId, canWrite = false, refreshToken = 0, batchId,
}: Props) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [detail, setDetail] = useState<LogicDocumentPlanDetail | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [preview, setPreview] = useState<LogicPlanPreview | null>(null);
  const [enrichments, setEnrichments] = useState<LogicOntologyEnrichment[]>([]);
  const [ontologyConfig, setOntologyConfig] = useState<LogicOntologyEnrichmentConfig | null>(null);
  // 审核结果视图：结论筛选 + 人工复核输入（按规则）
  const [decisionFilter, setDecisionFilter] = useState<'all' | 'pass' | 'reject' | 'not_applicable' | 'manual_review'>('all');
  const [overrideReason, setOverrideReason] = useState<Record<string, string>>({});
  const [overrideBusy, setOverrideBusy] = useState('');
  // 审核次数历史 / 复核记录 / 原文预览
  const [runs, setRuns] = useState<LogicReviewRunRow[]>([]);
  const [selectedRunId, setSelectedRunId] = useState('');
  const [historyDecisions, setHistoryDecisions] = useState<LogicPlanDecision[] | null>(null);
  const [docText, setDocText] = useState('');
  // 图片原文：左栏直接显示图片，并用 bbox 把结论引文框出来（原文高亮）
  const [docImage, setDocImage] = useState<{ dataUrl: string; mimeType: string } | null>(null);
  const [docSpans, setDocSpans] = useState<LogicDocumentChunkSpans[]>([]);
  // 图片高亮框：规则标签只在鼠标移到该区域时显示
  const [hoveredHighlight, setHoveredHighlight] = useState<number | null>(null);
  // 标注图：标识通过项开关（默认开）+ 查看全图 / 下载标注图
  const [showPassed, setShowPassed] = useState(true);
  const [fullImageOpen, setFullImageOpen] = useState(false);
  const [annotatedImage, setAnnotatedImage] = useState<string | null>(null);
  const [annotating, setAnnotating] = useState(false);
  const [reviewLogOpen, setReviewLogOpen] = useState(false);
  const [decisionEvents, setDecisionEvents] = useState<LogicDecisionEvent[]>([]);
  const [relaunching, setRelaunching] = useState(false);
  // 生效/冻结信息 + 抽取口径 + 语义增强：收进抽屉（主视图对齐原型：只看原文 + 规则结论）
  const [infoOpen, setInfoOpen] = useState(false);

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
      const config = await getLogicOntologyEnrichmentConfig(kbId, scope).catch(() => null);
      setOntologyConfig(config);
      if (next.frozen?.snapshotId) {
        setEnrichments(await listLogicOntologyEnrichments(next.frozen.snapshotId).catch(() => []));
      } else {
        setEnrichments([]);
      }
      // 审核次数历史（有 batchId 才有）：默认选最近一次
      if (batchId) {
        try {
          const runList = await listLogicReviewRuns(batchId);
          setRuns(runList);
          setSelectedRunId((prev) => (
            prev && runList.some((item) => item.id === prev)
              ? prev
              : (next.lastRun?.runId || runList[0]?.id || '')
          ));
        } catch {
          setRuns([]);
        }
      } else {
        setRuns([]);
      }
      // 原文（预览 + 引文高亮）
      try {
        setDocText(await getLogicDocumentText(documentId));
      } catch {
        setDocText('');
      }
      // 图片原文：拉 data URL + bbox 坐标（用来在图上画引文高亮）
      const isImageDoc = /\.(jpe?g|png|gif|bmp|tiff?|webp)$/i.test(next.document.fileName || '');
      if (isImageDoc) {
        try {
          const file = await getLogicDocumentFile(documentId);
          setDocImage(file.dataUrl ? { dataUrl: file.dataUrl, mimeType: file.mimeType } : null);
        } catch {
          setDocImage(null);
        }
        try {
          setDocSpans(await getLogicDocumentSpans(documentId));
        } catch {
          setDocSpans([]);
        }
      } else {
        setDocImage(null);
        setDocSpans([]);
      }
    } catch (err) {
      setError(errorText(err));
      setDetail(null);
    } finally {
      setLoading(false);
    }
  }, [kbId, scope, documentId, refreshToken, batchId]);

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

  const submitOverride = async (ruleId: string, decision: 'pass' | 'reject') => {
    const runId = detail?.lastRun?.runId || '';
    if (!runId) return;
    setOverrideBusy(ruleId);
    try {
      await recordLogicDecision(runId, {
        // 「材料 + 规则」级：只改当前这份材料的这条规则，不影响同 run 其它材料
        targetType: 'document_rule',
        targetKey: `${documentId || ''}:${ruleId}`,
        decision,
        reason: overrideReason[ruleId] || '',
      });
      message.success(t('logicFileDetail.overrideSaved'));
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setOverrideBusy('');
    }
  };

  // 选中的是历史运行（不是最近一次）：取那一次的报告里这份文档的结论
  useEffect(() => {
    const latestRunId = detail?.lastRun?.runId || '';
    if (!selectedRunId || !detail || selectedRunId === latestRunId) {
      setHistoryDecisions(null);
      return undefined;
    }
    let alive = true;
    void (async () => {
      try {
        const report = await getLogicRunReport(selectedRunId);
        const doc = (report?.documents ?? []).find((item) => item.documentId === documentId);
        if (!alive) return;
        setHistoryDecisions((doc?.decisions ?? []).map((item) => ({
          ruleId: item.ruleId,
          decision: item.decision,
          reason: item.reason,
          usedFacts: item.usedFacts ?? [],
          evidence: [],
        })));
      } catch {
        if (alive) setHistoryDecisions([]);
      }
    })();
    return () => { alive = false; };
  }, [selectedRunId, detail, documentId]);

  const openReviewLog = async () => {
    const runId = selectedRunId || detail?.lastRun?.runId || '';
    if (runId) {
      try {
        setDecisionEvents(await listLogicDecisions(runId));
      } catch {
        setDecisionEvents([]);
      }
    } else {
      setDecisionEvents([]);
    }
    setReviewLogOpen(true);
  };

  const handleRelaunch = () => {
    if (!batchId || !canWrite) return;
    Modal.confirm({
      title: t('logicFileDetail.relaunchTitle'),
      content: t('logicFileDetail.relaunchHint'),
      okText: t('logicFileDetail.relaunch'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        setRelaunching(true);
        try {
          await runLogicBatch(batchId);
          message.success(t('logicFileDetail.relaunchQueued'));
          await load();
        } catch (err) {
          setError(errorText(err));
        } finally {
          setRelaunching(false);
        }
      },
    });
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

  // 审核结果卡片：规则（计划条目）⊕ 最近一次结论，按规则 ID 合并
  type RuleCard = {
    ruleId: string;
    title: string;
    entry: LogicPlanEntry | null;
    decision: LogicPlanDecision | null;
  };
  const effectiveDecisions = historyDecisions ?? detail?.decisions ?? [];
  const decisionByRule = new Map(effectiveDecisions.map((item) => [item.ruleId, item]));
  const ruleCards: RuleCard[] = [
    ...(detail?.entries ?? []).map((entry) => ({
      ruleId: entry.ruleId,
      title: entry.title,
      entry,
      decision: decisionByRule.get(entry.ruleId) ?? null,
    })),
    ...effectiveDecisions
      .filter((item) => !(detail?.entries ?? []).some((entry) => entry.ruleId === item.ruleId))
      .map((item) => ({ ruleId: item.ruleId, title: '', entry: null, decision: item })),
  ];
  const cardStatus = (card: RuleCard): string => {
    if (card.decision?.decision) return card.decision.decision;
    if (card.entry?.status === 'not_applicable') return 'not_applicable';
    return '';
  };
  const cardCounts = ruleCards.reduce<Record<string, number>>((acc, card) => {
    const status = cardStatus(card) || 'other';
    acc[status] = (acc[status] ?? 0) + 1;
    return acc;
  }, {});
  const visibleCards = decisionFilter === 'all'
    ? ruleCards
    : ruleCards.filter((card) => cardStatus(card) === decisionFilter);

  // 原文高亮：把本轮结论的引文在原文里标出来
  const quotes = Array.from(new Set(
    effectiveDecisions.flatMap((item) => (item.evidence ?? []).map((ev) => ev.quote).filter(Boolean)),
  )).filter((quote) => quote.length >= 2);
  // 图片原文高亮：引文 quote → span（text_start/text_end 或 span.text 匹配）→ bbox + 关联规则
  const ruleTitleOf = (ruleId: string) =>
    detail?.entries?.find((entry) => entry.ruleId === ruleId)?.title || ruleId;
  const imageHighlightBoxes = buildAnnotationBoxes(
    docSpans,
    effectiveDecisions.flatMap((decision) => (decision.evidence ?? [])
      .map((ev) => (ev.quote || '').trim())
      .filter((quote) => quote.length >= 2)
      .map((quote) => ({
        quote,
        ruleId: decision.ruleId,
        title: ruleTitleOf(decision.ruleId),
        decision: decision.decision,
      }))),
    docText,
  );

  const renderQuotedText = (text: string) => {
    if (!text) return null;
    if (!quotes.length) return text;
    const pattern = new RegExp(
      '(' + quotes.map(escapeRegExp).sort((a, b) => b.length - a.length).join('|') + ')',
      'g',
    );
    return text.split(pattern).map((part, index) => (
      quotes.includes(part) ? <mark key={index}>{part}</mark> : <span key={index}>{part}</span>
    ));
  };

  const documentEnrichment = enrichments.find(
    (item) => item.documentId === detail?.document.documentId,
  );

  // 头部 meta：审核状态 / 审核结果（异常 N 项）
  // 选中历史审核次数时：审核时间/审核状态跟着**那一次**走（之前时间一直显示最新一次，
  // 而状态按历史裁决算，两处对不上；且历史那次如果一份结论都没有，会退成「最新」的 planState 标）
  const viewingHistory = historyDecisions !== null;
  const selectedRun = runs.find((item) => item.id === selectedRunId) || null;
  const overallValue = viewingHistory
    ? (historyDecisions.some((d) => d.decision === 'reject')
      ? 'reject'
      : historyDecisions.some((d) => d.decision === 'manual_review')
        ? 'manual_review'
        : historyDecisions.some((d) => d.decision === 'pass')
          ? 'pass'
          : historyDecisions.length
            ? 'not_applicable'
            : 'empty')
    : (detail?.lastRun?.overall || '');
  // 审核时间：历史模式取选中的那次；非历史模式取最近一次（lastRun 缺失时回退到 runs 最新一条）
  const metaTimeRaw = viewingHistory
    ? (selectedRun?.createdAt || '')
    : (detail?.lastRun?.createdAt || runs[0]?.createdAt || '');
  const abnormalCount = effectiveDecisions
    .filter((d) => d.decision === 'reject' || d.decision === 'manual_review').length;

  // 标识通过项：关掉时把「只关联 pass 结论」的框滤掉（与 dev_xgb 的 include_passed 开关同口径）
  const decisionValueByRule = new Map(effectiveDecisions.map((item) => [item.ruleId, item.decision]));
  const visibleHighlightBoxes = imageHighlightBoxes
    .map((box) => ({
      ...box,
      rules: showPassed
        ? box.rules
        : box.rules.filter((rule) => (decisionValueByRule.get(rule.ruleId) || '') !== 'pass'),
    }))
    .filter((box) => box.rules.length > 0);
  // 未定位项：没有任何高亮框的规则（缺事实的 manual_review 等）
  const locatedRuleIds = new Set(
    imageHighlightBoxes.flatMap((box) => box.rules.map((rule) => rule.ruleId)),
  );
  const unlocatedDecisions = effectiveDecisions.filter((item) => !locatedRuleIds.has(item.ruleId));
  const annotatedFileName = () => {
    const base = (detail?.document.fileName || 'document').replace(/\.[^.]+$/, '');
    return `annotated-${base}.png`;
  };
  const handleDownloadAnnotated = async () => {
    if (!docImage) return;
    try {
      const url = await buildAnnotatedImage(docImage.dataUrl, visibleHighlightBoxes);
      downloadDataUrl(url, annotatedFileName());
    } catch {
      message.error(t('logicFileDetail.annotatedFailed'));
    }
  };
  // 不能用 useEffect：本组件在它之前有「loading / 无 documentId」的提前 return，
  // 条件 return 之后的 hook 会让 hooks 数量在两次渲染间变化（React #300）。改为点击时算。
  const handleOpenFullImage = () => {
    setFullImageOpen(true);
    if (!docImage) return;
    setAnnotatedImage(null);
    setAnnotating(true);
    void buildAnnotatedImage(docImage.dataUrl, visibleHighlightBoxes)
      .then((url) => setAnnotatedImage(url))
      .catch(() => setAnnotatedImage(null))
      .finally(() => setAnnotating(false));
  };

  return (
    <div>
      <div
        style={{
          display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between',
          gap: 12, flexWrap: 'wrap', marginBottom: 12,
          background: 'var(--yx-bg-white)', border: '1px solid var(--yx-border-light)',
          borderRadius: 8, padding: '16px 20px',
        }}
      >
        <div style={{ minWidth: 0 }}>
          <Typography.Title level={4} style={{ margin: 0 }}>
            {detail?.document.fileName || detail?.document.documentId}
          </Typography.Title>
          <Space size={16} wrap style={{ marginTop: 6 }}>
            <Typography.Text type="secondary">
              {t('logicFileDetail.metaTime')}：{(metaTimeRaw || '').replace('T', ' ').slice(0, 19) || '—'}
            </Typography.Text>
            <Space size={4}>
              <Typography.Text type="secondary">{t('logicFileDetail.metaState')}：</Typography.Text>
              {overallValue ? (
                <Tag color={decisionColor(overallValue)}>
                  {t('logicFileDetail.decision.' + overallValue, { defaultValue: overallValue })}
                </Tag>
              ) : (
                <Tag>{t(`logicCenter.planState.${detail?.planState ?? 'never_reviewed'}`)}</Tag>
              )}
            </Space>
            <Space size={4}>
              <Typography.Text type="secondary">{t('logicFileDetail.metaResult')}：</Typography.Text>
              {abnormalCount > 0 ? (
                <Typography.Text type="danger">
                  {t('logicFileDetail.abnormalCount', { count: abnormalCount })}
                </Typography.Text>
              ) : (
                <Typography.Text type="success">{t('logicFileDetail.noAbnormal')}</Typography.Text>
              )}
            </Space>
            {detail?.document.versionNo !== null && detail?.document.versionNo !== undefined
              ? <Tag>{t('logicFileDetail.version', { version: detail.document.versionNo })}</Tag>
              : null}
          </Space>
        </div>
        <Space wrap>
          {runs.length ? (
            <Select
              size="small"
              style={{ width: 230 }}
              value={selectedRunId || undefined}
              onChange={(value) => setSelectedRunId(value as string)}
              options={runs.map((run, index) => ({
                value: run.id,
                label: t('logicFileDetail.reviewRoundOption', {
                  index: runs.length - index,
                  time: (run.createdAt || '').replace('T', ' ').slice(0, 19),
                }),
              }))}
            />
          ) : null}
          {batchId ? (
            <Button
              size="small"
              onClick={() => navigate(`/domain-knowledge/${kbId}/logic/batch-report?batch=${encodeURIComponent(batchId)}`)}
            >
              {t('logicFileDetail.viewReport')}
            </Button>
          ) : null}
          <Button size="small" onClick={() => void openReviewLog()}>
            {t('logicFileDetail.reviewLog')}
          </Button>
          {batchId && canWrite ? (
            <Button size="small" loading={relaunching} onClick={handleRelaunch}>
              {t('logicFileDetail.relaunch')}
            </Button>
          ) : null}
          <Button size="small" icon={<FileTextOutlined />} onClick={() => setInfoOpen(true)}>
            {t('logicFileDetail.infoDrawerBtn')}
          </Button>
          <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
            {t('logicCenter.refresh')}
          </Button>
          <Button size="small" icon={<ThunderboltOutlined />} onClick={() => void handlePreview()}>
            {t('logicFileDetail.preview')}
          </Button>
        </Space>
      </div>

      {historyDecisions !== null ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('logicFileDetail.historyRunNotice')}
        />
      ) : null}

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

      <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
        {/* 左：来源文件原文（命中句高亮） */}
        <div
          style={{
            width: '38%', flex: '0 0 38%', minWidth: 0,
            background: 'var(--yx-bg-white)', border: '1px solid var(--yx-border-light)',
            borderRadius: 8, padding: 16,
          }}
        >
          <Typography.Text strong style={{ display: 'block', marginBottom: 10 }}>
            {t('logicFileDetail.sourceTextTitle')}
          </Typography.Text>
          {docImage ? (
            <div>
              <div
                style={{
                  display: 'flex', justifyContent: 'space-between', alignItems: 'center',
                  gap: 8, flexWrap: 'wrap', marginBottom: 8,
                }}
              >
                <Space size={8}>
                  <Button size="small" icon={<FullscreenOutlined />} onClick={handleOpenFullImage}>
                    {t('logicFileDetail.viewFullImage')}
                  </Button>
                  <Button size="small" icon={<DownloadOutlined />} onClick={() => void handleDownloadAnnotated()}>
                    {t('logicFileDetail.downloadAnnotated')}
                  </Button>
                </Space>
                <Space size={6}>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {t('logicFileDetail.showPassed')}
                  </Typography.Text>
                  <Switch size="small" checked={showPassed} onChange={setShowPassed} />
                </Space>
              </div>
              <div
                style={{
                  position: 'relative', display: 'inline-block', maxWidth: '100%',
                  border: '1px solid var(--yx-border-light)', borderRadius: 4,
                }}
              >
                <img
                  src={docImage.dataUrl}
                  alt={detail?.document.fileName || ''}
                  style={{ display: 'block', maxWidth: '100%' }}
                />
                {visibleHighlightBoxes.map((box, index) => (
                  <div
                    key={index}
                    onMouseEnter={() => setHoveredHighlight(index)}
                    onMouseLeave={() => setHoveredHighlight((prev) => (prev === index ? null : prev))}
                    style={{
                      ...bboxPct(box.bbox),
                      pointerEvents: 'auto',
                      cursor: 'pointer',
                      border: '2px solid #ef4444',
                      background: hoveredHighlight === index
                        ? 'rgba(239,68,68,0.24)'
                        : 'rgba(239,68,68,0.12)',
                    }}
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
                    {hoveredHighlight === index ? (
                      <span
                        title={box.rules.map((rule) => `${rule.ruleId} · ${rule.title}`).join('\n')}
                        style={{
                          position: 'absolute', left: -2, top: -22,
                          background: 'rgba(239,68,68,0.92)', color: '#fff',
                          fontSize: 10, lineHeight: '14px', padding: '0 4px',
                          borderRadius: 2, whiteSpace: 'nowrap', pointerEvents: 'auto',
                        }}
                      >
                        {box.rules.map((rule) => `${rule.ruleId} ${rule.title}`).join(' / ')}
                      </span>
                    ) : null}
                  </div>
                ))}
              </div>
              {visibleHighlightBoxes.length ? (
                <Space direction="vertical" size={2} style={{ marginTop: 8, width: '100%' }}>
                  {visibleHighlightBoxes.map((box, index) => (
                    <Typography.Text key={index} style={{ fontSize: 12 }}>
                      <Tag color="red" style={{ marginInlineEnd: 6 }}>{index + 1}</Tag>
                      {box.rules.map((rule) => `${rule.ruleId} ${rule.title}`).join(' / ')}
                    </Typography.Text>
                  ))}
                </Space>
              ) : null}
              {unlocatedDecisions.length ? (
                <div style={{ marginTop: 8 }}>
                  <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                    {t('logicFileDetail.unlocatedTitle', { count: unlocatedDecisions.length })}
                  </Typography.Text>
                  <Space direction="vertical" size={2} style={{ width: '100%', marginTop: 4 }}>
                    {unlocatedDecisions.map((item) => (
                      <Typography.Text key={item.ruleId} style={{ fontSize: 12 }}>
                        <Tag color={decisionColor(item.decision)}>
                          {t('logicFileDetail.decision.' + item.decision, { defaultValue: item.decision })}
                        </Tag>
                        {item.ruleId} {ruleTitleOf(item.ruleId)}
                      </Typography.Text>
                    ))}
                  </Space>
                </div>
              ) : null}
              {docText ? (
                <details style={{ marginTop: 10 }}>
                  <summary style={{ cursor: 'pointer', color: 'var(--yx-text-secondary)', fontSize: 12 }}>
                    {t('logicFileDetail.sourceTextTitle')}（解析文本）
                  </summary>
                  <div
                    style={{
                      maxHeight: 240, overflow: 'auto', whiteSpace: 'pre-wrap',
                      fontSize: 13, lineHeight: 1.7, marginTop: 6,
                    }}
                  >
                    {renderQuotedText(docText)}
                  </div>
                </details>
              ) : null}
            </div>
          ) : docText ? (
            <div
              style={{
                maxHeight: 460, overflow: 'auto', whiteSpace: 'pre-wrap',
                fontSize: 13, lineHeight: 1.7,
              }}
            >
              {renderQuotedText(docText)}
            </div>
          ) : (
            <Typography.Text type="secondary">{t('logicFileDetail.sourceTextEmpty')}</Typography.Text>
          )}
        </div>

        <div
          style={{
            flex: 1, minWidth: 0,
            background: 'var(--yx-bg-white)', border: '1px solid var(--yx-border-light)',
            borderRadius: 8, padding: 16,
          }}
        >
        <Space style={{ marginBottom: 12 }} wrap>
        {([
          { value: 'all', label: t('logicFileDetail.filterAll'), count: ruleCards.length },
          { value: 'pass', label: t('logicFileDetail.decision.pass'), count: cardCounts.pass ?? 0 },
          { value: 'reject', label: t('logicFileDetail.decision.reject'), count: cardCounts.reject ?? 0 },
          { value: 'not_applicable', label: t('logicFileDetail.decision.not_applicable'), count: cardCounts.not_applicable ?? 0 },
          { value: 'manual_review', label: t('logicFileDetail.decision.manual_review'), count: cardCounts.manual_review ?? 0 },
        ] as const).map((chip) => (
          <Button
            key={chip.value}
            size="small"
            type={decisionFilter === chip.value ? 'primary' : 'default'}
            onClick={() => setDecisionFilter(chip.value)}
          >
            {chip.label} {chip.count}
          </Button>
        ))}
      </Space>

        {visibleCards.length === 0 ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicFileDetail.noRun')} />
      ) : (
        <Collapse
          size="small"
          items={visibleCards.map((card) => {
            const status = cardStatus(card);
            const decision = card.decision;
            return {
              key: card.ruleId,
              label: (
                <Space size={8} wrap>
                  <Typography.Text strong>{card.title || card.ruleId}</Typography.Text>
                  <Typography.Text code>{card.ruleId}</Typography.Text>
                  {status ? (
                    <>
                      <Tag color={decisionColor(status)}>
                        {t('logicFileDetail.decision.' + status, { defaultValue: status })}
                      </Tag>
                      {decision?.manualOverride ? (
                        <Tag color="orange">{t('logicFileDetail.manualOverride')}</Tag>
                      ) : null}
                    </>
                  ) : card.entry ? (
                    <Tag>{t('logicFileDetail.entryStatus.' + card.entry.status, { defaultValue: card.entry.status })}</Tag>
                  ) : null}
                </Space>
              ),
              children: (
                <Space direction="vertical" size={8} style={{ width: '100%' }}>
                  <Descriptions size="small" column={1} bordered>
                    <Descriptions.Item label={t('logicFileDetail.finalResult')}>
                      {decision ? (
                        <Space size={6} wrap>
                          <Tag color={decisionColor(decision.decision)}>
                            {t('logicFileDetail.decision.' + decision.decision, { defaultValue: decision.decision })}
                          </Tag>
                          {decision.manualOverride ? (
                            <Tag color="orange">{t('logicFileDetail.manualOverride')}</Tag>
                          ) : null}
                        </Space>
                      ) : '-'}
                    </Descriptions.Item>
                    {decision?.manualOverride ? (
                      <Descriptions.Item label={t('logicFileDetail.machineResult')}>
                        <Tag color={decisionColor(decision.autoDecision || decision.decision)}>
                          {t('logicFileDetail.decision.' + (decision.autoDecision || decision.decision), {
                            defaultValue: decision.autoDecision || decision.decision,
                          })}
                        </Tag>
                      </Descriptions.Item>
                    ) : null}
                    <Descriptions.Item label={t('logicFileDetail.reasonLabel')}>
                      {decision?.manualOverride
                        ? (decision.manualOverride.reason || '-')
                        : (decision?.reason || card.entry?.reason || '-')}
                    </Descriptions.Item>
                    {decision?.manualOverride ? (
                      <Descriptions.Item label={t('logicFileDetail.manualOverride')}>
                        <Space size={8} wrap>
                          <Typography.Text type="secondary">
                            {t('logicFileDetail.manualOverrideBy', { by: decision.manualOverride.decidedBy || '-' })}
                          </Typography.Text>
                          {decision.manualOverride.decidedAt ? (
                            <Typography.Text type="secondary">
                              {(decision.manualOverride.decidedAt || '').replace('T', ' ').slice(0, 19)}
                            </Typography.Text>
                          ) : null}
                        </Space>
                      </Descriptions.Item>
                    ) : null}
                    {decision?.evidence?.length ? (
                      <Descriptions.Item label={t('logicFileDetail.evidenceTitle')}>
                        <Space direction="vertical" size={2}>
                          {decision.evidence.map((item) => (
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
                      </Descriptions.Item>
                    ) : null}
                  </Descriptions>
                  {canWrite && detail?.lastRun?.runId && !historyDecisions ? (
                    <Space wrap>
                      <Input
                        size="small"
                        style={{ width: 220 }}
                        placeholder={t('logicFileDetail.overrideReasonPlaceholder')}
                        value={overrideReason[card.ruleId] || ''}
                        onChange={(event) => setOverrideReason((prev) => ({
                          ...prev, [card.ruleId]: event.target.value,
                        }))}
                      />
                      <Button
                        size="small"
                        type="primary"
                        loading={overrideBusy === card.ruleId}
                        onClick={() => void submitOverride(card.ruleId, 'pass')}
                      >
                        {t('logicFileDetail.overridePass')}
                      </Button>
                      <Button
                        size="small"
                        danger
                        loading={overrideBusy === card.ruleId}
                        onClick={() => void submitOverride(card.ruleId, 'reject')}
                      >
                        {t('logicFileDetail.overrideReject')}
                      </Button>
                    </Space>
                  ) : null}
                </Space>
              ),
            };
          })}
        />
      )}
        </div>
      </div>

      <Drawer
        open={infoOpen}
        onClose={() => setInfoOpen(false)}
        title={t('logicFileDetail.infoDrawerTitle')}
        width={760}
      >
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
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

        </Space>
      </Drawer>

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

      <Modal
        open={fullImageOpen}
        onCancel={() => setFullImageOpen(false)}
        width={1100}
        title={t('logicFileDetail.annotatedTitle')}
        footer={(
          <Space>
            <Button onClick={() => setFullImageOpen(false)}>{t('common.cancel')}</Button>
            <Button type="primary" icon={<DownloadOutlined />} onClick={() => void handleDownloadAnnotated()}>
              {t('logicFileDetail.downloadAnnotated')}
            </Button>
          </Space>
        )}
      >
        {annotating ? <Spin /> : annotatedImage ? (
          <img
            src={annotatedImage}
            alt={t('logicFileDetail.annotatedTitle')}
            style={{ width: '100%', display: 'block' }}
          />
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicFileDetail.annotatedEmpty')} />
        )}
      </Modal>

      <Modal
        open={reviewLogOpen}
        onCancel={() => setReviewLogOpen(false)}
        footer={null}
        width={720}
        title={t('logicFileDetail.reviewLogTitle')}
      >
        {decisionEvents.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicFileDetail.reviewLogEmpty')} />
        ) : (
          <Table<LogicDecisionEvent>
            size="small"
            rowKey="id"
            dataSource={decisionEvents}
            pagination={false}
            columns={[
              {
                title: t('logicFileDetail.reviewLogTarget'),
                key: 'target',
                render: (_: unknown, row: LogicDecisionEvent) => (
                  row.targetType === 'document_rule'
                    ? 'rule: ' + row.targetKey.split(':').slice(1).join(':')
                    : `${row.targetType}: ${row.targetKey}`
                ),
              },
              {
                title: t('logicFileDetail.reviewLogDecision'),
                dataIndex: 'decision',
                key: 'decision',
                width: 110,
              },
              { title: t('logicFileDetail.reviewLogReason'), dataIndex: 'reason', key: 'reason' },
              { title: t('logicFileDetail.reviewLogBy'), dataIndex: 'decidedBy', key: 'decidedBy', width: 120 },
              {
                title: t('logicFileDetail.reviewLogAt'),
                dataIndex: 'createdAt',
                key: 'createdAt',
                width: 170,
                render: (value: string) => (value ? value.replace('T', ' ').slice(0, 19) : '-'),
              },
            ]}
          />
        )}
      </Modal>
    </div>
  );
}
