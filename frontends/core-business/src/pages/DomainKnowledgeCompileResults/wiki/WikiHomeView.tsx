/** Wiki reading home with a direct article list for older releases without a saved outline. */
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button } from 'antd';
import {
  FileTextOutlined,
} from '@ant-design/icons';
import type { WikiOutline, WikiReaderPage } from '@/types/domainKnowledge';
import { countEntries } from './wikiMarkdown';
import './wikiReading.scss';

interface WikiHomeViewProps {
  standalone: WikiReaderPage[];
  outline: WikiOutline | null;
  stale: boolean;
  onOpenTopic: (nodeId: string) => void;
  onOpenPage: (path: string) => void;
}

export default function WikiHomeView({
  standalone,
  outline,
  stale,
  onOpenTopic,
  onOpenPage,
}: WikiHomeViewProps) {
  const { t } = useTranslation();
  const [limit, setLimit] = useState(30);
  useEffect(() => setLimit(30), [standalone]);

  const topics = outline?.topics || [];

  return (
    <div>
      {/* 目录已生成：总览 + 主题卡片 */}
      {outline && (
        <div>
          {stale && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 14, borderRadius: 8 }}
              message={t('domainKnowledge.wikiReader.staleTitle')}
              description={t('domainKnowledge.wikiReader.staleDesc')}
            />
          )}

          <h2 className="wiki-reader-home-title">
            {t('domainKnowledge.wikiReader.outlineTitle')}
          </h2>

          {outline.overview && (
            <div className="wiki-reader-home-overview">{outline.overview}</div>
          )}
        </div>
      )}

      <div className="wiki-reader-home-grid">
        {topics.map((topic) => {
          const count = countEntries(topic);
          const preview = collectPreviewEntries(topic, 4);
          const title = topic.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : topic.title;
          return (
            <div
              key={topic.id}
              className="wiki-reader-home-card"
              onClick={() => onOpenTopic(topic.id)}
            >
              <div className="wiki-reader-home-card-head">
                <span className="wiki-reader-home-card-title" title={title}>{title}</span>
                <span className="wiki-reader-home-card-count">
                  {t('domainKnowledge.wikiReader.pageCount', { count })}
                </span>
              </div>
              {topic.description && (
                <div className="wiki-reader-home-card-desc">{topic.description}</div>
              )}
              <div className="wiki-reader-home-card-entries">
                {preview.map((entry) => (
                  <div
                    key={entry.path}
                    className="wiki-reader-home-card-entry"
                    title={entry.title}
                    onClick={(event) => {
                      event.stopPropagation();
                      onOpenPage(entry.path);
                    }}
                  >
                    · {entry.title}
                  </div>
                ))}
                {count > preview.length && (
                  <div className="wiki-reader-home-card-more">
                    {t('domainKnowledge.wikiReader.moreEntries', {
                      count: count - preview.length,
                    })}
                  </div>
                )}
              </div>
            </div>
          );
        })}
        {standalone.slice(0, limit).map(page => (
          <button key={page.path} type="button" className="wiki-reader-entry-card"
            data-wiki-entry-path={page.path} onClick={() => onOpenPage(page.path)}>
            <span className="wiki-reader-entry-title"><FileTextOutlined />{page.title}</span>
            {page.description && <span className="wiki-reader-entry-description">{page.description}</span>}
          </button>
        ))}
      </div>
      {standalone.length > limit && <Button type="text" style={{ marginTop: 10 }}
        onClick={() => setLimit(current => current + 30)}>{t('wikiTableReading.showMore')}</Button>}

    </div>
  );
}

/** 取节点下前 N 个条目（跨小节，按 order）。 */
function collectPreviewEntries(node: WikiOutline['topics'][number], limit: number): { path: string; title: string }[] {
  const out: { path: string; title: string }[] = [];
  const walk = (current: WikiOutline['topics'][number]) => {
    for (const entry of current.entries || []) {
      if (out.length >= limit) return;
      out.push({ path: entry.path, title: entry.title });
    }
    for (const child of current.children || []) walk(child);
  };
  walk(node);
  return out;
}
