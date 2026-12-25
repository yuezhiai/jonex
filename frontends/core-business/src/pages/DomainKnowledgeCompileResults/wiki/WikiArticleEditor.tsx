import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Drawer, Flex, Input, InputNumber, Popover, Segmented, Select, Space, Tooltip } from 'antd';
import { FileSearchOutlined } from '@ant-design/icons';
import WikiGuidePanel from './WikiGuidePanel';
import { BoldOutlined, LinkOutlined, PictureOutlined, PlusOutlined, RedoOutlined, TableOutlined, UndoOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { uploadWikiDraftAsset, type WikiEditableArticle, type WikiEditConflict } from '@/api/wikiAuthoredEdit';
import { ArticleTables } from './WikiTableReader';
import type { WikiPageContent } from '@/types/domainKnowledge';
import WikiArticleBlocks, { replaceWikiRange, wikiImageMarkdown } from './WikiArticleBlocks';

export function withWikiTitle(markdown: string, title: string): string {
  const lineEnding = markdown.includes('\r\n') ? '\r\n' : '\n';
  const frontmatter = /^(?:\uFEFF)?---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/.exec(markdown);
  const offset = frontmatter?.[0].length ?? 0;
  const metadata = markdown.slice(0, offset);
  const body = markdown.slice(offset);
  const updated = /^\s*#(?:[ \t]+)[^\r\n]+/.test(body)
    ? body.replace(/^(\s*#)[ \t]+[^\r\n]+/, (_, marker) => `${marker} ${title}`)
    : `# ${title}${lineEnding}${lineEnding}${body}`;
  return metadata + updated;
}

// The input normalizes CRLF to LF. Map the one edited span back into the source
// so unchanged blocks retain their original line endings and whitespace.
export function editWikiMarkdown(previous: string, input: string): string {
  const normal = previous.replace(/\r\n?/g, '\n');
  if (normal === input) return previous;
  let start = 0;
  while (start < normal.length && start < input.length && normal[start] === input[start]) start++;
  let end = normal.length;
  let inputEnd = input.length;
  while (end > start && inputEnd > start && normal[end - 1] === input[inputEnd - 1]) {
    end--;
    inputEnd--;
  }
  let added = input.slice(start, inputEnd);
  if (previous.includes('\r\n') && !previous.replace(/\r\n/g, '').includes('\n')) added = added.replace(/\n/g, '\r\n');
  const lineEndings = Array.from(previous.matchAll(/\r\n|\r|\n/g));
  const originalOffset = (position: number) => {
    let offset = position;
    for (const ending of lineEndings) {
      if (ending.index >= offset) break;
      if (ending[0] === '\r\n') offset++;
    }
    return offset;
  };
  return previous.slice(0, originalOffset(start)) + added + previous.slice(originalOffset(end));
}

export interface WikiArticleEdit {
  article: WikiEditableArticle;
  title: string;
  markdown: string;
  resolved: string[];
  resolutions?: WikiEditableArticle['resolutions'];
  intent?: WikiEditableArticle['intent'];
  operations?: WikiEditableArticle['operations'];
}

export default function WikiArticleEditor({ kbId, value, disabled, onChange: apply, tables }: {
  tables?: WikiPageContent['articleTables'];
  kbId: string;
  value: WikiArticleEdit;
  disabled: boolean;
  onChange: (value: WikiArticleEdit) => void;
}) {
  const { t } = useTranslation();
  const input = useRef<HTMLTextAreaElement>(null);
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const [mode, setMode] = useState<'blocks' | 'markdown'>('blocks');
  const [guide, setGuide] = useState<{ selected?: string }>();
  const [imageOpen, setImageOpen] = useState(false);
  const [linkOpen, setLinkOpen] = useState(false);
  const [tableOpen, setTableOpen] = useState(false);
  const [tableColumns, setTableColumns] = useState(2);
  const [tableRows, setTableRows] = useState(2);
  const [file, setFile] = useState<File>();
  const [caption, setCaption] = useState('');
  const [width, setWidth] = useState<number | null>();
  const [destination, setDestination] = useState('');
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState('');
  const selection = useRef({ start: value.markdown.length, end: value.markdown.length });
  const blockEnd = useRef(value.markdown.length);
  // Keep undo across autosaves, but never restore obsolete server revisions
  // or hold a full copy of the server article for each typing burst.
  type Snapshot = Omit<WikiArticleEdit, 'article'>;
  const past = useRef<Snapshot[]>([]);
  const future = useRef<Snapshot[]>([]);
  const typing = useRef<{ field: Element; at: number } | null>(null);
  function snapshot(): Snapshot {
    const { article, ...draft } = value;
    return draft;
  }
  function onChange(next: WikiArticleEdit) {
    const field = document.activeElement;
    const now = Date.now();
    const text = field instanceof HTMLTextAreaElement && !field.readOnly;
    if (!text || typing.current?.field !== field || now - typing.current.at > 700) {
      const history = past.current;
      history.push(snapshot());
      const max = Math.min(36, Math.max(2, Math.floor(3000000 / Math.max(1, value.markdown.length))));
      if (history.length > max) history.splice(0, history.length - max);
    }
    typing.current = text ? { field, at: now } : null;
    future.current = [];
    apply(next);
  }
  function travel(back: boolean) {
    const target = (back ? past : future).current.pop();
    if (!target) return;
    (back ? future : past).current.push(snapshot());
    typing.current = null;
    const pos = Math.min(selection.current.start, target.markdown.length);
    selection.current = { start: pos, end: pos };
    blockEnd.current = Math.min(blockEnd.current, target.markdown.length);
    apply({ ...target, article: value.article });
  }

  function rememberSelection() {
    if (input.current) selection.current = { start: input.current.selectionStart, end: input.current.selectionEnd };
  }

  function insert(text: (selected: string) => string, block = false) {
    if (mode === 'blocks') {
      const anchor = Math.min(blockEnd.current, value.markdown.length);
      const { start, end } = block ? { start: anchor, end: anchor } : selection.current;
      const added = text(value.markdown.slice(start, end));
      const next = replaceWikiRange(value.markdown, { start, end }, added);
      const nextPosition = end + next.length - value.markdown.length;
      selection.current = { start: nextPosition, end: nextPosition };
      blockEnd.current = nextPosition;
      onChange({ ...value, markdown: next });
      return;
    }
    if (!input.current) return;
    const current = input.current.value;
    const { start, end } = selection.current;
    const added = text(current.slice(start, end));
    const nextPosition = start + added.length;
    selection.current = { start: nextPosition, end: nextPosition };
    onChange({ ...value, markdown: editWikiMarkdown(value.markdown, current.slice(0, start) + added + current.slice(end)) });
    requestAnimationFrame(() => {
      input.current?.focus();
      input.current?.setSelectionRange(nextPosition, nextPosition);
    });
  }

  async function insertImage() {
    if (!file) return;
    setUploading(true);
    setError('');
    try {
      const { markdown_url } = await uploadWikiDraftAsset(kbId, file);
      if (!mounted.current) return;
      const description = caption.trim() || file.name;
      insert(() => `\n\n${wikiImageMarkdown(markdown_url, description, width)}\n\n`, true);
      setImageOpen(false);
      setFile(undefined);
      setCaption('');
      setWidth(null);
    } catch (err) {
      if (mounted.current) setError(err instanceof Error ? err.message : t('common.operationFailed'));
    } finally {
      if (mounted.current) setUploading(false);
    }
  }

  function resolve(conflict: WikiEditConflict, action: 'source' | 'human' | 'manual') {
    let markdown = value.markdown;
    if (action === 'source') {
      const index = markdown.indexOf(conflict.human);
      if (!conflict.human || index < 0 || markdown.indexOf(conflict.human, index + conflict.human.length) >= 0) {
        setError(t('wikiEditing.resolveLocation'));
        return;
      }
      markdown = markdown.slice(0, index) + conflict.incoming + markdown.slice(index + conflict.human.length);
    }
    setError('');
    if (action === 'manual' && (!conflict.human || markdown.includes(conflict.human) || markdown === value.article.markdown)) {
      setError('请先修改对应段落，再确认自行修改。');
      setMode('markdown');
      requestAnimationFrame(() => input.current?.focus());
      return;
    }
    onChange({ ...value, markdown, resolutions: { ...value.resolutions, [conflict.id]: action },
      resolved: [...value.resolved, conflict.id] });
  }

  const readOnly = disabled || uploading;
  const conflicts = (value.article.conflicts || []).filter((conflict) => !value.resolved.includes(conflict.id));
  return (
    <section className="wiki-article-edit">
      {error && <Alert type="error" showIcon title={error} />}
      {conflicts.map((conflict) => (
        <Alert key={conflict.id} type="warning" showIcon title={t('wikiEditing.conflictTitle')} description={
          <>
            <dl className="wiki-edit-conflict">
              <div><dt>{t('wikiEditing.originalText')}</dt><dd>{conflict.base}</dd></div>
              <div><dt>{t('wikiEditing.authoredText')}</dt><dd>{conflict.human}</dd></div>
              <div><dt>{t('wikiEditing.incomingText')}</dt><dd>{conflict.incoming}</dd></div>
            </dl>
            <Space wrap>
              <Button size="small" disabled={readOnly} onClick={() => resolve(conflict, 'source')}>{t('wikiEditing.adoptSource')}</Button>
              <Button size="small" disabled={readOnly} onClick={() => resolve(conflict, 'human')}>{t('wikiEditing.keepAuthored')}</Button>
              <Button size="small" disabled={readOnly} onClick={() => resolve(conflict, 'manual')}>{t('wikiEditing.editManually')}</Button>
            </Space>
          </>
        } />
      ))}
      <label className="wiki-edit-field wiki-edit-title">
        <Input.TextArea variant="borderless" autoSize placeholder="文章标题" aria-label={t('wikiEditing.title')} disabled={readOnly} value={value.title} maxLength={250}
          onKeyDown={event => { if (event.key === 'Enter' && !event.nativeEvent.isComposing) event.preventDefault(); }}
          onChange={(event) => onChange({ ...value, title: event.target.value.replace(/[\r\n]+/g, ' ') })} />
      </label>
      <div className="wiki-write-tools">
      <div className="wiki-write-options">
        <Button className="wiki-guide-launch" aria-label="核对与试问" size="small" type="text" icon={<FileSearchOutlined />}
          disabled={readOnly} onMouseDown={e => e.preventDefault()} onClick={() => {
            const { start, end } = selection.current;
            const selected = (mode === 'markdown' && input.current
              ? input.current.value : value.markdown).slice(start, end).trim();
            setGuide({ selected: selected && value.markdown.includes(selected) ? selected : undefined });
          }}>核对与试问</Button>
        <Tooltip title={value.intent === 'editorial' ? '保留来源中的事实。表格修改仍会更正事实。'
          : value.intent === 'rule' ? '即使来源追平也保留此决定，有新差异时再核对。' : '更正可唯一定位的事实。来源追平后恢复跟随。'}>
          <Select size="small" variant="borderless" disabled={readOnly} aria-label="修改用途" value={value.intent || 'correct'}
            onChange={intent => onChange({ ...value, intent })} options={[
              { label: '更正事实', value: 'correct' }, { label: '只改措辞', value: 'editorial' }, { label: '持续采用', value: 'rule' }]} />
        </Tooltip>
      <Segmented<'blocks' | 'markdown'> value={mode} disabled={readOnly} size="small"
        aria-label={t('wikiEditing.editorMode')}
        options={[{ value: 'blocks', label: '正文' }, { value: 'markdown', label: t('wikiEditing.markdown') }]}
        onChange={(next) => {
          setMode(next);
          selection.current = { start: value.markdown.length, end: value.markdown.length };
          blockEnd.current = value.markdown.length;
        }} />
      </div>
      <Flex className="wiki-edit-toolbar" gap={4} wrap align="center" role="toolbar" aria-label={t('wikiEditing.format')}>
        <Button size="small" type="text" aria-label="撤销修改" title="撤销修改" icon={<UndoOutlined />}
          disabled={readOnly || !past.current.length} onClick={() => travel(true)} />
        <Button size="small" type="text" aria-label="重做修改" title="重做修改" icon={<RedoOutlined />}
          disabled={readOnly || !future.current.length} onClick={() => travel(false)} />
        <Button type="text" size="small" icon={<PlusOutlined />} disabled={readOnly} onClick={() =>
          insert(() => `\n\n${t('wikiEditing.newParagraph')}\n\n`, true)}>
          {t('wikiEditing.addParagraph')}
        </Button>
        <Button type="text" size="small" icon={<BoldOutlined />} disabled={readOnly} onClick={() => insert((text) => `**${text || t('wikiEditing.text')}**`)}>
          {t('wikiEditing.bold')}
        </Button>
        <Popover trigger="click" open={linkOpen} destroyOnHidden onOpenChange={(next) => {
          if (next) { rememberSelection(); setImageOpen(false); setTableOpen(false); }
          setLinkOpen(next);
        }}
          content={
            <Space.Compact>
              <Input aria-label={t('wikiEditing.linkTarget')} placeholder={t('wikiEditing.linkTarget')}
                value={destination} onChange={(event) => setDestination(event.target.value)} />
              <Button aria-label={t('wikiEditing.insertLink')} disabled={!destination.trim()} onClick={() => {
                const target = destination.trim().replace(/[\s()]/g, (char) => encodeURIComponent(char));
                insert((text) => `[${text || t('wikiEditing.text')}](${target})`);
                setLinkOpen(false);
                setDestination('');
              }}>{t('wikiEditing.insert')}</Button>
            </Space.Compact>
          }>
          <Button type="text" size="small" icon={<LinkOutlined />} disabled={readOnly}>{t('wikiEditing.link')}</Button>
        </Popover>
        <Popover trigger="click" open={imageOpen} destroyOnHidden onOpenChange={(next) => {
          if (uploading) return;
          if (next) { rememberSelection(); setLinkOpen(false); setTableOpen(false); }
          setImageOpen(next);
        }} content={
          <Space orientation="vertical">
            <input aria-label={t('wikiEditing.file')} type="file" accept="image/png,image/jpeg,image/webp,image/gif"
              disabled={readOnly} onChange={(event) => setFile(event.target.files?.[0])} />
            <Input aria-label={t('wikiEditing.caption')} placeholder={t('wikiEditing.caption')} value={caption} disabled={readOnly}
              maxLength={240} onChange={(event) => setCaption(event.target.value)} />
            <InputNumber aria-label={t('wikiEditing.imageWidth')} placeholder={t('wikiEditing.imageWidth')} value={width}
              min={64} max={1600} precision={0} controls={false} disabled={readOnly} style={{ width: '100%' }} onChange={setWidth} />
            <Button aria-label={t('wikiEditing.insertImage')} loading={uploading} disabled={!file || disabled} onClick={() => void insertImage()}>{t('wikiEditing.insert')}</Button>
          </Space>
        }>
          <Button type="text" size="small" icon={<PictureOutlined />} disabled={readOnly}>{t('wikiEditing.image')}</Button>
        </Popover>
        <Popover trigger="click" open={tableOpen} destroyOnHidden onOpenChange={(next) => {
          if (next) { rememberSelection(); setLinkOpen(false); setImageOpen(false); }
          setTableOpen(next);
        }} content={
          <Space orientation="vertical">
            <label className="wiki-edit-field">
              {t('wikiEditing.tableColumns')}
              <InputNumber min={1} max={12} precision={0} value={tableColumns} onChange={(count) => setTableColumns(Math.max(1, Math.min(count || 1, 12)))} />
            </label>
            <label className="wiki-edit-field">
              {t('wikiEditing.tableRows')}
              <InputNumber min={1} max={20} precision={0} value={tableRows} onChange={(count) => setTableRows(Math.max(1, Math.min(count || 1, 20)))} />
            </label>
            <Button aria-label={t('wikiEditing.insertTable')} onClick={() => {
              const headers = Array.from({ length: tableColumns }, (_, index) => `${t('wikiEditing.column')} ${index + 1}`);
              const header = `| ${headers.join(' | ')} |`;
              const rule = `|${' --- |'.repeat(tableColumns)}`;
              const row = `|${'  |'.repeat(tableColumns)}`;
              insert(() => `\n\n${header}\n${rule}\n${Array.from({ length: tableRows }, () => row).join('\n')}\n\n`, true);
              setTableOpen(false);
            }}>{t('wikiEditing.insert')}</Button>
          </Space>
        }>
          <Button type="text" size="small" icon={<TableOutlined />} disabled={readOnly}>
            {t('wikiEditing.table')}
          </Button>
        </Popover>
      </Flex>
      </div>
      {mode === 'blocks' ? <WikiArticleBlocks markdown={value.markdown} disabled={readOnly}
        onChange={(markdown) => onChange({ ...value, markdown })}
        onSelect={(start, end, anchor) => {
          selection.current = { start, end };
          blockEnd.current = anchor;
        }} /> : (
        <textarea ref={input} className="wiki-edit-markdown" aria-label={t('wikiEditing.body')}
          value={value.markdown.replace(/\r\n?/g, '\n')} disabled={readOnly} spellCheck={false}
          onSelect={rememberSelection}
          onChange={(event) => {
            rememberSelection();
            onChange({ ...value, markdown: editWikiMarkdown(value.markdown, event.target.value) });
          }} />
      )}
      <ArticleTables kbId={kbId} revision={value.article.current_revision} tables={tables}
        operations={value.operations} onChange={readOnly ? undefined : operations => onChange({ ...value, operations })} />
      <Drawer open={!!guide} title="核对与试问" size="min(570px, 100vw)" onClose={() => setGuide(undefined)}
        className="wiki-guide-drawer" destroyOnHidden>
        {guide && <WikiGuidePanel key={kbId + '/' + value.article.path} kbId={kbId}
          revision={value.article.current_revision} disabled={readOnly}
          article={{ path: value.article.path, markdown: value.markdown, selected: guide.selected }}
          onEdit={(before, after) => {
            const start = value.markdown.indexOf(before);
            if (readOnly || !before || start < 0 || value.markdown.lastIndexOf(before) !== start) return;
            const markdown = replaceWikiRange(value.markdown, { start, end: start + before.length }, after);
            onChange({ ...value, markdown });
            selection.current = { start, end: start + after.length };
            setGuide(undefined);
          }} />}
      </Drawer>
    </section>
  );
}
