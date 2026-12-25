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
import React, { useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Result, Select, Space, Spin, Tag, Tooltip, message } from 'antd';
import { UNSAFE_DataRouterContext } from 'react-router-dom';
import {
  ArrowLeftOutlined,
  ArrowRightOutlined,
  EditOutlined,
  HomeOutlined,
  ReloadOutlined,
} from '@ant-design/icons';
import { getLlmWikiSchema } from '@/api/llmWikiSchema';
import { useKbPermission } from '@/hooks/useKbPermission';
import { findWikiScrollPane, splitWikiSection } from '@/components/wikiSection';
import type { WikiBacklinkResult, WikiOutline, WikiOutlineNode, WikiOutlineView, WikiPageContent } from '@/types/domainKnowledge';
import {
  getWikiBacklinks,
  getWikiOutline,
  getWikiReaderPage,
  invalidateWikiOutline,
  peekWikiOutline,
  searchWikiArticleBodies,
} from '@/api/wikiReader';
import WikiOutlineRail from './WikiOutlineRail';
import WikiHomeView from './WikiHomeView';
import WikiTopicView from './WikiTopicView';
import WikiArticleView from './WikiArticleView';
import WikiImageBrowser from './WikiImageBrowser';
import WikiCompileHistory from './WikiCompileHistory';
import { alternateReading, hasCustomComposition, projectArticleReading } from './wikiReadingProjection';
import { presentReadingOutline } from './readerPresentation';
import WikiConflictReview from './WikiConflictReview';
import WikiArticleEditor, { type WikiArticleEdit } from './WikiArticleEditor';
import WikiOutlineEditor from './WikiOutlineEditor';
import useWikiEditing, { WikiRouteBlocker, type WikiNavigationGuard } from './useWikiEditing';
import './wikiEditing.scss';
import './wikiReading.scss';

const RAIL_COLLAPSED_KEY = 'jonex_wiki_reader_rail_collapsed';

function initialRailCollapsed(): boolean {
  try {
    return window.localStorage.getItem(RAIL_COLLAPSED_KEY) === '1';
  } catch {
    return false;
  }
}

/** 页面级滚动时真正的滚动容器（外层 .yx-content）；不在页面模式时回退找到的滚动容器。 */
function resolveScrollPane(node: HTMLElement | null): HTMLElement | null {
  if (!node) return null;
  const content = node.closest<HTMLElement>('.yx-content');
  if (content) return content;
  const found = findWikiScrollPane(node);
  return found && found !== document.scrollingElement ? found as HTMLElement : null;
}

type WikiView = { kind: 'home' } | { kind: 'topic'; nodeId: string }
  | { kind: 'article'; path: string; section?: string; excerpt?: string };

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
  /** 页面级滚动模式：页头/tab/工具栏随页面滚走，出现 44px 吸顶细条与回到顶部悬浮按钮。 */
  pageScroll?: boolean;
  registerNavigationGuard?: (guard: WikiNavigationGuard | null) => void;
}

/** 目录中的页面位置（面包屑 / 「所在章节」用）。 */
interface PageLocation {
  topicId: string;
  topicTitle: string;
  trail: string[];
}

export default function WikiReaderShell({ kbId, documentId = '', scrollHeight, pageScroll = false, registerNavigationGuard }: WikiReaderShellProps) {
  const { t } = useTranslation();
  const dataRouter = useContext(UNSAFE_DataRouterContext);
  const { canWrite: kbCanWrite } = useKbPermission(kbId);
  // 文档级：目录是知识库级的，此处只读（要改目录请去知识库级的「Wiki 界面」）
  const readOnly = !!documentId;
  const canWrite = kbCanWrite && !readOnly;

  const [data, setData] = useState<WikiOutlineView | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState('');
  const [revision, setRevision] = useState<string>();
  const [pageRequest, setPageRequest] = useState(0);
  const loadSequence = useRef(0);
  const currentScope = useRef(`${kbId}:${documentId}`);
  currentScope.current = `${kbId}:${documentId}`;
  // effect 内记录「已执行过重置」的 scope，用于跳过首次挂载的无效重置
  const resetScope = useRef(`${kbId}:${documentId}`);
  const [query, setQuery] = useState('');
  const [bodySearch, setBodySearch] = useState<{ query: string; paths: string[]; cursor: string | null; hasMore: boolean } | null>(null);
  const [bodySearchLoading, setBodySearchLoading] = useState(false);
  const [bodySearchError, setBodySearchError] = useState('');
  const bodySearchSequence = useRef(0);

  // 导航（带前进/后退栈；Wiki 是三段式阅读，读者会频繁来回跳）
  const [dimension, setDimension] = useState<'mine' | 'topic' | 'source'>('topic');
  const dimensionPicked = useRef(false);
  const [railCollapsed, setRailCollapsed] = useState<boolean>(initialRailCollapsed);
  const [showSlimBar, setShowSlimBar] = useState(false);
  const [history, setHistory] = useState<WikiView[]>([{ kind: 'home' }]);
  const [cursor, setCursor] = useState(0);
  const view = history[cursor];

  const [page, setPage] = useState<WikiPageContent | null>(null);
  const [receipt, setReceipt] = useState<{
    scope: string; sha: string; base?: string | null; draft?: WikiArticleEdit; tree?: WikiOutline;
  }>();
  const released = receipt && receipt.scope === currentScope.current && !revision &&
    (data?.bundleSha === receipt.base || data?.bundleSha === receipt.sha) ? receipt : undefined;
  const readSha = released?.sha || data?.bundleSha;
  const pendingTree = released && released.sha !== data?.bundleSha ? released.tree : undefined;
  const visibleSha = pendingTree ? readSha : data?.bundleSha;
  const activePage = view.kind === 'article' && page &&
    (!visibleSha || page.bundleSha === visibleSha) && (page.path === view.path || page.enginePath === view.path) ? page : null;
  const [pageLoading, setPageLoading] = useState(false);
  const [pageError, setPageError] = useState('');
  // 链入本页（反向链接）：条目页列表 + ego 图共用一次请求
  const [backlinks, setBacklinks] = useState<WikiBacklinkResult | null>(null);
  const [backlinksLoading, setBacklinksLoading] = useState(false);
  const mainRef = useRef<HTMLDivElement | null>(null);
  const toolbarRef = useRef<HTMLDivElement | null>(null);
  const scrollPositions = useRef(new WeakMap<WikiView, number>());

  const loadView = useCallback(
    async (silent = false, force = false) => {
      if (!kbId) return;
      const request = ++loadSequence.current;
      const scope = `${kbId}:${documentId}`;
      // [perf] 重新挂载（切 tab / 切回资产页）先同步命中 outline 缓存，不再每次转圈重拉。
      const cached = force ? null : peekWikiOutline(kbId, documentId || undefined, revision || undefined);
      if (cached && (!revision || cached.bundleSha === revision)) {
        setData(cached);
        setLoadError('');
        setLoading(false);
        return;
      }
      if (!silent) setLoading(true);
      try {
        const res = await getWikiOutline(kbId, documentId || undefined, revision || undefined, { force });
        if (revision && res.bundleSha !== revision) throw new Error(t('wikiTableReading.versionChanged'));
        if (request !== loadSequence.current || scope !== currentScope.current) return;
        setData(res);
        setLoadError('');
      } catch (err) {
        if (request === loadSequence.current && scope === currentScope.current) setLoadError((err as Error)?.message || t('common.loadFailed'));
      } finally {
        if (!silent && request === loadSequence.current && scope === currentScope.current) setLoading(false);
      }
    },
    [kbId, documentId, revision, t],
  );

  // 重置与加载必须在同一个 effect 内按「先重置、后加载」的顺序执行：
  // 拆成两个 effect 时，后声明的重置 effect 会把 loadView 同步命中 outline 缓存
  // 写入的 data 覆盖回 null；缓存分支又提前 return 不发请求，页面会停在空态
  // （「当前版本还没有综合文章」），只有刷新清空内存缓存后才恢复。
  useEffect(() => {
    const scope = `${kbId}:${documentId}`;
    let skipLoad = false;
    if (resetScope.current !== scope) {
      resetScope.current = scope;
      setDimension('topic');
      dimensionPicked.current = false;
      setData(null);
      setRevision(undefined);
      setHistory([{ kind: 'home' }]);
      setCursor(0);
      setPage(null);
      setBacklinks(null);
      // revision 被清空会让 loadView 重建并再次触发本 effect，这里先不拿旧 revision 抢跑。
      skipLoad = revision !== undefined;
    }
    // 首次挂载不需要重置：各状态初值已与重置目标一致。
    if (!skipLoad) void loadView();
    return () => { ++loadSequence.current; };
  }, [kbId, documentId, revision, loadView]);

  // 默认按主题；只有用户在「内容编排」里保存过自定义设置时才默认回到「我的目录」。
  useEffect(() => {
    if (!kbId) return;
    let alive = true;
    getLlmWikiSchema(kbId).then((schema) => {
      if (!alive || dimensionPicked.current) return;
      setDimension(hasCustomComposition(schema.composition) ? 'mine' : 'topic');
    }).catch(() => {
      // Schema 不可用时维持默认「按主题」。
    });
    return () => { alive = false; };
  }, [kbId]);

  useEffect(() => {
    try {
      window.localStorage.setItem(RAIL_COLLAPSED_KEY, railCollapsed ? '1' : '0');
    } catch {
      // localStorage 不可用时仅本次会话生效。
    }
  }, [railCollapsed]);

  const publishedPages = useMemo(() => data?.pages || [], [data]);
  const publishedReading = useMemo(
    () => projectArticleReading(publishedPages, data?.outline || null, t('wikiTableReading.articleGroup'), true),
    [publishedPages, data?.outline, t],
  );
  const editablePath = view.kind === 'article' && publishedPages.some((item) => item.path === view.path && item.type === 'article')
    ? view.path : undefined;
  const editing = useWikiEditing({
    kbId, enabled: canWrite && !revision, revision: data?.bundleSha, articlePath: editablePath,
    outline: publishedReading.outline, pages: publishedReading.pages, onPublished: (sha, draft, tree) => {
      invalidateWikiOutline(kbId);
      if (sha !== data?.bundleSha) {
        ++loadSequence.current;
        setPage(null);
        setPageError('');
        setReceipt({ scope: currentScope.current, sha, draft, tree, base: data?.bundleSha });
        if (tree) return;
      }
      void loadView(true, true);
    },
  });
  const { guard } = editing;
  // A directory-only publication already acknowledged this tree. Let the
  // pinned article acquire the read lock first. Never relabel old citations.
  useEffect(() => {
    if (pendingTree && (view.kind !== 'article' || activePage || pageError)) void loadView(true, true);
  }, [pendingTree, view.kind, activePage, pageError, loadView]);
  useEffect(() => {
    registerNavigationGuard?.(guard);
    return () => registerNavigationGuard?.(null);
  }, [registerNavigationGuard, guard]);
  // A draft surviving a rollback must not replace the published reader.
  const allPages = publishedPages;
  const { pages, outline, standalone } = useMemo(() => {
    const reading = projectArticleReading(allPages, pendingTree || data?.outline || null, t('wikiTableReading.articleGroup'));
    if (dimension !== 'mine') {
      return presentReadingOutline(reading.pages, alternateReading(reading.pages, dimension, t('jonexWikiPrompt.other')));
    }
    return presentReadingOutline(reading.pages, reading.outline, !pendingTree && data?.source === 'composition');
  }, [allPages, data?.outline, data?.source, pendingTree, dimension, t]);
  // Show acknowledged text without stale citations while the server renders
  // the new version. Fetch the article and its outline concurrently.
  const syncing = view.kind === 'article' && released?.draft?.article.path === view.path &&
    !activePage && !pageError ? released.draft : undefined;
  useEffect(() => {
    if (receipt && (!released || (data?.bundleSha === receipt.sha && !syncing))) setReceipt(undefined);
  }, [receipt, released, data?.bundleSha, syncing]);
  const savedPage = activePage;
  // Explicit article links can still open their registered sources and tables.
  const pagesByPath = useMemo(
    () => new Map([...allPages, ...pages].map((page) => [page.path, page])), [allPages, pages],
  );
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
      if (editing.outlineEdit) {
        rememberScroll();
        setHistory(prev => [...prev.slice(0, cursor + 1), next]);
        setCursor(prev => prev + 1);
        return;
      }
      guard(() => {
      rememberScroll();
      setHistory((prev) => [...prev.slice(0, cursor + 1), next]);
      setCursor((prev) => prev + 1);
      });
    },
    [cursor, guard, rememberScroll, editing.outlineEdit],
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
    if (!data || (revision && data.bundleSha !== revision)) return;
    let alive = true;
    setPage(null);
    setPageLoading(true);
    setPageError('');
    getWikiReaderPage(kbId, view.path, readSha || undefined)
      .then((res) => {
        if (!alive) return;
        if (readSha && res.bundleSha !== readSha) throw new Error(t('wikiTableReading.versionChanged'));
        setPage(res);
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
  }, [view, kbId, revision, readSha, pageRequest, t]);

  // 正文和反向链接共用版本读锁，先让长文可读，避免目录图谱占用首屏。
  useEffect(() => {
    if (view.kind !== 'article') {
      setBacklinks(null);
      return;
    }
    if (!data || (revision && data.bundleSha !== revision)) return;
    let alive = true;
    setBacklinks(null);
    if (view.path.startsWith('articles/authored/') &&
        (!page || page.path !== view.path || page.bundleSha !== data.bundleSha)) {
      setBacklinksLoading(false);
      return;
    }
    setBacklinksLoading(true);
    getWikiBacklinks(kbId, view.path, documentId || undefined, data.bundleSha || undefined)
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
  }, [view, kbId, documentId, revision, data?.bundleSha, page?.path, page?.bundleSha]);

  // 视图切换回到顶部（长文章 + 左侧目录，不回到顶部会「跳在原地」）
  useEffect(() => {
    const main = mainRef.current;
    if (pageScroll && main) {
      const pane = resolveScrollPane(main);
      if (!pane) {
        window.scrollTo({ top: 0, behavior: 'auto' });
      } else {
        const paneTop = pane.getBoundingClientRect().top;
        const toolbarTop = toolbarRef.current?.getBoundingClientRect().top ?? main.getBoundingClientRect().top;
        if (toolbarTop <= paneTop + 44) {
          // 已经滚过页头：保持页头/tab 滚出，只把新内容起点对齐到吸顶条下方
          pane.scrollTo({ top: Math.max(0, pane.scrollTop + toolbarTop - paneTop - 44) });
        } else {
          pane.scrollTo({ top: 0 });
        }
      }
    } else if (scrollHeight && main) {
      const host = main.closest<HTMLElement>('[data-wiki-scroll]');
      if (host && host.scrollTop > 0) {
        const top = main.getBoundingClientRect().top - host.getBoundingClientRect().top + host.scrollTop - 46;
        host.scrollTo({ top });
      }
    } else {
      main?.scrollTo?.({ top: 0 });
      window.scrollTo({ top: 0, behavior: 'auto' });
    }
  }, [view, pageScroll]);

  useLayoutEffect(() => {
    if (pageLoading || !activePage) return;
    const pane = findWikiScrollPane(mainRef.current);
    const top = scrollPositions.current.get(view);
    if (pane && top !== undefined) pane.scrollTop = top;
  }, [activePage, pageLoading, view]);

  // 页面级滚动：工具栏滚出视口后显示 44px 吸顶细条与回到顶部悬浮按钮。
  useEffect(() => {
    if (!pageScroll) {
      setShowSlimBar(false);
      return;
    }
    const main = mainRef.current;
    if (!main) return;
    const pane = resolveScrollPane(main);
    const target: HTMLElement | Window = pane || window;
    let raf = 0;
    const measure = () => {
      raf = 0;
      const toolbar = toolbarRef.current;
      if (!toolbar) return;
      const paneTop = pane ? pane.getBoundingClientRect().top : 0;
      setShowSlimBar(toolbar.getBoundingClientRect().top - paneTop <= 44);
    };
    const onScroll = () => {
      if (!raf) raf = requestAnimationFrame(measure);
    };
    target.addEventListener('scroll', onScroll, { passive: true });
    window.addEventListener('resize', onScroll);
    measure();
    return () => {
      if (raf) cancelAnimationFrame(raf);
      target.removeEventListener('scroll', onScroll);
      window.removeEventListener('resize', onScroll);
    };
  }, [pageScroll, view, loading, pages.length]);

  const scrollToTop = useCallback(() => {
    const pane = resolveScrollPane(mainRef.current);
    if (!pane) {
      window.scrollTo({ top: 0, behavior: 'smooth' });
      return;
    }
    pane.scrollTo({ top: 0, behavior: 'smooth' });
  }, []);

  const switchRelease = (target?: string) => guard(() => {
    setLoading(true);
    setHistory([{ kind: 'home' }]);
    setCursor(0);
    setQuery('');
    setPage(null);
    setData(null);
    setRevision(target);
  });

  function afterRestore() {
    setReceipt(undefined);
    invalidateWikiOutline(kbId);
    setHistory([{ kind: 'home' }]);
    setCursor(0);
    setPage(null);
    setData(null);
    setQuery('');
    setBodySearch(null);
    setBacklinks(null);
    setLoading(true);
    if (revision) setRevision(undefined);
    else void loadView(false, true);
    void editing.reloadWorkspace();
    message.success(t('wikiEditing.restored'));
  }
  const releaseActions = {
    disabled: !!pendingTree || !!editing.articleEdit || !!editing.outlineEdit || editing.publishing || editing.opening,
    onRestored: canWrite ? afterRestore : undefined,
    onOpen: !revision ? switchRelease : undefined,
  };

  // ── 面包屑（单行、逐级省略，避免长标题折成多行）──
  const breadcrumbTrail = useMemo(() => {
    const items: { key: string; label: string; onClick?: () => void; home?: boolean }[] = [
      { key: 'home', label: t('domainKnowledge.wikiReader.home'), onClick: () => navigate({ kind: 'home' }), home: true },
    ];
    if (view.kind === 'topic') {
      const node = topicById.get(view.nodeId);
      if (node) {
        items.push({ key: 'topic', label: node.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : node.title });
      }
    }
    if (view.kind === 'article') {
      const location = pageLocations.get(view.path);
      if (location) {
        items.push({
          key: 'location',
          label: location.topicTitle,
          onClick: () => navigate({ kind: 'topic', nodeId: location.topicId }),
        });
        if (location.trail.length > 0) items.push({ key: 'trail', label: location.trail.join(' / ') });
      }
      items.push({ key: 'page', label: pagesByPath.get(view.path)?.title || savedPage?.title || view.path });
    }
    return items;
  }, [view, topicById, pageLocations, savedPage?.title, pagesByPath, navigate, t]);

  const renderBreadcrumb = () => (
    <nav className="wiki-reader-breadcrumb" aria-label="面包屑">
      {breadcrumbTrail.map((item, index) => (
        <React.Fragment key={item.key}>
          {index > 0 && <span className="wiki-breadcrumb-sep" aria-hidden="true">/</span>}
          {item.onClick ? (
            <button
              type="button"
              className={`wiki-breadcrumb-link${item.home ? ' is-home' : ''}`}
              title={item.label}
              onClick={item.onClick}
            >
              {item.home && <HomeOutlined />}
              <span>{item.label}</span>
            </button>
          ) : (
            <span
              className={`wiki-breadcrumb-text${index === breadcrumbTrail.length - 1 ? ' is-current' : ''}`}
              title={item.label}
            >
              {item.label}
            </span>
          )}
        </React.Fragment>
      ))}
    </nav>
  );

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

  const pageFlow = pageScroll === true;
  const panelLeftIcon = (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect width="18" height="18" x="3" y="3" rx="2" />
      <path d="M9 3v18" />
    </svg>
  );
  const renderHistoryControls = () => (
    <Space size={4}>
      <Tooltip title={t('domainKnowledge.wikiReader.back')}>
        <Button
          size="small"
          type="text"
          icon={<ArrowLeftOutlined />}
          disabled={cursor === 0}
          onClick={() => guard(() => { rememberScroll(); setCursor((prev) => Math.max(0, prev - 1)); })}
        />
      </Tooltip>
      <Tooltip title={t('domainKnowledge.wikiReader.forward')}>
        <Button
          size="small"
          type="text"
          icon={<ArrowRightOutlined />}
          disabled={cursor >= history.length - 1}
          onClick={() => guard(() => { rememberScroll(); setCursor((prev) => Math.min(history.length - 1, prev + 1)); })}
        />
      </Tooltip>
    </Space>
  );
  const canEditOutline = !revision && !pendingTree && canWrite && editing.workspace && pages.length > 0 && !editing.outlineEdit && !editing.articleEdit;
  const renderEditOutlineButton = () => (canEditOutline ? (
    <Button size="small" disabled={!!editing.articleEdit || !!editing.outlineEdit || editing.opening}
      onClick={() => { dimensionPicked.current = true; setRailCollapsed(false); setDimension('mine'); void editing.openOutline(); }}>
      {t('wikiEditing.editOutline')}
    </Button>
  ) : null);
  const compileUsage = canWrite && data?.bundleSha && data.compileUsage
    ? { revision: data.bundleSha, usage: data.compileUsage } : undefined;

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
        extra={<Space>
          {revision && <Button onClick={() => switchRelease()}>{t('wikiEditing.returnCurrent')}</Button>}
          <Button icon={<ReloadOutlined />} onClick={() => loadView(false, true)}>{t('common.retry')}</Button>
        </Space>}
      />
    );
  }

  return (
    // 知识库资产页：pageFlow 时由页面外层滚动（页头/tab 一起滚走）；
    // 文档页保持内部滚动；目录始终独立滚动。
    <div
      className="wiki-edit-reading"
      style={{
        display: 'flex',
        flexDirection: pageFlow ? 'column' : 'row',
        alignItems: 'stretch',
        height: pageFlow || scrollHeight ? 'auto' : '100%',
        minHeight: pageFlow ? 0 : scrollHeight || 0,
      }}
    >
      {dataRouter && <WikiRouteBlocker dirty={editing.dirty || editing.saving} guard={guard} />}
      {editing.modals}
      {pageFlow && (
        <div className={`wiki-reader-slim-wrap${showSlimBar ? ' is-visible' : ''}`} aria-hidden={!showSlimBar}>
          <div className="wiki-reader-slim-bar">
            {railCollapsed && (
              <Tooltip title={t('domainKnowledge.wikiReader.expandRail')} placement="bottom">
                <button
                  type="button"
                  className="wiki-reader-rail-toggle"
                  aria-label={t('domainKnowledge.wikiReader.expandRail')}
                  onClick={() => setRailCollapsed(false)}
                >
                  {panelLeftIcon}
                </button>
              </Tooltip>
            )}
            {renderHistoryControls()}
            {renderBreadcrumb()}
            <div className="wiki-reader-slim-actions">
              <WikiImageBrowser key={`images:slim:${kbId}:${documentId}`} kbId={kbId} documentId={documentId} revision={data?.bundleSha || undefined} />
              {renderEditOutlineButton()}
              <WikiCompileHistory
                key={`history:slim:${kbId}:${documentId}`}
                kbId={kbId}
                documentId={documentId}
                currentUsage={compileUsage} {...releaseActions}
              />
            </div>
          </div>
        </div>
      )}
      <div
        className="wiki-reader-layout"
        style={{
          display: 'flex',
          alignItems: pageFlow ? 'flex-start' : 'stretch',
          width: '100%',
          ...(pageFlow ? { minHeight: 0 } : { flex: 1, minHeight: 0 }),
        }}
      >
        <div
          className="wiki-edit-rail"
          style={{
            width: railCollapsed ? 0 : editing.outlineEdit ? 'clamp(268px, 27vw, 394px)' : 268,
            flex: railCollapsed ? '0 0 0px' : '0 0 auto',
            overflow: 'hidden',
            opacity: railCollapsed ? 0 : 1,
            pointerEvents: railCollapsed ? 'none' : undefined,
            transition: 'width .2s ease, flex-basis .2s ease, opacity .16s ease',
            ...(pageFlow
              ? { position: 'sticky', top: 44, height: 'calc(100vh - 112px)', minHeight: 280, alignSelf: 'flex-start' }
              : scrollHeight
                ? { position: 'sticky', top: 46, height: scrollHeight, alignSelf: 'flex-start' }
                : { height: '100%' }),
          }}
        >
          {editing.outlineEdit ? (
            <WikiOutlineEditor outline={editing.outlineEdit.outline} onChange={editing.setOutline} currentPath={editablePath}
              disabled={editing.saving} onInspect={openPage} footer={editing.editorButtons} />
          ) : <WikiOutlineRail
            standalone={standalone}
            outline={outline}
            activePath={view.kind === 'article' ? view.path : ''}
            activeTopicId={view.kind === 'topic' ? view.nodeId : view.kind === 'article' ? pageLocations.get(view.path)?.topicId || '' : ''}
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
            onToggleCollapsed={() => setRailCollapsed(true)}
          />}
        </div>

        <div
          ref={mainRef}
          className="wiki-reader-main"
          style={{
            flex: 1,
            minWidth: 0,
            height: pageFlow || scrollHeight ? 'auto' : '100%',
            boxSizing: 'border-box',
            overflowY: pageFlow || scrollHeight ? 'visible' : 'auto',
            padding: pageFlow ? '12px 20px 72px' : '12px 20px 32px',
          }}
        >
          {/* 工具条：路径 + 视图/操作；单行不折行 */}
          <div ref={toolbarRef} className="wiki-reader-toolbar">
            {railCollapsed && (
              <Tooltip title={t('domainKnowledge.wikiReader.expandRail')} placement="bottom">
                <button
                  type="button"
                  className="wiki-reader-rail-toggle"
                  aria-label={t('domainKnowledge.wikiReader.expandRail')}
                  onClick={() => setRailCollapsed(false)}
                >
                  {panelLeftIcon}
                </button>
              </Tooltip>
            )}
            <Select size="small" style={{ minWidth: 122 }} value={dimension} aria-label={t('jonexWikiPrompt.views')}
              disabled={!!editing.articleEdit || !!editing.outlineEdit || editing.saving}
              options={['mine', 'topic', 'source'].map(value => ({ value, label: t(value === 'mine'
                ? 'jonexWikiPrompt.mine' : `jonexWikiPrompt.directory.${value}`) }))}
              onChange={value => {
                dimensionPicked.current = true;
                setDimension(value);
                setHistory([view.kind === 'article' ? view : { kind: 'home' }]);
                setCursor(0);
              }} />
            <WikiImageBrowser key={`images:${kbId}:${documentId}`} kbId={kbId} documentId={documentId} revision={data?.bundleSha || undefined} />
            {renderHistoryControls()}
            {renderBreadcrumb()}
            {/* 文档级：目录是知识库级的投影，这里只读 */}
            {readOnly && (
              <span style={{ fontSize: 12, color: 'var(--yx-text-muted)', flexShrink: 0 }}>
                {t('domainKnowledge.wikiReader.docScopedHint')}
              </span>
            )}
            {!revision && canWrite && !documentId && !editing.outlineEdit && !editing.articleEdit && editing.workspace && (
              <WikiConflictReview key={kbId} kbId={kbId} revision={data?.bundleSha || undefined}
                titleFor={path => pagesByPath.get(path)?.title}
                disabled={!!editing.articleEdit || !!editing.outlineEdit || editing.publishing || editing.opening}
                onPublished={() => { invalidateWikiOutline(kbId); void loadView(true, true); void editing.reloadWorkspace(); }}
                onArticle={(path, excerpt) => {
                  navigate({ kind: 'article', path, excerpt });
                  if (excerpt === undefined) void editing.openArticle(path);
                }} />
            )}
            {renderEditOutlineButton()}
            {!revision && canWrite && !editing.outlineEdit && !editing.articleEdit && editing.workspace && pages.length > 0
              && (editing.workspace.drafts.length > 0 || editing.workspace.outline_pending) && (
              <Button type="primary" size="small" disabled={editing.dirty || editing.saving} loading={editing.publishing}
                onClick={editing.openPublish}>
                {editing.workspace.drafts.length > 0
                  ? t('wikiEditing.publishArticles', { count: editing.workspace.drafts.length })
                  : t('wikiEditing.publishOutline')}
              </Button>
            )}
            <WikiCompileHistory
              key={`history:${kbId}:${documentId}`}
              kbId={kbId}
              documentId={documentId}
              currentUsage={compileUsage} {...releaseActions}
            />
          </div>

        {revision && (
          <Alert type="info" showIcon className="wiki-edit-alert" title={t('wikiEditing.previousRelease')}
            action={<Space wrap>
              <Button size="small" onClick={() => switchRelease()}>{t('wikiEditing.returnCurrent')}</Button>
            </Space>} />
        )}

        {!revision && canWrite && editing.workspaceError && (
          <Alert type="warning" showIcon className="wiki-edit-alert" title={editing.workspaceError}
            action={<Button size="small" onClick={() => void editing.reloadWorkspace()}>{t('common.retry')}</Button>} />
        )}
        {!revision && editing.draftOutline && !editing.outlineEdit && !editing.articleEdit && (
          <Tag color="gold" className="wiki-edit-alert">{t('wikiEditing.savedOutline')}</Tag>
        )}
        {editing.editError && <Alert type="error" showIcon className="wiki-edit-alert" title={editing.editError} />}
        {editing.articleEdit && (
          <div className="wiki-edit-header" style={{ top: pageFlow ? 44 : 0 }}>
            <strong><EditOutlined /> 正在编辑</strong>
            {editing.editorButtons}
          </div>
        )}
        {editing.outlineEdit?.needsReview && <Alert type="warning" showIcon className="wiki-edit-alert" title={t('wikiEditing.reviewOutline')} />}
        {editing.articleEdit && canWrite && !revision && (
          <WikiArticleEditor key={editing.articleEdit.article.path} kbId={kbId} value={editing.articleEdit}
            tables={activePage?.articleTables} onChange={editing.setArticle} disabled={editing.saving} />
        )}

        {/* 主内容区 */}
        {view.kind === 'home' && pages.length === 0 && (
          <Result status="info" title={t('wikiTableReading.noArticles')} />
        )}
        {view.kind === 'home' && pages.length > 0 && (
          <WikiHomeView
            standalone={standalone}
            outline={outline}
            stale={data?.stale === true}
            onOpenTopic={(nodeId) => navigate({ kind: 'topic', nodeId })}
            onOpenPage={openPage}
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

        {syncing && !editing.articleEdit && (
          <>
            <div className="wiki-edit-header" role="status" style={{ top: pageFlow ? 44 : 0 }}>已发布 · 正在读取新版正文和引用</div>
            <WikiArticleEditor key={syncing.article.path} kbId={kbId} value={syncing} onChange={editing.setArticle} disabled />
          </>
        )}
        {!syncing && !editing.articleEdit && view.kind === 'article' && (
          <Spin spinning={pageLoading}>
            {pageError ? (
              <Result
                status="warning"
                title={t('common.loadFailed')}
                subTitle={pageError}
                extra={
                  <Button icon={<ReloadOutlined />} onClick={() => { void loadView(true, true); setPageRequest((request) => request + 1); }}>
                    {t('common.retry')}
                  </Button>
                }
              />
            ) : savedPage ? (
              <WikiArticleView
                key={view.path}
                kbId={kbId}
                page={savedPage}
                editingOutline={!!editing.outlineEdit}
                actions={!revision && !pendingTree && canWrite && !editing.outlineEdit && editablePath && (
                  <Space size={4} wrap>
                    {editing.hasArticleDraft && <Tag color="gold">有未发布草稿</Tag>}
                    <Button size="small" type="text" icon={<EditOutlined />} loading={editing.opening} aria-label={t('wikiEditing.edit')}
                      onClick={() => void editing.openArticle(editablePath)}>
                      {editing.hasArticleDraft ? '继续编辑' : t('wikiEditing.edit')}
                    </Button>
                  </Space>
                )}
                initialSection={scrollPositions.current.has(view) ? undefined : view.section}
                initialExcerpt={scrollPositions.current.has(view) ? undefined : view.excerpt}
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

      {pageFlow && (
        <Tooltip title={t('domainKnowledge.wikiReader.backToTop')} placement="left">
          <button
            type="button"
            className={`wiki-reader-back-to-top${showSlimBar ? ' is-visible' : ''}`}
            aria-label={t('domainKnowledge.wikiReader.backToTop')}
            aria-hidden={!showSlimBar}
            tabIndex={showSlimBar ? 0 : -1}
            onClick={scrollToTop}
          >
            <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M12 19V5" />
              <path d="m5 12 7-7 7 7" />
            </svg>
          </button>
        </Tooltip>
      )}
    </div>
  );
}
