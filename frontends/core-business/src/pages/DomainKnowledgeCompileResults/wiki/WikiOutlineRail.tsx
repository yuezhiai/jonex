/**
 * [jonex] Wiki 阅读界面左侧导航栏：目录树 + 全书搜索。
 *
 * 目录树 = LLM 起草的 Topic → Section → Entry（后端 knowledge_base.wiki_outlines）。
 * 未生成目录时退化为「按分类浏览」（引擎分类目录），保证任何编译产物都能读。
 */
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Button, Empty, Input, Tooltip } from 'antd';
import {
  CaretDownOutlined,
  CaretRightOutlined,
  HomeOutlined,
  SearchOutlined,
} from '@ant-design/icons';
import type { WikiOutline, WikiOutlineNode, WikiReaderPage } from '@/types/domainKnowledge';
import { countEntries } from './wikiMarkdown';
import { READING_TOPIC } from './readerPresentation';
import './wikiReading.scss';

interface WikiOutlineRailProps {
  standalone: WikiReaderPage[];
  outline: WikiOutline | null;
  activePath: string;
  activeTopicId: string;
  onOpenHome: () => void;
  onOpenTopic: (nodeId: string) => void;
  onOpenPage: (path: string) => void;
  query: string;
  onQueryChange: (value: string) => void;
  searchResults: WikiReaderPage[];
  bodySearchLoading: boolean;
  bodySearchHasMore: boolean;
  bodySearchError: string;
  onSearchMore: () => void;
  /** 目录生成信息（模型 / 时间），显示在栏底 */
  metaText?: string;
  /** 整栏收起按钮（位于目录栏标题行右侧） */
  onToggleCollapsed?: () => void;
}

export default function WikiOutlineRail({
  standalone,
  outline,
  activePath,
  activeTopicId,
  onOpenHome,
  onOpenTopic,
  onOpenPage,
  query,
  onQueryChange,
  searchResults,
  bodySearchLoading,
  bodySearchHasMore,
  bodySearchError,
  onSearchMore,
  metaText,
  onToggleCollapsed,
}: WikiOutlineRailProps) {
  const { t } = useTranslation();
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [searchLimit, setSearchLimit] = useState(50);
  const [standaloneLimit, setStandaloneLimit] = useState(60);
  useEffect(() => setSearchLimit(50), [query]);

  useEffect(() => setStandaloneLimit(60), [standalone]);

  const renderEntry = (path: string, title: string, note?: string) => (
    <Tooltip key={path} title={activePath === path ? undefined : note ? `${title} · ${note}` : title} placement="right">
      <span
        className={`wiki-reader-rail-entry${activePath === path ? ' is-active' : ''}`}
        onClick={() => onOpenPage(path)}
      >
        {title}
      </span>
    </Tooltip>
  );

  const renderNode = (node: WikiOutlineNode, depth: number): React.ReactNode => {
    const isCollapsed = collapsed[node.id] ?? (node.id.startsWith(READING_TOPIC) && node.id !== activeTopicId &&
      !(node.entries || []).some(entry => entry.path === activePath));
    const count = countEntries(node);
    return (
      <div key={node.id} className="wiki-reader-rail-node" style={{ marginLeft: depth * 10 }}>
        <div
          className={`wiki-reader-rail-group${activeTopicId === node.id ? ' is-active' : ''}`}
          onClick={() => {
            if (node.kind === 'topic' || node.kind === 'unclassified') onOpenTopic(node.id);
            else setCollapsed((prev) => ({ ...prev, [node.id]: !isCollapsed }));
          }}
        >
          <span
            className="wiki-reader-rail-caret"
            onClick={(event) => {
              event.stopPropagation();
              setCollapsed((prev) => ({ ...prev, [node.id]: !isCollapsed }));
            }}
          >
            {isCollapsed ? <CaretRightOutlined /> : <CaretDownOutlined />}
          </span>
          <span className="wiki-reader-rail-group-title">
            {node.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : node.title}
          </span>
          <span className="wiki-reader-rail-count">{count}</span>
        </div>
        {!isCollapsed && (
          <div className="wiki-reader-rail-entries">
            {(node.children || []).map((child) => renderNode(child, depth + 1))}
            {(node.entries || []).map((entry) =>
              renderEntry(entry.path, entry.title, entry.note),
            )}
          </div>
        )}
      </div>
    );
  };

  return (
    <div className="wiki-reader-rail">
      <div className="wiki-reader-rail-head">
        <div className="wiki-reader-rail-home" onClick={onOpenHome}>
          <HomeOutlined />
          <span>{t('domainKnowledge.wikiReader.home')}</span>
        </div>
        {onToggleCollapsed && (
          <Tooltip title={t('domainKnowledge.wikiReader.collapseRail')} placement="bottom">
            <button
              type="button"
              className="wiki-reader-rail-toggle"
              aria-label={t('domainKnowledge.wikiReader.collapseRail')}
              onClick={onToggleCollapsed}
            >
              <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <rect width="18" height="18" x="3" y="3" rx="2" />
                <path d="M9 3v18" />
              </svg>
            </button>
          </Tooltip>
        )}
      </div>

      <Input
        size="small"
        allowClear
        className="wiki-reader-rail-search"
        prefix={<SearchOutlined style={{ color: 'var(--yx-text-muted)' }} />}
        placeholder={t('domainKnowledge.wikiReader.searchPlaceholder')}
        value={query}
        maxLength={256}
        onChange={(e) => onQueryChange(e.target.value)}
      />
      <div className="wiki-reader-rail-hint">{t('wikiTableReading.articleSearchHint')}</div>

      {query.trim() ? (
        <div>
          <div className="wiki-reader-rail-results-meta">
            {t('domainKnowledge.wikiReader.searchResults', { count: searchResults.length })}
          </div>
          {searchResults.length === 0 && !bodySearchLoading ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={t('domainKnowledge.wikiReader.searchEmpty')}
              style={{ margin: '12px 0' }}
            />
          ) : (
            <>{searchResults.slice(0, searchLimit).map((page) => renderEntry(page.path, page.title))}
              {searchResults.length > searchLimit && <Button type="link" onClick={() => setSearchLimit(searchLimit + 50)}>{t('wikiTableReading.showMore')}</Button>}</>
          )}
          {bodySearchError && (
            <div className="wiki-reader-rail-status is-error">{t('wikiTableReading.articleSearchUnavailable')}</div>
          )}
          {bodySearchLoading && (
            <div className="wiki-reader-rail-status">{t('wikiTableReading.articleSearching')}</div>
          )}
          {bodySearchHasMore && (
            <Button type="link" onClick={onSearchMore} loading={bodySearchLoading}>{t('wikiTableReading.searchMoreArticles')}</Button>
          )}
        </div>
      ) : (
        <>
          {(outline?.topics || []).map(topic => renderNode(topic, 0))}
          {standalone.slice(0, standaloneLimit).map(page => renderEntry(page.path, page.title))}
          {standalone.length > standaloneLimit && (
            <Button type="text" onClick={() => setStandaloneLimit(current => current + 60)}>
              {t('wikiTableReading.showMore')}
            </Button>
          )}
        </>
      )}

      {metaText && <div className="wiki-reader-rail-meta">{metaText}</div>}
    </div>
  );
}
