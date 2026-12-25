import { getData, request } from './request';
import type { WikiOutline, WikiSourceImage } from '@/types/domainKnowledge';

const route = '/knowledge-base/wiki/authored-edit';

export interface WikiEditConflict {
  id: string;
  line: number;
  base: string;
  human: string;
  incoming: string;
}

export interface WikiArticleDraftSummary {
  path: string;
  title: string;
  revision: number;
  base_revision: string;
  changes?: { before: string; after: string }[];
}

export interface WikiCellEdit {
  op: 'replace' | 'add' | 'delete';
  table_id: string;
  row: number;
  column: number;
  expected: string;
  value: string;
}

export interface WikiEditableArticle extends WikiArticleDraftSummary {
  operations?: WikiCellEdit[];
  intent?: EditIntent;
  resolutions?: Record<string,Resolution>;
  current_revision: string;
  base_title: string;
  base_markdown: string;
  markdown: string;
  pending: boolean;
  rendered_content?: string;
  images?: WikiSourceImage[];
  conflicts?: WikiEditConflict[];
}

// The node and entry fields are identical to those of the reader outline.
type SavedOutline = Pick<WikiOutline, 'version' | 'overview' | 'topics'> & {
  page_count?: number;
  covered_count?: number;
};

export interface WikiEditWorkspace {
  base_revision: string;
  previous_revision?: string | null;
  drafts: WikiArticleDraftSummary[];
  outline?: SavedOutline | null;
  outline_revision?: number | null;
  outline_pending?: boolean;
  outline_needs_review?: boolean;
}

export interface WikiPublishBatch {
  only_selected?: boolean;
  base_revision: string;
  revisions: Record<string, number>;
  outline_revision: number | null;
  request_id: string;
}

interface WikiEditPublication {
  bundle_sha: string;
  previous_bundle_sha?: string | null;
  edit_base?: string;
  unchanged_articles_from?: string;
  publication?: { kind: string; article_count: number; outline_changed: boolean };
  batch_id?: string;
  status?: string;
}

function scoped(kbId: string) {
  return { params: { knowledge_base_id: kbId } };
}

export function getWikiEditWorkspace(kbId: string): Promise<WikiEditWorkspace> {
  return getData(request.get(`${route}/workspace`, scoped(kbId)));
}

export function getWikiEditableArticle(kbId: string, path: string): Promise<WikiEditableArticle> {
  return getData(request.get(`${route}/article`, { params: { ...scoped(kbId).params, path } }));
}

export function saveWikiArticle(kbId: string, draft: {
  path: string;
  title: string;
  markdown: string;
  expected_revision: number;
  base_revision: string;
  operations?: WikiCellEdit[];
  intent?: EditIntent;
  resolutions?: Record<string,Resolution>;
  resolved_conflicts?: string[];
}): Promise<WikiEditableArticle> {
  return getData(request.put(`${route}/article`, draft, scoped(kbId)));
}

export function saveWikiOutline(kbId: string, draft: {
  outline: WikiOutline;
  expected_revision: number;
  base_revision: string;
}): Promise<WikiEditWorkspace> {
  const { pageCount, coveredCount, ...outline } = draft.outline;
  return getData(request.put(`${route}/outline`, {
    ...draft,
    outline: { ...outline, page_count: pageCount, covered_count: coveredCount },
  }, scoped(kbId)));
}

export function publishWikiEdits(kbId: string, batch: WikiPublishBatch): Promise<WikiEditPublication> {
  return getData(request.post(`${route}/publish`, batch, { ...scoped(kbId), timeout: 180_000 }));
}

export function restoreWikiPublication(kbId: string, current: string, target: string): Promise<WikiEditPublication> {
  return getData(request.post(`${route}/restore`, { base_revision: current, target_revision: target }, scoped(kbId)));
}

export function uploadWikiDraftAsset(kbId: string, file: File): Promise<{ asset_id: string; markdown_url: string }> {
  const body = new FormData();
  body.set('file', file);
  return getData(request.post(`${route}/assets`, body, scoped(kbId)));
}

export function getWikiAuthoredAsset(kbId: string, assetId: string, options?: {
  revision?: string;
  draft?: boolean;
}): Promise<Blob> {
  return request.get<Blob>(`${route}/assets/${assetId}`, {
    responseType: 'blob',
    params: {
      ...scoped(kbId).params,
      ...(options?.revision ? { bundle_sha: options.revision } : {}),
      ...(options?.draft ? { draft: true } : {}),
    },
  }).then((result) => result.data);
}

export type ReviewState = 'open' | 'deferred' | 'active' | 'history' | 'article';
export type EditIntent = 'correct' | 'editorial' | 'rule';
export type Resolution = 'human' | 'source' | 'manual';
export interface ReviewItem {
  id: string;
  digest: string;
  kind?: 'sources' | 'edit' | 'location' | 'article';
  title: string;
  current?: string;
  incoming?: string;
  basis?: string;
  actor?: string;
  reason?: string;
  message?: string;
  action?: string;
  time?: string;
  path?: string;
  value?: string;
  evidence: { id?: string; document_id: string; original: string; left?: string; right?: string;
    source_name?: string; historical?: boolean; manual?: string | boolean; bound?: boolean; sheet_name?: string; coordinate?: string; start?: number; source_path?: string }[];
}
export interface ReviewPage {
  semantic_review?: { state: string; truncated?: boolean; matches?: number; unchecked_rows?: string[] };
  bundle_sha: string;
  total: number;
  counts: Record<ReviewState, number>;
  items: ReviewItem[];
}
export interface Decision {
  id: string;
  digest: string;
  action: string;
  evidence_id?: string;
  value?: string;
  conditions?: Record<string, string>;
  reason?: string;
}
export interface ReviewRequest { request_id: string; base_revision: string; decision: Decision }
export interface ReviewPreview {
  bundle_sha: string;
  articles: string[];
  changes: { path: string; before: string; after: string; coordinate?: string }[];
  total: number;
}
export function listReviews(kbId: string, state: ReviewState, offset = 0): Promise<ReviewPage> {
  return getData(request.get(route + '/conflicts', {params: { ...scoped(kbId).params, state, offset, limit: 20 }}));
}
export function previewDecision(kbId: string, data: ReviewRequest): Promise<ReviewPreview> {
  return getData(request.post(route + '/conflicts/preview', data, scoped(kbId)));
}
export function publishDecision(kbId: string, data: ReviewRequest): Promise<WikiEditPublication> {
  return getData(request.post(route + '/conflicts/decide', data, { ...scoped(kbId), timeout: 180_000 }));
}

export type GuideKind = 'review' | 'question';
export interface SavedGuide { guide_id: string; kind: GuideKind; prompt: string }
export interface GuideEvidence {
  id: number;
  kind: 'issue' | 'source' | 'article' | 'draft';
  quote: string;
  title: string;
  path?: string;
  offset?: number;
  changed?: boolean;
  selected?: boolean;
  matched?: boolean;
  excerpt?: string;
}
export interface GuideAnswer {
  verdict: 'consistent' | 'conflict' | 'conditional' | 'unclear';
  summary: string;
  evidence: GuideEvidence[];
  related?: GuideEvidence[];
  matches?: GuideEvidence[];
  decision?: Decision;
  edit?: { before: string; after: string };
}
export interface GuidePreview {
  bundle_sha: string;
  coverage: { scanned: number; available: number };
  usage: { model: string; tokens: number; calls: number };
  policy: { scope: string; exceptions: string; from?: string; until?: string; as_of: string;
    applicable: boolean; relation: 'unknown' | 'parallel' | 'supersedes' };
  result: GuideAnswer;
  published?: GuideAnswer;
  terms: string[];
}
export function previewGuide(kbId: string, input: {
  base_revision: string; kind: GuideKind; prompt: string; path?: string; draft?: string;
  selection?: string; issue_id?: string; digest?: string; state?: 'open' | 'deferred';
}): Promise<GuidePreview> {
  return getData(request.post(route + '/guide', { operation: 'preview', ...input },
    { ...scoped(kbId), timeout: 60_000 }));
}

export function personalGuides(kbId: string, input: {
  operation: 'list' | 'save' | 'delete'; guide_id?: string; kind?: GuideKind; prompt?: string;
}): Promise<{ items: SavedGuide[] }> {
  return getData(request.post(route + '/guide', input, scoped(kbId)));
}
