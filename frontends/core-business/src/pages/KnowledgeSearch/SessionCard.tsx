import React from 'react';
import { useTranslation } from 'react-i18next';
import { Card, Button, Spin, message, Image, Typography } from 'antd';
import {
  SearchOutlined,
  StopOutlined,
  ReloadOutlined,
  CloseCircleOutlined,
  CaretDownOutlined,
  CaretRightOutlined,
  BulbOutlined,
  DatabaseOutlined,
  FileTextOutlined,
  PictureOutlined,
} from '@ant-design/icons';
import MarkdownContent from '@/components/MarkdownContent';
import type {
  DataBlock,
  DataReference,
  KnowledgeReference,
  KnowledgeReferenceLocation,
  SearchFeedbackType,
  FeedbackReason,
  WikiProgressEvent,
} from '@/types/knowledgeSearch';
import type { OntologyInstanceRow } from '@/types/domainKnowledge';
import type { SearchSession } from './index';
import { getChunkDetail } from '@/api/domainKnowledge';
import { getQueryImageViewTicket } from '@/api/knowledgeSearch';
import OntologyEntityDrawer from './OntologyEntityDrawer';
import RagRecallDrawer, { type RagRecallItem } from './RagRecallDrawer';
import CitationDrawer from './CitationDrawer';
import AnswerMarkdown from './AnswerMarkdown';
import DataBlocksView from './DataBlocksView';
import { chooseWikiTraceView } from './wikiPresentation';
import DataLineageView from './DataLineageView';
import ToolResultsView from './ToolResultsView';
import PendingActionCard from './PendingActionCard';
import OntologyToolCallsView, { type OntologyToolCallView } from './OntologyToolCallsView';
import { stripDataReference } from './dataAnswerText';import {
  formatTimestamp,
  isMarkdownSnippet,
  preferredLocation,
  snippetLocation,
} from './citationIndex';
import styles from './Citation.module.scss';
import wikiStyles from './WikiSearch.module.scss';
import { WikiSources } from './WikiSearchDetails';
import WikiTrace from './WikiTrace';
import { buildWikiTrace, type WikiChainCall } from './wikiTraceModel';
import WikiAnswerContent from './WikiAnswerContent';
import ThoughtSteps from './ThoughtSteps';
import { searchModeLabelKey } from './sessionModeLabel';
import { getErrorMessage } from '@jonex/shared-lib';
import ImageAssetThumb, { collectImageAssets } from './SessionImageAssetThumb';
import StepDetail from './SessionStepDetail';
import FeedbackButtons from './SessionFeedbackButtons';
import { getSearchStatusLabel, isSearchRunning, parseReferences, parseThink } from './sessionCardUtils';
// ── Helper: 媒体类型标签 ──
function getMediaLabel(type: string, t: (key: string) => string): string {
  const map: Record<string, string> = {
    text: 'knowledgeSearch.mediaTypeText',
    pdf: 'knowledgeSearch.mediaTypePdf',
    audio: 'knowledgeSearch.mediaTypeAudio',
    video: 'knowledgeSearch.mediaTypeVideo',
    image: 'knowledgeSearch.mediaTypeImage',
    office: 'knowledgeSearch.mediaTypeOffice',
  };
  return t(map[type] || 'knowledgeSearch.mediaTypeOther');
}

// ═══════════════════════════════════════════════════════════
// SessionCard 主组件
// ═══════════════════════════════════════════════════════════

interface SessionCardProps {
  session: SearchSession;
  domainName: string;
  thinkExpanded: boolean;
  reasoningExpanded: boolean;
  refsExpanded: boolean;
  sessionVote: SearchFeedbackType | null;
  feedbackLoading: SearchFeedbackType | null;
  thinkGenerating: boolean;
  onToggleThink: (sessionId: string) => void;
  onToggleReasoning: (sessionId: string) => void;
  onToggleRefs: (sessionId: string) => void;
  onStop: () => void;
  /** [jonex] 以图问知识：把**整个会话**交回去 —— 重新检索要沿用它的图片、原话等，
   *  只传 query+domainId 会丢掉附图，且新历史不带图。 */
  onReSearch: (session: SearchSession) => void;
  onFollowup?: () => void;
  /** [①②] 候选 chip 提交：`{ds_id: entity_name}`（可多个源），父级走 handleSearch 的 pins 通道 */
  onPickCandidate?: (pins: Record<string, string>) => void;
  onClear: () => void;
  // ── [jonex] 以图问知识：识别失败后的两个出口（**不自动降级**，用户自己选）──
  /** 仅用文字检索（保留会话里保存的原话） */
  onTextOnlyRetry?: () => void;
  /** 用同一组图重试（已识别成功的张会命中缓存） */
  onImageRetry?: () => void;
  onVote: (type: SearchFeedbackType) => void;
  onOpenReference: (ref: KnowledgeReference, loc?: KnowledgeReferenceLocation) => void;
  /** 点踩 Popconfirm 受控状态与表单（由父级 KnowledgeSearch 持有） */
  dislikeOpen: boolean;
  voteReason: FeedbackReason | null;
  voteComment: string;
  onDislikeOpenChange: (open: boolean) => void;
  onVoteReasonChange: (reason: FeedbackReason) => void;
  onVoteCommentChange: (comment: string) => void;
  onDislikeConfirm: () => void;
}

export default function SessionCard({
  session,
  domainName,
  thinkExpanded,
  reasoningExpanded,
  refsExpanded,
  sessionVote,
  feedbackLoading,
  thinkGenerating,
  onToggleThink,
  onToggleReasoning,
  onToggleRefs,
  onStop,
  onReSearch,
  onFollowup,
  onPickCandidate,
  onClear,
  onTextOnlyRetry,
  onImageRetry,
  onVote,
  onOpenReference,
  dislikeOpen,
  voteReason,
  voteComment,
  onDislikeOpenChange,
  onVoteReasonChange,
  onVoteCommentChange,
  onDislikeConfirm,
}: SessionCardProps) {
  const { t } = useTranslation();
  // [①②] 数据引用默认收起（与「引用原文」同款折叠样式，位于其下方）
  const [dataRefsExpanded, setDataRefsExpanded] = React.useState(false);

  const parsedAnswer = parseThink(session.rawAnswer);
  const { body: parsedBody } = parseReferences(parsedAnswer.answer);
  // 数据答案 = LLM 总结 + 「数据引用」段；有结构化块时后者由 DataBlocksView 渲染
  // 真表格（SQL 折叠可见），正文再贴一遍就是重复 —— 切掉，只留总结。
  const responseBody = stripDataReference(parsedBody, Boolean(session.dataBlocks?.length));
  const running = isSearchRunning(session.status);
  const wikiKbNames = [...new Set((session.references ?? []).map((ref) => ref.kb_name || ref.kb_id).filter(Boolean))].join('、');
  const hasThink = parsedAnswer.think.length > 0;
  const hasAnswerContent = responseBody.length > 0;
  const hasContent = hasThink || hasAnswerContent;
  const statusLabel = getSearchStatusLabel(session.status, t);

  // [jonex] §image-refs P3-2: 答案旁图片资产（与 prompt 同源的 references 中筛出）
  const imageAssets = React.useMemo(() => collectImageAssets(session.references), [session.references]);
  // [jonex] Wiki 检索轨迹：流式读 session.wikiProgress，历史回放读后端落库的
  // `detail.trace_events` —— 两者是同一份引擎公开事件，所以渲染完全一致。
  // calls 只在检索结束后才有，用来把「候选 N 页」补成精确的「命中 N 页」。
  const wikiTraceSteps = React.useMemo(() => {
    const steps = session.reasoning?.steps ?? [];
    const details = steps.map((step) => (step.detail ?? {}) as Record<string, unknown>);
    const storedEvents = details.flatMap((detail) =>
      Array.isArray(detail.trace_events) ? (detail.trace_events as WikiProgressEvent[]) : []);
    const calls = details.flatMap((detail) =>
      Array.isArray(detail.calls) ? (detail.calls as WikiChainCall[]) : []);
    return buildWikiTrace(session.wikiProgress?.length ? session.wikiProgress : storedEvents, calls);
  }, [session.wikiProgress, session.reasoning]);
  // 是否用 WikiTrace 替代通用推理链（判定规则见 chooseWikiTraceView）：
  // 混合检索即使引用里带 wiki 的 query_id，也必须展示完整 reasoning.steps。
  const isWiki = chooseWikiTraceView({
    wikiSession: session.wiki,
    source: session.source,
    hasWikiEvidence: (session.references ?? []).some((ref) => !!ref.query_id),
    wikiTraceStepCount: wikiTraceSteps.length,
  });
  // 轨迹里的页面路径如果命中某条引用的 wiki_path，点它就能直接打开原文
  const openWikiPath = React.useCallback((path: string) => {
    const ref = (session.references ?? []).find((item) => item.wiki_path === path);
    if (ref) onOpenReference?.(ref);
  }, [session.references, onOpenReference]);
  // [jonex] 以图问知识：历史长期停留时，后端补签的 view_url 会过期（默认 15 分钟），
  // 图片加载失败就按 image_id 重签一次并缓存。
  // ⚠️ 用 ref 记账「已经刷过哪些」而不是在 setState 的更新函数里发请求 ——
  // 更新函数必须是纯的（StrictMode 下会被调两次，那就是两次请求）。
  const [imageTicketMap, setImageTicketMap] = React.useState<Record<string, string>>({});
  const refreshedImageIdsRef = React.useRef<Set<string>>(new Set());
  // 重签过一次仍失败 → 判定为真的取不到，渲染占位块（而不是浏览器默认的破图图标）
  const [failedImageIds, setFailedImageIds] = React.useState<Set<string>>(() => new Set());
  const markImageFailed = React.useCallback((imageId: string) => {
    setFailedImageIds((prev) => (prev.has(imageId) ? prev : new Set(prev).add(imageId)));
  }, []);
  const refreshImageTicket = React.useCallback(
    (imageId: string) => {
      if (refreshedImageIdsRef.current.has(imageId)) {
        // 每张只重试一次，避免死循环；第二次失败就认了
        markImageFailed(imageId);
        return;
      }
      refreshedImageIdsRef.current.add(imageId);
      void getQueryImageViewTicket(imageId)
        .then((ticket) => setImageTicketMap((prev) => ({ ...prev, [imageId]: ticket.url })))
        .catch(() => markImageFailed(imageId));
    },
    [markImageFailed],
  );

  const [entityDrawerOpen, setEntityDrawerOpen] = React.useState(false);
  const [drawerEntity, setDrawerEntity] = React.useState<OntologyInstanceRow | null>(null);

  const [ragRecallOpen, setRagRecallOpen] = React.useState(false);
  const [ragRecallItem, setRagRecallItem] = React.useState<RagRecallItem | null>(null);
  const [ragRecallRank, setRagRecallRank] = React.useState(1);
  const [ragRecallScore, setRagRecallScore] = React.useState<number | null>(null);
  const [chunkLoading, setChunkLoading] = React.useState(false);

  // [jonex] 引用角标激活下标（0-based，与 session.references 对齐）。
  // 归 SessionCard 自己持有：每会话一个实例，天然隔离，无需上提到 index.tsx。
  const [activeCitationIndex, setActiveCitationIndex] = React.useState<number | null>(null);
  const referenceCount = session.references?.length ?? 0;
  // [①②] 本条答案是否带数据库结果：标题行挂「数据」角标，与文档引用 [n] 区分。
  const hasDataSources = (session.dataBlocks?.length ?? 0) > 0
    || (session.dataReferences?.length ?? 0) > 0;

  // 重新检索后归零，避免面板指向上一轮的下标。
  // 只依赖 session.id：每次检索都生成新 id（index.tsx `Date.now().toString()`），
  // 足以覆盖「重新检索复位」；不能依赖 session.rawAnswer —— 它随每个流式
  // delta 变化（index.tsx `prev.rawAnswer + delta`），会在流式期间把面板反复关掉。
  React.useEffect(() => {
    setActiveCitationIndex(null);
  }, [session.id]);

  // 激活的引用被后续流式更新移除时同步归零，防止面板挂着空引用
  React.useEffect(() => {
    if (activeCitationIndex !== null && activeCitationIndex >= referenceCount) {
      setActiveCitationIndex(null);
    }
  }, [activeCitationIndex, referenceCount]);

  const openEntityDrawer = (hit: OntologyInstanceRow & { score?: number; kb_id?: string }) => {
    // 本体实体信息直接取自问答接口返回的 ontology_match hits（含 description/attributes），不再二次查询
    setDrawerEntity(hit);
    setEntityDrawerOpen(true);
  };

  const entityAttributeEntries = React.useMemo(() => {
    if (!drawerEntity?.attributes) return [];
    return Object.entries(drawerEntity.attributes).map(([key, value]) => ({ key, value }));
  }, [drawerEntity]);

  const openRagRecallDrawer = async (item: RagRecallItem, rank: number, score?: number | null) => {
    setRagRecallItem(item);
    setRagRecallRank(rank);
    setRagRecallScore(score ?? null);
    setRagRecallOpen(true);
    setChunkLoading(true);
    try {
      const detail = await getChunkDetail(item.doc_id, item.chunk_id);
      setRagRecallItem((prev) =>
        prev && prev.chunk_id === item.chunk_id ? { ...prev, text: detail.content || prev.text } : prev,
      );
    } catch (err) {
      message.warning(getErrorMessage(err, t('knowledgeSearch.chunkLoadError')));
    } finally {
      setChunkLoading(false);
    }
  };

  return (
    <Card style={{ borderRadius: 12, marginBottom: 20 }} styles={{ body: { padding: '20px 24px' } }}>
      {/* Header */}
      <div
        style={{ marginBottom: 16, display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12 }}
      >
        <div
          style={{
            minWidth: 0,
            display: 'flex',
            alignItems: 'center',
            gap: 8,
            fontSize: 16,
            fontWeight: 600,
            color: 'var(--yx-brand-dark)',
          }}
        >
          <SearchOutlined style={{ color: 'var(--yx-accent)', flexShrink: 0 }} />
          {/*
            [jonex] 以图问知识：有图时标题优先显示**用户原话**（他认得出自己问的是什么），
            没原话就标「以图检索（n 张）」；`session.query` 存的是识别产出，
            显示它会让用户以为那是自己打的字。
          */}
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            {session.imageQuestion ||
              (session.queryImages?.length
                ? t('knowledgeSearch.imageSearchTitle', { count: session.queryImages.length })
                : session.query)}
          </span>
          {session.mode && (
            <span
              style={{
                fontSize: 12,
                color: '#1d4ed8',
                fontWeight: 400,
                background: '#eef4ff',
                border: '1px solid #dbeafe',
                borderRadius: 999,
                padding: '2px 8px',
                flexShrink: 0,
              }}
            >
              {t(searchModeLabelKey(session.mode))}
            </span>
          )}
          <span
            style={{
              fontSize: 12,
              color: 'var(--yx-text-secondary)',
              fontWeight: 400,
              background: 'var(--yx-bg-muted)',
              borderRadius: 999,
              padding: '2px 8px',
              flexShrink: 0,
            }}
          >
            {domainName}
          </span>
          {running && (
            <span style={{ fontSize: 12, color: 'var(--yx-text-muted)', fontWeight: 400, marginLeft: 8, flexShrink: 0 }}>
              <Spin size="small" style={{ marginRight: 4 }} />
              {/* 两段式：识别和检索是两次往返回合，用户得知道这会儿在等哪一段 */}
              {session.status === 'recognizing'
                ? t('knowledgeSearch.recognizingImage')
                : t('knowledgeSearch.searching')}
            </span>
          )}
          {session.status === 'error' && (
            <span style={{ fontSize: 12, color: '#ef4444', fontWeight: 400, flexShrink: 0 }}>{statusLabel}</span>
          )}
          {session.status === 'stopped' && (
            <span style={{ fontSize: 12, color: '#f97316', fontWeight: 400, flexShrink: 0 }}>{statusLabel}</span>
          )}
          {session.status === 'done' && (
            <span style={{ fontSize: 12, color: '#10b981', fontWeight: 400, flexShrink: 0 }}>{statusLabel}</span>
          )}
          {session.source && (
            <span
              style={{
                fontSize: 11,
                color: '#8b5cf6',
                fontWeight: 400,
                background: '#f5f3ff',
                borderRadius: 999,
                padding: '2px 10px',
                flexShrink: 0,
                marginLeft: 'auto',
              }}
            >
              {t('knowledgeSearch.source', { source: session.source })}
            </span>
          )}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 }}>
          {session.startedAt ? (
            <span style={{ fontSize: 12, color: '#a8b6c8', whiteSpace: 'nowrap' }}>
              {new Date(session.startedAt).toLocaleString()}
            </span>
          ) : null}
          {onFollowup && (
            <Button size="small" onClick={onFollowup}>
              {t('knowledgeSearch.followup')}
            </Button>
          )}
          {running ? (
            <Button size="small" icon={<StopOutlined />} onClick={onStop}>
              {t('knowledgeSearch.stopGenerate')}
            </Button>
          ) : (
            <Button size="small" icon={<ReloadOutlined />} onClick={() => onReSearch(session)}>
              {t('knowledgeSearch.reSearch')}
            </Button>
          )}
          <Button size="small" icon={<CloseCircleOutlined />} onClick={onClear}>
            {t('knowledgeSearch.clear')}
          </Button>
        </div>
      </div>

      {/* [jonex] 以图问知识：本轮附带的图片（缩略图 + 点开大图左右切换） */}
      {Boolean(session.queryImages?.length) && (
        <div style={{ marginBottom: 14 }}>
          <Image.PreviewGroup>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
              {session.queryImages!.map((image, index) => {
                // 重签过的地址优先（票据过期过）；否则用回包里带的
                const src =
                  (image.imageId ? imageTicketMap[image.imageId] : undefined) ||
                  image.localUrl ||
                  image.viewUrl ||
                  '';
                const failed = image.status === 'failed';
                // 取不到图（票据过期且重签也失败 / 已被清理）→ 走占位分支
                const unavailable = Boolean(image.imageId) && failedImageIds.has(image.imageId!);
                return (
                  <div key={image.imageId ?? `${index}`} style={{ textAlign: 'center' }}>
                    {src && !unavailable ? (
                      <Image
                        src={src}
                        alt={t('knowledgeSearch.uploadImage')}
                        width={72}
                        height={72}
                        style={{
                          objectFit: 'cover',
                          borderRadius: 8,
                          border: '1px solid var(--yx-border)',
                          // 识别失败的张置灰：它**没有参与检索**，不能看着像生效了
                          opacity: failed ? 0.45 : 1,
                          filter: failed ? 'grayscale(1)' : undefined,
                        }}
                        onError={() => {
                          // 服务端票据会过期（历史长期停留时），按 image_id 重签一次。
                          // 本地 objectURL 不会过期，所以只在「服务端地址」这条路上重试。
                          if (image.imageId && !image.localUrl) refreshImageTicket(image.imageId);
                        }}
                      />
                    ) : (
                      <div
                        style={{
                          width: 72,
                          height: 72,
                          borderRadius: 8,
                          border: '1px dashed var(--yx-border)',
                          background: 'var(--yx-bg-subtle)',
                        }}
                      />
                    )}
                    {failed && (
                      <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginTop: 2 }}>
                        {t('knowledgeSearch.imageNotUsed')}
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </Image.PreviewGroup>
        </div>
      )}

      {/* [jonex] 以图问知识：识别产出。可折叠 —— 用户要能看出「它把图认成了什么」 */}
      {session.recognized && (
        <div
          style={{
            padding: '10px 14px',
            background: 'var(--yx-bg-subtle)',
            border: '1px solid var(--yx-border)',
            borderRadius: 10,
            marginBottom: 14,
            fontSize: 13,
            color: '#475569',
            lineHeight: 1.7,
          }}
        >
          <span style={{ color: 'var(--yx-text-muted)', marginRight: 6 }}>{t('knowledgeSearch.recognizedAs')}:</span>
          <span>{session.recognized.query}</span>
          {session.recognized.images.some((image) => image.ocrText) && (
            <div style={{ marginTop: 6, fontSize: 12, color: 'var(--yx-text-muted)' }}>
              {session.recognized.images
                .filter((image) => image.ocrText)
                .map((image) => image.ocrText.slice(0, 120))
                .join(' / ')}
            </div>
          )}
        </div>
      )}

      {/* Error */}
      {session.status === 'error' && (
        <div
          style={{
            padding: '12px 14px',
            background: '#fef2f2',
            border: '1px solid #fecaca',
            borderRadius: 10,
            color: 'var(--yx-error-text)',
            fontSize: 13,
            marginBottom: 16,
            lineHeight: 1.7,
          }}
        >
          <div>{session.errorMessage || t('knowledgeSearch.searchFailed')}</div>
          {/*
            [jonex] 以图问知识：识别失败的出口。**有意不做自动降级**（D2）——
            自动用纯文字重搜会让用户以为图片参与了检索，实际没有。
            所以把选择交给用户：有文字才给「仅用文字检索」，有原图才给「重试」。
          */}
          {Boolean(session.retryFiles?.length || session.imageQuestion) && (
            <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
              {session.retryFiles?.length ? (
                <Button size="small" onClick={onImageRetry}>
                  {t('knowledgeSearch.retry')}
                </Button>
              ) : null}
              {session.imageQuestion ? (
                <Button size="small" onClick={onTextOnlyRetry}>
                  {t('knowledgeSearch.textOnlySearch')}
                </Button>
              ) : null}
            </div>
          )}
        </div>
      )}

      {/* Thinking stream */}
      {hasThink && (
        <div
          style={{
            padding: '12px 14px',
            background: 'var(--yx-bg-subtle)',
            border: '1px solid var(--yx-border)',
            borderRadius: 10,
            marginBottom: 12,
          }}
        >
          <Button
            type="text"
            block
            onClick={() => onToggleThink(session.id)}
            style={{
              width: '100%',
              padding: 0,
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'flex-start',
              gap: 8,
              color: 'var(--yx-text-secondary)',
              textAlign: 'left',
              height: 'auto',
              lineHeight: 'inherit',
              border: 'none',
              background: 'transparent',
              cursor: 'pointer',
              fontSize: 13,
            }}
          >
            {thinkExpanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
            <span style={{ fontSize: 13, fontWeight: 600, color: '#475569' }}>
              {t('knowledgeSearch.thinkingProcess')}
            </span>
            {thinkGenerating ? (
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 4, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                <Spin size="small" />
                {t('knowledgeSearch.generating')}
              </span>
            ) : (
              <span style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>
                {thinkExpanded ? t('knowledgeSearch.clickCollapse') : t('knowledgeSearch.collapsed')}
              </span>
            )}
          </Button>
          {thinkExpanded ? (
            <div
              style={{
                marginTop: 10,
                padding: '10px 12px',
                background: '#ffffff',
                borderRadius: 8,
                fontSize: 13,
                color: 'var(--yx-text-secondary)',
                lineHeight: 1.75,
                whiteSpace: 'pre-wrap',
              }}
            >
              {parsedAnswer.think}
            </div>
          ) : (
            <div
              style={{
                marginTop: 8,
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
                fontSize: 12,
                color: 'var(--yx-text-muted)',
              }}
            >
              {parsedAnswer.think.split('\n').find(Boolean) || t('knowledgeSearch.reasoningComplete')}
            </div>
          )}
        </div>
      )}

      {isWiki && <WikiTrace
        steps={wikiTraceSteps}
        running={running}
        startedAt={session.startedAt}
        durationMs={session.elapsedMs ?? session.reasoning?.total_ms}
        source={session.reasoning?.final_source || session.source || (session.wiki ? 'jonex_wiki' : undefined)}
        expanded={reasoningExpanded}
        onToggle={() => onToggleReasoning(session.id)}
        onOpenPath={openWikiPath} />}
      {/* Reasoning chain */}
      {!isWiki && (
        <ThoughtSteps
          steps={session.reasoning?.steps ?? []}
          totalMs={session.reasoning?.total_ms}
          finalSource={session.reasoning?.final_source}
          strategy={session.reasoning?.strategy}
          ioTruncated={session.reasoning?.io_truncated}
          expanded={reasoningExpanded}
          onToggle={() => onToggleReasoning(session.id)}
          renderDetail={(step) => (
            <StepDetail
              step={step}
              t={t}
              onEntityClick={openEntityDrawer}
              onRecallClick={openRagRecallDrawer}
              references={session.references}
              onOpenReference={onOpenReference}
              kbNames={session.reasoning?.kb_names}
            />
          )}
        />
      )}

      {/* Answer */}
      {(responseBody || (!isWiki && running)) && (
        <div className={`${styles.answerBlock} ${isWiki ? wikiStyles.answer : ''}`}>
          {/* 左栏：标题行 + 正文 + 流式 loading（角标激活时与右栏「引用详情」并排） */}
          <div className={styles.answerMain}>
            <div className={isWiki ? wikiStyles.answerHeading : undefined}
              style={isWiki ? undefined : { fontSize: 13, fontWeight: 600, color: '#6366f1',
                marginBottom: 10, display: 'flex', alignItems: 'center', gap: 6 }}>
              <BulbOutlined />
              {t('knowledgeSearch.searchResult')}
              {!isWiki && hasDataSources && (
                <span className={styles.dataBadge} title={t('knowledgeSearch.dataBadgeHint')}>
                  <DatabaseOutlined style={{ fontSize: 10 }} />
                  {t('knowledgeSearch.dataBadge')}
                </span>
              )}
              <span style={isWiki ? undefined : { fontWeight: 400, fontSize: 12, color: 'var(--yx-text-muted)' }}>
                {isWiki ? wikiKbNames : t('knowledgeSearch.knowledgeAnalysis', { domain: domainName })}
              </span>
            </div>
            {isWiki ? <WikiAnswerContent content={responseBody} referenceCount={referenceCount}
              activeIndex={activeCitationIndex} onCitation={setActiveCitationIndex} streaming={running} />
            : <div style={{ fontSize: 15, color: 'var(--yx-text-body)', lineHeight: 1.85 }}>
              <AnswerMarkdown
                content={responseBody || (running ? t('knowledgeSearch.analyzing') : '')}
                referenceCount={referenceCount}
                activeCitationIndex={activeCitationIndex}
                onCitation={setActiveCitationIndex}
                streaming={running}
                components={{
                  h1: ({ children }) => (
                    <h1 style={{ fontSize: 22, lineHeight: 1.45, margin: '14px 0 8px', color: '#0f172a' }}>
                      {children}
                    </h1>
                  ),
                  h2: ({ children }) => (
                    <h2 style={{ fontSize: 19, lineHeight: 1.5, margin: '14px 0 8px', color: '#0f172a' }}>
                      {children}
                    </h2>
                  ),
                  h3: ({ children }) => (
                    <h3 style={{ fontSize: 17, lineHeight: 1.5, margin: '12px 0 6px', color: '#0f172a' }}>
                      {children}
                    </h3>
                  ),
                  p: ({ children }) => <p style={{ margin: '0 0 10px' }}>{children}</p>,
                  ul: ({ children }) => <ul style={{ margin: '0 0 10px', paddingLeft: 20 }}>{children}</ul>,
                  ol: ({ children }) => <ol style={{ margin: '0 0 10px', paddingLeft: 20 }}>{children}</ol>,
                  li: ({ children }) => <li style={{ marginBottom: 4 }}>{children}</li>,
                  strong: ({ children }) => <strong style={{ color: '#0f172a' }}>{children}</strong>,
                }}
              />
            </div>}
            {/* [①②] 数据路径结构化块（NL→SQL 表格 + 引擎标；无字段时组件返回 null ⇒ 零回归） */}
            <DataBlocksView blocks={session.dataBlocks} onPick={onPickCandidate} />
            {running && hasContent && (
              <div style={{ marginTop: 8 }}>
                <Spin size="small" />
              </div>
            )}
          </div>

          {/* 引用详情：抽屉从右侧滑出，不再挤占正文宽度 */}
          <CitationDrawer
            open={activeCitationIndex !== null && Boolean(session.references?.[activeCitationIndex])}
            index={activeCitationIndex ?? 0}
            total={referenceCount}
            reference={
              activeCitationIndex !== null ? session.references?.[activeCitationIndex] ?? null : null
            }
            onPrev={() =>
              setActiveCitationIndex((prev) => (prev === null ? null : (prev - 1 + referenceCount) % referenceCount))
            }
            onNext={() => setActiveCitationIndex((prev) => (prev === null ? null : (prev + 1) % referenceCount))}
            onClose={() => setActiveCitationIndex(null)}
            onOpenReference={onOpenReference}
          />

          {session.status === 'done' && (
            <div className={styles.answerFooter}>
              <FeedbackButtons
                activeVote={sessionVote}
                loading={feedbackLoading}
                onVote={onVote}
                dislikeOpen={dislikeOpen}
                voteReason={voteReason}
                voteComment={voteComment}
                onDislikeOpenChange={onDislikeOpenChange}
                onVoteReasonChange={onVoteReasonChange}
                onVoteCommentChange={onVoteCommentChange}
                onDislikeConfirm={onDislikeConfirm}
                totalTokens={session.totalTokens}
              />
            </div>
          )}
        </div>
      )}

      {/* [jonex] §image-refs P3-2: 答案相关图片条（answer 下方、References 上方） */}
      {imageAssets.length > 0 && (
        <div
          style={{
            background: '#fdfdff',
            border: '1px solid #e8edf5',
            borderRadius: 10,
            padding: '12px 16px',
            marginBottom: 16,
          }}
        >
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              fontSize: 13,
              fontWeight: 600,
              color: '#6366f1',
              marginBottom: 10,
            }}
          >
            <PictureOutlined />
            {t('knowledgeSearch.answerImages', { count: imageAssets.length })}
          </div>
          <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
            {imageAssets.map((a) => (
              <div
                key={`${a.docId}-${a.assetId || a.imageIdx}`}
                style={{ display: 'flex', flexDirection: 'column', gap: 4, alignItems: 'center', maxWidth: 96 }}
              >
                <ImageAssetThumb asset={a} t={t} />
                <span style={{ fontSize: 11, color: 'var(--yx-text-secondary)' }}>{t(a.usage === 'visual_evidence' && a.visualReadId ? 'knowledgeSearch.sourceImageRead' : 'knowledgeSearch.sourceImageIllustration')}</span>
                {a.description && (
                  <div
                    style={{
                      fontSize: 11,
                      color: 'var(--yx-text-secondary)',
                      textAlign: 'center',
                      lineHeight: 1.4,
                      maxWidth: 96,
                      overflow: 'hidden',
                    }}
                  >
                    {a.description.length > 48 ? `${a.description.slice(0, 48)}…` : a.description}
                  </div>
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {isWiki && (session.references?.length ?? 0) > 0 && <WikiSources references={session.references!}
        expanded={refsExpanded} onToggle={() => onToggleRefs(session.id)} onOpen={onOpenReference}
        activeIndex={activeCitationIndex} />}
      {/* References */}
      {!isWiki && (session.references?.length ?? 0) > 0 && (
        <div
          style={{
            background: 'var(--yx-bg-subtle)',
            borderLeft: '3px solid var(--yx-accent)',
            borderRadius: 8,
            padding: '14px 18px',
            marginBottom: 16,
          }}
        >
          <Button
            type="text"
            block
            onClick={() => onToggleRefs(session.id)}
            style={{
              width: '100%',
              padding: 0,
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              justifyContent: 'flex-start',
              fontSize: 12,
              color: 'var(--yx-accent)',
              fontWeight: 600,
              height: 'auto',
              lineHeight: 'inherit',
              border: 'none',
              background: 'transparent',
              cursor: 'pointer',
            }}
          >
            {refsExpanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
            <FileTextOutlined />
            {t('knowledgeSearch.relatedDocs', { count: session.references!.length })}
          </Button>
          {refsExpanded && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 12 }}>
              {session.references!.map((ref: KnowledgeReference, i: number) => {
                const locs = ref.locations || [];
                const tsLoc = locs.find(
                  (l: KnowledgeReferenceLocation) => l.type === 'timestamp' && l.time_start != null,
                );
                const pageLoc = locs.find((l: KnowledgeReferenceLocation) => l.type === 'page' && l.page_no != null);
                // 命中片段正文：与引用详情面板同口径（citationIndex.snippetLocation）
                const snippet = snippetLocation(ref)?.text || '';
                // [jonex] §image-refs P3-2: 本卡片内可直开的图片 location
                // （有 asset_url 才给 location 级打开，无则回落文档级）
                const imageLocs = locs.filter(
                  (l: KnowledgeReferenceLocation) => l.type === 'image' && l.asset_url && (l.asset_id || l.image_idx != null),
                );
                // 命中片段含块级结构（或本身就是 md 文件）才走 MarkdownContent 保留格式，其余纯文本
                const renderAsMarkdown = isMarkdownSnippet(ref.file_name, snippet);
                return (
                  <div
                    key={`${ref.doc_id}-${i}`}
                    style={{ background: '#fff', border: '1px solid #e8edf5', borderRadius: 8, padding: '10px 12px' }}
                  >
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                      {/* [jonex] 引用角标：编号 i+1 与答案内联角标一致
                          （后端 normalize_citations 按 final_references 下标 +1 重排） */}
                      <span
                        style={{
                          display: 'inline-flex',
                          alignItems: 'center',
                          justifyContent: 'center',
                          minWidth: 15,
                          height: 15,
                          padding: '0 3px',
                          borderRadius: 999,
                          background: '#e5e7eb',
                          color: '#6b7280',
                          fontSize: 10,
                          fontWeight: 600,
                          lineHeight: '15px',
                          flexShrink: 0,
                        }}
                      >
                        {i + 1}
                      </span>
                      <span
                        style={{
                          fontSize: 11,
                          color: 'var(--yx-text-secondary)',
                          background: 'var(--yx-bg-muted)',
                          borderRadius: 4,
                          padding: '1px 7px',
                          flexShrink: 0,
                        }}
                      >
                        {getMediaLabel(ref.media_type, t)}
                      </span>
                      <span
                        style={{
                          fontSize: 13,
                          fontWeight: 600,
                          color: 'var(--yx-brand-dark)',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                          maxWidth: 360,
                        }}
                        title={ref.file_name}
                      >
                        {ref.file_name}
                      </span>
                      {(ref.kb_name || ref.kb_id) && (
                        <span style={{ fontSize: 12, color: 'var(--yx-text-secondary)', flexShrink: 0 }}>
                          {t('knowledgeSearch.sourceKb', { name: ref.kb_name || ref.kb_id })}
                        </span>
                      )}
                      {tsLoc && (
                        <span style={{ fontSize: 12, color: '#8b5cf6', flexShrink: 0 }}>
                          {formatTimestamp(tsLoc.time_start)}
                          {tsLoc.time_end != null ? ` - ${formatTimestamp(tsLoc.time_end)}` : ''}
                        </span>
                      )}
                      {pageLoc && (
                        <span style={{ fontSize: 12, color: 'var(--yx-text-secondary)', flexShrink: 0 }}>
                          {t('knowledgeSearch.docPage', { page: (pageLoc.page_no ?? 0) + 1 })}
                        </span>
                      )}
                      <Typography.Link
                        className="yx-table-action"
                        style={{ marginLeft: 'auto', fontSize: 12, flexShrink: 0 }}
                        onClick={() => onOpenReference(ref, preferredLocation(ref))}
                      >
                        {ref.media_type === 'video'
                          ? tsLoc
                            ? t('knowledgeSearch.locatePlay')
                            : t('knowledgeSearch.viewVideo')
                          : ref.media_type === 'audio'
                            ? t('knowledgeSearch.playAudio')
                            : ref.media_type === 'image'
                              ? t('knowledgeSearch.viewImage')
                              : t('knowledgeSearch.viewOriginal')}
                      </Typography.Link>
                    </div>
                    {/* [jonex] §image-refs P3-2: 卡片内图片缩略图（location 级打开原图） */}
                    {imageLocs.length > 0 && (
                      <div style={{ display: 'flex', gap: 8, marginTop: 8, flexWrap: 'wrap' }}>
                        {imageLocs.map((l: KnowledgeReferenceLocation) => (
                          <ImageAssetThumb
                            key={`${ref.kb_id}:${ref.doc_id}:${l.bundle_sha}:${l.asset_id || l.image_idx}`}
                            compact
                            asset={{
                              docId: ref.doc_id,
                              imageIdx: l.image_idx!,
                              assetId: l.asset_id,
                              assetUrl: l.asset_url!,
                              assetExt: l.asset_ext,
                              pageNo: l.page_no,
                              description: (l.text || '').replace(/^图片描述：/, '').trim(),
                            }}
                            t={t}
                          />
                        ))}
                      </div>
                    )}
                    {snippet &&
                      (renderAsMarkdown ? (
                        <div
                          style={{
                            marginTop: 8,
                            background: '#fafcff',
                            borderRadius: 6,
                            padding: '8px 10px',
                            maxHeight: 240,
                            overflow: 'auto',
                          }}
                        >
                          <MarkdownContent content={snippet} />
                        </div>
                      ) : (
                        <div
                          style={{
                            marginTop: 8,
                            fontSize: 13,
                            color: '#475569',
                            lineHeight: 1.7,
                            background: '#fafcff',
                            borderRadius: 6,
                            padding: '8px 10px',
                            maxHeight: 120,
                            overflow: 'auto',
                            whiteSpace: 'pre-wrap',
                          }}
                        >
                          {snippet}
                        </div>
                      ))}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      )}

      {/* [①②] 数据引用（默认收起；位于「引用原文」下方） */}
      {session.dataReferences && session.dataReferences.length > 0 && (
        <div
          style={{
            background: 'var(--yx-bg-subtle)',
            borderLeft: '3px solid #0ea5e9',
            borderRadius: '0 8px 8px 0',
            padding: '14px 18px',
            marginBottom: 16,
          }}
        >
          <button
            onClick={() => setDataRefsExpanded((v) => !v)}
            style={{
              width: '100%',
              padding: 0,
              display: 'flex',
              alignItems: 'center',
              gap: 6,
              justifyContent: 'flex-start',
              fontSize: 12,
              color: '#0284c7',
              fontWeight: 600,
              height: 'auto',
              lineHeight: 'inherit',
              border: 'none',
              background: 'transparent',
              cursor: 'pointer',
            }}
          >
            {dataRefsExpanded ? <CaretDownOutlined /> : <CaretRightOutlined />}
            {t('knowledgeSearch.dataReferences')} ({session.dataReferences.length})
          </button>
          {dataRefsExpanded && (
            <div style={{ marginTop: 12 }}>
              <DataBlocksView
                blocks={session.dataReferences.map((r: DataReference, i: number): DataBlock => ({
                  data_source_id: r.data_source_id ?? `data-ref-${i}`,
                  source_name: r.source_name,
                  engine: 'nl2sql',
                  kind: 'answer',
                  text: '',
                  table: r.table ?? undefined,
                  sql: r.sql ?? undefined,
                  row_count: r.row_count ?? undefined,
                  truncated: r.truncated ?? undefined,
                }))}
              />
            </div>
          )}
        </div>
      )}

      {/* [A] 血缘解释块（数据来源/下游；样式同数据引用；位于其下方；默认收起） */}
      <DataLineageView block={session.dataLineage} />

      {/* 实时数据：问答调用了动作绑定的外部工具（无调用时不渲染） */}
      <ToolResultsView results={session.toolResults} />

      {/* 动作提案卡片：写操作/需确认动作，用户确认后由真实登录身份执行 */}
      {(session.pendingActions || []).map((item, index) => (
        <PendingActionCard
          key={item.pending_id || `pending-${index}-${item.action || ''}`}
          item={item}
          actionResults={session.actionResults}
        />
      ))}

      {/* Searching spinner */}
      {running && !hasContent && !isWiki && (
        <div style={{ textAlign: 'center', padding: '30px 0' }}>
          <Spin size="default" />
          <div style={{ marginTop: 10, color: 'var(--yx-text-muted)', fontSize: 13 }}>{t('knowledgeSearch.searchingKnowledge')}</div>
        </div>
      )}

      <OntologyEntityDrawer
        open={entityDrawerOpen}
        loading={false}
        entity={drawerEntity}
        attributeEntries={entityAttributeEntries}
        onClose={() => setEntityDrawerOpen(false)}
      />

      <RagRecallDrawer
        open={ragRecallOpen}
        loading={chunkLoading}
        item={ragRecallItem}
        rank={ragRecallRank}
        score={ragRecallScore}
        onClose={() => setRagRecallOpen(false)}
      />
    </Card>
  );
}
