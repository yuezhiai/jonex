import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Checkbox, Form, Input, Modal, Select, Space, Spin, Typography, message } from 'antd';
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined, EditOutlined, PlusOutlined } from '@ant-design/icons';
import { getWikiCompilationState } from '@/api/domainKnowledge';
import { getLlmWikiSchema, previewWikiComposition, saveLlmWikiSchema } from '@/api/llmWikiSchema';
import type { LlmWikiSchema, WikiCompositionPreview, WikiCompositionPlan } from '@/types/domainKnowledge';
import { asDraft, changeColumns, checkDraft, normalizeDraft, splitLabels, type Draft } from './compositionModel';
import CompositionPreview from './CompositionPreview';
import './wikiComposition.scss';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

const primary = ['auto', 'topic', 'workflow', 'source', 'field', 'custom'];
const secondary = ['none', 'topic', 'workflow', 'source', 'field'];
const organizations = ['auto', 'item', 'topic', 'source', 'object'];
const layouts = ['auto', 'encyclopedia', 'comparison', 'faq', 'custom'];
type Editor = 'sample' | 'columns' | 'rename' | 'sections' | 'add';

export default function JonexWikiCompositionTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();
  const tr = (key: string) => t(`jonexWikiPrompt.${key}`);
  const [schema, setSchema] = useState<LlmWikiSchema | null>(null);
  const [draft, setDraft] = useState(() => asDraft());
  const [loadError, setLoadError] = useState('');
  const [saving, setSaving] = useState(false);
  const [acceptAuto, setAcceptAuto] = useState(false);
  const [pendingTask, setPendingTask] = useState('');
  const [generationError, setGenerationError] = useState('');
  const [description, setDescription] = useState('');
  const [planning, setPlanning] = useState(false);
  const [proposal, setProposal] = useState<Draft>();
  const [sample, setSample] = useState('');
  const [editor, setEditor] = useState<Editor>();
  const [buffer, setBuffer] = useState('');
  const [rename, setRename] = useState('');
  const [result, setResult] = useState<WikiCompositionPreview>();
  const [previewError, setPreviewError] = useState('');
  const [loading, setLoading] = useState(false);
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let active = true;
    setLoadError('');
    setPendingTask('');
    setGenerationError('');
    setResult(undefined);
    getLlmWikiSchema(kbId).then(current => {
      if (!active) return;
      setSchema(current);
      setDraft(asDraft(current.composition));
    }).catch((err: unknown) => {
      if (active) setLoadError(err instanceof Error ? err.message : t('common.loadFailed'));
    });
    return () => { active = false; };
  }, [kbId, t]);

  const composition = useMemo(() => normalizeDraft(draft), [draft]);
  const dirty = acceptAuto || JSON.stringify(composition) !== JSON.stringify(normalizeDraft(asDraft(schema?.composition)));
  const invalid = !dirty && schema?.composition && !schema.composition.plan ? '' : checkDraft(composition);
  const legacy = !!schema?.agents_md_extra && !schema.composition && !acceptAuto;
  const disabled = !canWrite || saving || planning;
  const plan = draft.plan;
  const patchPlan = (patch: Partial<WikiCompositionPlan>) => setDraft({ ...draft, plan: { ...plan, ...patch } });
  const options = (keys: string[], prefix: string) => keys.map(value => ({ value, label: tr(`${prefix}.${value}`) }));

  useEffect(() => {
    if (!schema || invalid || !canWrite) return;
    let active = true;
    setPreviewError('');
    setLoading(true);
    const timer = window.setTimeout(() => {
      const effective = !dirty && schema.composition ? schema.composition : composition;
      previewWikiComposition({ knowledge_base_id: kbId, composition: effective, sample, offset })
        .then(data => {
          if (!active) return;
          if (offset && offset >= data.total) setOffset(0);
          else setResult(data);
        })
        .catch((error: Error) => { if (active) setPreviewError(error.message || t('common.loadFailed')); })
        .finally(() => { if (active) setLoading(false); });
    }, 350);
    return () => { active = false; window.clearTimeout(timer); };
  }, [schema, canWrite, invalid, kbId, composition, dirty, sample, offset, retry, t]);

  // Saving the plan queues asynchronous work. The first preview can still be
  // the preceding publication. Refresh the preview only, preserving unsaved edits.
  useEffect(() => {
    if (!canWrite || !schema || (!result && !pendingTask)) return;
    let active = true;
    let timer: number;
    const parsed = result?.mode === 'parsed';
    const check = async () => {
      let delay = 15000;
      try {
        const state = await getWikiCompilationState(kbId);
        if (!active) return;
        const running = state.tasks.some(task => task.task_id === pendingTask);
        if (pendingTask && !running && ['failed', 'cancelled'].includes(state.last_task_status || '')) {
          setGenerationError(state.last_task_error || tr('generationFailed'));
          setPendingTask('');
          return;
        }
        if (pendingTask && !running && state.last_task_status === 'done' && state.active_bundle) {
          setPendingTask('');
          setRetry(v => v + 1);
          return;
        }
        if ((!parsed && state.active_bundle && state.active_bundle !== result?.revision)
            || (parsed && (state.active_bundle || state.parsed_source_count !== result?.total))) {
          setRetry(v => v + 1);
        }
        if (pendingTask || state.tasks.length) delay = 2500;
      } catch {
        // Transient connection failures must not erase the local draft.
      }
      if (active) timer = window.setTimeout(check, delay);
    };
    timer = window.setTimeout(check, pendingTask ? 1000 : parsed ? 4000 : 15000);
    return () => { active = false; window.clearTimeout(timer); };
  }, [canWrite, kbId, schema, result?.mode, result?.revision, result?.total, pendingTask, t]);

  const propose = async () => {
    if (disabled || !description.trim()) return;
    setPlanning(true);
    try {
      const data = await previewWikiComposition({
        knowledge_base_id: kbId, instruction: description.trim(),
        composition: invalid ? normalizeDraft(asDraft(schema?.composition)) : composition,
      });
      setProposal(asDraft(data.composition));
    } catch (err) {
      message.error(err instanceof Error ? err.message : t('common.loadFailed'));
    } finally {
      setPlanning(false);
    }
  };

  const generate = async () => {
    if (!schema || disabled || invalid) return;
    setSaving(true);
    setGenerationError('');
    try {
      const next = await saveLlmWikiSchema({
        knowledge_base_id: kbId,
        expected_schema_version: schema.schema_version,
        schema_name: schema.schema_name,
        language: schema.language,
        model: schema.model,
        entity_types: [],
        concept_types: [],
        agents_md_extra: schema.agents_md_extra,
        generate: true,
        ...(dirty || (!schema.composition && !legacy) ? { composition } : {}),
      });
      setSchema(next);
      setDraft(asDraft(next.composition));
      setAcceptAuto(false);
      if (next.sync_status !== 'apply_failed') {
        setPendingTask(next.compile_task_id || '');
        message.success(tr(next.compile_task_id ? 'submitted' : 'awaitingSources'));
      }
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  const edit = (kind: Editor, text = '') => {
    setBuffer(text);
    setEditor(kind);
    if (kind === 'rename') setRename(text);
  };
  const applyEditor = () => {
    const values = splitLabels(buffer);
    if (editor === 'sample') {
      setSample(buffer.trim());
      setOffset(0);
    } else if (editor === 'sections') {
      if (checkDraft({ ...asDraft(), plan: { ...asDraft().plan, layout: 'custom', sections: values } })) {
        message.warning(tr('sectionRule'));
        return;
      }
      patchPlan({ layout: 'custom', sections: values });
    } else {
      const columns = editor === 'rename' ? draft.columns.map(c => c === rename ? buffer.trim() : c)
        : editor === 'add' ? [...draft.columns, ...values] : values;
      if (checkDraft({ ...asDraft(), directory: 'custom', columns }) || (editor === 'rename' && values.length !== 1)) {
        message.warning(tr('columnRule'));
        return;
      }
      setDraft(changeColumns({ ...draft, directory: 'custom' }, columns,
        editor === 'rename' ? [rename, buffer.trim()] : undefined));
    }
    setEditor(undefined);
  };
  const move = (index: number, delta: number) => {
    const columns = [...draft.columns];
    const [name] = columns.splice(index, 1);
    columns.splice(index + delta, 0, name);
    setDraft(changeColumns(draft, columns));
  };

  if (loadError) return <Alert showIcon type="error" title={loadError} />;
  if (!schema) return <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>;

  return (
    <section className="wiki-composition">
      {generationError && <Alert type="error" showIcon title={tr('generationFailed')} description={generationError} />}
      <header className="wc-line">
        <h2>{tr('title')}</h2>
        <Typography.Text type="secondary">{tr('intro')}</Typography.Text>
        <Space className="wc-end">
          <Button disabled={disabled} onClick={() => edit('sample', sample)}>{tr('sample')}</Button>
          <Button disabled={disabled} onClick={() => edit('columns', draft.columns.join('\n'))}>{tr('columns')}</Button>
        </Space>
      </header>
      {schema.sync_status === 'apply_failed' &&
        <Alert showIcon type="warning" title={t('llmWikiSchema.applyFailedHint')} />}
      {legacy && <Alert showIcon type={dirty ? 'warning' : 'info'} title={tr(dirty ? 'replaceLegacy' : 'legacy')}
        action={<Button size="small" disabled={disabled} onClick={() => { setDraft(asDraft()); setAcceptAuto(true); }}>
          {tr('useAutomatic')}</Button>} />}
      <Form component="div" layout="vertical" disabled={disabled}>
        <div className="wc-prompt">
          <Input.TextArea aria-label={tr('describe')} placeholder={tr('describe')} value={description}
            onChange={e => setDescription(e.target.value)} maxLength={1500} autoSize={{ minRows: 1, maxRows: 5 }} />
          <Button loading={planning} disabled={disabled || !description.trim()} onClick={propose}>{tr('propose')}</Button>
        </div>
        <div className="wc-selectors">
          <Form.Item label={tr('primary')} htmlFor="wiki-composition-directory">
            <Select id="wiki-composition-directory" value={draft.directory} options={options(primary, 'directory')}
              onChange={directory => setDraft({ ...draft, directory })} />
            {draft.directory === 'field' && <Input maxLength={40} value={plan.field} aria-label={tr('firstField')}
              placeholder={tr('firstField')} onChange={e => patchPlan({ field: e.target.value })} />}
          </Form.Item>
          <Form.Item label={tr('second')} htmlFor="wiki-composition-secondary">
            <Select id="wiki-composition-secondary" value={plan.secondary} options={options(secondary, 'directory')}
              onChange={value => patchPlan({ secondary: value })} />
            {plan.secondary === 'field' && <Input maxLength={40} aria-label={tr('secondField')}
              placeholder={tr('secondField')} value={plan.secondary_field}
              onChange={e => patchPlan({ secondary_field: e.target.value })} />}
          </Form.Item>
          <Form.Item label={tr('articlesLabel')} htmlFor="wiki-composition-articles">
            <Select id="wiki-composition-articles" value={draft.articles} options={options(organizations, 'articles')}
              onChange={articles => setDraft({ ...draft, articles })} />
            {draft.articles === 'object' && <Input maxLength={40} aria-label={tr('objectField')}
              placeholder={tr('objectField')} value={plan.object_field}
              onChange={e => patchPlan({ object_field: e.target.value })} />}
          </Form.Item>
          <Form.Item label={tr('layout')} htmlFor="wiki-composition-layout">
            <Select id="wiki-composition-layout" value={plan.layout} options={options(layouts, 'layouts')}
              onChange={layout => patchPlan({ layout })} />
            {plan.layout === 'custom' && <Button block onClick={() => edit('sections', plan.sections.join('\n'))}>
              {tr('sections')} ({plan.sections.length})</Button>}
          </Form.Item>
        </div>
        {[draft.directory, plan.secondary].includes('field') && <p className="wc-help">{tr('fieldHint')}</p>}
        {draft.articles === 'object' && <div className="wc-help">
          <Checkbox checked={plan.cross_source} onChange={e => patchPlan({ cross_source: e.target.checked })}>
            {tr('crossSource')}
          </Checkbox>
          {tr('objectHint')}
        </div>}
        {draft.directory === 'custom' && (
          <details className="wc-rules" open>
            <summary>{tr('rules')} · {draft.columns.length}</summary>
            <p className="wc-help">{tr('ruleHint')}</p>
            {draft.columns.map((name, index) => {
              const rule = Object.prototype.hasOwnProperty.call(plan.rules, name)
                ? plan.rules[name] : { include: [], exclude: [] };
              return (
                <div className="wc-rule" key={name}>
                  <Button type="text" icon={<EditOutlined />} onClick={() => edit('rename', name)}>{name}</Button>
                  {(['include', 'exclude'] as const).map(kind => (
                    <Select key={kind} mode="tags" aria-label={`${name} ${tr(kind)}`} placeholder={tr(kind)}
                      value={rule[kind]} maxCount={20} tokenSeparators={['，', ',', '、', '\n']} open={false}
                      onChange={(terms: string[]) => patchPlan({ rules: { ...plan.rules,
                        [name]: { ...rule, [kind]: terms.map(v => v.trim()).filter(Boolean) } } })} />
                  ))}
                  <Space size={0}>
                    <Button type="text" aria-label={tr('up')} icon={<ArrowUpOutlined />} disabled={disabled || !index}
                      onClick={() => move(index, -1)} />
                    <Button type="text" aria-label={tr('down')} icon={<ArrowDownOutlined />}
                      disabled={disabled || index === draft.columns.length - 1} onClick={() => move(index, 1)} />
                    <Button type="text" aria-label={tr('remove')} icon={<DeleteOutlined />}
                      onClick={() => setDraft(changeColumns(draft, draft.columns.filter(c => c !== name)))} />
                  </Space>
                </div>
              );
            })}
            <Button type="link" icon={<PlusOutlined />} disabled={disabled || draft.columns.length >= 12}
              onClick={() => edit('add')}>{tr('add')}</Button>
          </details>
        )}
        <div className="wc-line wc-reader">
          <div className="wc-line">
            <label htmlFor="wiki-composition-reader">{tr('readerLabel')}</label>
            <Input style={{ flex: 1 }} id="wiki-composition-reader" value={draft.reader} maxLength={500} placeholder={tr('readerExample')}
            aria-label={tr('readerLabel')}
            onChange={e => setDraft({ ...draft, reader: e.target.value })} />
          </div>
          <Checkbox checked={plan.multiple} onChange={e => patchPlan({ multiple: e.target.checked })}>
            {tr('multiple')}
          </Checkbox>
        </div>
      </Form>
      {invalid && <Alert type="warning" showIcon title={tr(invalid)} />}
      {sample && <Alert type="info" title={tr('sampleOnly')} closable onClose={() => setSample('')} />}
      {!invalid && canWrite && (previewError
        ? <Alert type="warning" title={previewError} action={<Button onClick={() => setRetry(retry + 1)}>
          {t('common.retry')}</Button>} />
        : <Spin spinning={loading}>
          {result && <CompositionPreview kbId={kbId} result={result} draft={composition} update={setDraft}
            disabled={disabled || loading} onSample={() => edit('sample', sample)} onPage={setOffset} />}
        </Spin>)}
      <footer className="wc-line wc-action">
        <Typography.Text type="secondary">{tr('incremental')}</Typography.Text>
        <Space wrap className="wc-end">
          {pendingTask && <Spin size="small" />}
          {pendingTask && <span role="status">{tr('generating')}</span>}
          {!pendingTask && result?.mode === 'published' && <Link to={`/domain-knowledge/${encodeURIComponent(kbId)}?tab=assets`}>{tr('readWiki')}</Link>}
          {dirty && <Button disabled={disabled} onClick={() => {
            setDraft(asDraft(schema.composition)); setAcceptAuto(false);
          }}>{tr('reset')}</Button>}
          <Button type="primary" disabled={disabled || !!invalid || !!pendingTask} loading={saving} onClick={generate}>{tr('generate')}</Button>
        </Space>
      </footer>
      <Modal open={!!editor} title={tr(editor || 'columns')} onCancel={() => setEditor(undefined)}
        onOk={applyEditor} okButtonProps={{ disabled }} okText={tr('apply')} destroyOnHidden>
        <Input.TextArea id="wiki-composition-columns" rows={editor === 'rename' ? 1 : 7} value={buffer}
          maxLength={editor === 'sample' ? 8000 : 850} onChange={e => setBuffer(e.target.value)}
          placeholder={tr(editor === 'sample' ? 'sampleHint' : 'columnExample')} />
        <p>{tr(editor === 'sample' ? 'sampleOnly' : 'pasteHint')}</p>
      </Modal>
      <Modal open={!!proposal} title={tr('proposal')} okText={tr('apply')} okButtonProps={{ disabled }}
        onCancel={() => setProposal(undefined)} onOk={() => {
          if (proposal) { setDraft(proposal); setProposal(undefined); setDescription(''); setOffset(0); }
        }}>
        {proposal && <>
          <p>{tr('primary')} · {proposal.plan.field || tr(`directory.${proposal.directory}`)} {proposal.columns.join('、')}</p>
          <p>{tr('second')} · {proposal.plan.secondary_field || tr(`directory.${proposal.plan.secondary}`)}</p>
          <p>{tr('articlesLabel')} · {tr(`articles.${proposal.articles}`)} {proposal.plan.object_field}</p>
          <p>{tr('layout')} · {tr(`layouts.${proposal.plan.layout}`)} {proposal.plan.sections.join('、')}</p>
          {proposal.plan.cross_source && <Alert type="warning" title={tr('crossSource')} />}
          <p>{proposal.reader}</p>
          <small>{tr('proposalHint')}</small>
        </>}
      </Modal>
    </section>
  );
}
