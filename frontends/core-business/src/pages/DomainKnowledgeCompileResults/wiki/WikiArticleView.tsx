/**
 * [jonex] Wiki 阅读界面「条目页」：维基百科式的文章视图。
 *
 * 页面结构（与维基百科条目对应）：
 *   标题 + 类型徽标
 *   导语（引擎 `## Summary`）
 *   信息框（别名 / 分类 / 标签 / 来源文档数 / 阅读提示）
 *   页内目录（正文 h2~h4）
 *   正文（蓝字 wikilink 可点击跳转；解析不到的目标降级为纯文本——不做红链）
 *   相关页面（引擎页间链接 ∩ 有效页面）
 *   参考来源 References（页面级溯源 → 打开**原始文档**）
 *   所属分类 / 标签
 */
import React, { useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Drawer, Tag, Tooltip } from 'antd';
import { ArrowLeftOutlined, ArrowRightOutlined, BookOutlined, FileTextOutlined, LinkOutlined } from '@ant-design/icons';
import MarkdownContent from '@/components/MarkdownContent';
import WikiSourcePicture from '@/components/WikiSourcePicture';
import { splitWikiSection, wikiSectionSlug } from '@/components/wikiSection';
import { useDocumentViewer, inferMediaType } from '@/components/DocumentViewer';
import type { WikiArticleSourceLink, WikiBacklinkResult, WikiPageContent, WikiPageReference, WikiReaderPage } from '@/types/domainKnowledge';
import WikiBacklinks from './WikiBacklinks';
import type { WikiCellEdit } from '@/api/wikiAuthoredEdit';
import WikiTableReader, { ArticleTables } from './WikiTableReader';
import WikiLinkGroups from './WikiLinkGroups';
import WikiArticleToc, { ARTICLE_START } from './WikiArticleToc';
import styles from './WikiArticleToc.module.scss';
import { buildLinkGroups } from './wikiRelations';
import { analyzePageLinks, hideFragmentLinks, isRepeatedWikiLead, numberArticleSources, roleLabelKey } from './wikiMarkdown';
import type { WikiTocItem } from './wikiMarkdown';
import { placeArticleAssets } from './readerPresentation';

/** 「相关页面」至少给这么多（不足时用同分类页补齐，保证条目不是死胡同） */
const SEE_ALSO_MIN = 5;

// Rebuilding the TOC, receiving backlinks and opening an evidence drawer
// should not parse and sanitize a multi-hundred-KB article a second time.
const ArticleMarkdown = React.memo(MarkdownContent);

function useArticleEvent<T extends unknown[]>(fn: (...args: T) => void) {
  const latest = useRef(fn);
  useLayoutEffect(() => { latest.current = fn; }, [fn]);
  return React.useCallback((...args: T) => latest.current(...args), []);
}

/** 共享标签数（同分类补齐时的排序依据：越相关越靠前）。 */
function sharedTagCount(page: WikiReaderPage, current?: WikiReaderPage): number {
  if (!current || !page.tags?.length || !current.tags?.length) return 0;
  const currentTags = new Set(current.tags);
  return page.tags.filter((tag) => currentTags.has(tag)).length;
}

interface WikiArticleViewProps {
  kbId: string;
  page: WikiPageContent;
  pages: WikiReaderPage[];
  pagesByPath: Map<string, WikiReaderPage>;
  /** 目录中所在位置（面包屑第二段由 shell 渲染，这里只显示「所在章节」） */
  location?: { topicId: string; topicTitle: string; trailText: string };
  /** 链入本页（反向链接）结果，由 shell 统一取一次，图谱与列表共用 */
  backlinks?: WikiBacklinkResult | null;
  backlinksLoading?: boolean;
  onOpenPage: (path: string) => void;
  onOpenTopic: (nodeId: string) => void;
  initialSection?: string;
  initialExcerpt?: string;
  previous?: WikiReaderPage;
  next?: WikiReaderPage;
  actions?: React.ReactNode;
  operations?: WikiCellEdit[];
  authoredDraft?: boolean;
  editingOutline?: boolean;
}

const roleColor = (role: string) =>
  role === 'concept' ? 'blue' : role === 'table' ? 'purple' : role === 'source' ? 'green' : 'default';

export default function WikiArticleView({
  kbId,
  page,
  pages,
  pagesByPath,
  location,
  backlinks,
  backlinksLoading,
  onOpenPage,
  onOpenTopic,
  initialSection,
  initialExcerpt,
  previous,
  next,
  actions,
  authoredDraft = false, operations, editingOutline = false,
}: WikiArticleViewProps) {
  const { t } = useTranslation();
  const { openDocument, viewer } = useDocumentViewer();
  const articleRef = useRef<HTMLDivElement>(null);
  const [toc, setToc] = useState<WikiTocItem[]>([]);

  const canonicalPath = page.enginePath || page.path;
  // 引擎 frontmatter 偶尔没有标题 → 回退目录清单里的标题，避免 h1 空白
  const catalogPage = pagesByPath.get(canonicalPath);
  const displayTitle = authoredDraft ? page.title || canonicalPath : catalogPage?.title || page.title || canonicalPath;
  const authoredAssets = useMemo(() => ({
    kbId, revision: authoredDraft ? undefined : page.bundleSha, draft: authoredDraft,
  }), [kbId, authoredDraft, page.bundleSha]);
  const readingPagesByPath = useMemo(
    () => new Map([...pagesByPath].filter(([, item]) => item.type === 'article' || item.type === 'table')),
    [pagesByPath],
  );
  const readingPaths = useMemo(() => new Set(readingPagesByPath.keys()), [readingPagesByPath]);
  const readingBacklinks = useMemo(() => backlinks ? {
    ...backlinks, items: backlinks.items.filter((item) => readingPaths.has(item.path)),
  } : null, [backlinks, readingPaths]);

  // 正文分段 + 链接解析 + 首次提及自动链接 + 页内目录（纯函数，见 wikiMarkdown.ts）
  const [opened, setOpened] = useState<{ path: string; href: string }>();
  const { leadMarkdown, bodyMarkdown, mentionPaths, appendix, groups, tables } = useMemo(() => {
    const authored = page.type === 'article';
    const content = hideFragmentLinks(page.content || '', readingPaths, page.sourceLinks);
    const reading = authored ? placeArticleAssets(content, page.images || []) : { body: content, appendix: '' };
    const result = analyzePageLinks(reading.body, pages, canonicalPath, !authored);
    const { markdown, groups, tables } = numberArticleSources(
      [result.leadMarkdown, result.bodyMarkdown, reading.appendix], authored ? page.sourceLinks : undefined,
      authored ? readingPagesByPath : undefined,
    );
    return { ...result, leadMarkdown: markdown[0], bodyMarkdown: markdown[1], appendix: markdown[2], groups, tables };
  }, [page.content, page.type, page.images, page.sourceLinks, pages, canonicalPath, readingPaths, readingPagesByPath]);
  function openSection(section: string) {
    const headings = articleRef.current?.querySelectorAll<HTMLElement>('[data-wiki-section]');
    const slug = wikiSectionSlug(section);
    const target = Array.from(headings || []).find((node) => node.dataset.wikiSection === section ||
      node.dataset.wikiSection === slug || node.id === section);
    target?.scrollIntoView({ block: 'start', inline: 'nearest' });
  }

  function openReadingLink(destination: string) {
    const { path, section } = splitWikiSection(destination);
    if ((!path || path === canonicalPath) && section) openSection(section);
    else onOpenPage(destination);
  }

  useLayoutEffect(() => {
    const headings = articleRef.current?.querySelectorAll<HTMLElement>('[data-wiki-section]');
    setToc(Array.from(headings || [], (node) => ({
      id: node.id, level: Number(node.tagName.slice(1)), text: node.dataset.wikiTitle || node.textContent || '',
    })));
    if (initialSection) openSection(initialSection);
  }, [leadMarkdown, bodyMarkdown, initialSection, canonicalPath]);

  useLayoutEffect(() => {
    if (!initialExcerpt || !articleRef.current) return;
    const normalize = (text: string) => text.replace(/\s+/g, ' ').trim();
    const excerpt = normalize(initialExcerpt);
    if (!excerpt) return;
    const paragraphs = articleRef.current.querySelectorAll<HTMLElement>('p, li, th, td, h1, h2, h3, h4');
    const matching = Array.from(paragraphs).filter((node) => normalize(node.textContent || '').includes(excerpt));
    // An ambiguous excerpt can still be read above the article in the citation drawer.
    if (matching.length !== 1) return;
    const [hit] = matching;
    hit.dataset.wikiCitationHit = 'true';
    hit.scrollIntoView?.({ block: 'center', inline: 'nearest' });
    return () => { delete hit.dataset.wikiCitationHit; };
  }, [leadMarkdown, bodyMarkdown, initialExcerpt]);

  // 相关页面：显式页间链接 → 正文提及 → 同分类补齐（保证任何条目都有横向出口）
  const seeAlso = useMemo(() => {
    const explicitCandidates = [...(page.links || []), ...(page.related || [])];
    const seen = new Set<string>();
    const out: WikiReaderPage[] = [];
    const push = (path: string) => {
      if (!path || path === canonicalPath || seen.has(path) || out.length >= 12) return;
      const target = pagesByPath.get(path);
      if (!target) return; // 目标不是可见页面（raw/evidence 等）→ 不展示，避免死链
      if (target.type !== 'article' && target.type !== 'table') return;
      seen.add(path);
      out.push(target);
    };
    for (const raw of explicitCandidates) push(`${raw}`.replace(/^\//, ''));
    for (const path of mentionPaths) push(path);
    if (out.length < SEE_ALSO_MIN && page.type !== 'article') {
      const category = catalogPage?.category || '';
      const siblings = pages
        .filter((p) => p.path !== canonicalPath && p.category && p.category === category)
        .sort((a, b) => sharedTagCount(b, catalogPage) - sharedTagCount(a, catalogPage));
      for (const sibling of siblings) {
        push(sibling.path);
        if (out.length >= SEE_ALSO_MIN) break;
      }
    }
    return out;
  }, [page.links, page.related, page.type, mentionPaths, pagesByPath, pages, canonicalPath, catalogPage]);

  const protectedDocuments = page.protectedDocuments;
  const references = page.references || [];
  const sourceLinks = page.sourceLinks || {};
  const role = page.type || 'concept';

  // 本页关联（右栏列表）：与图谱 Tab 的星形图共用同一个分组模型。
  // 不含「链入本页」——正文里已有一段完整的「链入本页」（带提及次数），不重复。
  const linkGroups = useMemo(
    () =>
      buildLinkGroups({
        page,
        pagesByPath: readingPagesByPath,
        mentionPaths,
        backlinks: readingBacklinks?.items || [],
        seeAlso,
        includeBacklinks: false,
      }),
    [page, readingPagesByPath, mentionPaths, readingBacklinks, seeAlso],
  );

  const openReference = (documentId: string, fileName: string, mimeType: string, page?: number, source?: WikiArticleSourceLink) => {
    if (protectedDocuments?.includes(documentId)) {
      const linked = Array.from(articleRef.current?.querySelectorAll<HTMLElement>('[data-table-document]') || [])
        .find(el => el.dataset.tableDocument === documentId);
      if (linked) linked.scrollIntoView({ block: 'nearest' });
      else {
        const group = Array.from(groups).find(([, g]) => g.links.some(href => sourceLinks[href]?.document_id === documentId));
        if (group) setOpened({ path: canonicalPath, href: group[0] });
        else articleRef.current?.scrollIntoView({ block: 'start' });
      }
      return;
    }
    const pinnedPdfUrl = references.find(ref => ref.documentId === documentId)?.originalUrl;
    openDocument({
      docId: documentId,
      fileName: fileName || documentId,
      mediaType: pinnedPdfUrl ? 'pdf' : inferMediaType(fileName || mimeType),
      pinnedPdfUrl,
      page: source?.page_number ?? page,
      timeStart: source?.time_start,
      timeEnd: source?.time_end,
      sourceSpans: source?.spans,
      sourceContext: source?.context_segments,
    });
  };

  const sourcesForDocument = (documentId: string) => Object.values(sourceLinks).filter(source =>
    source.document_id === documentId && (source.page_number != null || source.time_start != null));
  const openPageReference = (ref: WikiPageReference) => {
    const located = sourcesForDocument(ref.documentId);
    openReference(ref.documentId, ref.fileName, ref.mimeType, undefined, located.length === 1 ? located[0] : undefined);
  };
  const openImageSource = (image: NonNullable<WikiPageContent['images']>[number]) => {
    const page = image.source_locator?.page_number;
    openReference(image.document_id, image.source_name, '',
      typeof page === 'number' && Number.isInteger(page) && page > 0 ? page : undefined);
  };
  const activeGroup = opened?.path === canonicalPath ? groups.get(opened.href) : undefined;
  const openSourceLink = (documentId: string, href: string) => {
    if (groups.has(href)) {
      setOpened({ path: canonicalPath, href });
      return;
    }
    const ref = references.find((item) => item.documentId === documentId);
    const location = sourceLinks[href];
    if (ref) openReference(documentId, ref.fileName, ref.mimeType, undefined,
      location?.document_id === documentId ? location : undefined);
  };

  const markdownProps = {
    wikiMath: true, images: page.images, authoredAssets,
    onInternalLink: useArticleEvent(openReadingLink),
    onSectionLink: useArticleEvent(openSection),
    onSourceLink: useArticleEvent(openSourceLink),
    onOpenImageSource: useArticleEvent(openImageSource),
  };

  return (
    <div className={styles.layout}>
      <div ref={articleRef} className={styles.article} data-wiki-article-path={canonicalPath}>
        <div className={page.tableData ? undefined : styles.prose}>
        {/* 标题 */}
        <header className={styles.articleHeader}>
          <h1 id={ARTICLE_START}>{displayTitle}</h1>
          {role !== 'article' && <Tag color={roleColor(role)} style={{ borderRadius: 6 }}>
            {t(roleLabelKey(role))}
          </Tag>}
          {actions}
          {location && (
            <Tooltip title={t('domainKnowledge.wikiReader.locateInOutline')}>
              <a style={{ fontSize: 12, color: 'var(--yx-text-muted)' }} onClick={() => onOpenTopic(location.topicId)}>
                <BookOutlined /> {location.trailText}
              </a>
            </Tooltip>
          )}
        </header>

        {/* 导语 */}
        {leadMarkdown ? (
          <div style={{ marginTop: 12, fontSize: 16, lineHeight: 1.85, color: 'var(--yx-text-body)' }}>
            <ArticleMarkdown {...markdownProps} wikiSections="lead" content={leadMarkdown} />
          </div>
        ) : (
          page.description && !isRepeatedWikiLead(page.description, bodyMarkdown) && <div style={{ marginTop: 10, fontSize: 15, color: '#475569' }}>{page.description}</div>
        )}

        {/* 正文 */}
        <div style={{ marginTop: 12 }}>
          {bodyMarkdown && !page.tableData && <ArticleMarkdown {...markdownProps} wikiSections="body" content={bodyMarkdown} />}
          {page.tableData && <WikiTableReader kbId={kbId} data={page.tableData} />}
          <ArticleTables kbId={kbId} revision={page.bundleSha} tables={page.articleTables} operations={operations} />
        </div>

        {(appendix || page.images?.some(image => image.placement !== 'inline')) && (
          <details className={styles.articleSources}>
            <summary>{t('domainKnowledge.wikiReader.articleFigures')}</summary>
            {appendix && <ArticleMarkdown {...markdownProps} wikiSections="appendix" content={appendix} />}
            <div className={styles.gallery}>
              {(page.images || []).filter(image => image.placement !== 'inline').map(image =>
                <WikiSourcePicture key={image.asset_id} image={image} onOpenSource={openImageSource} />)}
            </div>
          </details>
        )}
        {page.imageError && <div role="status" style={{ color: 'var(--yx-text-secondary)' }}>图片暂不可读，正文仍可阅读。请查看原文。</div>}
        {(page.imagesTotal || 0) > (page.images?.length || 0) && <p style={{ color: 'var(--yx-text-secondary)' }}>本页还有更多原文图片，可通过顶部「找图」分页浏览。</p>}

        {/* 相关页面 */}
        {seeAlso.length > 0 && (
          <div style={{ marginTop: 26 }}>
            <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--yx-brand-dark)', marginBottom: 8 }}>
              <LinkOutlined /> {t('domainKnowledge.wikiReader.seeAlso')}
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
              {seeAlso.map((target) => (
                <a
                  key={target.path}
                  onClick={() => onOpenPage(target.path)}
                  style={{
                    color: '#2563eb',
                    fontSize: 14,
                    padding: '2px 10px',
                    background: 'var(--yx-bg-subtle)',
                    borderRadius: 14,
                    border: '1px solid var(--yx-border)',
                  }}
                >
                  {target.title}
                </a>
              ))}
            </div>
          </div>
        )}

        {/* 链入本页（What links here）：谁引用了这一页 */}
        {(backlinksLoading || (readingBacklinks?.items.length || 0) > 0) &&
          <WikiBacklinks result={readingBacklinks} loading={backlinksLoading} onOpenPage={onOpenPage} />}

        {/* 参考来源：页面级溯源 → 源文档 */}
        {references.length > 0 && <details className={styles.articleSources}>
          <summary>
            <FileTextOutlined /> {t('domainKnowledge.wikiReader.references')}
            {references.length > 0 && (
              <span style={{ fontSize: 12, color: 'var(--yx-text-muted)', fontWeight: 400, marginLeft: 8 }}>
                {t('domainKnowledge.wikiReader.referencesCount', { count: references.length })}
              </span>
            )}
          </summary>
          <ol style={{ paddingLeft: 20, margin: 0, fontSize: 13, color: '#475569' }}>
              {references.map((ref) => (
                <li key={ref.documentId} style={{ marginBottom: 10, lineHeight: 1.7 }}>
                  <a
                    onClick={() => openPageReference(ref)}
                    style={{ color: '#2563eb', cursor: 'pointer' }}
                  >
                    {ref.fileName || ref.documentId.slice(0, 12)}
                  </a>
                  {ref.claimCount > 0 && <span style={{ color: '#cbd5e1', marginLeft: 8 }}>
                    {t('domainKnowledge.wikiReader.claimCount', { count: ref.claimCount })}
                  </span>}
                  {sourcesForDocument(ref.documentId).map((source, index) => (
                    <Button type="link" size="small" key={index}
                      onClick={() => openReference(ref.documentId, ref.fileName, ref.mimeType, undefined, source)}>
                      {source.label}{source.page_number ? ' · ' + t('domainKnowledge.wikiReader.sourcePage', { page: source.page_number })
                        : source.time_start != null ? ' · ' + Math.floor(source.time_start / 60) + ':' + String(Math.floor(source.time_start % 60)).padStart(2, '0') : ''}
                    </Button>
                  ))}
                  {ref.excerpts.slice(0, 1).map((excerpt) => (
                    <div
                      key={excerpt}
                      style={{
                        color: 'var(--yx-text-secondary)',
                        borderLeft: '2px solid var(--yx-border)',
                        paddingLeft: 8,
                        marginTop: 4,
                      }}
                    >
                      {excerpt}
                    </div>
                  ))}
                </li>
              ))}
            </ol>
        </details>}

        {/* 分类 / 标签 */}
        {((page.category && page.category !== 'articles') || (page.tags || []).length > 0) && <div
          style={{
            marginTop: 24,
            paddingTop: 12,
            borderTop: '1px solid var(--yx-bg-muted)',
            fontSize: 12,
            color: 'var(--yx-text-muted)',
            display: 'flex',
            gap: 8,
            flexWrap: 'wrap',
            alignItems: 'center',
          }}
        >
          <span>{t('domainKnowledge.wikiReader.categories')}</span>
          {page.category && page.category !== 'articles' && <Tag color="blue">{page.category}</Tag>}
          {(page.tags || []).map((tag) => (
            <Tag key={tag}>{tag}</Tag>
          ))}
        </div>}
        {!page.tableData && (previous || next) && (
          <nav className={styles.neighbors} aria-label={t('domainKnowledge.wikiReader.articleNavigation')}>
            {previous && <button type="button" onClick={() => onOpenPage(previous.path)}>
              <small><ArrowLeftOutlined /> {t('domainKnowledge.wikiReader.previousArticle')}</small>
              <strong>{previous.title}</strong>
            </button>}
            {next && <button type="button" data-next onClick={() => onOpenPage(next.path)}>
              <small>{t('domainKnowledge.wikiReader.nextArticle')} <ArrowRightOutlined /></small>
              <strong>{next.title}</strong>
            </button>}
          </nav>
        )}
        </div>
      </div>

      {/* 右栏：本页目录、页面信息、本页关联 */}
      {!page.tableData && !editingOutline && <div className={styles.rail}>
        {toc.length > 0 && <WikiArticleToc key={canonicalPath} items={toc} articleRef={articleRef} />}
        <div className={styles.details}>
        <div
          style={{
            border: '1px solid var(--yx-border)',
            borderRadius: 10,
            background: '#fbfdff',
            fontSize: 13,
            overflow: 'hidden',
          }}
        >
          <div
            style={{
              padding: '8px 12px',
              background: 'var(--yx-info-bg)',
              color: 'var(--yx-brand-dark)',
              fontWeight: 600,
              fontSize: 13,
            }}
          >
            {t('domainKnowledge.wikiReader.infobox')}
          </div>
          <div style={{ padding: '10px 12px', display: 'grid', gap: 8 }}>
            <InfoRow label={t('domainKnowledge.wikiReader.field.type')} value={t(roleLabelKey(role))} />
            {page.category && page.category !== 'articles' && <InfoRow label={t('domainKnowledge.wikiReader.field.category')} value={page.category} />}
            {(page.aliases || []).length > 0 && (
              <InfoRow label={t('domainKnowledge.wikiReader.field.aliases')} value={(page.aliases || []).join('、')} />
            )}
            {(page.tags || []).length > 0 && (
              <InfoRow label={t('domainKnowledge.wikiReader.field.tags')} value={(page.tags || []).join('、')} />
            )}
            <InfoRow
              label={t('domainKnowledge.wikiReader.field.sources')}
              value={String(references.length)}
            />
            {(page.whyVisit || catalogPage?.whyVisit) && (
              <InfoRow
                label={t('domainKnowledge.wikiReader.field.whyVisit')}
                value={page.whyVisit || catalogPage?.whyVisit || ''}
              />
            )}
            {(page.limitations || []).length > 0 && (
              <InfoRow
                label={t('domainKnowledge.wikiReader.field.limitations')}
                value={(page.limitations || []).join('；')}
              />
            )}
          </div>
        </div>

        {/* 本页关联：右栏是 240px 的窄栏，画图必然压叠 —— 这里用分组列表（图谱 Tab 才画图）。
            分组顺序「页间链接 → 正文提及 → 链入本页 → 源文档」与图谱页完全一致。 */}
        <WikiLinkGroups
          groups={linkGroups}
          onOpenPage={onOpenPage}
          onOpenDocument={(documentId) => {
            const ref = references.find((r) => r.documentId === documentId);
            if (ref) openPageReference(ref);
            else openReference(documentId, documentId, '');
          }}
        />
        </div>
      </div>}
      {activeGroup && (
        <Drawer open placement="right" size="min(460px, 100vw)" onClose={() => setOpened(undefined)}
          title={'引用 ' + activeGroup.number + '　证据摘录 · ' + activeGroup.links.length + ' 条'}>
          {activeGroup.links.map(href => {
            const table = tables.get(href);
            if (table) return (
              <section className={styles.excerpt} key={href}>
                <strong>{table.title}</strong>
                <div><Button size="small" onClick={() => {
                  setOpened(undefined);
                  const linked = Array.from(articleRef.current?.querySelectorAll<HTMLElement>('[data-table-page]') || [])
                    .find(el => el.dataset.tablePage === table.path);
                  if (linked) linked.scrollIntoView({ block: 'start' });
                  else onOpenPage(table.path);
                }}>查看表格</Button></div>
              </section>
            );
            const source = sourceLinks[href];
            const ref = references.find(item => item.documentId === source.document_id);
            const position = source.page_number != null ? '第 ' + source.page_number + ' 页'
              : source.time_start != null ? source.time_start + ' 秒' : source.label;
            return (
              <section className={styles.excerpt} key={href}>
                <strong>{ref?.fileName || source.label}</strong>
                <div>{position}</div>
                {!!source.context_segments?.length && <blockquote>
                  {source.context_segments.map((segment, index) => segment.highlight
                    ? <mark key={index}>{segment.text}</mark> : <span key={index}>{segment.text}</span>)}
                </blockquote>}
                {ref && !protectedDocuments?.includes(ref.documentId) && <Button size="small" onClick={() => {
                  setOpened(undefined);
                  openReference(ref.documentId, ref.fileName, ref.mimeType, undefined, source);
                }}>打开原文</Button>}
              </section>
            );
          })}
        </Drawer>
      )}
      {viewer}
    </div>
  );
}

function InfoRow({ label, value }: { label: string; value: string }) {
  return (
    <div style={{ display: 'flex', gap: 8 }}>
      <span style={{ color: 'var(--yx-text-muted)', flex: '0 0 62px' }}>{label}</span>
      <span style={{ color: 'var(--yx-text-body)', flex: 1, wordBreak: 'break-word' }}>{value}</span>
    </div>
  );
}
