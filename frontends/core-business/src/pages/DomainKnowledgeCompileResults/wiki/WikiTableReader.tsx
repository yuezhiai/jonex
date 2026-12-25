import { useEffect, useRef, useState } from 'react';
import { Alert, Button, Input, Pagination, Spin } from 'antd';
import { useTranslation } from 'react-i18next';
import type { WikiPageContent, WikiTableData, WikiTableModel } from '@/types/domainKnowledge';
import type { WikiCellEdit } from '@/api/wikiAuthoredEdit';
import { getWikiReaderPage } from '@/api/wikiReader';
import { lookupWikiRecords } from '@/api/wikiResources';
import './WikiTableReader.scss';

interface EditProps {
  kbId: string;
  operations?: WikiCellEdit[];
  onChange?: (changes: WikiCellEdit[]) => void;
}
interface ArticleProps extends EditProps {
  revision?: string;
  tables?: WikiPageContent['articleTables'];
}

export function ArticleTables({ tables, ...props }: ArticleProps) {
  return <>{tables?.map(({ page, label, document_id }) => (
    <LinkedTable key={[props.kbId, props.revision, page].join('/')} {...props} page={page} label={label} documentId={document_id} />
  ))}</>;
}

// Keep tables below the fold out of the initial article request.
function LinkedTable({ page, label, revision, documentId, ...props }: ArticleProps & { page: string; label: string; documentId?: string }) {
  const ref = useRef<HTMLElement>(null);
  const [visible, setVisible] = useState(false);
  const [failed, setFailed] = useState(false);
  const [data, setData] = useState<WikiTableData>();
  const { t } = useTranslation();
  useEffect(() => {
    if (!ref.current || typeof IntersectionObserver === 'undefined') {
      setVisible(true);
      return;
    }
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) { setVisible(true); observer.disconnect(); }
    }, { rootMargin: '350px' });
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    if (!visible || failed || data) return;
    let active = true;
    getWikiReaderPage(props.kbId, page, revision).then(result => {
      if (!active) return;
      if (!result.tableData || (revision && result.tableData.revision !== revision)) setFailed(true);
      else setData(result.tableData);
    }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [visible, failed, props.kbId, page, revision, data]);
  return <section ref={ref} className="wiki-effective-table" data-table-document={documentId} data-table-page={page} aria-label={label}>
    {data ? <WikiTableReader {...props} data={data} /> : failed
      ? <Alert type="warning" showIcon title={label} action={<Button onClick={() => setFailed(false)}>{t('common.retry')}</Button>} />
      : <><span>{label}</span> {visible && <Spin size="small" />}</>}
  </section>;
}

type Row = WikiTableModel['rows'][number];

export function updateCell(changes: WikiCellEdit[], tableId: string, row: number,
  column: number, expected: string, value: string): WikiCellEdit[] {
  const remaining = changes.filter(c => c.table_id !== tableId || c.row !== row || c.column !== column);
  if (expected === value) return remaining;
  return remaining.concat({ table_id: tableId, row, column, expected, value,
    op: !value ? 'delete' : expected ? 'replace' : 'add' });
}

export default function WikiTableReader({ data, kbId, operations = [], onChange }: EditProps & { data: WikiTableData; fileName?: string; onOpenSource?: (page?: number) => void }) {
  const { t } = useTranslation();
  const table = data.sheets.flatMap(s => s.tables).find(item => item.table_id === data.selected_table_id);
  const [page, setPage] = useState(1);
  const [extra, setExtra] = useState<Row[]>([]);
  const [cursor, setCursor] = useState<string | null>('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const [active, setActive] = useState('');
  if (!table) return <Alert type="warning" title={t('common.operationFailed')} />;
  const rows = [...table.rows, ...extra];
  const pageSize = 40;
  const start = (page - 1) * pageSize;
  const values = new Map(operations.filter(c => c.table_id === table.table_id).map(c => [c.row + '/' + c.column, c.value]));
  const load = async () => {
    setLoading(true);
    setError('');
    try {
      const next = await lookupWikiRecords(kbId, { revision: data.revision, table_id: data.selected_table_id,
        cursor: cursor ?? '', limit: 100 });
      if (next.revision !== data.revision) throw new Error(t('common.operationFailed'));
      const fresh = next.records.filter(r => r.row_id > (rows[rows.length - 1]?.row ?? 0)).map(r => ({
        row: r.row_id, cells: r.cells.map(c => ({
          column: c.column_index, coordinate: c.coordinate, raw_value: c.raw_value, formula: c.formula,
          value: c.normalized_value ?? c.effective_value ?? c.cached_value ?? c.raw_value ?? '',
          hidden: !!c.hidden_row || !!c.hidden_column, read_only: !!c.normalized_value || !!c.formula || !!c.merge_anchor,
        })),
      }));
      if (fresh.length) {
        setExtra(previous => [...previous, ...fresh]);
        setPage(Math.floor(rows.length / pageSize) + 1);
      }
      setCursor(next.has_more ? next.next_cursor ?? null : null);
    } catch (err) { setError(err instanceof Error ? err.message : t('common.operationFailed')); }
    finally { setLoading(false); }
  };
  return <section className="wiki-effective-table">
    <h3>{table.title}</h3>
    {table.context?.map((line, index) => <p key={index}>{line}</p>)}
    <div className="wiki-effective-scroll"><table aria-label={table.title}>
      <tbody>{rows.slice(start, start + pageSize).map(row => <tr key={row.row}>
        <th scope="row">{row.row}</th>
        {row.cells.filter(c => !c.hidden).map(cell => {
          const key = row.row + '/' + cell.column;
          const pending = values.has(key);
          const current = values.get(key) ?? cell.value ?? '';
          const editable = onChange && !cell.formula && !cell.read_only && (!cell.anchor || cell.anchor === cell.coordinate);
          return <td key={key} data-modified={pending || undefined} title={cell.coordinate}>
            {editable && key === active
              ? <Input autoFocus aria-label={cell.coordinate} value={current} maxLength={32768}
                  onBlur={() => setActive('')} onPressEnter={() => setActive('')}
                  onChange={e => onChange(updateCell(operations, table.table_id, row.row, cell.column, cell.raw_value ?? '', e.target.value))} />
              : editable ? <button type="button" aria-label={cell.coordinate} onClick={() => setActive(key)}>{current || '\u00a0'}</button>
                : current}
          </td>;
        })}
      </tr>)}</tbody>
    </table></div>
    {rows.length > pageSize && <Pagination size="small" current={page} pageSize={pageSize}
      total={rows.length} showSizeChanger={false} onChange={setPage} />}
    {!table.complete && cursor !== null && <Button loading={loading} onClick={load}>{t(cursor ? 'wikiTableReading.nextPage' : 'wikiTableReading.pagedTable')}</Button>}
    {error && <Alert type="warning" title={error} />}
    {table.nearby_note_evidence?.map((note, i) => <p key={i}>{note.text}</p>)}
  </section>;
}
