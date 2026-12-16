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

export interface WikiEditableArticle extends WikiArticleDraftSummary {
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
  base_revision: string;
  revisions: Record<string, number>;
  outline_revision: number | null;
  request_id: string;
}

interface WikiEditPublication {
  bundle_sha: string;
  previous_bundle_sha?: string | null;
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
