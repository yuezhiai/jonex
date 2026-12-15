import { useEffect, useState } from 'react';
import { Alert, Drawer, Spin } from 'antd';
import { useTranslation } from 'react-i18next';
import { getWikiOutline, getWikiReaderPage } from '@/api/wikiReader';
import { splitWikiSection } from '@/components/wikiSection';
import WikiArticleView from '@/pages/DomainKnowledgeCompileResults/wiki/WikiArticleView';
import type { WikiPageContent, WikiReaderPage } from '@/types/domainKnowledge';
import type { KnowledgeReference, KnowledgeReferenceLocation } from '@/types/knowledgeSearch';

export function isWikiAuthoredCitation(location?: KnowledgeReferenceLocation): boolean {
  return location?.evidence_ref?.kind === 'authored_revision';
}

export default function WikiAuthoredCitation({ reference, location, onClose }: {
  reference: KnowledgeReference;
  location: KnowledgeReferenceLocation;
  onClose: () => void;
}) {
  const { t } = useTranslation();
  const evidence = location.evidence_ref;
  const revision = typeof evidence?.bundle_sha === 'string' ? evidence.bundle_sha : '';
  const originalPath = typeof evidence?.path === 'string' ? evidence.path : reference.wiki_path || '';
  const kbId = reference.kb_id || '';
  const [target, setTarget] = useState(originalPath);
  const [result, setResult] = useState<{ target: string; page: WikiPageContent; pages: WikiReaderPage[] }>();
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const { path } = splitWikiSection(target);
    setError('');
    if (!revision || !path || !kbId) {
      setError(t('common.loadFailed'));
      return;
    }
    Promise.all([getWikiOutline(kbId, undefined, revision), getWikiReaderPage(kbId, path, revision)])
      .then(([outline, page]) => {
        if (!active) return;
        if (outline.bundleSha !== revision || page.bundleSha !== revision) throw new Error(t('wikiTableReading.versionChanged'));
        setResult({ target, page, pages: outline.pages });
      }).catch((err) => {
        if (active) setError(err instanceof Error ? err.message : t('common.loadFailed'));
      });
    return () => { active = false; };
  }, [kbId, revision, target, t]);

  return (
    <Drawer open onClose={onClose} width="min(960px, 100vw)" zIndex={1100} title={t('wikiEditing.openEditedArticle')}>
      {location.text && <blockquote>{location.text}</blockquote>}
      {error ? <Alert type="warning" showIcon title={error} />
        : result?.target === target ? (
          <WikiArticleView key={target} kbId={kbId} page={result.page} pages={result.pages}
            pagesByPath={new Map(result.pages.map((page) => [page.path, page]))}
            initialSection={splitWikiSection(target).section} initialExcerpt={target === originalPath ? location.text ?? undefined : undefined}
            onOpenPage={setTarget} onOpenTopic={() => {}} />
        ) : <Spin />}
    </Drawer>
  );
}
