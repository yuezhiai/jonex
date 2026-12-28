import React from 'react';
import { Button, Typography } from 'antd';
import type { OntologyInstanceRow } from '@/types/domainKnowledge';
import type { RagRecallItem } from './RagRecallDrawer';
import OntologyToolCallsView, { type OntologyToolCallView } from './OntologyToolCallsView';

// ── Helper: 数值安全格式化 ──
// [jonex] 2026-09-23：**缺失 ≠ 0**。原实现对 null/undefined 走 `Number(v)`，
// 而 `Number(null) === 0` → 渲染成 "0.00"，把「这个字段没有值」显示成「分值是 0」。
// 线上实例：本体候选里**只被向量召回**的实体（融合产物没有 `score` 键）在面板上
// 显示成「score 0.00」，被读成「召回了但打分是 0」。与后端 `_route_trace` 修的是
// 同一类假 0，只是这一头在前端。缺失一律显示「—」。
function fmtScore(v: unknown): string {
  if (v === null || v === undefined) return '—';
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n.toFixed(2) : String(v);
}

// ── 推理状态小标签 ──
function ReasoningChip({
  children,
  tone = 'default',
}: {
  children: React.ReactNode;
  tone?: 'default' | 'primary' | 'success' | 'danger';
}) {
  const tones = {
    default: { bg: 'var(--yx-bg-muted)', color: 'var(--yx-text-secondary)' },
    primary: { bg: '#f5f3ff', color: '#7c3aed' },
    success: { bg: 'var(--yx-success-bg)', color: '#10b981' },
    danger: { bg: '#fef2f2', color: '#ef4444' },
  } as const;
  const t = tones[tone];
  return (
    <span
      style={{
        fontSize: 11,
        background: t.bg,
        color: t.color,
        borderRadius: 4,
        padding: '1px 7px',
        whiteSpace: 'nowrap',
      }}
    >
      {children}
    </span>
  );
}

// ── 推理步骤详情 ──
export default function StepDetail({
  step,
  t,
  onEntityClick,
  onRecallClick,
  references,
  onOpenReference,
  kbNames,
}: {
  step: any;
  t: (key: string, opts?: any) => string;
  onEntityClick?: (hit: OntologyInstanceRow & { score?: number; kb_id?: string }) => void;
  onRecallClick?: (item: RagRecallItem, rank: number, score?: number | null) => void;
  references?: any[];
  onOpenReference?: (ref: any) => void;
  kbNames?: Record<string, string>;
}) {
  const [showAllRecalls, setShowAllRecalls] = React.useState(false);
  if (!step.detail) return null;
  const d = step.detail as Record<string, any>;
  const kbName = (id: unknown) => (id ? kbNames?.[String(id)] || String(id) : '—');

  // [jonex] 方案 C：步骤正文直接落在编号卡里（卡片已自带白底 + 描边），
  // 这里只留上间距。再套一层带边框的盒子会让每一步都像框里再套一个框。
  const wrap = (children: React.ReactNode) => <div style={{ marginTop: 8 }}>{children}</div>;

  switch (step.stage) {
    case 'ontology_match': {
      const hits: any[] = Array.isArray(d.hits) ? d.hits : [];
      if (hits.length === 0) return null;
      return wrap(
        <>
          <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginBottom: 6 }}>
            {t('knowledgeSearch.hitEntities', {
              count: hits.length,
              total: d.total_hits ?? hits.length,
              kbCount: d.kb_count ?? '—',
            })}
          </div>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
            {hits.map((h, idx) => (
              <Button
                key={idx}
                size="small"
                type="default"
                onClick={() => onEntityClick?.(h)}
                style={{
                  display: 'inline-flex',
                  alignItems: 'center',
                  gap: 6,
                  fontSize: 12,
                  background: '#f7f5fe',
                  borderColor: '#ece9fb',
                  borderRadius: 6,
                  padding: '2px 8px',
                  height: 'auto',
                }}
                onMouseEnter={(e) => (e.currentTarget.style.background = '#efeafc')}
                onMouseLeave={(e) => (e.currentTarget.style.background = '#f7f5fe')}
              >
                <span style={{ fontWeight: 600, color: '#4c1d95' }}>{h.name}</span>
                {/* [jonex] 判据分（rerank）：rerank 生效时**决定路由的就是它**，
                    而它在匹配之后才算 → 由后端按**对象身份**回填进这一步的 hits
                    （F1：不能按实体名——同 KB 跨 entity_type 重名是常态，会张冠李戴）。
                    F2 补进来的项带 `_from_gate`（过 gate 后追加，正常渲染即可）。 */}
                {h.rerank_score != null && (
                  <span style={{ fontSize: 11, color: '#7c3aed' }}>
                    {t('knowledgeSearch.matchRerank', { score: fmtScore(h.rerank_score) })}
                  </span>
                )}
                {/* [jonex] 检索分：**两条召回路径各产出一个、且常常只有一个非零**
                    （全文命中 ft_score>0/vscore=0；纯向量命中反之），故哪个有值
                    显示哪个，并标明是全文还是向量——不再凑成无意义的 "score 0.00"。 */}
                {(h.ft_score || h.vscore) && (
                  <span style={{ fontSize: 11, color: '#a78bda' }}>
                    {[
                      h.ft_score
                        ? t('knowledgeSearch.matchFulltext', { score: fmtScore(h.ft_score) })
                        : null,
                      h.vscore
                        ? t('knowledgeSearch.matchVector', { score: fmtScore(h.vscore) })
                        : null,
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                )}
                {h.kb_id && <span style={{ fontSize: 10, color: '#b6bdc7' }}>{kbName(h.kb_id)}</span>}
              </Button>
            ))}
          </div>
        </>,
      );
    }
    case 'route_decision': {
      const route = d.route;
      const routeLabel =
        route === 'ontology'
          ? t('knowledgeSearch.ontologyRoute')
          : route === 'rag'
            ? t('knowledgeSearch.ragRoute')
            : String(route ?? '—');
      // [jonex] C（2026-09-23）：只展示**生效判据**那一套。rerank 生效时
      // vscore/ft_score 的阈值根本不参与判定——照旧展示会让人拿「全文分 14.65 ≫
      // 阈值 1.00」去质问「凭什么还降级」。两者仍在 detail 里（供日志/接口排查），
      // 只是不再当作判据摆在这里。
      // 后端旧版本无 `threshold_source` → 落回旧展示，前向兼容。
      const rerankMode = d.threshold_source === 'rerank';
      return wrap(
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
          <ReasoningChip tone="primary">{t('knowledgeSearch.routeTo', { route: routeLabel })}</ReasoningChip>
          {rerankMode ? (
            <ReasoningChip>
              {t('knowledgeSearch.rerankScore', {
                // fmtScore 现已把缺失渲染成「—」，无需再 ?? 兜底
                score: fmtScore(d.rerank_score),
                threshold: fmtScore(d.rerank_threshold),
              })}
            </ReasoningChip>
          ) : (
            <>
              {d.ft_score != null && (
                <ReasoningChip>
                  {t('knowledgeSearch.ftScore', { score: fmtScore(d.ft_score), threshold: fmtScore(d.ftscore_threshold) })}
                </ReasoningChip>
              )}
              {d.vscore != null && (
                <ReasoningChip>
                  {t('knowledgeSearch.vscore', { score: fmtScore(d.vscore), threshold: fmtScore(d.vscore_threshold) })}
                </ReasoningChip>
              )}
            </>
          )}
        </div>,
      );
    }
    case 'fact_lookup': {
      // [jonex] fact_lookup 有多个发送点：邻域事实检索、stub 事实过滤、
      // 枚举意图处置，以及 P8「inverse 语义翻译」。除邻域检索外，其余几条的
      // detail 里没有 entity / fact_count / kb_id（如 inverse 只有 inverse_map），
      // 无条件 wrap 就会渲染出一个没有内容的描边空盒——看着就是一条空白横条。
      // 本 case 能渲染的只有这三项，全空时直接不渲染。
      const hasFactContent = Boolean(d.entity) || d.fact_count != null || Boolean(d.kb_id);
      if (!hasFactContent) return null;
      return wrap(
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
          {d.entity && <ReasoningChip tone="primary">{t('knowledgeSearch.entity', { name: d.entity })}</ReasoningChip>}
          {d.fact_count != null && (
            <ReasoningChip tone="success">{t('knowledgeSearch.factsCount', { count: d.fact_count })}</ReasoningChip>
          )}
          {d.kb_id && <ReasoningChip>{kbName(d.kb_id)}</ReasoningChip>}
        </div>,
      );
    }
    // [jonex] 2026-09-22：原 case 名属已删除的旧链路 stage（多库生成 + 融合）。
    // 现路径（平台取回答作权）发 'context_retrieve'，detail 字段（kb_ok /
    // kb_failed / recalls）与原 case 兼容，故直接沿用它渲染召回明细 + 抽屉。
    // 注意 context_retrieve 有多个发送点（低质过滤 / 双路配额 / 召回明细 / 空命中），
    // 非召回明细那几条 detail 三项全空 → 下面的 hasContent 守卫返回 null，
    // 与改前落 `default: return null` 一致，不引入回归。
    case 'context_retrieve': {
      const ok: string[] = Array.isArray(d.kb_ok) ? d.kb_ok : [];
      const failed: string[] = Array.isArray(d.kb_failed) ? d.kb_failed : [];
      const recalls: RagRecallItem[] = Array.isArray(d.recalls) ? d.recalls : [];
      // 召回可能有几十条：默认只展示前 5 条，其余按需展开（原型口径）。
      const shownRecalls = showAllRecalls ? recalls : recalls.slice(0, 5);
      const hasContent = ok.length > 0 || failed.length > 0 || recalls.length > 0;
      if (!hasContent) return null;
      return wrap(
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          {ok.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
              <span style={{ fontSize: 11, color: 'var(--yx-text-muted)' }}>{t('knowledgeSearch.hitKbs')}</span>
              {ok.map((k) => (
                <ReasoningChip key={k} tone="success">
                  {kbName(k)}
                </ReasoningChip>
              ))}
            </div>
          )}
          {failed.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }}>
              <span style={{ fontSize: 11, color: 'var(--yx-text-muted)' }}>{t('knowledgeSearch.failedKbs')}</span>
              {failed.map((k) => (
                <ReasoningChip key={k} tone="danger">
                  {kbName(k)}
                </ReasoningChip>
              ))}
            </div>
          )}
          {recalls.length > 0 && (
            <div>
              <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginBottom: 6 }}>{t('knowledgeSearch.recallChunks')}</div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {shownRecalls.map((item, idx) => {
                  const rank = idx + 1;
                  // 每条自带分（后端 recalls[].score，走统一分、缺失退 relevance）。
                  // 旧实现是按位次对齐另一份 prellm 分数数组，后端已不再产出。
                  const score = item.score ?? null;
                  return (
                    <Button
                      key={item.chunk_id || idx}
                      size="small"
                      type="default"
                      onClick={() => onRecallClick?.(item, rank, score ?? null)}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 6,
                        fontSize: 12,
                        background: '#f0f9ff',
                        borderColor: '#bae6fd',
                        borderRadius: 6,
                        padding: '2px 8px',
                        height: 'auto',
                      }}
                      onMouseEnter={(e) => (e.currentTarget.style.background = '#e0f2fe')}
                      onMouseLeave={(e) => (e.currentTarget.style.background = '#f0f9ff')}
                    >
                      <span style={{ fontWeight: 600, color: '#0369a1' }}>
                        {t('knowledgeSearch.chunkTag', { rank: String(rank).padStart(3, '0') })}
                      </span>
                      <span style={{ fontSize: 11, color: '#38bdf8' }}>
                        {score != null ? `${t('knowledgeSearch.relevanceShort')} ${fmtScore(score)}` : ''}
                      </span>
                    </Button>
                  );
                })}
              </div>
              {recalls.length > 5 && (
                <Button
                  type="link"
                  size="small"
                  style={{ padding: 0, height: 'auto', fontSize: 12, marginTop: 4 }}
                  onClick={() => setShowAllRecalls((v) => !v)}
                >
                  {showAllRecalls
                    ? t('knowledgeSearch.ioCollapse')
                    : t('knowledgeSearch.ioViewAll', { total: recalls.length })}
                </Button>
              )}
            </div>
          )}
        </div>,
      );
    }
    case 'openkb_query': {
      const turns: any[] = Array.isArray(d.turns) ? d.turns : [];
      // [jonex] 构建 wiki_path → reference 索引，供路径可点开
      const refByPath: Record<string, any> = {};
      if (references && onOpenReference) {
        for (const r of references) {
          if (r.wiki_path) refByPath[r.wiki_path] = r;
        }
      }
      const renderCall = (c: any, idx: number) => {
        const wikiPath: string = c.args?.path || '';
        const ref = wikiPath ? refByPath[wikiPath] : undefined;
        const canOpen = Boolean(ref && onOpenReference);
        return (
          <div key={idx} style={{ display: 'flex', alignItems: 'baseline', gap: 6, fontSize: 12 }}>
            <ReasoningChip tone="primary">{c.tool}</ReasoningChip>
            {canOpen ? (
              <Typography.Link
                onClick={(e) => {
                  e.preventDefault();
                  onOpenReference!(ref);
                }}
                style={{
                  color: '#4c1d95',
                  cursor: 'pointer',
                  wordBreak: 'break-all' as const,
                  textDecoration: 'underline',
                }}
              >
                {wikiPath}
              </Typography.Link>
            ) : (
              <span style={{ color: '#4c1d95', wordBreak: 'break-all' as const }}>
                {c.args?.path || c.args?.doc_name || c.args?.image_path || '—'}
              </span>
            )}
            {c.output_chars != null && <span style={{ fontSize: 10, color: '#b6bdc7' }}>{c.output_chars} chars</span>}
          </div>
        );
      };
      if (turns.length === 0) {
        // fallback to flat tool_calls for backward compat
        const flat: any[] = Array.isArray(d.tool_calls) ? d.tool_calls : [];
        if (flat.length === 0) return null;
        return wrap(
          <>
            <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginBottom: 6 }}>
              {t('knowledgeSearch.wikiBrowsed', { count: flat.length })}
            </div>
            <div
              style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 240, overflowY: 'auto' as const }}
            >
              {flat.map((c, idx) => renderCall(c, idx))}
            </div>
            {d.tool_calls_truncated && (
              <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginTop: 4 }}>
                {t('knowledgeSearch.wikiTruncated', { shown: flat.length, total: d.tool_calls_total })}
              </div>
            )}
          </>,
        );
      }
      return wrap(
        <>
          <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginBottom: 6 }}>
            {t('knowledgeSearch.wikiTurns', { turns: turns.length, calls: d.tool_calls_total })}
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6, maxHeight: 320, overflowY: 'auto' as const }}>
            {turns.map((turn: any, ti: number) => (
              <div key={ti}>
                <div
                  style={{ display: 'flex', alignItems: 'baseline', gap: 6, marginBottom: turn.calls?.length ? 2 : 0 }}
                >
                  <ReasoningChip tone="primary">
                    {/* [jonex] 后端 turn.index 从 0 开始（len(turns) 递增），
                        展示"第几轮"需 +1；无 index 时用数组位置 ti 兜底同样 +1。
                        注意不能写 turn.index ?? ti + 1——那会在有 index 时显示 0 起始。 */}
                    {t('knowledgeSearch.wikiTurn', { index: (turn.index ?? ti) + 1 })}
                  </ReasoningChip>
                  {turn.llm_ms != null && (
                    <span style={{ fontSize: 10, color: '#b6bdc7' }}>
                      {turn.llm_ms >= 1000 ? `${(turn.llm_ms / 1000).toFixed(1)}s` : `${turn.llm_ms}ms`}
                    </span>
                  )}
                </div>
                {turn.thinking && (
                  <div
                    style={{
                      fontSize: 11,
                      color: 'var(--yx-text-secondary)',
                      marginBottom: turn.calls?.length ? 4 : 0,
                      lineHeight: 1.5,
                    }}
                    title={turn.thinking}
                  >
                    {turn.thinking.length > 120 ? turn.thinking.slice(0, 120) + '…' : turn.thinking}
                  </div>
                )}
                {(turn.calls || []).map((c: any, ci: number) => renderCall(c, ci))}
              </div>
            ))}
          </div>
          {d.tool_calls_truncated && (
            <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginTop: 4 }}>
              {t('knowledgeSearch.wikiTruncated', {
                shown: turns.reduce((s: number, t: any) => s + (t.calls?.length || 0), 0),
                total: d.tool_calls_total,
              })}
            </div>
          )}
        </>,
      );
    }
    case 'jonex_wiki_query': {
      // [jonex] jonex_wiki 引擎专用端点（/search/jonex_wiki）的检索链路：
      // 后端把引擎公开 trace 投影成 calls[]（wiki_search 带检索词 + 候选页、
      // wiki_read 带实读页、query_rewrite/query_constraints 带改写与约束），
      // 与 openkb 的「轮次 + 工具调用」不同——这里是一条平铺的调用序列。
      const calls: any[] = Array.isArray(d.calls) ? d.calls : [];
      if (calls.length === 0) return null;
      // 链路里的页路径若命中某条引用的 wiki_path，就渲染成可点开的链接
      const refByPath: Record<string, any> = {};
      (references || []).forEach((r: any) => {
        if (r?.wiki_path) refByPath[r.wiki_path] = r;
      });
      const labelOf = (tool: string) => {
        if (tool === 'wiki_search') return t('knowledgeSearch.jonexSearch');
        if (tool === 'wiki_read') return t('knowledgeSearch.jonexRead');
        if (tool === 'image_find') return t('knowledgeSearch.wikiImageFind');
        if (tool === 'image_inspect') return t('knowledgeSearch.wikiImageInspect');
        if (tool === 'query_rewrite') return t('knowledgeSearch.jonexRewrite');
        if (tool === 'query_constraints') return t('knowledgeSearch.jonexConstraints');
        if (tool === 'table_material') return t('wikiTableReading.readScope');
        return tool;
      };
      // 引擎公开 span 的耗时（只投 tool/evidence/synthesis，见后端 _jonex_wiki_chain_spans）
      const spans: any[] = Array.isArray(d.spans) ? d.spans : [];
      const toolMs = spans.reduce(
        (sum: number, s: any) => sum + (typeof s?.duration_ms === 'number' ? s.duration_ms : 0),
        0,
      );
      return wrap(
        <>
          <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginBottom: 6 }}>
            {t('knowledgeSearch.jonexChain', {
              count: d.tool_calls_total ?? calls.length,
              citations: d.citation_count ?? 0,
            })}
            {toolMs > 0 ? ' · ' + t('knowledgeSearch.jonexToolMs', { ms: toolMs }) : ''}
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 4, maxHeight: 320, overflowY: 'auto' as const }}>
            {calls.map((c: any, ci: number) => {
              const tool = String(c.tool || '');
              const paths: string[] = Array.isArray(c.paths) ? c.paths : [];
              const shown = paths.slice(0, 3);
              const queryText = c.query || c.from_query || '';
              const showQuery = tool === 'wiki_search' || tool === 'query_rewrite' || tool === 'query_constraints';
              return (
                <div
                  key={ci}
                  style={{ display: 'flex', alignItems: 'baseline', gap: 6, fontSize: 12, flexWrap: 'wrap' }}
                >
                  <ReasoningChip tone="primary">{labelOf(tool)}</ReasoningChip>
                  {showQuery && queryText && (
                    <span style={{ color: '#4c1d95', wordBreak: 'break-all' as const }}>{queryText}</span>
                  )}
                  {shown.length > 0 && (
                    <span style={{ color: 'var(--yx-text-secondary)', wordBreak: 'break-all' as const }}>
                      {shown.map((p: string, pi: number) => {
                        const ref = refByPath[p];
                        return (
                          <span key={p + pi}>
                            {pi > 0 ? '、' : ''}
                            {ref && onOpenReference ? (
                              <Typography.Link
                                onClick={(e) => {
                                  e.preventDefault();
                                  onOpenReference(ref);
                                }}
                                style={{ color: '#4c1d95', cursor: 'pointer' }}
                                title={p}
                              >
                                {p}
                              </Typography.Link>
                            ) : (
                              <span title={p}>{p}</span>
                            )}
                          </span>
                        );
                      })}
                      {paths.length > shown.length ? ' +' + (paths.length - shown.length) : ''}
                    </span>
                  )}
                  {tool === 'table_material' && <span style={{ color: 'var(--yx-text-secondary)' }}>
                    {c.status === 'budget_limited' ? t('wikiTableReading.budgetExceeded') :
                      t(`wikiTableReading.${c.selected_level || 'full_table'}`)}
                  </span>}
                  {c.count != null && (
                    <span style={{ fontSize: 10, color: '#b6bdc7' }}>
                      {t('knowledgeSearch.jonexCandidates', { count: c.count })}
                    </span>
                  )}
                </div>
              );
            })}
          </div>
          {d.tool_calls_truncated && (
            <div style={{ fontSize: 11, color: 'var(--yx-text-muted)', marginTop: 4 }}>
              {t('knowledgeSearch.wikiTruncated', { shown: calls.length, total: d.tool_calls_total })}
            </div>
          )}
        </>,
      );
    }
    case 'ontology_tools': {
      // 本体查询工具化：模型每轮发出的工具调用，单条展开看入参与返回给模型的结果
      const calls: OntologyToolCallView[] = Array.isArray(d.calls) ? d.calls : [];
      if (calls.length === 0) return null;
      return wrap(<OntologyToolCallsView calls={calls} total={d.tool_calls_total} rounds={d.rounds} />);
    }
    default:
      return null;
  }
}
