import { getWikiMediaSegment } from '@/api/wikiResources';
import type { KnowledgeReference, KnowledgeReferenceLocation } from '@/types/knowledgeSearch';

/** Reopen the exact published media object and obtain a fresh viewer ticket. */
export async function resolveWikiEvidencePlayback(ref: KnowledgeReference, location: KnowledgeReferenceLocation) {
  const evidence = location.evidence_ref;
  const objectId = evidence?.object_id;
  const revision = evidence?.revision;
  if (location.type !== 'timestamp' || evidence?.kind !== 'media_segment' || !ref.kb_id
    || typeof objectId !== 'string' || !objectId || typeof revision !== 'string'
    || !/^[0-9a-f]{64}$/.test(revision) || revision !== ref.bundle_sha) {
    throw new Error('Wiki evidence playback is unavailable');
  }
  const result = await getWikiMediaSegment(ref.kb_id, revision, objectId);
  const { segment, playback } = result;
  if (result.revision !== revision || segment.object_id !== objectId || segment.kind !== 'media_segment'
    || segment.document_id !== ref.doc_id || playback.document_id !== ref.doc_id || !playback.url
    || !Number.isFinite(playback.start_seconds) || !Number.isFinite(playback.end_seconds)
    || playback.start_seconds < 0 || playback.end_seconds < playback.start_seconds) {
    throw new Error('Wiki evidence playback is unavailable');
  }
  const source = new URL(playback.url, window.location.origin);
  const query = source.searchParams;
  if (source.origin !== window.location.origin
    || source.pathname !== `/api/v1/knowledge-base/wiki/resource-media/${encodeURIComponent(objectId)}`
    || query.get('document_id') !== ref.doc_id || query.get('knowledge_base_id') !== ref.kb_id
    || query.get('revision') !== revision || !query.get('token')) {
    throw new Error('Wiki evidence playback is unavailable');
  }
  return {
    url: source.pathname + source.search,
    timeStart: playback.start_seconds,
    timeEnd: playback.end_seconds,
  };
}
