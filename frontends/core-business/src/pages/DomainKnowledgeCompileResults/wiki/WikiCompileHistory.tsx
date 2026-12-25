import { useEffect, useState } from 'react';
import { Alert, Button, Drawer, Empty, Modal, Select, Space, Spin } from 'antd';
import { restoreWikiPublication } from '@/api/wikiAuthoredEdit';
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

const names = { full: '全量编译', incremental: '增量编译', edit: '人工编辑', outline: '目录调整', decision: '知识核对', authored: '人工发布' };
export function duration(ms?: number | null) {
  if (ms == null) return '未记录';
  if (ms < 1000) return ms + ' 毫秒';
  if (ms < 60000) return (ms / 1000).toFixed(2) + ' 秒';
  return Math.floor(ms / 60000) + ' 分 ' + Math.floor((ms % 60000) / 1000) + ' 秒';
}

export default function WikiCompileHistory({ kbId, documentId, currentUsage, onRestored, disabled, onOpen }: {
  onRestored?: (sha: string) => void;
  onOpen?: (sha: string) => void;
  disabled?: boolean;
  kbId: string;
  documentId: string;
  currentUsage?: { revision: string; usage: WikiCompileUsage };
}) {
  const { t, i18n } = useTranslation();
  const [open, setOpen] = useState(false);
  const [versions, setVersions] = useState<WikiCompilePublication[] | null>(null);
  const [error, setError] = useState(false);
  const [viewing, setViewing] = useState<WikiCompilePublication | null>(null);
  const [target, setTarget] = useState<WikiCompilePublication & { expected: string }>();
  const [restoring, setRestoring] = useState(false);
  const [failure, setFailure] = useState('');
  const active = versions?.find(v => v.active);
  async function restore() {
    if (!active || !target || !onRestored || disabled || restoring) return;
    setRestoring(true);
    try {
      const result = await restoreWikiPublication(kbId, target.expected, target.bundle_sha);
      if (result.bundle_sha !== target.bundle_sha) throw new Error('版本已变化，请重新打开编译记录');
      setTarget(undefined);
      setOpen(false);
      onRestored(target.bundle_sha);
    } catch (e) {
      setFailure(e instanceof Error ? e.message : '恢复失败，请刷新记录后重试');
    } finally { setRestoring(false); }
  }
  const caption = t('domainKnowledge.wikiReader.history.title');
  const usage = currentUsage && versions?.some((item) => item.active && item.bundle_sha === currentUsage.revision)
    ? currentUsage.usage : undefined;
  const number = (value: number) => value.toLocaleString(i18n.language);

  useEffect(() => {
    if (!open) return;
    let active = true;
    let timer: number | undefined;
    function refresh(first: boolean) {
      getWikiCompileHistory(kbId)
        .then((result) => {
          if (!active) return;
          const rows = result.versions || [];
          setVersions(rows);
          if (rows.some(row => row.active && row.review?.state === 'checking')) {
            timer = window.setTimeout(() => refresh(false), 4000);
          }
        })
        .catch(() => { if (active && first) setError(true); });
    }
    refresh(true);
    return () => { active = false; window.clearTimeout(timer); };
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
        title={viewing ? '版本预览 · ' + viewing.bundle_sha.slice(0, 10) : '编译与发布记录'}
        open={open}
        onClose={() => { if (!restoring) setOpen(false); }}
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
          <div className="wiki-releases">
            <p>保留当前版和上一版。用量按本次整库任务计，后台核对单独列出。</p>
            {versions.map(item => (
              <section key={item.bundle_sha} data-current={item.active}>
                <header>
                  <strong>{item.active ? '当前版' : '上一版'}</strong>
                  <span>{item.kind ? names[item.kind] : '发布版本'}</span>
                  <code title={item.bundle_sha}>{item.bundle_sha.slice(0, 10)}</code>
                </header>
                <p>{item.published_at ? new Date(item.published_at).toLocaleString(i18n.language) : '时间未记录'}
                  {item.source_count != null && ' · ' + item.source_count + ' 份来源'}
                  {!!item.article_count && ' · 修改 ' + item.article_count + ' 篇'}
                  {item.outline_changed && ' · 目录已调整'}</p>
                <dl>
                  <div><dt>{['full', 'incremental'].includes(item.kind || '') ? '整库编译耗时' : '发布耗时'}</dt><dd>{duration(item.wall_ms)}</dd></div>
                  <div><dt>{['full', 'incremental'].includes(item.kind || '') ? '整库编译 Token' : '发布 Token'}{item.usage?.partial && '（部分计量）'}</dt><dd>{item.usage ? number(item.usage.tokens) : '未记录'}</dd></div>
                </dl>
                {item.usage?.input != null && item.usage.output != null &&
                  <p>输入 {number(item.usage.input)} · 输出 {number(item.usage.output)}</p>}
                {item.review && <p>后台核对 · {item.review.state === 'checking' ? (item.active ? '进行中' : '切换时未完成') : item.review.state === 'unavailable' ? '暂不可用'
                  : item.review.state !== 'ready' || item.review.truncated ? '部分完成' : '已完成'}
                  {item.review.elapsed_ms != null && ' · ' + duration(item.review.elapsed_ms)}
                  {' · '}{item.review.tokens == null ? '用量待确认' : number(item.review.tokens) + ' Token'}</p>}
                <footer>
                  {item.preview === false ? <small>包含已被更正的内容，普通预览已暂停</small> :
                    <Button onClick={() => {
                      if (!item.active && onOpen && !disabled) { setOpen(false); onOpen(item.bundle_sha); }
                      else setViewing(item);
                    }}>{t('domainKnowledge.wikiReader.history.open')}</Button>}
                  {!item.active && onRestored && active && !documentId &&
                    <Button disabled={disabled} onClick={() => { setFailure(''); setTarget({ ...item, expected: active.bundle_sha }); }}>恢复此版本</Button>}
                </footer>
              </section>
            ))}
          </div>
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
      <Modal title="恢复整个知识库到上一版？" open={!!target} confirmLoading={restoring}
        okText="确认恢复" cancelText="取消" onOk={() => void restore()} onCancel={() => { if (!restoring) setTarget(undefined); }}>
        <p>将从 {active?.bundle_sha.slice(0, 10)} 切换到 {target?.bundle_sha.slice(0, 10)}。目录、正文、检索和问答一起切换，当前版将成为可恢复的上一版。</p>
        <p>原始文件与未发布的草稿会保留。后续增量编译仍会使用知识库中的来源。</p>
        {failure && <Alert type="error" title={failure} showIcon />}
      </Modal>
    </>
  );
}
