/** Wiki reading home with a direct article list for older releases without a saved outline. */
import React, { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Card, Tag } from 'antd';
import {
  FileTextOutlined,
} from '@ant-design/icons';
import type { WikiOutline, WikiReaderPage } from '@/types/domainKnowledge';
import { countEntries } from './wikiMarkdown';

interface WikiHomeViewProps {
  pages: WikiReaderPage[];
  standalone: WikiReaderPage[];
  outline: WikiOutline | null;
  stale: boolean;
  generatedAt: string | null;
  onOpenTopic: (nodeId: string) => void;
  onOpenPage: (path: string) => void;
}

export default function WikiHomeView({
  pages,
  standalone,
  outline,
  stale,
  generatedAt,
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

          <div style={{ display: 'flex', alignItems: 'baseline', gap: 12, flexWrap: 'wrap' }}>
            <h2 style={{ margin: 0, fontSize: 22, color: 'var(--yx-brand-dark)' }}>
              {t('domainKnowledge.wikiReader.outlineTitle')}
            </h2>
            <span style={{ color: 'var(--yx-text-muted)', fontSize: 13 }}>
              {t('domainKnowledge.wikiReader.outlineStats', {
                topics: topics.length,
                pages: pages.length,
              })}
            </span>
            {generatedAt && (
              <span style={{ color: '#cbd5e1', fontSize: 12 }}>
                {/* [jonex] 只报生成时间：生成所用的 LLM 模型名属内部实现，不对最终用户暴露 */}
                {t('domainKnowledge.wikiReader.generatedMeta', {
                  time: new Date(generatedAt).toLocaleString(),
                })}
              </span>
            )}
          </div>

          {outline.overview && (
            <div style={{ marginTop: 8, fontSize: 14, color: '#475569', lineHeight: 1.8 }}>{outline.overview}</div>
          )}

        </div>
      )}

      <div style={{ display: 'grid', gap: 14, marginTop: 16,
        gridTemplateColumns: 'repeat(auto-fill, minmax(min(100%, 280px), 1fr))' }}>
            {topics.map((topic) => {
              const count = countEntries(topic);
              const preview = collectPreviewEntries(topic, 4);
              return (
                <Card
                  key={topic.id}
                  hoverable
                  onClick={() => onOpenTopic(topic.id)}
                  style={{
                    borderRadius: 12,
                    border: '1px solid var(--yx-border-light)',
                    opacity: topic.kind === 'unclassified' ? 0.92 : 1,
                  }}
                  styles={{ body: { padding: '16px 18px' } }}
                >
                  <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                    <span title={topic.title} style={{ fontSize: 15, fontWeight: 600, color: 'var(--yx-brand-dark)', flex: 1,
                      minWidth: 0, overflowWrap: 'anywhere', display: '-webkit-box', WebkitBoxOrient: 'vertical',
                      WebkitLineClamp: 2, overflow: 'hidden' }}>
                      {topic.kind === 'unclassified' ? t('domainKnowledge.wikiReader.unclassified') : topic.title}
                    </span>
                    <Tag
                      color={topic.kind === 'unclassified' ? 'default' : 'blue'}
                      style={{ margin: 0, borderRadius: 6 }}
                    >
                      {t('domainKnowledge.wikiReader.pageCount', { count })}
                    </Tag>
                  </div>
                  {topic.description && (
                    <div style={{ fontSize: 12, color: 'var(--yx-text-muted)', marginTop: 6, lineHeight: 1.7 }}>
                      {topic.description}
                    </div>
                  )}
                  <div style={{ marginTop: 10 }}>
                    {preview.map((entry) => (
                      <div
                        key={entry.path}
                        style={{
                          fontSize: 13,
                          color: '#355861',
                          lineHeight: 1.9,
                          whiteSpace: 'nowrap',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                        }}
                        onClick={(event) => {
                          event.stopPropagation();
                          onOpenPage(entry.path);
                        }}
                      >
                        · {entry.title}
                      </div>
                    ))}
                    {count > preview.length && (
                      <div style={{ fontSize: 12, color: '#cbd5e1', marginTop: 4 }}>
                        {t('domainKnowledge.wikiReader.moreEntries', {
                          count: count - preview.length,
                        })}
                      </div>
                    )}
                  </div>
                </Card>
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
