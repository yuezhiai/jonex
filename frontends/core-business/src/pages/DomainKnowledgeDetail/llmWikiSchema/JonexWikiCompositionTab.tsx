import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Form, Input, Select, Space, Spin, Typography, message } from 'antd';
import { getLlmWikiSchema, saveLlmWikiSchema } from '@/api/llmWikiSchema';
import type { LlmWikiSchema, WikiContentComposition } from '@/types/domainKnowledge';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

type Draft = Omit<WikiContentComposition, 'columns'> & { columnNames: string };

const defaultDraft: Draft = { directory: 'auto', articles: 'auto', columnNames: '', reader: '' };

function asDraft(composition?: WikiContentComposition | null): Draft {
  if (!composition) return defaultDraft;
  const { columns, ...fields } = composition;
  return { ...fields, columnNames: columns.join('、') };
}

export default function JonexWikiCompositionTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();
  const [schema, setSchema] = useState<LlmWikiSchema | null>(null);
  const [draft, setDraft] = useState<Draft>(defaultDraft);
  const [loadError, setLoadError] = useState('');
  const [saving, setSaving] = useState(false);
  const [acceptAuto, setAcceptAuto] = useState(false);
  const [submitted, setSubmitted] = useState(false);

  useEffect(() => {
    let active = true;
    setLoadError('');
    getLlmWikiSchema(kbId).then((current) => {
      if (!active) return;
      setSchema(current);
      setDraft(asDraft(current.composition));
    }).catch((err: unknown) => {
      if (active) setLoadError(err instanceof Error ? err.message : t('common.loadFailed'));
    });
    return () => { active = false; };
  }, [kbId, t]);

  const baseline = asDraft(schema?.composition);
  const dirty = acceptAuto || draft.directory !== baseline.directory || draft.articles !== baseline.articles
    || draft.reader.trim() !== baseline.reader || (draft.directory === 'custom' && draft.columnNames !== baseline.columnNames);
  const columns = [...new Set(draft.columnNames.split(/[、,，;；]+/).map((name) => name.trim()).filter(Boolean))];
  const invalidColumns = draft.directory === 'custom'
    && (!columns.length || columns.length > 12 || columns.some((name) => name.length > 40));
  const legacy = !!schema?.agents_md_extra && !schema.composition && !dirty;

  const generate = async () => {
    if (!schema || !canWrite || saving || invalidColumns) return;
    setSaving(true);
    setSubmitted(false);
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
        ...(dirty ? { composition: {
          directory: draft.directory,
          articles: draft.articles,
          columns: draft.directory === 'custom' ? columns : [],
          reader: draft.reader.trim(),
        } } : {}),
      });
      setSchema(next);
      setDraft(asDraft(next.composition));
      setAcceptAuto(false);
      if (next.sync_status !== 'apply_failed') {
        setSubmitted(!!next.compile_task_id);
        message.success(t(next.compile_task_id ? 'jonexWikiPrompt.submitted' : 'jonexWikiPrompt.awaitingSources'));
      }
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.saveFailed'));
    } finally {
      setSaving(false);
    }
  };

  if (loadError) return <Alert showIcon type="error" message={loadError} />;
  if (!schema) return <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>;

  const directoryOptions: WikiContentComposition['directory'][] = ['auto', 'topic', 'workflow', 'custom'];
  const articleOptions: WikiContentComposition['articles'][] = ['auto', 'item', 'topic'];
  const summary = [
    draft.directory === 'auto' ? '' : t(`jonexWikiPrompt.directory.${draft.directory}`),
    draft.articles === 'auto' ? '' : t(`jonexWikiPrompt.articles.${draft.articles}`),
    draft.reader.trim() ? t('jonexWikiPrompt.readerSelected') : '',
  ].filter(Boolean).join(' · ') || t(legacy ? 'jonexWikiPrompt.legacy' : 'jonexWikiPrompt.auto');

  return (
    <section style={{ maxWidth: 660, padding: 24, border: '1px solid var(--yx-border-light)', borderRadius: 8 }}>
      {schema.sync_status === 'apply_failed' && (
        <Alert showIcon type="warning" message={t('llmWikiSchema.applyFailedHint')} style={{ marginBottom: 16 }} />
      )}
      <details>
        <summary style={{ cursor: 'pointer', paddingBlock: 12, borderBlock: '1px solid var(--yx-border-light)' }}>
          <Typography.Text strong>{t('jonexWikiPrompt.title')}</Typography.Text>
          <Typography.Text type="secondary" style={{ marginInlineStart: 12 }}>{summary}</Typography.Text>
        </summary>
        <Form component="div" layout="vertical" disabled={!canWrite || saving} style={{ marginTop: 16 }}>
          {legacy && canWrite && (
            <Button type="link" style={{ paddingInline: 0 }} onClick={() => setAcceptAuto(true)}>
              {t('jonexWikiPrompt.useAutomatic')}
            </Button>
          )}
          <Form.Item label={t('jonexWikiPrompt.directoryLabel')} htmlFor="wiki-composition-directory">
            <Select
              id="wiki-composition-directory"
              value={draft.directory}
              onChange={(directory) => setDraft((current) => ({ ...current, directory }))}
              options={directoryOptions.map((value) => ({ value, label: t(`jonexWikiPrompt.directory.${value}`) }))}
            />
          </Form.Item>
          {draft.directory === 'custom' && (
            <Form.Item
              label={t('jonexWikiPrompt.columnNames')}
              htmlFor="wiki-composition-columns"
              validateStatus={invalidColumns ? 'error' : undefined}
              help={invalidColumns ? t('jonexWikiPrompt.columnRule') : undefined}
            >
              <Input id="wiki-composition-columns" value={draft.columnNames}
                placeholder={t('jonexWikiPrompt.columnExample')}
                onChange={(event) => setDraft((current) => ({ ...current, columnNames: event.target.value }))} />
            </Form.Item>
          )}
          <Form.Item label={t('jonexWikiPrompt.articlesLabel')} htmlFor="wiki-composition-articles">
            <Select
              id="wiki-composition-articles"
              value={draft.articles}
              onChange={(articles) => setDraft((current) => ({ ...current, articles }))}
              options={articleOptions.map((value) => ({ value, label: t(`jonexWikiPrompt.articles.${value}`) }))}
            />
          </Form.Item>
          <Form.Item label={t('jonexWikiPrompt.readerLabel')} htmlFor="wiki-composition-reader">
            <Input.TextArea id="wiki-composition-reader" rows={2} maxLength={500} value={draft.reader}
              placeholder={t('jonexWikiPrompt.readerExample')}
              onChange={(event) => setDraft((current) => ({ ...current, reader: event.target.value }))} />
          </Form.Item>
        </Form>
      </details>
      <Space wrap style={{ justifyContent: 'flex-end', width: '100%', marginTop: 18 }}>
        {submitted && <Link to={`/domain-knowledge/${encodeURIComponent(kbId)}?tab=assets`}>{t('jonexWikiPrompt.readWiki')}</Link>}
        <Button type="primary" disabled={!canWrite || invalidColumns} loading={saving} onClick={generate}>
          {t('jonexWikiPrompt.generate')}
        </Button>
      </Space>
    </section>
  );
}
