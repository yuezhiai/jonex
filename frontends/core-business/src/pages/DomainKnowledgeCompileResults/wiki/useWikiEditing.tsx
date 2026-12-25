import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Alert, Button, Checkbox, Modal, Space, Spin, message } from 'antd';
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

function hasChanges(edit: EditState) {
  const articleEdit = edit.kind === 'article' ? edit.value : null;
  const outlineEdit = edit.kind === 'outline' ? edit.value : null;
  return articleEdit ? articleEdit.title !== articleEdit.article.title ||
    articleEdit.markdown !== articleEdit.article.markdown || articleEdit.intent !== (articleEdit.article.intent || 'correct') ||
    JSON.stringify(articleEdit.resolutions || {}) !== JSON.stringify(articleEdit.article.resolutions || {}) ||
    JSON.stringify(articleEdit.operations ?? []) !== JSON.stringify(articleEdit.article.operations ?? [])
    : outlineEdit?.needsReview || (outlineEdit ? JSON.stringify(outlineEdit.outline) !== JSON.stringify(outlineEdit.original) : false);
}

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
  onPublished: (sha: string, draft?: WikiArticleEdit, outline?: WikiOutline) => void;
}) {
  const { t } = useTranslation();
  const [workspace, setWorkspace] = useState<WikiEditWorkspace | null>(null);
  const [workspaceError, setWorkspaceError] = useState('');
  const [edit, updateEdit] = useState<EditState | null>(null);
  const editRef = useRef<EditState | null>(null);
  const setEdit = useCallback((next: EditState | null) => {
    editRef.current = next;
    updateEdit(next);
  }, []);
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
  const dirty = !!edit && hasChanges(edit);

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
    if (saving || flight.current) {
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
        setEdit({ kind: 'article', value: { article, title: article.title, markdown: article.markdown, operations: article.operations,
          resolved: Object.keys(article.resolutions || {}), resolutions: article.resolutions || {}, intent: article.intent || 'correct'  } });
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

  const flight = useRef<Promise<boolean> | null>(null);
  const committing = useRef(false);
  const [autoSaving, setAutoSaving] = useState(false);

  // A background save only advances the base of the draft. Keystrokes
  // arriving while the PUT is in flight must survive its acknowledgement.
  async function persist(snapshot: EditState) {
    try {
      if (snapshot.kind === 'article') {
        const { article, title, markdown, resolved } = snapshot.value;
        const cleanTitle = title.trim();
        if (!cleanTitle) throw new Error(t('wikiEditing.titleRequired'));
        const next = await saveWikiArticle(kbId, {
          path: article.path, title: cleanTitle, base_revision: article.base_revision,
          expected_revision: article.revision,
          markdown: cleanTitle === article.title ? markdown : withWikiTitle(markdown, cleanTitle),
          resolved_conflicts: resolved, resolutions: snapshot.value.resolutions, intent: snapshot.value.intent,
          operations: snapshot.value.operations ?? [],
        });
        const live = editRef.current;
        if (scope.current !== kbId || live?.kind !== 'article' || live.value.article !== article) return false;
        ++workspaceSequence.current;
        setWorkspace(current => current && ({
          ...current,
          drafts: next.pending
            ? [...current.drafts.filter(item => item.path !== next.path), next]
            : current.drafts.filter(item => item.path !== next.path),
        }));
        const acknowledged = live === snapshot;
        const synced = acknowledged ? {
          title: next.title, markdown: next.markdown, operations: next.operations,
          resolutions: next.resolutions, resolved: Object.keys(next.resolutions || {}), intent: next.intent || 'correct' as const,
        } : {
          // Preserve edits made after a simultaneous title change.
          markdown: title !== article.title ? withWikiTitle(live.value.markdown, next.title) : live.value.markdown,
        };
        setEdit({ kind: 'article', value: { ...live.value, ...synced, article: next } });
      } else {
        const { outline, base, revision } = snapshot.value;
        const valid = (folder: WikiOutline['topics'][number]): boolean =>
          !!folder.title.trim() && folder.children.every(valid);
        if (!outline.topics.every(valid)) throw new Error(t('wikiEditing.folderRequired'));
        const next = await saveWikiOutline(kbId, { outline, base_revision: base, expected_revision: revision });
        const live = editRef.current;
        if (scope.current !== kbId || live?.kind !== 'outline' || live.value.revision !== revision) return false;
        ++workspaceSequence.current;
        setWorkspace(next);
        setEdit({ kind: 'outline', value: { ...live.value, original: outline, revision: next.outline_revision ?? 0,
          base: next.base_revision, needsReview: false } });
      }
      return true;
    } catch (error) {
      if (scope.current === kbId) setEditError(errorText(error, t('common.operationFailed')));
      return false;
    }
  }

  async function flush() {
    if (flight.current && !(await flight.current)) return false;
    if (scope.current !== kbId || !editRef.current) return false;
    if (!hasChanges(editRef.current)) return true;
    setEditError('');
    const work = persist(editRef.current);
    flight.current = work;
    try { return await work; } finally { if (flight.current === work) flight.current = null; }
  }

  async function save(close = true) {
    if (committing.current || !editRef.current) return false;
    committing.current = true;
    setSaving(true);
    try {
      if (!(await flush())) return false;
      if (close) { setEdit(null); void reloadWorkspace(); }
      if (!close) message.success(t('wikiEditing.saved'));
      return true;
    } finally {
      committing.current = false;
      setSaving(false);
    }
  }

  useEffect(() => {
    if (!dirty || saving || autoSaving || publishing || editError || exit || outlineEdit?.needsReview ||
      (articleEdit && (!articleEdit.title.trim() || articleEdit.article.conflicts?.length))) return;
    const timer = window.setTimeout(async () => {
      if (committing.current || flight.current || editRef.current !== edit) return;
      setAutoSaving(true);
      try { await flush(); } finally { setAutoSaving(false); }
    }, 1250);
    return () => window.clearTimeout(timer);
  }, [edit, dirty, saving, autoSaving, publishing, exit, editError]);

  async function publishCurrent() {
    if (committing.current || publishing || !editRef.current) return;
    committing.current = true;
    setPublishing(true);
    setSaving(true);
    try {
      if (!(await flush())) return;
      const live = editRef.current;
      if (!live || scope.current !== kbId) return;
      if (live.kind === 'article' && !live.value.article.pending) {
        message.info('当前文章没有待发布的修改');
        return;
      }
      const target = live.kind === 'article' ? live.value.article : null;
      const base = target?.current_revision || (live.kind === 'outline' ? live.value.base : '');
      const result = await publishWikiEdits(kbId, {
        base_revision: base, request_id: newLocalId(), only_selected: true,
        revisions: target ? { [target.path]: target.revision } : {},
        outline_revision: live.kind === 'outline' ? live.value.revision : null,
      });
      if (scope.current !== kbId) return;
      setEdit(null);
      message.success(t('wikiEditing.published'));
      if (result.bundle_sha !== revision) setWorkspace(null);
      else void reloadWorkspace();
      const tree = live.kind === 'outline' && result.previous_bundle_sha === base && base === revision &&
        result.unchanged_articles_from === base &&
        result.edit_base === 'immutable_base' && result.publication?.kind === 'outline' &&
        result.publication.outline_changed && result.publication.article_count === 0 ? live.value.outline : undefined;
      onPublished(result.bundle_sha, live.kind === 'article' ? live.value : undefined, tree);
    } catch (error) {
      if (scope.current === kbId) setEditError(errorText(error, t('common.operationFailed')));
    } finally {
      committing.current = false;
      setSaving(false);
      setPublishing(false);
    }
  }
  useEffect(() => {
    if (!edit) return;
    function hotkey(event: KeyboardEvent) {
      if (event.isComposing || !(event.ctrlKey || event.metaKey) || exit || event.repeat) return;
      if (event.key.toLowerCase() === 's') { event.preventDefault(); void save(false); }
      if (event.key === 'Enter') { event.preventDefault(); void publishCurrent(); }
    }
    window.addEventListener('keydown', hotkey);
    return () => window.removeEventListener('keydown', hotkey);
  });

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
      const result = await publishWikiEdits(kbId, batch);
      if (scope.current !== kbId) return;
      setBatch(null);
      setBatchWorkspace(null);
      message.success(t('wikiEditing.published'));
      if (result.bundle_sha !== revision) setWorkspace(null);
      else void reloadWorkspace();
      onPublished(result.bundle_sha);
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
      okButtonProps={{ disabled: !batch || (!Object.keys(batch.revisions).length && !batch.outline_revision) }}
      onCancel={() => setBatch(null)}
      cancelButtonProps={{ disabled: publishing }}
      mask={{ closable: !publishing }}
    >
      <p>勾选本次要发布的内容。未选中的草稿会继续保留。</p>
      {batchWorkspace?.drafts.length ? <ul className="wiki-publish-articles">
        {batchWorkspace.drafts.map((article) => (
          <li key={article.path}>
            <Checkbox disabled={publishing} checked={!!batch?.revisions[article.path]} onChange={e => {
              if (!batch) return;
              const revisions = { ...batch.revisions };
              if (e.target.checked) revisions[article.path] = article.revision;
              else delete revisions[article.path];
              setBatch({ ...batch, only_selected: true, request_id: newLocalId(), revisions });
            }}><strong>{article.title}</strong></Checkbox>
            {(article.changes || batchDetails[article.path] || []).map((change, index) => (
              <div className="wiki-publish-diff" key={index}>
                <del>{change.before.trim()}</del><ins>{change.after.trim()}</ins>
              </div>
            ))}
          </li>
        ))}
      </ul> : null}
      {batchWorkspace?.outline_pending && <Checkbox disabled={publishing} checked={!!batch?.outline_revision}
        onChange={e => batch && setBatch({ ...batch, only_selected: true, request_id: newLocalId(),
          outline_revision: e.target.checked ? batchWorkspace.outline_revision ?? null : null })}>{t('wikiEditing.pendingOutline')}</Checkbox>}
      {publishError && <Alert type="error" showIcon title={publishError} />}
      {publishError && batchChanged && (
        <Button onClick={openPublish}>{t('wikiEditing.reviewLatest')}</Button>
      )}
    </Modal>
  );

  return {
    workspace, workspaceError, reloadWorkspace, dirty, guard, opening, saving, editError,
    draftOutline,
    hasArticleDraft: enabled && !!summary,
    outlineEdit, articleEdit,
    setOutline: (outline: WikiOutline) => {
      const current = editRef.current;
      if (current?.kind === 'outline') { setEditError(''); setEdit({ kind: 'outline', value: { ...current.value, outline } }); }
    },
    setArticle: (value: WikiArticleEdit) => {
      const live = editRef.current;
      if (live?.kind === 'article') { setEditError(''); setEdit({ kind: 'article', value: { ...value, article: live.value.article } }); }
    },
    openArticle, openOutline, save, openPublish, publishing,
    editorButtons: edit && (
      <div className="wiki-edit-actions">
        <span role="status">{editError ? '请核对修改' : publishing ? '正在发布…' : autoSaving || saving ? '正在保存…' :
          dirty ? '等待保存' : articleEdit?.article.pending || (outlineEdit && workspace?.outline_pending) ? '草稿已保存' : '无新修改'}</span>
        <Button size="small" type="text" onClick={() => void save()} disabled={saving}>完成</Button>
        <Button type="primary" loading={publishing} disabled={saving || (!dirty && !autoSaving &&
          !(articleEdit?.article.pending || (outlineEdit && workspace?.outline_pending)))}
          onClick={() => void publishCurrent()}>{outlineEdit ? '发布目录' : '发布本文'}</Button>
      </div>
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
