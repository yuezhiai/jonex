import React, { useEffect, useState } from 'react';
import { Alert, Button, Drawer, Spin } from 'antd';
import { getShellContext, isPlatformAdmin } from '@jonex/shell-sdk';
import { useTranslation } from 'react-i18next';
import { resolveWikiEvidence, type WikiEvidenceView } from '@/api/knowledgeSearch';
import type { KnowledgeReference, KnowledgeReferenceLocation } from '@/types/knowledgeSearch';
import styles from './WikiSearch.module.scss';
import WikiSourcePassage from './WikiSourcePassage';
import { describeLocation } from './citationIndex';
import WikiAuthoredCitation, { isWikiAuthoredCitation } from './WikiAuthoredCitation';

type EvidenceDrawerProps = {
  reference: KnowledgeReference | null;
  location?: KnowledgeReferenceLocation;
  onClose: () => void;
  onOriginal: (ref: KnowledgeReference, location?: KnowledgeReferenceLocation, page?: number | null) => void;
};

export default function WikiEvidenceDrawer(props: EvidenceDrawerProps) {
  const { reference, location, onClose } = props;
  if (reference && location && isWikiAuthoredCitation(location)) {
    return <WikiAuthoredCitation key={JSON.stringify(location.evidence_ref)} reference={reference} location={location} onClose={onClose} />;
  }
  return <SourceEvidenceDrawer {...props} />;
}

function SourceEvidenceDrawer({ reference, location, onClose, onOriginal }: EvidenceDrawerProps) {
  const { t } = useTranslation();
  const [response, setResponse] = useState<{ reference: KnowledgeReference; view: WikiEvidenceView } | null>(null);
  const view = response?.reference === reference ? response.view : null;
  const [error, setError] = useState('');
  useEffect(() => {
    setResponse(null); setError('');
    if (!reference) return;
    const controller = new AbortController();
    resolveWikiEvidence(reference, controller.signal).then((data) => {
      if (!controller.signal.aborted) setResponse({ reference, view: data });
    }).catch((e) => {
      if (!controller.signal.aborted) setError(e.message);
    });
    return () => controller.abort();
  }, [reference]);
  const cells = new Map(view?.cells?.map((c) => [`${c.row}:${c.column}`, c]) ?? []);
  const timestamp = location?.type === 'timestamp' ? describeLocation(location, t) : null;
  const pinnedPlayback = (reference?.media_type === 'video' || reference?.media_type === 'audio')
    && location?.evidence_ref?.kind === 'media_segment';
  const locatedPage = location?.page_no == null ? null : location.page_no + 1;
  const page = location?.type === 'image' ? locatedPage ?? view?.page_number : view?.page_number ?? locatedPage;
  const originalUrl = view?.original_url && reference?.media_type === 'pdf' && page != null
    ? `${view.original_url}#page=${page}` : view?.original_url;
  const canDownloadOriginal = isPlatformAdmin(getShellContext()?.user ?? null);
  const canPreviewOriginal = ['pdf', 'text', 'image'].includes(reference?.media_type ?? '');
  // 显式分层：叠放顺序不能靠 portal 的增删顺序（2026-10-30 实测复现的错位就出在这里）。
  // 两层抽屉都用 antd 默认 z-index（1000）时，谁在上面只由 DOM 里谁后出现决定；而
  // 「引用详情」带 `destroyOnHidden` —— 每次打开都会重建 portal 并追加到 body 末尾，
  // 「原文证据」（本组件）不带，portal 一直留着。于是「关掉两层再重开」的第二轮里，
  // 引用详情反而压到原文证据之上（用户看到的就是原文证据掉到下面）。
  // 固定成：引用详情 1000（antd 默认）→ 原文证据 1100 → 文档查看弹层 1200（DocumentViewer）。
  // 三者都低于 antd message / notification（zIndexPopupBase + CONTAINER_MAX_OFFSET + 10
  // = 2110），下载失败这类轻提示仍浮在最上面。
  return <Drawer open={!!reference} onClose={onClose} width="min(880px, 100vw)"
    title={t('knowledgeSearch.wikiEvidenceTitle')}
    zIndex={1100}>
    <div className={styles.evidenceHeader}>
      <strong>{reference?.file_name}</strong>
      {timestamp ? <span>{timestamp}</span> : view && <span>{view.sheet_name || (view.page_number != null
        ? t('knowledgeSearch.docPage', { page: view.page_number }) : t('knowledgeSearch.wikiParsedSource'))}</span>}
      {pinnedPlayback ? (
        <Button onClick={() => reference && onOriginal(reference, location, view?.page_number)}>
          {t('knowledgeSearch.wikiOpenFile')}
        </Button>
      ) : (canPreviewOriginal || canDownloadOriginal) && (
        <Button href={originalUrl} disabled={!originalUrl} target="_blank" rel="noopener noreferrer">
          {t(canPreviewOriginal ? 'knowledgeSearch.wikiOpenFile' : 'common.downloadOriginal')}
        </Button>
      )}
    </div>
    {error && <Alert type="warning" showIcon title={error} />}
    {!error && !view && <Spin />}
    {view && <>
      {!view.exact_location && <Alert type="info" showIcon title={t('knowledgeSearch.wikiNoExactLocation')} />}
      {view.cells && <>
        <h3>{view.table_title}</h3>
        <p className={styles.note}>{t('knowledgeSearch.wikiTableContext')}</p>
        {view.source_header_stub && <p className={styles.note}>{view.source_header_stub}</p>}
        <div className={styles.tableViewport}>
          <table className={styles.sourceTable}>
            <thead><tr><th>#</th>{view.columns?.map((c) => <th key={c}>C{c}</th>)}</tr></thead>
            <tbody>{view.rows?.map((r) => <tr key={r}><th>{r}</th>{view.columns?.map((c) => {
              const cell = cells.get(`${r}:${c}`);
              return <td key={c} className={cell?.highlight ? styles.hitCell : undefined}
                title={[cell?.coordinate, cell?.formula].filter(Boolean).join(' · ')}>{cell?.value ?? ''}</td>;
            })}</tr>)}</tbody>
          </table>
        </div>
        <h3>{t('knowledgeSearch.wikiCitedExcerpt')}</h3>
      </>}
      <WikiSourcePassage segments={view.segments} />
      {view.truncated && <p className={styles.note}>{t('knowledgeSearch.wikiPartialContext')}</p>}
    </>}
  </Drawer>;
}
