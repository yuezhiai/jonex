import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Modal, Space, Spin, message } from 'antd';
import { useTranslation } from 'react-i18next';
import { useBlocker } from 'react-router-dom';
import {
  getWikiEditableArticle,
  getWikiEditWorkspace,
  publishWikiEdits,
  saveWikiArticle,
  saveWikiOutline,
  type WikiEditableArticle,
  type WikiEditWorkspace,
  type WikiPublishBatch,
} from '@/api/wikiAuthoredEdit';
import type { WikiOutline, WikiReaderPage } from '@/types/domainKnowledge';
import { newLocalId } from '@/utils/uid';
import { type WikiArticleEdit, withWikiTitle } from './WikiArticleEditor';
import { editableWikiOutline } from './WikiOutlineEditor';

export type WikiNavigationGuard = (proceed: () => void, stay?: () => void) => void;

type OutlineEdit = { original: WikiOutline; outline: WikiOutline; base: string; revision: number; needsReview: boolean };

type EditState =
  | { kind: 'article'; value: WikiArticleEdit }
  | { kind: 'outline'; value: OutlineEdit };

function errorText(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback;
}

function toOutline(workspace: WikiEditWorkspace | null): WikiOutline | null {
  if (!workspace?.outline_pending || !workspace.outline) return null;
  const { page_count, covered_count, ...outline } = workspace.outline;
  return { ...outline, pageCount: page_count ?? 0, coveredCount: covered_count ?? 0 };
}

export function snapshotWikiBatch(workspace: WikiEditWorkspace, requestId: string): WikiPublishBatch {
  return {
    base_revision: workspace.base_revision,
    revisions: Object.fromEntries(workspace.drafts.map(({ path, revision }) => [path, revision])),
    outline_revision: workspace.outline_pending ? workspace.outline_revision ?? null : null,
    request_id: requestId,
  };
}

export function WikiRouteBlocker({ dirty, guard }: { dirty: boolean; guard: WikiNavigationGuard }) {
  const blocker = useBlocker(dirty);
  const latestGuard = useRef(guard);
  latestGuard.current = guard;
  useEffect(() => {
    if (blocker.state === 'blocked') latestGuard.current(blocker.proceed, blocker.reset);
  }, [blocker]);
  return null;
}

export default function useWikiEditing({
  kbId, enabled, revision, articlePath, outline, pages, onPublished,
}: {
  kbId: string;
  enabled: boolean;
  revision?: string | null;
  articlePath?: string;
  outline: WikiOutline | null;
  pages: WikiReaderPage[];
  onPublished: () => void;
}) {
  const { t } = useTranslation();
  const [workspace, setWorkspace] = useState<WikiEditWorkspace | null>(null);
  const [workspaceError, setWorkspaceError] = useState('');
  const [savedArticle, setSavedArticle] = useState<WikiEditableArticle | null>(null);
  const [edit, setEdit] = useState<EditState | null>(null);
  const [opening, setOpening] = useState(false);
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState('');
  const [publishing, setPublishing] = useState(false);
  const [batch, setBatch] = useState<WikiPublishBatch | null>(null);
  const [batchWorkspace, setBatchWorkspace] = useState<WikiEditWorkspace | null>(null);
  const [batchDetails, setBatchDetails] = useState<Record<string, { before: string; after: string }[]>>({});
  const [publishError, setPublishError] = useState('');
  const [exit, setExit] = useState<{ proceed: () => void; stay?: () => void } | null>(null);
  const workspaceSequence = useRef(0);
  const articleSequence = useRef(0);
  const scope = useRef(kbId);
  scope.current = kbId;
  const draftOutline = useMemo(() => enabled ? toOutline(workspace) : null, [enabled, workspace]);

  const reloadWorkspace = useCallback(async () => {
    if (!enabled || !revision) return;
    const request = ++workspaceSequence.current;
    try {
      const next = await getWikiEditWorkspace(kbId);
      if (request !== workspaceSequence.current) return;
      setWorkspace(next);
      setWorkspaceError('');
    } catch (error) {
      if (request === workspaceSequence.current) setWorkspaceError(errorText(error, t('common.loadFailed')));
    }
  }, [enabled, revision, kbId, t]);

  useEffect(() => {
    setWorkspace(null);
    setSavedArticle(null);
    setEdit(null);
    setEditError('');
    setExit(null);
    setBatch(null);
    setBatchWorkspace(null);
    setWorkspaceError('');
  }, [kbId]);

  useEffect(() => {
    void reloadWorkspace();
    return () => { ++workspaceSequence.current; };
  }, [reloadWorkspace]);

  const summary = workspace?.drafts.find((draft) => draft.path === articlePath);
  useEffect(() => {
    if (!enabled || !articlePath || !summary?.revision) return;
    let active = true;
    getWikiEditableArticle(kbId, articlePath)
      .then((article) => { if (active) setSavedArticle(article); })
      .catch((error) => { if (active) setWorkspaceError(errorText(error, t('common.loadFailed'))); });
    return () => { active = false; };
  }, [kbId, enabled, articlePath, summary?.revision, workspace?.base_revision]);

  useEffect(() => {
    if (!batch) return;
    let active = true;
    const entries = Object.entries(batch.revisions).filter(([path]) =>
      !batchWorkspace?.drafts.find((draft) => draft.path === path)?.changes);
    setBatchDetails({});
    if (entries.length > 8) return; // Keep the review responsive for large batches.
    void Promise.allSettled(entries.map(async ([path, revision]) => {
      const article = await getWikiEditableArticle(kbId, path);
      return [path, article.revision === revision ? summarizeWikiChange(article) : []] as const;
    })).then((results) => {
      if (active) setBatchDetails(Object.fromEntries(results.flatMap((result) => result.status === 'fulfilled' ? [result.value] : [])));
    });
    return () => { active = false; };
  }, [kbId, batch, batchWorkspace]);

  const articleEdit = edit?.kind === 'article' ? edit.value : null;
  const outlineEdit = edit?.kind === 'outline' ? edit.value : null;
  const dirty = articleEdit ? articleEdit.title !== articleEdit.article.title ||
    articleEdit.markdown !== articleEdit.article.markdown || articleEdit.resolved.length > 0
    : outlineEdit ? JSON.stringify(outlineEdit.outline) !== JSON.stringify(outlineEdit.original) : false;

  useEffect(() => {
    if (!dirty) return;
    function beforeUnload(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = '';
    }
    window.addEventListener('beforeunload', beforeUnload);
    return () => window.removeEventListener('beforeunload', beforeUnload);
  }, [dirty]);

  const guard = useCallback((proceed: () => void, stay?: () => void) => {
    if (saving) {
      stay?.();
      return;
    }
    if (dirty) setExit({ proceed, stay });
    else {
      ++articleSequence.current;
      setOpening(false);
      setEdit(null);
      proceed();
    }
  }, [dirty, saving]);

  async function openArticle(path: string) {
    const sequence = ++articleSequence.current;
    setOpening(true);
    setEditError('');
    try {
      const article = await getWikiEditableArticle(kbId, path);
      if (scope.current === kbId && sequence === articleSequence.current) {
        setEdit({ kind: 'article', value: { article, title: article.title, markdown: article.markdown, resolved: [] } });
      }
    } catch (error) {
      if (scope.current === kbId && sequence === articleSequence.current) setEditError(errorText(error, t('common.loadFailed')));
    } finally {
      if (scope.current === kbId && sequence === articleSequence.current) setOpening(false);
    }
  }

  function openOutline() {
    if (!workspace) return;
    const value = editableWikiOutline(draftOutline || outline, pages, t('wikiTableReading.articleGroup'));
    setEditError('');
    setEdit({ kind: 'outline', value: { original: value, outline: value,
      base: workspace.base_revision, revision: workspace.outline_revision ?? 0, needsReview: workspace.outline_needs_review === true } });
  }

  async function save() {
    if (!edit || saving) return false;
    setSaving(true);
    setEditError('');
    try {
      if (edit.kind === 'article') {
        const { article, title, markdown, resolved } = edit.value;
        const cleanTitle = title.trim();
        if (!cleanTitle) throw new Error(t('wikiEditing.titleRequired'));
        const next = await saveWikiArticle(kbId, {
          path: article.path, title: cleanTitle, base_revision: article.base_revision,
          expected_revision: article.revision,
          markdown: cleanTitle === article.title ? markdown : withWikiTitle(markdown, cleanTitle),
          resolved_conflicts: resolved,
        });
        if (scope.current !== kbId) return false;
        setSavedArticle(next);
        setWorkspace((current) => current ? {
          ...current,
          drafts: next.pending
            ? [...current.drafts.filter((item) => item.path !== next.path), next]
            : current.drafts.filter((item) => item.path !== next.path),
        } : current);
        void reloadWorkspace();
      } else {
        const { outline, base, revision } = edit.value;
        const validFolder = (folder: WikiOutline['topics'][number]): boolean =>
          !!folder.title.trim() && folder.children.every(validFolder);
        if (!outline.topics.every(validFolder)) throw new Error(t('wikiEditing.folderRequired'));
        const next = await saveWikiOutline(kbId, { outline, base_revision: base, expected_revision: revision });
        if (scope.current !== kbId) return false;
        ++workspaceSequence.current;
        setWorkspace(next);
      }
      setEdit(null);
      message.success(t('wikiEditing.saved'));
      return true;
    } catch (error) {
      if (scope.current === kbId) setEditError(errorText(error, t('common.operationFailed')));
      return false;
    } finally {
      if (scope.current === kbId) setSaving(false);
    }
  }

  function openPublish() {
    if (!workspace) return;
    try {
      const pending = snapshotWikiBatch(workspace, newLocalId());
      setBatch(pending);
      setBatchWorkspace(workspace);
      setPublishError('');
    } catch (error) {
      // 打开发布确认弹层失败时必须给出口提示，不能静默「点了没反应」。
      message.error(errorText(error, t('common.operationFailed')));
    }
  }

  async function publish() {
    if (!batch || publishing) return;
    setPublishing(true);
    setPublishError('');
    try {
      await publishWikiEdits(kbId, batch);
      if (scope.current !== kbId) return;
      setBatch(null);
      setBatchWorkspace(null);
      message.success(t('wikiEditing.published'));
      void reloadWorkspace();
      onPublished();
    } catch (error) {
      if (scope.current === kbId) {
        setPublishError(errorText(error, t('common.operationFailed')));
        void reloadWorkspace();
      }
    } finally {
      if (scope.current === kbId) setPublishing(false);
    }
  }

  const cancelExit = () => {
    exit?.stay?.();
    setExit(null);
  };
  const exitModal = (
    <Modal
      title={t('wikiEditing.unsavedTitle')}
      open={!!exit}
      closable={!saving}
      onCancel={cancelExit}
      footer={<Space wrap>
        <Button disabled={saving} onClick={cancelExit}>{t('wikiEditing.continueEditing')}</Button>
        <Button danger disabled={saving} onClick={() => {
          setEdit(null);
          setEditError('');
          setExit(null);
          exit?.proceed();
        }}>{t('wikiEditing.discard')}</Button>
        <Button type="primary" loading={saving} onClick={async () => {
          if (await save()) {
            setExit(null);
            exit?.proceed();
          }
        }}>{t('wikiEditing.saveAndExit')}</Button>
      </Space>}
    >
      {editError ? <Alert type="error" showIcon title={editError} /> : t('wikiEditing.unsavedDescription')}
    </Modal>
  );
  const currentBatch = workspace && batch ? snapshotWikiBatch(workspace, batch.request_id) : null;
  const batchChanged = !!currentBatch && JSON.stringify(currentBatch) !== JSON.stringify(batch);
  const publishModal = (
    <Modal
      title={t('wikiEditing.confirmPublish')}
      open={!!batch}
      okText={publishError ? t('common.retry') : t('wikiEditing.publish')}
      onOk={() => void publish()}
      closable={!publishing}
      confirmLoading={publishing}
      onCancel={() => setBatch(null)}
      cancelButtonProps={{ disabled: publishing }}
      mask={{ closable: !publishing }}
    >
      <p>{t('wikiEditing.confirmDescription')}</p>
      {batchWorkspace?.drafts.length ? <ul className="wiki-publish-articles">
        {batchWorkspace.drafts.map((article) => (
          <li key={article.path}>
            <strong>{article.title}</strong>
            {(article.changes || batchDetails[article.path] || []).map((change, index) => (
              <div className="wiki-publish-diff" key={index}>
                <del>{change.before}</del><ins>{change.after}</ins>
              </div>
            ))}
          </li>
        ))}
      </ul> : null}
      {batchWorkspace?.outline_pending && <p>{t('wikiEditing.pendingOutline')}</p>}
      {publishError && <Alert type="error" showIcon title={publishError} />}
      {publishError && batchChanged && (
        <Button onClick={openPublish}>{t('wikiEditing.reviewLatest')}</Button>
      )}
    </Modal>
  );

  return {
    workspace, workspaceError, reloadWorkspace, dirty, guard, opening, saving, editError,
    draftOutline,
    savedArticle: enabled && savedArticle?.path === articlePath && savedArticle?.pending &&
      savedArticle.revision === summary?.revision ? savedArticle : null,
    outlineEdit, articleEdit,
    setOutline: (outline: WikiOutline) => outlineEdit && setEdit({ kind: 'outline', value: { ...outlineEdit, outline } }),
    setArticle: (value: WikiArticleEdit) => setEdit({ kind: 'article', value }),
    openArticle, openOutline, save, openPublish, publishing,
    editorButtons: edit && (
      <Space wrap>
        <Button onClick={() => guard(() => setEditError(''))} disabled={saving}>{t('common.cancel')}</Button>
        <Button type="primary" aria-label={t('wikiEditing.save')} onClick={() => void save()} disabled={!dirty && !outlineEdit?.needsReview} loading={saving}>{t('wikiEditing.save')}</Button>
      </Space>
    ),
    modals: <>{exitModal}{publishModal}{opening && <Spin size="small" />}</>,
  };
}

function summarizeWikiChange(article: WikiEditableArticle): { before: string; after: string }[] {
  const changes: { before: string; after: string }[] = [];
  if (article.base_title !== article.title) changes.push({ before: article.base_title, after: article.title });
  let before = article.base_markdown.split(/\r?\n/);
  let after = article.markdown.split(/\r?\n/);
  if (before[0]?.startsWith('# ') && after[0]?.startsWith('# ')) {
    before = before.slice(1);
    after = after.slice(1);
  }
  let start = 0;
  while (start < before.length && start < after.length && before[start] === after[start]) start++;
  let beforeEnd = before.length;
  let afterEnd = after.length;
  while (beforeEnd > start && afterEnd > start && before[beforeEnd - 1] === after[afterEnd - 1]) {
    beforeEnd--;
    afterEnd--;
  }
  if (beforeEnd > start || afterEnd > start) {
    changes.push({
      before: before.slice(start, beforeEnd).join('\n').slice(0, 600),
      after: after.slice(start, afterEnd).join('\n').slice(0, 600),
    });
  }
  return changes;
}
