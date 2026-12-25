import { memo, useMemo, useRef, useState } from 'react';
import MarkdownContent from '@/components/MarkdownContent';
import { Button, Input, InputNumber, Popconfirm, Space } from 'antd';
import { DeleteOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { fromMarkdown } from 'mdast-util-from-markdown';
import { gfmFromMarkdown } from 'mdast-util-gfm';
import { gfm } from 'micromark-extension-gfm';

type Range = { start: number; end: number };
type Block =
  | (Range & { kind: 'text'; label: 'paragraph' | 'heading'; contentStart: number })
  | (Range & { kind: 'image'; caption: string; source: string; width?: number; captionRange: Range; widthRange?: Range })
  | (Range & { kind: 'table'; cells: Range[][] })
  | (Range & { kind: 'raw'; type: string });

const AUTHORED_ASSET = /^#wiki-authored-asset\/[a-f0-9]{64}$/;
const escapeCaption = (caption: string) => caption.replace(/[\\[\]]/g, '\\$&');
const escapeHtml = (text: string) => text.replace(/[&"<]/g, (character) =>
  ({ '&': '&amp;', '"': '&quot;', '<': '&lt;' })[character] || character);
const unescapeHtml = (text: string) => text.replace(/&(?:amp|quot|lt);/g, (entity) =>
  ({ '&amp;': '&', '&quot;': '"', '&lt;': '<' })[entity] || entity);

export function wikiImageMarkdown(source: string, caption: string, width?: number | null): string {
  if (width && AUTHORED_ASSET.test(source)) {
    return `<img src="${source}" alt="${escapeHtml(caption)}" width="${width}" />`;
  }
  return `![${escapeCaption(caption)}](${source})`;
}

export function replaceWikiRange(markdown: string, { start, end }: Range, next: string): string {
  const lineEnding = markdown.includes('\r\n') ? '\r\n' : '\n';
  return markdown.slice(0, start) + next.replace(/\r?\n/g, lineEnding) + markdown.slice(end);
}

export function readWikiBlocks(markdown: string): Block[] {
  const preamble = /^(?:\uFEFF)?---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/.exec(markdown)?.[0].length ?? 0;
  const root = fromMarkdown(markdown.slice(preamble), {
    extensions: [gfm()],
    mdastExtensions: [gfmFromMarkdown()],
  });
  type Positioned = { position?: { start: { offset?: number }; end: { offset?: number } } };
  const bounds = (node: Positioned): Range => ({
    start: preamble + (node.position?.start.offset ?? 0),
    end: preamble + (node.position?.end.offset ?? 0),
  });
  const blocks: Block[] = [];
  for (const [index, node] of root.children.entries()) {
    const range = bounds(node);
    const raw = markdown.slice(range.start, range.end);
    if (node.type === 'heading' && node.depth === 1 && index === 0) continue;
    if (node.type === 'heading' && /^#{1,6}[ \t]+/.test(raw)) {
      blocks.push({ ...range, kind: 'text', label: 'heading', contentStart: range.start + (raw.match(/^#{1,6}[ \t]+/)?.[0].length || 0) });
      continue;
    }
    if (node.type === 'paragraph') {
      const picture = node.children[0];
      if (node.children.length === 1 && picture?.type === 'image') {
        const caption = /^!\[((?:\\.|[^\]\\])*)\]\(/.exec(raw);
        if (caption) {
          blocks.push({
            ...range, kind: 'image', caption: picture.alt || '', source: picture.url,
            captionRange: { start: range.start + 2, end: range.start + 2 + caption[1].length },
          });
          continue;
        }
      }
      blocks.push({ ...range, kind: 'text', label: 'paragraph', contentStart: range.start });
      continue;
    }
    if (node.type === 'html') {
      // Only interpret the simple picture element written by this editor.
      // Complex HTML, including merged-cell tables, stays as raw source.
      const picture = /^<img src="(#wiki-authored-asset\/[a-f0-9]{64})" alt="([^"]*)" width="(\d{1,4})" \/>$/.exec(raw);
      if (picture) {
        const captionStart = range.start + raw.indexOf(' alt="') + 6;
        const widthStart = range.start + raw.lastIndexOf(' width="') + 8;
        blocks.push({
          ...range, kind: 'image', caption: unescapeHtml(picture[2]), source: picture[1], width: Number(picture[3]),
          captionRange: { start: captionStart, end: captionStart + picture[2].length },
          widthRange: { start: widthStart, end: widthStart + picture[3].length },
        });
        continue;
      }
    }
    if (node.type === 'table' && node.children.every((row) => row.children.length === node.children[0].children.length)) {
      const cells = node.children.map((row) => row.children.map((cell) => {
        const { start, end } = bounds(cell);
        const rowMarkup = markdown.slice(start, end);
        const left = Number(rowMarkup.startsWith('|'));
        const right = rowMarkup.length > left && /(?<!\\)\|$/.test(rowMarkup) ? 1 : 0;
        const content = rowMarkup.slice(left, rowMarkup.length - right);
        const leading = content.length - content.trimStart().length;
        const trimmed = content.trim().length;
        return { start: start + left + leading, end: start + left + leading + trimmed };
      }));
      blocks.push({ ...range, kind: 'table', cells });
      continue;
    }
    blocks.push({ ...range, kind: 'raw', type: node.type });
  }
  if (preamble) blocks.unshift({ start: 0, end: preamble, kind: 'raw', type: 'frontmatter' });
  return blocks;
}

function WikiTableCell({ label, value, disabled, onChange }: {
  label: string;
  value: string;
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const [typed, setTyped] = useState<string | null>(null);
  return <Input size="small" aria-label={label} value={typed ?? value} disabled={disabled}
    onBlur={() => setTyped(null)} onChange={(event) => {
      const next = event.target.value;
      setTyped(next);
      onChange(next.trim().replace(/(?<!\\)\|/g, '\\|'));
    }} />;
}

// Keep generated source links byte-for-byte when someone is editing prose.
export function articleTextParts(raw: string) {
  const sources = /(?:[ \t]*[·•]?[ \t]*\[[^\]\n]+\]\((?:\.\.\/)*sources\/articles\/[^()\s]+\.md#span=\d+-\d+\))+[ \t]*$/u.exec(raw);
  const suffix = sources?.[0] ?? '';
  return { text: raw.slice(0, raw.length - suffix.length), suffix, count: suffix.split('#span=').length - 1 };
}

function shiftBlock(block: Block, delta: number): Block {
  const move = (r: Range) => ({ start: r.start + delta, end: r.end + delta });
  const range = move(block);
  if (block.kind === 'text') return { ...block, ...range, contentStart: block.contentStart + delta };
  if (block.kind === 'table') return { ...block, ...range, cells: block.cells.map(row => row.map(move)) };
  if (block.kind === 'image') return { ...block, ...range, captionRange: move(block.captionRange),
    widthRange: block.widthRange && move(block.widthRange) };
  return { ...block, ...range };
}

const TextPreview = memo(function TextPreview({ text }: { text: string }) {
  return /[*_~$\x60\[]/.test(text) ? <MarkdownContent content={text} wikiMath /> : <>{text}</>;
});

export default function WikiArticleBlocks({ markdown, disabled, onChange, onSelect }: {
  markdown: string;
  disabled: boolean;
  onChange: (markdown: string) => void;
  onSelect: (start: number, end: number, blockEnd: number) => void;
}) {
  const { t } = useTranslation();
  const [active, setActive] = useState(-1);
  const cached = useRef<{ value: string; blocks: Block[] } | undefined>(undefined);
  const blocks = useMemo(() => cached.current?.value === markdown ? cached.current.blocks : readWikiBlocks(markdown), [markdown]);
  const selectBlock = (block: Range) => onSelect(block.end, block.end, block.end);
  return (
    <section className="wiki-edit-blocks">
      {blocks.map((block, index) => {
        const label = t(`wikiEditing.block.${block.kind === 'text' ? block.label : block.kind}`);
        const name = `${label} ${index + 1}`;
        const source = markdown.slice(block.kind === 'text' ? block.contentStart : block.start, block.end);
        const { text: raw, suffix, count } = block.kind === 'text' ? articleTextParts(source) : { text: source, suffix: '', count: 0 };
        const change = (range: Range, next: string) => {
          const updated = replaceWikiRange(markdown, range, next);
          const shift = updated.length - markdown.length;
          // Local single-line replacements cannot move a neighbouring
          // heading or table. Reparse on structural edits and mode changes.
          if (block.kind === 'text' && range !== block && range.start === block.contentStart && range.end === block.end - suffix.length &&
            !/[\n\r]/.test(next + raw) && !/^\s*(?:[#>*~_\x60|+<!-]|\d+[.)]|\[)/.test(next) &&
            !next.includes('|') && !/ {4}/.test(next.slice(0, 4))) {
            cached.current = { value: updated, blocks: blocks.map((other, i) => i < index ? other :
              i === index ? { ...block, end: block.end + shift } : shiftBlock(other, shift)) };
          } else cached.current = undefined;
          onSelect(range.end + shift, range.end + shift, block.end + shift);
          onChange(updated);
        };
        return (
          <section className={'wiki-edit-block is-' + (block.kind === 'text' ? block.label : block.kind) + (active === index ? ' is-editing' : '')} aria-label={name} key={`${index}:${block.kind}`}>
            {block.kind !== 'raw' && (
              <div className="wiki-edit-block-label">
                <Popconfirm title={'删除这个' + label + '？'} okText="删除" cancelText="取消"
                  onConfirm={() => { setActive(-1); change(block, ''); }}>
                  <Button type="text" size="small" disabled={disabled}
                    aria-label={t('wikiEditing.deleteBlock', { name })} icon={<DeleteOutlined />} />
                </Popconfirm>
              </div>
            )}
            {block.kind === 'text' && active !== index && (
              <div className="wiki-text-preview" role="button" aria-label={'编辑' + name} tabIndex={disabled ? -1 : 0}
                onClick={e => { e.preventDefault(); if (!disabled) setActive(index); }}
                onKeyDown={e => { if (!disabled && ['Enter',' '].includes(e.key)) { e.preventDefault(); setActive(index); } }}>
                <TextPreview text={raw} />
              </div>
            )}
            {count > 0 && <span className="wiki-source-hint" title="编辑正文会保留这些来源链接，可在 Markdown 源码中查看">引用 {count}</span>}
            {block.kind === 'text' && active === index && (
              <Input.TextArea autoFocus aria-label={name} value={raw} variant="borderless"
                onKeyDown={e => { if (e.key === 'Escape') setActive(-1); }} disabled={disabled} autoSize={{ minRows: 1, maxRows: 12 }}
                onFocus={e => {
                  selectBlock(block);
                  const field = e.currentTarget;
                  requestAnimationFrame(() => {
                    if (document.activeElement !== field) return;
                    const tools = field.closest('.wiki-article-edit')?.querySelector('.wiki-write-tools');
                    if (tools && field.getBoundingClientRect().top < tools.getBoundingClientRect().bottom) {
                      field.closest('.wiki-edit-block')?.scrollIntoView({ block: 'start' });
                    }
                  });
                }}
                onSelect={(event) => {
                  const { selectionStart, selectionEnd, value } = event.currentTarget;
                  const originalOffset = (offset: number) => offset + (raw.includes('\r\n')
                    ? (value.slice(0, offset).match(/\n/g) || []).length : 0);
                  onSelect(block.contentStart + originalOffset(selectionStart), block.contentStart + originalOffset(selectionEnd), block.end);
                }}
                onChange={(event) => {
                  const text = event.target.value.replace(/(?:\r?\n){2,}/g, '\n');
                  change({ start: block.contentStart, end: block.end - suffix.length }, block.label === 'heading' ? text.replace(/[\r\n]/g, ' ') : text);
                }} />
            )}
            {block.kind === 'image' && (
              <Space wrap onFocus={() => selectBlock(block)}>
                <label className="wiki-edit-field">
                  {t('wikiEditing.caption')}
                  <Input maxLength={240} value={block.caption} disabled={disabled} onChange={(event) =>
                    change(block.captionRange, block.widthRange ? escapeHtml(event.target.value) : escapeCaption(event.target.value))} />
                </label>
                {AUTHORED_ASSET.test(block.source) && (
                  <label className="wiki-edit-field">
                    {t('wikiEditing.imageWidth')}
                    <InputNumber disabled={disabled} min={64} max={1600} precision={0} controls={false}
                      value={block.width} style={{ width: 150 }} onChange={(width) => {
                        if (width && block.widthRange) change(block.widthRange, String(width));
                        else change(block, wikiImageMarkdown(block.source, block.caption, width));
                      }} />
                  </label>
                )}
              </Space>
            )}
            {block.kind === 'table' && (
              <div className="wiki-edit-table" onFocus={() => selectBlock(block)}>
                <table>
                  <tbody>
                    {block.cells.map((row, rowIndex) => (
                      <tr key={rowIndex}>
                        {row.map((cell, cellIndex) => (
                          <td key={cellIndex}>
                            <WikiTableCell label={t('wikiEditing.tableCell', { row: rowIndex + 1, column: cellIndex + 1 })}
                              value={markdown.slice(cell.start, cell.end)} disabled={disabled}
                              onChange={(value) => change(cell, value)} />
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {block.kind === 'raw' && (
              block.type !== 'frontmatter' && <details>
                <summary>{t('wikiEditing.unchangedBlock')}</summary>
                <pre>{raw}</pre>
              </details>
            )}
          </section>
        );
      })}
    </section>
  );
}
