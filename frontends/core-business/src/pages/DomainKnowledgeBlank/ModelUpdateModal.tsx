import React, { useCallback, useEffect, useRef, useState } from 'react';
import { Alert, Button, Checkbox, Modal, Space, Spin, Steps, Tag, Typography, message } from 'antd';
import { useTranslation } from 'react-i18next';
import {
  applyModelUpdate,
  getModelUpdateStatus,
  startModelUpdate,
} from '@/api/domainKnowledge';
import type { ModelUpdateDiff, ModelUpdateJob } from '@/types/domainKnowledge';

import { getErrorMessage } from '@jonex/shared-lib';
const POLL_INTERVAL_MS = 2000;
const YAML_PREVIEW_LIMIT = 8000;

function collectDiffKeys(diff: ModelUpdateDiff | null): string[] {
  if (!diff) return [];
  const keys: string[] = [];
  for (const action of ['added', 'removed'] as const) {
    const bucket = diff[action];
    if (!bucket) continue;
    const singularByKind: Record<string, string> = {
      entities: 'entity', attributes: 'attribute', relations: 'relation', constraints: 'constraint',
    };
    for (const kind of ['entities', 'attributes', 'relations', 'constraints'] as const) {
      const singular = singularByKind[kind];
      for (const name of (bucket[kind] ?? []) as string[]) {
        keys.push(`${action}:${singular}:${name}`);
      }
    }
  }
  for (const item of (diff.modified ?? []) as Array<{ kind: string; name: string; key?: string }>) {
    keys.push(item.key ?? `modified:${item.kind}:${item.name}`);
  }
  return keys;
}

const STAGE_KEYS: Record<string, string> = {
  queued: 'stageQueued',
  normalizing: 'stageNormalizing',
  upserting: 'stageUpserting',
  projecting: 'stageProjecting',
  schema: 'stageSchema',
};

/** 进度展示用：与 Ontology Builder 的 job.status 一一对应（顺序即实际执行顺序） */
const STAGE_ORDER = ['queued', 'normalizing', 'upserting', 'projecting', 'schema'] as const;

interface ModelUpdateModalProps {
  open: boolean;
  kbId: string;
  docId: string;
  docName: string;
  onClose: () => void;
  /** 导入成功后通知父级刷新文档/模型相关数据。 */
  onApplied: () => void;
}

/**
 * 「更新模型」：发起 → 轮询 → 草稿预览 → 人工确认导入。
 *
 * 草稿**不会自动落库**：ready 之前 Apply 按钮一直不可点；invalid/failed 只展示
 * 原因，用户关掉重试即可（重新发起会开新任务）。
 */
export default function ModelUpdateModal({
  open,
  kbId,
  docId,
  docName,
  onClose,
  onApplied,
}: ModelUpdateModalProps) {
  const { t } = useTranslation();
  const [job, setJob] = useState<ModelUpdateJob | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const [started, setStarted] = useState(false);
  const [starting, setStarting] = useState(false);
  const [applying, setApplying] = useState(false);
  const [approved, setApproved] = useState<Record<string, boolean>>({});
  const [error, setError] = useState<string | null>(null);
  const pollTimer = useRef<number | null>(null);
  const cancelled = useRef(false);
  /** 任务发起时刻：轮询每 2s 触发一次重渲染，用它算「已运行 N 秒」，避免用户以为卡死 */
  const startedAtRef = useRef<number | null>(null);

  const stopPolling = useCallback(() => {
    if (pollTimer.current !== null) {
      window.clearTimeout(pollTimer.current);
      pollTimer.current = null;
    }
  }, []);

  // 打开弹窗只重置状态——**不自动发起**；用户点「确认开始」才提交任务。
  useEffect(() => {
    if (!open) return;
    cancelled.current = false;
    setJob(null);
    setJobId(null);
    setStarted(false);
    setStarting(false);
    setApplying(false);
    setApproved({});
    setError(null);
    return () => {
      cancelled.current = true;
      stopPolling();
    };
  }, [open, stopPolling]);

  const handleStart = useCallback(async () => {
    setStarting(true);
    setError(null);
    try {
      const startedJob = await startModelUpdate(kbId, docId);
      if (cancelled.current) return;
      setJob(startedJob);
      setJobId(startedJob.job_id);
      setStarted(true);
      startedAtRef.current = Date.now();
    } catch (err) {
      if (!cancelled.current) {
        setError(getErrorMessage(err, t('domainKnowledge.modelUpdate.startFailed')));
      }
    } finally {
      if (!cancelled.current) setStarting(false);
    }
  }, [kbId, docId, t]);

  useEffect(() => {
    if (!open || !jobId) return;
    let active = true;

    const poll = async () => {
      try {
        const next = await getModelUpdateStatus(kbId, jobId);
        if (!active) return;
        setJob(next);
        if (next.status === 'running') {
          pollTimer.current = window.setTimeout(poll, POLL_INTERVAL_MS);
        }
      } catch (err) {
        if (active) {
          setError(getErrorMessage(err, t('domainKnowledge.modelUpdate.pollFailed')));
        }
      }
    };

    void poll();
    return () => {
      active = false;
      stopPolling();
    };
  }, [open, jobId, kbId, stopPolling, t]);

  const handleApply = async () => {
    if (!job || job.status !== 'ready') return;
    setApplying(true);
    try {
      const diffKeys = collectDiffKeys(job.draft?.diff ?? null);
      // 始终把勾选结果（哪怕是空数组）传给后端，让后端基于旧 TBox 做增量合并，
      // 而不是回落到整份草稿覆盖。
      const approvedChanges = diffKeys.filter((key) => approved[key] === true);
      const applied = await applyModelUpdate(kbId, job.job_id, {
        approvedChanges,
      });
      message.success(
        t('domainKnowledge.modelUpdate.applySuccess', {
          version: applied.schema_version ?? '',
        }),
      );
      onApplied();
      onClose();
    } catch (err) {
      message.error(getErrorMessage(err, t('domainKnowledge.modelUpdate.applyFailed')));
    } finally {
      setApplying(false);
    }
  };

  const status = job?.status ?? 'running';
  const stageIndex = STAGE_ORDER.indexOf(
    (job?.stage as (typeof STAGE_ORDER)[number]) ?? 'queued',
  );
  // 终态（ready/invalid/applied）时所有阶段已执行完；只认运行态阶段值，
  // 避免 "done" 之类非阶段值让 current 回落成 0（显示成「排队中」）。
  const allStagesDone = status === 'ready' || status === 'invalid' || status === 'applied';
  const currentStage = allStagesDone || stageIndex < 0
    ? (allStagesDone ? STAGE_ORDER.length : 0)
    : stageIndex;
  const draft = job?.draft ?? null;
  const diff = draft?.diff ?? null;
  const allDiffKeys = collectDiffKeys(diff);
  const approvedCount = allDiffKeys.filter((key) => approved[key] === true).length;
  const confirmationReady = allDiffKeys.length === 0 || approvedCount > 0;

  const setKeys = (keys: string[], value: boolean) => {
    setApproved((prev) => {
      const next = { ...prev };
      for (const key of keys) next[key] = value;
      return next;
    });
  };

  const renderDiffSection = (
    action: 'added' | 'modified' | 'removed',
    title: string,
    items: Array<{ key: string; label: string }>,
  ) => {
    if (items.length === 0) return null;
    return (
      <div style={{ marginTop: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <strong style={{ fontSize: 13 }}>{title} ({items.length})</strong>
          <Button size="small" onClick={() => setKeys(items.map((i) => i.key), true)}>
            {t('domainKnowledge.modelUpdate.confirmAllGroup')}
          </Button>
          <Button size="small" onClick={() => setKeys(items.map((i) => i.key), false)}>
            {t('domainKnowledge.modelUpdate.rejectAllGroup')}
          </Button>
        </div>
        <div style={{ marginTop: 4, maxHeight: 140, overflow: 'auto' }}>
          {items.map((item) => (
            <div key={item.key} style={{ fontSize: 12, padding: '2px 0' }}>
              <Checkbox
                checked={approved[item.key] === true}
                onChange={(e) => setApproved((prev) => ({ ...prev, [item.key]: e.target.checked }))}
              >
                {item.label}
              </Checkbox>
            </div>
          ))}
        </div>
      </div>
    );
  };
  const yamlPreview =
    draft?.yaml_text && draft.yaml_text.length > YAML_PREVIEW_LIMIT
      ? `${draft.yaml_text.slice(0, YAML_PREVIEW_LIMIT)}\n…`
      : draft?.yaml_text;

  return (
    <Modal
      open={open}
      title={t('domainKnowledge.modelUpdate.title', { name: docName })}
      width={760}
      onCancel={onClose}
      destroyOnClose
      footer={
        <Space>
          <Button onClick={onClose}>
            {started
              ? t('domainKnowledge.modelUpdate.close')
              : t('common.cancel')}
          </Button>
          {started ? (
            <Button
              type="primary"
              disabled={status !== 'ready' || !confirmationReady}
              loading={applying}
              onClick={handleApply}
            >
              {t('domainKnowledge.modelUpdate.apply')}
            </Button>
          ) : (
            <Button type="primary" loading={starting} onClick={handleStart}>
              {t('domainKnowledge.modelUpdate.confirmStart')}
            </Button>
          )}
        </Space>
      }
    >
      <Typography.Paragraph type="secondary">
        {t('domainKnowledge.modelUpdate.description')}
      </Typography.Paragraph>

      {error && <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} />}

      {!started && (
        <>
          <Alert
            type="info"
            showIcon
            message={t('domainKnowledge.modelUpdate.beforeStart')}
            style={{ marginBottom: 12 }}
          />
          {starting && (
            <Space>
              <Spin size="small" />
              <span>{t('domainKnowledge.modelUpdate.starting')}</span>
            </Space>
          )}
        </>
      )}

      {started && job && (
        <>
          <Steps
            size="small"
            style={{ marginBottom: 12 }}
            status={status === 'failed' ? 'error' : status === 'running' ? 'process' : 'finish'}
            current={currentStage}
            items={STAGE_ORDER.map((stage) => ({
              title: t(`domainKnowledge.modelUpdate.${STAGE_KEYS[stage]}`),
            }))}
          />
          <Space style={{ marginBottom: 12 }}>
            <span>{t('domainKnowledge.modelUpdate.statusLabel')}</span>
            {status === 'running' ? (
              <Tag color="processing">
                {t(
                  `domainKnowledge.modelUpdate.${
                    STAGE_KEYS[job.stage] || 'stageRunning'
                  }`,
                )}
              </Tag>
            ) : (
              <Tag color={status === 'ready' || status === 'applied' ? 'success' : 'error'}>
                {t(`domainKnowledge.modelUpdate.status.${status}`)}
              </Tag>
            )}
            {status === 'running' && startedAtRef.current !== null && (
              <Typography.Text type="secondary">
                {t('domainKnowledge.modelUpdate.elapsed', {
                  seconds: Math.max(0, Math.round((Date.now() - startedAtRef.current) / 1000)),
                })}
              </Typography.Text>
            )}
            {job.stats && (
              <Typography.Text type="secondary">
                {t('domainKnowledge.modelUpdate.stats', {
                  entities: job.stats.entities,
                  relations: job.stats.relations,
                  constraints: job.stats.constraints,
                })}
              </Typography.Text>
            )}
          </Space>

          {job.warnings.length > 0 && (
            <Alert
              type="warning"
              showIcon
              style={{ marginBottom: 12 }}
              message={
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {job.warnings.map((w) => (
                    <li key={w}>{w}</li>
                  ))}
                </ul>
              }
            />
          )}

          {status === 'failed' && job.error && (
            <Alert type="error" showIcon message={job.error} style={{ marginBottom: 12 }} />
          )}

          {draft && draft.errors.length > 0 && (
            <Alert
              type="error"
              showIcon
              style={{ marginBottom: 12 }}
              message={t('domainKnowledge.modelUpdate.invalidTitle')}
              description={
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {draft.errors.map((e) => (
                    <li key={e}>{e}</li>
                  ))}
                </ul>
              }
            />
          )}

          {draft && diff && (
            <div style={{ marginBottom: 12 }}>
              <Typography.Text strong>
                {t('domainKnowledge.modelUpdate.diffTitle')}
              </Typography.Text>
              <div style={{ fontSize: 13, marginTop: 6 }}>
                {t('domainKnowledge.modelUpdate.diffCounts', {
                  added: diff.counts.added,
                  modified: diff.counts.modified,
                  removed: diff.counts.removed,
                })}
              </div>
              <div style={{ marginTop: 8, display: 'flex', gap: 8 }}>
                <Button size="small" onClick={() => setKeys(allDiffKeys, true)}>
                  {t('domainKnowledge.modelUpdate.confirmAll')}
                </Button>
                <Button size="small" onClick={() => setKeys(allDiffKeys, false)}>
                  {t('domainKnowledge.modelUpdate.rejectAll')}
                </Button>
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t('domainKnowledge.modelUpdate.selectedCount', {
                    selected: approvedCount,
                    total: allDiffKeys.length,
                  })}
                </Typography.Text>
              </div>
              {renderDiffSection('added',
                t('domainKnowledge.modelUpdate.diffAdded'),
                [
                  ...diff.added.entities.map((n) => ({ key: `added:entity:${n}`, label: `entity:${n}` })),
                  ...diff.added.attributes.map((n) => ({ key: `added:attribute:${n}`, label: `attribute:${n}` })),
                  ...diff.added.relations.map((n) => ({ key: `added:relation:${n}`, label: `relation:${n}` })),
                  ...diff.added.constraints.map((n) => ({ key: `added:constraint:${n}`, label: `constraint:${n}` })),
                ],
              )}
              {renderDiffSection('modified',
                t('domainKnowledge.modelUpdate.diffModified'),
                diff.modified.map((m) => ({
                  key: m.key ?? `modified:${m.kind}:${m.name}`,
                  label: `${m.kind}:${m.name} (${m.changes.join(',')})`,
                })),
              )}
              {renderDiffSection('removed',
                t('domainKnowledge.modelUpdate.diffRemoved'),
                [
                  ...diff.removed.entities.map((n) => ({ key: `removed:entity:${n}`, label: `entity:${n}` })),
                  ...diff.removed.attributes.map((n) => ({ key: `removed:attribute:${n}`, label: `attribute:${n}` })),
                  ...diff.removed.relations.map((n) => ({ key: `removed:relation:${n}`, label: `relation:${n}` })),
                  ...diff.removed.constraints.map((n) => ({ key: `removed:constraint:${n}`, label: `constraint:${n}` })),
                ],
              )}
              {allDiffKeys.length > 0 && approvedCount === 0 && (
                <Typography.Text type="warning" style={{ fontSize: 12, display: 'block', marginTop: 6 }}>
                  {t('domainKnowledge.modelUpdate.noChangesSelected')}
                </Typography.Text>
              )}
            </div>
          )}

          {draft && (
            <>
              <Typography.Text strong>
                {t('domainKnowledge.modelUpdate.preview')}
              </Typography.Text>
              <pre
                style={{
                  marginTop: 8,
                  maxHeight: 320,
                  overflow: 'auto',
                  padding: 12,
                  borderRadius: 6,
                  background: 'var(--yx-bg-subtle)',
                  border: '1px solid var(--yx-border)',
                  fontSize: 12,
                  whiteSpace: 'pre-wrap',
                  wordBreak: 'break-word',
                }}
              >
                {yamlPreview}
              </pre>
            </>
          )}
        </>
      )}
    </Modal>
  );
}
