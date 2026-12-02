/**
 * [jonex] Wiki 阅读界面（kb_type=jonex_wiki 的编译结果 Tab）。
 *
 * 数据来源三条（都与检索链路解耦）：
 * - GET  /knowledge-base/wiki/outline        目录 + 页面清单
 * - POST /knowledge-base/wiki/outline/draft  AI 起草目录
 * - GET  /knowledge-base/parse-results/wiki-page  单页正文 + 页面级 References
 *
 * 展示模型（用户确认口径）：
 *   首页（主题卡片） → 主题页（有序目录，像课本） → 条目页（维基式文章 +
 *   蓝字 wikilink + 底部 References 溯源到源文档）
 * 不做红链：无法解析的链接降级为纯文本。目录只影响阅读体验，不参与检索。
 */
import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Breadcrumb, Button, Result, Space, Spin, Tooltip, message } from 'antd';
import {
  ArrowLeftOutlined,
  ArrowRightOutlined,
  HomeOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import { useKbPermission } from '@/hooks/useKbPermission';
import { findWikiScrollPane, splitWikiSection } from '@/components/wikiSection';
import type { WikiBacklinkResult, WikiOutlineNode, WikiOutlineView, WikiPageContent } from '@/types/domainKnowledge';
import {
  draftWikiOutline,
  getWikiBacklinks,
  getWikiOutline,
  getWikiReaderPage,
  searchWikiArticleBodies,
} from '@/api/wikiReader';
import WikiOutlineRail from './WikiOutlineRail';
import WikiHomeView from './WikiHomeView';
import WikiTopicView from './WikiTopicView';
import WikiArticleView from './WikiArticleView';
import WikiImageBrowser from './WikiImageBrowser';
import { projectArticleReading } from './wikiReadingProjection';

type WikiView = { kind: 'home' } | { kind: 'topic'; nodeId: string } | { kind: 'article'; path: string; section?: string };

interface WikiReaderShellProps {
  kbId: string;
  /**
   * 文档级阅读视图（文档详情页的「Wiki 界面」）：页面清单与目录都限定在该文档内。
   * 目录本身是**知识库级**的（LLM 起草、落库、带版本），这里只做过滤投影：
   * 文档级阅读视图仅展示目录。
   */
  documentId?: string;
  /** 知识库资产页由外层统一滚动；目录仍独立滚动。 */
  scrollHeight?: number;
}

/** 目录中的页面位置（面包屑 / 「所在章节」用）。 */
interface PageLocation {
  topicId: string;
  topicTitle: string;
  trail: string[];
}

export default function WikiReaderShell({ kbId, documentId = '', scrollHeight }: WikiReaderShellProps) {
  const { t } = useTranslation();
  const { canWrite: kbCanWrite } = useKbPermission(kbId);
  // 文档级：目录是知识库级的，此处只读（要改目录请去知识库级的「Wiki 界面」）
  const readOnly = !!documentId;
  const canWrite = kbCanWrite && !readOnly;

  const [data, setData] = useState<WikiOutlineView | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [busy, setBusy] = useState(false);
  const loadSequence = useRef(0);
  const currentScope = useRef(`${kbId}:${documentId}`);
  currentScope.current = `${kbId}:${documentId}`;
  const [query, setQuery] = useState('');
  const [bodySearch, setBodySearch] = useState<{ query: string; paths: string[]; cursor: string | null; hasMore: boolean } | null>(null);
  const [bodySearchLoading, setBodySearchLoading] = useState(false);
  const [bodySearchError, setBodySearchError] = useState('');
  const bodySearchSequence = useRef(0);

  // 导航（带前进/后退栈；Wiki 是三段式阅读，读者会频繁来回跳）
  const [history, setHistory] = useState<WikiView[]>([{ kind: 'home' }]);
  const [cursor, setCursor] = useState(0);
  const view = history[cursor];

  const [page, setPage] = useState<WikiPageContent | null>(null);
  const activePage = view.kind === 'article' && page &&
    (page.path === view.path || page.enginePath === view.path) ? page : null;
  const [pageLoading, setPageLoading] = useState(false);
  const [pageError, setPageError] = useState('');
  // 链入本页（反向链接）：条目页列表 + ego 图共用一次请求
  const [backlinks, setBacklinks] = useState<WikiBacklinkResult | null>(null);
  const [backlinksLoading, setBacklinksLoading] = useState(false);
  const mainRef = useRef<HTMLDivElement | null>(null);
  const scrollPositions = useRef(new WeakMap<WikiView, number>());

  const loadView = useCallback(
    async (silent = false) => {
      if (!kbId) return;
      const request = ++loadSequence.current;
      const scope = `${kbId}:${documentId}`;
      if (!silent) setLoading(true);
      try {
        const res = await getWikiOutline(kbId, documentId || undefined);
        if (request !== loadSequence.current || scope !== currentScope.current) return;
        setData(res);
        setLoadError('');
      } catch (err) {
        if (request === loadSequence.current && scope === currentScope.current) setLoadError((err as Error)?.message || t('common.loadFailed'));
      } finally {
        if (!silent && request === loadSequence.current && scope === currentScope.current) setLoading(false);
      }
    },
    [kbId, documentId, t],
  );

  useEffect(() => {
    void loadView();
    return () => { ++loadSequence.current; };
  }, [loadView]);

  useEffect(() => {
    setData(null);
    setHistory([{ kind: 'home' }]);
    setCursor(0);
    setPage(null);
    setBacklinks(null);
  }, [kbId, documentId]);

  const allPages = useMemo(() => data?.pages || [], [data]);
  const { pages, outline } = useMemo(
    () => projectArticleReading(allPages, data?.outline || null, t('wikiTableReading.articleGroup')),
    [allPages, data?.outline, t],
  );
  // Explicit article links can still open their registered sources and tables.
  const pagesByPath = useMemo(() => new Map(allPages.map((p) => [p.path, p])), [allPages]);
  const articleSequence = useMemo(() => {
    const ordered = new Set<string>();
    const walk = (nodes: WikiOutlineNode[]) => {
      for (const node of [...nodes].sort((a, b) => a.order - b.order)) {
        for (const entry of [...(node.entries || [])].sort((a, b) => a.order - b.order)) ordered.add(entry.path);
        walk(node.children || []);
      }
    };
    walk(outline?.topics || []);
    for (const entry of pages) ordered.add(entry.path);
    return Array.from(ordered).map(path => pagesByPath.get(path)).filter(entry => entry?.type === 'article');
  }, [outline, pages, pagesByPath]);
  const articleIndex = view.kind === 'article' ? articleSequence.findIndex(entry => entry?.path === view.path) : -1;

  useEffect(() => {
    const token = ++bodySearchSequence.current;
    const keyword = query.trim();
    setBodySearch(null);
    setBodySearchError('');
    setBodySearchLoading(false);
    if (!keyword || !kbId || !data) return;
    const timer = window.setTimeout(async () => {
      setBodySearchLoading(true);
      try {
        const result = await searchWikiArticleBodies(kbId, {
          query: keyword,
          ...(data.bundleSha ? { revision: data.bundleSha } : {}),
          ...(documentId ? { document_id: documentId } : {}),
        });
        if (token !== bodySearchSequence.current) return;
        if (data.bundleSha && result.revision !== data.bundleSha) throw new Error('revision changed');
        setBodySearch({ query: keyword, paths: result.items.map((item) => item.path),
          cursor: result.cursor, hasMore: result.has_more });
      } catch (error) {
        if (token === bodySearchSequence.current) setBodySearchError(String(error));
      } finally {
        if (token === bodySearchSequence.current) setBodySearchLoading(false);
      }
    }, 350);
    return () => { window.clearTimeout(timer); ++bodySearchSequence.current; };
  }, [kbId, documentId, data, query]);

  const searchMoreArticles = useCallback(async () => {
    if (!bodySearch?.cursor || bodySearch.query !== query.trim() || !data || bodySearchLoading) return;
    const token = ++bodySearchSequence.current;
    setBodySearchLoading(true);
    setBodySearchError('');
    try {
      const result = await searchWikiArticleBodies(kbId, {
        query: bodySearch.query, cursor: bodySearch.cursor,
        ...(data.bundleSha ? { revision: data.bundleSha } : {}),
        ...(documentId ? { document_id: documentId } : {}),
      });
      if (token !== bodySearchSequence.current) return;
      if (data.bundleSha && result.revision !== data.bundleSha) throw new Error('revision changed');
      setBodySearch((previous) => previous && previous.query === bodySearch.query
        ? { query: previous.query, paths: [...new Set([...previous.paths, ...result.items.map((item) => item.path)])],
          cursor: result.cursor, hasMore: result.has_more } : previous);
    } catch (error) {
      if (token === bodySearchSequence.current) setBodySearchError(String(error));
    } finally {
      if (token === bodySearchSequence.current) setBodySearchLoading(false);
    }
  }, [bodySearch, bodySearchLoading, data, documentId, kbId, query]);

  // 目录 → 页面位置索引（主题 / 小节链路）
  const pageLocations = useMemo(() => {
    const map = new Map<string, PageLocation>();
    const walk = (node: WikiOutlineNode, topicId: string, topicTitle: string, trail: string[]) => {
      const nextTrail = node.kind === 'topic' || node.kind === 'unclassified' ? trail : [...trail, node.title];
      for (const entry of node.entries || []) {
        if (!map.has(entry.path)) {
          map.set(entry.path, { topicId, topicTitle, trail: nextTrail });
        }
      }
      for (const child of node.children || []) walk(child, topicId, topicTitle, nextTrail);
    };
    for (const topic of outline?.topics || []) {
      walk(
        topic,
        topic.id,
        topic.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : topic.title,
        [],
      );
    }
    return map;
  }, [outline, t]);

  const topicById = useMemo(() => {
    const map = new Map<string, WikiOutlineNode>();
    const walk = (node: WikiOutlineNode) => {
      map.set(node.id, node);
      for (const child of node.children || []) walk(child);
    };
    for (const topic of outline?.topics || []) walk(topic);
    return map;
  }, [outline]);

  const searchResults = useMemo(() => {
    const keyword = query.trim().toLowerCase();
    if (!keyword) return [];
    const bodyPaths = new Set(bodySearch?.query.toLowerCase() === keyword ? bodySearch.paths : []);
    return pages.filter((p) => {
      const haystack = [p.title, p.description, p.category, ...(p.aliases || []), ...(p.tags || [])]
        .join(' ')
        .toLowerCase();
      return haystack.includes(keyword) || bodyPaths.has(p.path);
    });
  }, [pages, query, bodySearch]);

  // ── 导航 ──
  const rememberScroll = useCallback(() => {
    if (view.kind === 'article') scrollPositions.current.set(view, findWikiScrollPane(mainRef.current)?.scrollTop ?? 0);
  }, [view]);

  const navigate = useCallback(
    (next: WikiView) => {
      rememberScroll();
      setHistory((prev) => [...prev.slice(0, cursor + 1), next]);
      setCursor((prev) => prev + 1);
    },
    [cursor, rememberScroll],
  );

  const openPage = useCallback(
    (destination: string) => {
      const { path, section } = splitWikiSection(destination);
      if (!path) return;
      // 重复点击当前页不产生历史栈噪音（后退键语义保持「回到上一处」）
      if (view.kind === 'article' && view.path === path) return;
      navigate({ kind: 'article', path, section });
    },
    [navigate, view],
  );

  // 条目页正文加载
  useEffect(() => {
    if (view.kind !== 'article') {
      setPage(null);
      setPageError('');
      return;
    }
    let alive = true;
    setPage(null);
    setPageLoading(true);
    setPageError('');
    getWikiReaderPage(kbId, view.path)
      .then(async (res) => {
        if (!alive) return;
        if (data?.bundleSha && res.bundleSha && data.bundleSha !== res.bundleSha) {
          const refreshed = await getWikiOutline(kbId, documentId || undefined);
          if (!alive) return;
          if (refreshed.bundleSha !== res.bundleSha) {
            throw new Error(t('wikiTableReading.versionChanged'));
          }
          setData(refreshed);
        }
        if (alive) setPage(res);
      })
      .catch((err) => {
        if (alive) setPageError((err as Error)?.message || t('common.loadFailed'));
      })
      .finally(() => {
        if (alive) setPageLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [view, kbId, documentId, data?.bundleSha, t]);

  // 链入本页（反向链接）：与正文并行取一次，条目页的列表与 ego 图共用
  useEffect(() => {
    if (view.kind !== 'article') {
      setBacklinks(null);
      return;
    }
    let alive = true;
    setBacklinks(null);
    setBacklinksLoading(true);
    getWikiBacklinks(kbId, view.path, documentId || undefined)
      .then((res) => {
        if (alive) setBacklinks(res);
      })
      .catch(() => {
        if (alive) setBacklinks(null);
      })
      .finally(() => {
        if (alive) setBacklinksLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [view, kbId, documentId]);

  // 视图切换回到顶部（长文章 + 左侧目录，不回到顶部会「跳在原地」）
  useEffect(() => {
    const main = mainRef.current;
    if (scrollHeight && main) {
      const host = main.closest<HTMLElement>('[data-wiki-scroll]');
      if (host && host.scrollTop > 0) {
        const top = main.getBoundingClientRect().top - host.getBoundingClientRect().top + host.scrollTop - 46;
        host.scrollTo({ top });
      }
    } else {
      main?.scrollTo?.({ top: 0 });
      window.scrollTo({ top: 0, behavior: 'auto' });
    }
  }, [view]);

  useLayoutEffect(() => {
    if (pageLoading || !activePage) return;
    const pane = findWikiScrollPane(mainRef.current);
    const top = scrollPositions.current.get(view);
    if (pane && top !== undefined) pane.scrollTop = top;
  }, [activePage, pageLoading, view]);

  // 首次生成目录
  const handleDraft = useCallback(async () => {
    setBusy(true);
    try {
      const res = await draftWikiOutline(kbId, {
        unclassifiedTitle: t('domainKnowledge.wikiReader.unclassified'),
      });
      setData(res);
      message.success(t('domainKnowledge.wikiReader.draftDone'));
    } catch (err) {
      message.error((err as Error)?.message || t('common.operationFailed'));
    } finally {
      setBusy(false);
    }
  }, [kbId, t]);

  // ── 面包屑 ──
  const breadcrumbItems = useMemo(() => {
    const items: { title: React.ReactNode }[] = [
      {
        title: (
          <a onClick={() => navigate({ kind: 'home' })}>
            <HomeOutlined /> {t('domainKnowledge.wikiReader.home')}
          </a>
        ),
      },
    ];
    if (view.kind === 'topic') {
      const node = topicById.get(view.nodeId);
      if (node)
        items.push({ title: node.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : node.title });
    }
    if (view.kind === 'article') {
      const location = pageLocations.get(view.path);
      if (location) {
        items.push({
          title: <a onClick={() => navigate({ kind: 'topic', nodeId: location.topicId })}>{location.topicTitle}</a>,
        });
        if (location.trail.length > 0) items.push({ title: location.trail.join(' / ') });
      }
      items.push({ title: page?.title || pagesByPath.get(view.path)?.title || view.path });
    }
    return items;
  }, [view, topicById, pageLocations, page, pagesByPath, navigate, t]);

  const railMeta = useMemo(() => {
    if (!data) return '';
    const parts = [t('domainKnowledge.wikiReader.pageCount', { count: pages.length })];
    if (data.outlineVersion > 0) {
      parts.push(t('domainKnowledge.wikiReader.outlineVersion', { version: data.outlineVersion }));
    }
    if (data.generatedAt) {
      parts.push(new Date(data.generatedAt).toLocaleDateString());
    }
    // 过期提示在栏底也留一句：读者可能停在条目页，看不到首页的横幅
    if (data.stale) parts.push(t('domainKnowledge.wikiReader.staleShort'));
    parts.push(t('domainKnowledge.wikiReader.outlineOnlyHint'));
    return parts.join(' · ');
  }, [data, pages.length, t]);

  if (loading) {
    return (
      <div style={{ padding: 48, textAlign: 'center' }}>
        <Spin />
      </div>
    );
  }

  if (loadError) {
    return (
      <Result
        status="warning"
        title={t('common.loadFailed')}
        subTitle={loadError}
        extra={
          <Button icon={<ReloadOutlined />} onClick={() => loadView()}>
            {t('common.retry')}
          </Button>
        }
      />
    );
  }

  return (
    // 知识库资产页统一由面板滚动，目录吸顶且独立滚动；文档页保持内部滚动。
    <div style={{ display: 'flex', alignItems: 'stretch', height: scrollHeight ? 'auto' : '100%', minHeight: scrollHeight || 0 }}>
      <div style={{ width: 268, flexShrink: 0, ...(scrollHeight ? { position: 'sticky', top: 46, height: scrollHeight, alignSelf: 'flex-start' } : { height: '100%' }) }}>
        <WikiOutlineRail
        pages={pages}
        outline={outline}
        activePath={view.kind === 'article' ? view.path : ''}
        activeTopicId={view.kind === 'topic' ? view.nodeId : ''}
        onOpenHome={() => navigate({ kind: 'home' })}
        onOpenTopic={(nodeId) => (nodeId === 'home' ? navigate({ kind: 'home' }) : navigate({ kind: 'topic', nodeId }))}
        onOpenPage={openPage}
        query={query}
        onQueryChange={setQuery}
        searchResults={searchResults}
        bodySearchLoading={bodySearchLoading}
        bodySearchHasMore={bodySearch?.query === query.trim() && bodySearch.hasMore || false}
        bodySearchError={bodySearchError}
        onSearchMore={() => { void searchMoreArticles(); }}
        metaText={railMeta}
        />
      </div>

      <div
        ref={mainRef}
        style={{
          flex: 1,
          minWidth: 0,
          height: scrollHeight ? 'auto' : '100%',
          boxSizing: 'border-box',
          overflowY: scrollHeight ? 'visible' : 'auto',
          padding: '12px 20px 32px',
        }}
      >
        {/* 工具条：面包屑 + 前进/后退 */}
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 12,
            marginBottom: 14,
            flexWrap: 'wrap',
          }}
        >
          <WikiImageBrowser key={`${kbId}:${documentId}`} kbId={kbId} documentId={documentId} />
          <Space size={4}>
            <Tooltip title={t('domainKnowledge.wikiReader.back')}>
              <Button
                size="small"
                type="text"
                icon={<ArrowLeftOutlined />}
                disabled={cursor === 0}
                onClick={() => { rememberScroll(); setCursor((prev) => Math.max(0, prev - 1)); }}
              />
            </Tooltip>
            <Tooltip title={t('domainKnowledge.wikiReader.forward')}>
              <Button
                size="small"
                type="text"
                icon={<ArrowRightOutlined />}
                disabled={cursor >= history.length - 1}
                onClick={() => { rememberScroll(); setCursor((prev) => Math.min(history.length - 1, prev + 1)); }}
              />
            </Tooltip>
          </Space>
          <Breadcrumb items={breadcrumbItems} style={{ flex: 1, fontSize: 13 }} />
          {/* 文档级：目录是知识库级的投影，这里只读 */}
          {readOnly && (
            <span style={{ fontSize: 12, color: 'var(--yx-text-muted)' }}>
              {t('domainKnowledge.wikiReader.docScopedHint')}
            </span>
          )}
        </div>

        {busy && (
          <div style={{ fontSize: 12, color: 'var(--yx-accent)', marginBottom: 10 }}>
            <Spin size="small" /> {t('domainKnowledge.wikiReader.llmBusy')}
          </div>
        )}

        {/* 主内容区 */}
        {view.kind === 'home' && !documentId && canWrite && data?.compileUsage && (() => {
          const usage = data.compileUsage;
          const input = (value: number) => value.toLocaleString();
          return (
            <details style={{ padding: '8px 16px' }}>
              <summary>
                {t('domainKnowledge.wikiReader.compileUsage', {
                  understanding: input(usage.understanding_input),
                  writing: input(usage.writing_input),
                  recovered: usage.recovered.length,
                })}
              </summary>
              <p>{t('domainKnowledge.wikiReader.compileUsageLimits', {
                main: input(usage.batch_input_limit),
                final: input(usage.batch_final_input_limit),
                unknown: usage.understanding_unknown_requests,
              })}</p>
              <ul>
                {usage.batches.map((batch) => (
                  <li key={batch.name}>{batch.name}{' · '}
                    {t('domainKnowledge.wikiReader.compileUsageBatch', {
                      main: input(batch.input), estimated: input(batch.estimated_input),
                      final: input(batch.final_input), estimatedFinal: input(batch.estimated_final_input),
                    })}
                  </li>
                ))}
                {usage.recovered.map((batch) => (
                  <li key={batch.batch}>{batch.batch}{' · '}{batch.mode}{' · '}{batch.reason}</li>
                ))}
              </ul>
            </details>
          );
        })()}
        {view.kind === 'home' && pages.length === 0 && (
          <Result status="info" title={t('wikiTableReading.noArticles')} />
        )}
        {view.kind === 'home' && pages.length > 0 && (
          <WikiHomeView
            pages={pages}
            outline={outline}
            stale={data?.stale === true}
            canWrite={canWrite}
            busy={busy}
            generatedAt={data?.generatedAt || null}
            onOpenTopic={(nodeId) => navigate({ kind: 'topic', nodeId })}
            onOpenPage={openPage}
            onDraft={handleDraft}
          />
        )}

        {view.kind === 'topic' &&
          (() => {
            const node = topicById.get(view.nodeId);
            if (!node) {
              return (
                <Result
                  status="info"
                  title={t('domainKnowledge.wikiReader.topicMissing')}
                  extra={
                    <Button onClick={() => navigate({ kind: 'home' })}>{t('domainKnowledge.wikiReader.home')}</Button>
                  }
                />
              );
            }
            return (
              <WikiTopicView
                node={node}
                pagesByPath={pagesByPath}
                onOpenPage={openPage}
              />
            );
          })()}

        {view.kind === 'article' && (
          <Spin spinning={pageLoading}>
            {pageError ? (
              <Result
                status="warning"
                title={t('common.loadFailed')}
                subTitle={pageError}
                extra={
                  <Button icon={<ReloadOutlined />} onClick={() => openPage(view.path)}>
                    {t('common.retry')}
                  </Button>
                }
              />
            ) : activePage ? (
              <WikiArticleView
                key={view.path}
                kbId={kbId}
                page={activePage}
                initialSection={scrollPositions.current.has(view) ? undefined : view.section}
                previous={articleIndex > 0 ? articleSequence[articleIndex - 1] : undefined}
                next={articleIndex >= 0 ? articleSequence[articleIndex + 1] : undefined}
                pages={pages}
                pagesByPath={pagesByPath}
                location={(() => {
                  const location = pageLocations.get(view.path);
                  return location
                    ? {
                        topicId: location.topicId,
                        topicTitle: location.topicTitle,
                        trailText: [location.topicTitle, ...location.trail].join(' / '),
                      }
                    : undefined;
                })()}
                backlinks={backlinks}
                backlinksLoading={backlinksLoading}
                onOpenPage={openPage}
                onOpenTopic={(nodeId) => navigate({ kind: 'topic', nodeId })}
              />
            ) : null}
          </Spin>
        )}
      </div>

    </div>
  );
}
