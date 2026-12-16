import { useEffect, useState } from 'react';
import { Alert, Button, Drawer, Empty, Flex, Select, Space, Spin, Tag, Typography } from 'antd';
import { HistoryOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import MarkdownContent from '@/components/MarkdownContent';
import { splitWikiSection } from '@/components/wikiSection';
import { getWikiCompileHistory } from '@/api/wikiReader';
import type { WikiCompilePublication } from '@/api/wikiReader';
import type { WikiCompileUsage } from '@/types/domainKnowledge';
import { normalizeWikiPath, resolveWikiLinks } from './wikiMarkdown';

function RetainedPublication({ kbId, documentId, publication }: {
  kbId: string;
  documentId: string;
  publication: WikiCompilePublication;
}) {
  const { t } = useTranslation();
  const revision = publication.bundle_sha;
  const [pages, setPages] = useState<{ path: string; title: string }[] | null>(null);
  const [selectedPath, setSelectedPath] = useState('');
  const [page, setPage] = useState<{ path: string; content: string } | null>(null);
  const [error, setError] = useState(false);
  const [pageError, setPageError] = useState(false);

  useEffect(() => {
    let active = true;
    getWikiCompileHistory(kbId, { revision, document_id: documentId })
      .then((result) => {
        if (!active) return;
        if (result.revision !== revision || !result.pages) {
          setError(true);
          return;
        }
        setPages(result.pages);
        setSelectedPath(result.pages[0]?.path || '');
      })
      .catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [kbId, documentId, revision]);

  useEffect(() => {
    if (!selectedPath) return;
    let active = true;
    setPageError(false);
    setPage(null);
    getWikiCompileHistory(kbId, { revision, document_id: documentId, path: selectedPath })
      .then((result) => {
        if (!active) return;
        if (result.revision !== revision || result.page?.path !== selectedPath) {
          setPageError(true);
          return;
        }
        setPage(result.page);
      })
      .catch(() => { if (active) setPageError(true); });
    return () => { active = false; };
  }, [kbId, documentId, revision, selectedPath]);

  if (error) return <Alert type="warning" showIcon title={t('domainKnowledge.wikiReader.history.unavailable')} />;
  if (!pages) return <Spin />;
  if (!pages.length) return <Empty description={t('domainKnowledge.wikiReader.history.noPages')} />;

  const selectPage = (target: string) => {
    const path = splitWikiSection(target).path;
    if (pages.some((item) => item.path === path)) setSelectedPath(path);
  };
  const content = page?.path === selectedPath ? resolveWikiLinks(page.content, (target) => {
    const { path: targetPath } = splitWikiSection(target.trim());
    const direct = normalizeWikiPath(selectedPath, targetPath);
    const relative = normalizeWikiPath(selectedPath, `./${targetPath}`);
    return pages.find((item) => item.path === direct)?.path
      ?? pages.find((item) => item.path === relative)?.path ?? null;
  }).markdown : null;
  return (
    <Space orientation="vertical" size="middle" style={{ width: '100%' }}>
      <Select
        aria-label={t('domainKnowledge.wikiReader.history.selectPage')}
        showSearch={{ optionFilterProp: 'label' }}
        value={selectedPath}
        onChange={selectPage}
        options={pages.map(({ path, title }) => ({ value: path, label: title }))}
        style={{ width: '100%' }}
      />
      {pageError
        ? <Alert type="warning" showIcon title={t('domainKnowledge.wikiReader.history.unavailable')} />
        : content === null ? <Spin /> : <MarkdownContent content={content} onInternalLink={selectPage} wikiMath authoredAssets={{ kbId, revision }} />}
    </Space>
  );
}

export default function WikiCompileHistory({ kbId, documentId, currentUsage }: {
  kbId: string;
  documentId: string;
  currentUsage?: { revision: string; usage: WikiCompileUsage };
}) {
  const { t, i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const [versions, setVersions] = useState<WikiCompilePublication[] | null>(null);
  const [error, setError] = useState(false);
  const [viewing, setViewing] = useState<WikiCompilePublication | null>(null);
  const caption = t('domainKnowledge.wikiReader.history.title');
  const usage = currentUsage && versions?.some((item) => item.active && item.bundle_sha === currentUsage.revision)
    ? currentUsage.usage : undefined;
  const number = (value: number) => value.toLocaleString(i18n.language);

  useEffect(() => {
    if (!open) return;
    let active = true;
    getWikiCompileHistory(kbId)
      .then((result) => { if (active) setVersions(result.versions || []); })
      .catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [kbId, open]);

  return (
    <>
      <Button size="small" icon={<HistoryOutlined aria-hidden="true" />} onClick={() => {
        setVersions(null);
        setError(false);
        setViewing(null);
        setOpen(true);
      }}>{caption}</Button>
      <Drawer
        title={viewing ? t('domainKnowledge.wikiReader.history.publication', { sha: viewing.bundle_sha.slice(0, 12) }) : caption}
        open={open}
        onClose={() => setOpen(false)}
        size="large"
        styles={{ wrapper: { maxWidth: '100vw' } }}
        destroyOnHidden
        extra={viewing && <Button size="small" onClick={() => setViewing(null)}>{caption}</Button>}
      >
        {viewing ? (
          <RetainedPublication key={viewing.bundle_sha} kbId={kbId} documentId={documentId} publication={viewing} />
        ) : error ? (
          <Alert type="warning" showIcon title={t('common.loadFailed')} />
        ) : versions === null ? <Spin /> : versions.length === 0 ? (
          <Empty description={t('domainKnowledge.wikiReader.history.empty')} />
        ) : (
          <ul style={{ margin: 0, padding: 0, listStyle: 'none' }}>
            {versions.map((item) => (
              <li key={item.bundle_sha} style={{ paddingBlock: 12, borderBottom: '1px solid var(--yx-border)' }}>
                <Flex align="center" justify="space-between" gap={12} wrap>
                  <Space orientation="vertical" size={4}>
                    <Space size={8} wrap>
                      <Typography.Text code>{item.bundle_sha.slice(0, 12)}</Typography.Text>
                      {item.active && <Tag color="blue">{t('domainKnowledge.wikiReader.history.current')}</Tag>}
                    </Space>
                    <Space size={[12, 0]} wrap>
                      {item.published_at && <Typography.Text type="secondary">
                        {new Date(item.published_at).toLocaleString(i18n.language)}
                      </Typography.Text>}
                      {typeof item.source_count === 'number' && <span>
                        {t('domainKnowledge.wikiReader.history.sources', { total: item.source_count })}
                      </span>}
                      <span>{item.usage
                        ? t(item.usage.partial
                          ? 'domainKnowledge.wikiReader.history.partialUsage'
                          : 'domainKnowledge.wikiReader.history.usage',
                        { tokens: number(item.usage.tokens) })
                        : t('domainKnowledge.wikiReader.history.unknownUsage')}</span>
                    </Space>
                  </Space>
                  <Button type="link" onClick={() => setViewing(item)}>
                    {t('domainKnowledge.wikiReader.history.open')}
                  </Button>
                </Flex>
              </li>
            ))}
          </ul>
        )}
        {!viewing && usage && (
          <details>
            <summary>{t('domainKnowledge.wikiReader.compileUsage', {
              understanding: number(usage.understanding_input), writing: number(usage.writing_input),
              recovered: usage.recovered.length,
            })}</summary>
            <p>{t('domainKnowledge.wikiReader.compileUsageLimits', {
              main: number(usage.batch_input_limit), final: number(usage.batch_final_input_limit),
              unknown: usage.understanding_unknown_requests,
            })}</p>
            <ul>
              {usage.batches.map((batch) => (
                <li key={batch.name}>{batch.name}{' · '}{t('domainKnowledge.wikiReader.compileUsageBatch', {
                  main: number(batch.input), estimated: number(batch.estimated_input),
                  final: number(batch.final_input), estimatedFinal: number(batch.estimated_final_input),
                })}</li>
              ))}
              {usage.recovered.map((batch) => (
                <li key={batch.batch}>{batch.batch}{' · '}{batch.mode}{' · '}{batch.reason}</li>
              ))}
            </ul>
          </details>
        )}
      </Drawer>
    </>
  );
}
