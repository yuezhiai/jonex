import { useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Empty, Pagination, Select, Space, Tag, Typography } from 'antd';
import { FileTextOutlined, FolderOpenOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import type { WikiCompositionPreview } from '@/types/domainKnowledge';
import { previewWikiComposition } from '@/api/llmWikiSchema';
import { previewGroups, type Draft } from './compositionModel';

interface Props {
  kbId: string;
  draft: Draft;
  result: WikiCompositionPreview;
  update: (draft: Draft) => void;
  onPage: (offset: number) => void;
  onSample: () => void;
  disabled: boolean;
}

export default function CompositionPreview({ kbId, draft, result, update, onPage, onSample, disabled }: Props) {
  const { t } = useTranslation(undefined, { keyPrefix: 'jonexWikiPrompt' });
  const [selected, setSelected] = useState('');
  const { items, mode, total, offset, page_size: size } = result;
  const groups = useMemo(() => previewGroups(items, draft.columns), [items, draft.columns]);
  const article = items.find(item => item.path === selected) || items[0];
  const sequence = useRef(0);
  const [trial, setTrial] = useState<WikiCompositionPreview['trial']>();
  const [writing, setWriting] = useState(false);
  const [failure, setFailure] = useState('');
  useEffect(() => {
    setTrial(undefined);
    setFailure('');
    setWriting(false);
    return () => { sequence.current += 1; };
  }, [article?.path, result, draft]);

  const tryWriting = async () => {
    const token = ++sequence.current;
    setFailure('');
    setWriting(true);
    try {
      const data = await previewWikiComposition({
        knowledge_base_id: kbId, composition: result.composition, trial_path: article.path,
        revision: result.revision || undefined, offset,
      });
      if (token === sequence.current && data.trial?.path === article.path) setTrial(data.trial);
    } catch (error) {
      if (token === sequence.current) setFailure(error instanceof Error ? error.message : t('trialFailed'));
    } finally {
      if (token === sequence.current) setWriting(false);
    }
  };
  const plan = draft.plan;
  const unsorted = items.filter(item => item.routes.some(route => route.primary === '待归类')).length;
  const shared = items.filter(item => item.routes.length > 1).length;
  const setMembership = (names: string[]) => {
    const pins = { ...plan.pins };
    if (names.length) pins[article.path] = names;
    else delete pins[article.path];
    update({ ...draft, plan: { ...plan, pins } });
  };
  const label = (name: string) => name === '待归类' ? t('unsorted') : name;
  return (
    <section className="wc-preview">
      <header className="wc-line">
        <strong>{t('preview')}</strong>
        <Typography.Text type="secondary">{t(mode, { count: total })}</Typography.Text>
        <span className="wc-end">{t('counts', { count: items.length, shared, unsorted })}</span>
      </header>
      {!items.length ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('noArticles')}>
          <Button onClick={onSample} disabled={disabled}>{t('sample')}</Button>
        </Empty>
      ) : (
        <div className="wc-book">
          <nav className="wc-tree" aria-label={t('preview')}>
            {Array.from(groups, ([primary, children]) => (
              <details key={primary} open>
                <summary><FolderOpenOutlined /> {label(primary)}
                  <span>{Array.from(children.values()).reduce((n, group) => n + group.length, 0)}</span>
                </summary>
                {Array.from(children, ([secondary, members]) => (
                  <div key={secondary}>
                    {secondary && <div className="wc-sub">{label(secondary)}</div>}
                    {members.map(item => (
                      <button type="button" key={item.path} onClick={() => setSelected(item.path)}
                        aria-current={item.path === article.path ? 'page' : undefined}>
                        <FileTextOutlined />{item.title}{item.path === 'sample' && <Tag>{t('trial')}</Tag>}
                      </button>
                    ))}
                  </div>
                ))}
              </details>
            ))}
          </nav>
          <article aria-live="polite">
            <div className="wc-line">
              <Typography.Text type="secondary">{article.path === 'sample' ? t('trial')
                : article.source || t('article')}</Typography.Text>
              {article.truncated && <Tag>{t('partial')}</Tag>}
            </div>
            <h3>{article.title}</h3>
            {article.manual.length > 0 && <Alert type="info" title={t('manual')}
              description={article.manual.join(' · ')} />}
            <div className="wc-routes">
              {article.routes.map(r => <div key={r.primary}>
                <b>{[label(r.primary), label(r.secondary)].filter(Boolean).join(' / ')}</b>
                <span>{r.reason}</span>
              </div>)}
            </div>
            {draft.directory === 'custom' && article.path.startsWith('articles/authored/') && !article.manual.length && (
              <Space wrap>
                <Select aria-label={t('pin')} disabled={disabled} style={{ minWidth: 190 }}
                  mode={plan.multiple ? 'multiple' : undefined}
                  placeholder={t('pin')} allowClear
                  value={plan.multiple ? plan.pins[article.path] || [] : plan.pins[article.path]?.[0]}
                  options={draft.columns.map(value => ({ value, label: value }))}
                  onChange={(value: string | string[] | undefined) => setMembership(
                    typeof value === 'string' ? [value] : value || [])} />
                {!!plan.pins[article.path] && <Button type="link" disabled={disabled}
                  onClick={() => setMembership([])}>{t('unpin')}</Button>}
              </Space>
            )}
            <div className="wc-line" style={{ marginTop: 16 }}>
              <strong>{article.path === 'sample' ? t('sampleExcerpt')
                : t(mode === 'published' ? 'articleExcerpt' : 'read')}</strong>
              {article.path !== 'sample' && <Button size="small" className="wc-end" disabled={disabled}
                loading={writing} onClick={tryWriting}>{t('trialWrite')}</Button>}
            </div>
            {failure && <Alert type="warning" title={failure} />}
            {trial && <section className="wc-draft">
              <Tag>{t('trialOnly')}</Tag>{trial.partial && <Tag>{t('partialDraft')}</Tag>}
              {trial.sections.map((section, index) => (
                <div key={index}>
                  {section.heading && <h4>{section.heading}</h4>}
                  <p className="wc-excerpt">{section.text}</p>
                  <details><summary>{t('showQuote')}</summary><blockquote>{section.quote}</blockquote></details>
                </div>
              ))}
            </section>}
            <p className="wc-excerpt">{article.excerpt}</p>
            {plan.layout !== 'auto' && (
              <div className="wc-template">
                <strong>{t('layout')} · {t(`layouts.${plan.layout}`)}</strong>
                {plan.layout === 'custom'
                  ? plan.sections.map(section => (
                    <div key={section}>{section} <small>{article.headings.includes(section)
                      ? t('existing') : t('unsupported')}</small></div>
                  ))
                  : <p>{t(`hints.${plan.layout}`)}</p>}
              </div>
            )}
          </article>
        </div>
      )}
      <footer className="wc-line">
        <small>{t('previewNote')}</small>
        {total > size && <Pagination size="small" current={1 + Math.floor(offset / size)} total={total}
          pageSize={size} showSizeChanger={false} onChange={page => onPage((page - 1) * size)} />}
      </footer>
    </section>
  );
}
