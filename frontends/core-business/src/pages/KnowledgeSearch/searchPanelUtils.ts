import type { KnowledgeSearchDomain, KnowledgeSearchUiMode, SearchSession } from '@/types/knowledgeSearch';

/**
 * 提交判据：有文字**或**有图片即可检索。
 *
 * 「仅图片无文字」必须放行 —— 后端以图问知识链路本来就支持只传图片，
 * 这里若按文本判空会把那条路径堵死。
 */
export function canSubmitSearch(query: string, imageCount: number): boolean {
  return query.trim().length > 0 || imageCount > 0;
}
export function getWikiFollowupSessionId(
  session: SearchSession | null,
  domain: KnowledgeSearchDomain | undefined,
  mode: KnowledgeSearchUiMode,
): string | undefined {
  if (!session?.wiki || !session.wikiKnowledgeBaseId || !session.wikiSessionId || session.status !== 'done'
    || session.domainId !== domain?.id || session.mode !== mode) {
    return undefined;
  }
  if (session.queryOutcomes?.some(({ stop_reason }) => stop_reason === 'empty_kb' || stop_reason === 'engine_error')) {
    return undefined;
  }
  const kbIds = domain.kb_ids ?? [];
  const kbTypes = domain.kb_types ?? [];
  if (kbIds.length !== kbTypes.length) return undefined;
  const wikiKbIds = kbIds.filter((_, index) => kbTypes[index] === 'jonex_wiki');
  if ((mode === 'wiki' || (mode === 'fast' && kbIds.length === 1))
    && wikiKbIds.length === 1 && wikiKbIds[0] === session.wikiKnowledgeBaseId) {
    return session.wikiSessionId;
  }
}
