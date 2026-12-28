import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Collapse, Descriptions, Empty, Input, Modal, Popconfirm, Select, Space, Spin, Switch,
  Table, Tag, Tooltip, Typography, message,
} from 'antd';
import { ReloadOutlined, SearchOutlined, ThunderboltOutlined, UploadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router-dom';

import LogicConflictDrawer from './LogicConflictDrawer';
import LogicRuleDetailDrawer from './LogicRuleDetailDrawer';
import {
  getLogicCurrentRulesetState,
  getLogicRegulation,
  type LogicRuleDetail,
  type LogicRuleDrift,
  getLogicKbRuleset,
  listLogicRuleSources,
  listLogicRules,
  setLogicRuleSelection,
  previewLogicResolvedReleaseUpdate,
  publishLogicResolvedRelease,
  getLogicResolvedRulesetRelease,
  rollbackLogicResolvedRelease,
  setLogicRuleSourceEnabled,
  switchLogicRuleSourceRelease,
  type LogicCurrentRulesetState,
  type LogicFlatRule,
  type LogicKbRuleset,
  type LogicReleaseUpdatePreview,
  type LogicRuleConflict,
  type LogicRuleSource,
  type LogicRuleSourceRelease,
  type LogicRuleSources,
} from '@/api/logicEngine';

interface Props {
  kbId: string;
  scope: string;
  canWrite?: boolean;
}

const short = (value?: string | null) => (value ? value.slice(0, 8) : '-');
const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * 规则页：规则清单 + 当前规则集。
 *
 * 规则集区块的口径（R10）：**改 binding 只是准备**，启停/切换不会动线上口径；
 * 只有「发布解析版本」才切线上，发布与回滚都要带上 expected_release_id（乐观锁）。
 */
export default function LogicRulesTab({ kbId, scope, canWrite = false }: Props) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [rules, setRules] = useState<LogicFlatRule[]>([]);
  const [state, setState] = useState<LogicCurrentRulesetState | null>(null);
  const [sources, setSources] = useState<LogicRuleSources | null>(null);
  const [kbRuleset, setKbRuleset] = useState<LogicKbRuleset | null>(null);
  const [preview, setPreview] = useState<LogicReleaseUpdatePreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  // 全库规则（折叠区）：只列当前生效解析版本里的规则，可按 ID / 名称 / 来源规制搜索
  const [ruleKeyword, setRuleKeyword] = useState('');
  const [effectiveRules, setEffectiveRules] = useState<{ id: string; title: string }[] | null>(null);
  // 规则详情抽屉：平铺清单只有摘要，明细（check/when/证据/样例/条款原文）按需拉
  const [ruleDetail, setRuleDetail] = useState<LogicRuleDetail | null>(null);
  const [ruleDetailOpen, setRuleDetailOpen] = useState(false);
  const [ruleDetailMeta, setRuleDetailMeta] = useState<{ name: string; status: string; drift: LogicRuleDrift | null }>({ name: '', status: '', drift: null });
  const [ruleDetailLoading, setRuleDetailLoading] = useState(false);
  // 冲突对比抽屉：裁决前要能看清各来源的实际定义差异
  const [conflictTarget, setConflictTarget] = useState<LogicRuleConflict | null>(null);
  // 历史解析版本的内容抽屉（点版本号打开）
  const [error, setError] = useState<string | null>(null);
  const [previewOpen, setPreviewOpen] = useState(false);
  const [previewLoading, setPreviewLoading] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [ruleList, current, sourceList, pending, kbRuleSet] = await Promise.all([
        listLogicRules(kbId, { scope }),
        scope ? getLogicCurrentRulesetState(kbId, scope) : Promise.resolve(null),
        scope ? listLogicRuleSources(kbId, scope) : Promise.resolve(null),
        scope ? previewLogicResolvedReleaseUpdate(kbId, scope) : Promise.resolve(null),
        getLogicKbRuleset(kbId, scope),
      ]);
      setRules(ruleList);
      setState(current);
      setSources(sourceList);
      setPreview(pending);
      setKbRuleset(kbRuleSet);
      const releaseId = current?.resolvedRelease?.id || '';
      if (releaseId) {
        try {
          const release = await getLogicResolvedRulesetRelease(releaseId);
          setEffectiveRules(release.rules.map((item) => ({ id: item.id, title: item.title })));
        } catch {
          setEffectiveRules([]);
        }
      } else {
        setEffectiveRules([]);
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [kbId, scope]);

  useEffect(() => {
    void load();
  }, [load]);

  const currentReleaseId = state?.resolvedRelease?.id ?? '';

  const withBusy = async (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await work();
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  // 「发布解析版本」弹窗：来源启用 / 各来源取哪个 release 都是**下次发布**的输入，
  // 收进弹窗里选完一起提交；规则页本身只展示当前生效版本的内容。
  const [publishOpen, setPublishOpen] = useState(false);
  const [publishBaseline, setPublishBaseline] = useState<LogicRuleSource[]>([]);
  const [publishDraft, setPublishDraft] = useState<LogicRuleSource[]>([]);
  const [publishBusy, setPublishBusy] = useState(false);

  const openPublishModal = async () => {
    setError(null);
    try {
      const fresh = await listLogicRuleSources(kbId, scope);
      const list = fresh.sources ?? [];
      setSources(fresh);
      setPublishBaseline(list.map((item) => ({ ...item, availableReleases: [...item.availableReleases] })));
      setPublishDraft(list.map((item) => ({ ...item, availableReleases: [...item.availableReleases] })));
    } catch (err) {
      setError(errorText(err));
      return;
    }
    setPublishOpen(true);
  };

  const confirmPublish = async () => {
    setPublishBusy(true);
    setError(null);
    try {
      const original = new Map(publishBaseline.map((item) => [item.regulationId, item]));
      for (const row of publishDraft) {
        const before = original.get(row.regulationId);
        if (!before) continue;
        if (before.enabled !== row.enabled) {
          await setLogicRuleSourceEnabled(kbId, { scope, regulationId: row.regulationId, enabled: row.enabled });
        }
        if (before.bindingReleaseId !== row.bindingReleaseId) {
          await switchLogicRuleSourceRelease(kbId, { scope, regulationId: row.regulationId, releaseId: row.bindingReleaseId });
        }
      }
      const result = await publishLogicResolvedRelease(kbId, {
        scope, expectedReleaseId: currentReleaseId,
      });
      message.success(
        result.reused
          ? t('logicRules.publishNoChange')
          : t('logicRules.published', { release: short(result.release.id) }),
      );
      setPublishOpen(false);
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setPublishBusy(false);
    }
  };

  const handleRollback = (targetReleaseId: string) =>
    withBusy(async () => {
      const result = await rollbackLogicResolvedRelease(kbId, {
        scope, targetReleaseId, expectedReleaseId: currentReleaseId,
      });
      message.success(
        result.reused
          ? t('logicRules.publishNoChange')
          : t('logicRules.rolledBack', { release: short(result.release.id) }),
      );
    });

  const handleSelect = (ruleId: string, regulationId: string) =>
    withBusy(async () => {
      await setLogicRuleSelection(kbId, ruleId, regulationId, scope);
      message.success(t('logicRules.selectionSaved'));
    });

  const handlePreview = async () => {
    setPreviewLoading(true);
    setPreviewOpen(true);
    try {
      const result = await previewLogicResolvedReleaseUpdate(kbId, scope);
      setPreview(result);
    } catch (err) {
      setError(errorText(err));
      setPreviewOpen(false);
    } finally {
      setPreviewLoading(false);
    }
  };

  const openRuleDetail = async (row: LogicFlatRule) => {
    setRuleDetailOpen(true);
    setRuleDetail(null);
    setRuleDetailLoading(true);
    setRuleDetailMeta({ name: row.regulationName, status: row.regulationStatus, drift: row.metadataDrift });
    try {
      const detail = await getLogicRegulation(row.regulationId);
      setRuleDetail((detail.rules ?? []).find((item) => item.id === row.ruleId) ?? null);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setRuleDetailLoading(false);
    }
  };

  // 全库规则只列**当前生效解析版本**里的规则：草稿规制、未选中的来源都不在里面。
  const effectiveRows = (() => {
    if (!effectiveRules || !effectiveRules.length) return [] as LogicFlatRule[];
    return effectiveRules
      .map((eff) => {
        const candidates = rules.filter((row) => row.ruleId === eff.id);
        return candidates.find((row) => row.title === eff.title) ?? candidates[0] ?? null;
      })
      .filter((row): row is LogicFlatRule => row !== null);
  })();
  const ruleKeywordNorm = ruleKeyword.trim().toLowerCase();
  const searchedRules = ruleKeywordNorm
    ? effectiveRows.filter((row) =>
      row.ruleId.toLowerCase().includes(ruleKeywordNorm)
      || row.title.toLowerCase().includes(ruleKeywordNorm)
      || row.regulationName.toLowerCase().includes(ruleKeywordNorm))
    : effectiveRows;

  const ruleColumns = [
    {
      title: t('logicRules.column.ruleId'),
      dataIndex: 'ruleId',
      key: 'ruleId',
      width: 200,
      render: (_: unknown, row: LogicFlatRule) => (
        <Typography.Link onClick={() => void openRuleDetail(row)}>{row.ruleId}</Typography.Link>
      ),
    },
    { title: t('logicRules.column.title'), dataIndex: 'title', key: 'title' },
    {
      title: t('logicRules.column.regulation'),
      key: 'regulation',
      width: 180,
      render: (_: unknown, row: LogicFlatRule) => (
        <Space size={4} wrap>
          <Typography.Text>{row.regulationName}</Typography.Text>
          <Tag color={row.published ? 'success' : 'default'}>
            {row.published ? t('logicRules.statusPublished') : t('logicRules.statusDraft')}
          </Tag>
        </Space>
      ),
    },
    {
      title: t('logicRules.column.release'),
      key: 'release',
      width: 110,
      render: (_: unknown, row: LogicFlatRule) => {
        if (row.regulationReleaseId) {
          return <Typography.Text code>{short(row.regulationReleaseId)}</Typography.Text>;
        }
        // 草稿没有 binding / release：说"未发布"比留一个 "-" 清楚
        return row.published
          ? '-'
          : <Typography.Text type="secondary">{t('logicRules.notPublished')}</Typography.Text>;
      },
    },
    {
      title: t('logicRules.column.applicability'),
      key: 'applicability',
      width: 170,
      render: (_: unknown, row: LogicFlatRule) => {
        const inForce = state?.applicabilityRevision?.ruleApplicability?.[row.ruleId];
        const applicability = inForce ?? row.metadata.applicability;
        if (!applicability) return t('logicRules.applicabilityInherit');
        if (applicability.inheritRegulation) return t('logicRules.applicabilityInherit');
        return applicability.documentCategoryCodes.length
          ? applicability.documentCategoryCodes.join(', ')
          : t('logicRules.applicabilityGeneral');
      },
    },
    {
      title: t('logicRules.column.enabled'),
      key: 'enabled',
      width: 90,
      render: (_: unknown, row: LogicFlatRule) => {
        // 草稿还没进执行：启用状态对它没有意义，统一灰 Tag（不显示绿色误导）
        if (!row.published) {
          return (
            <Tooltip title={t('logicRules.enabledDraftHint')}>
              <Tag>{t('logicRules.enabled')}</Tag>
            </Tooltip>
          );
        }
        return (
          <Tag color={row.enabled ? 'success' : 'default'}>
            {row.enabled ? t('logicRules.enabled') : t('logicRules.disabled')}
          </Tag>
        );
      },
    },
  ];

  const sourceColumns = [
    {
      title: t('logicRules.column.sourceRegulation'),
      key: 'regulation',
      render: (_: unknown, row: LogicRuleSource) => (
        <Typography.Text code>{short(row.regulationId)}</Typography.Text>
      ),
    },
    {
      title: t('logicRules.column.enabled'),
      key: 'enabled',
      width: 100,
      render: (_: unknown, row: LogicRuleSource) => (
        <Switch
          size="small"
          checked={row.enabled}
          disabled={!canWrite || publishBusy}
          onChange={(checked) => setPublishDraft((prev) => prev.map((item) => (
            item.regulationId === row.regulationId ? { ...item, enabled: checked } : item
          )))}
        />
      ),
    },
    {
      title: t('logicRules.sourceRelease'),
      key: 'release',
      width: 240,
      render: (_: unknown, row: LogicRuleSource) => (
        row.availableReleases.length > 1
          ? (
            <Select
              size="small"
              style={{ width: 220 }}
              value={row.bindingReleaseId}
              disabled={!canWrite || publishBusy}
              onChange={(value) => setPublishDraft((prev) => prev.map((item) => (
                item.regulationId === row.regulationId ? { ...item, bindingReleaseId: value } : item
              )))}
              options={row.availableReleases.map((release) => ({
                value: release.releaseId,
                label: `v${release.releaseVersion} · ${short(release.releaseId)} · ${release.ruleCount}`,
              }))}
            />
          )
          : (
            <Space size={4}>
              <Typography.Text code>{short(row.bindingReleaseId)}</Typography.Text>
              <Tag>v{row.availableReleases[0]?.releaseVersion ?? 1}</Tag>
            </Space>
          )
      ),
    },
  ];

  const pendingChange = preview ? !preview.unchanged : false;
  const conflicts = kbRuleset?.conflicts ?? [];

  return (
    <div>
      <Space style={{ marginBottom: 8 }} wrap>
        <Typography.Title level={5} style={{ margin: 0 }}>
          {t('logicRules.rulesetTitle')}
        </Typography.Title>
        <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
          {t('logicCenter.refresh')}
        </Button>
        <Button size="small" icon={<ThunderboltOutlined />} onClick={() => void handlePreview()}>
          {t('logicRules.previewUpdate')}
        </Button>
        <Button
          size="small"
          type="primary"
          icon={<UploadOutlined />}
          loading={busy}
          disabled={!canWrite || !scope}
          onClick={() => void openPublishModal()}
        >
          {t('logicRules.publish')}
        </Button>
        <Typography.Link
          onClick={() => navigate(`/domain-knowledge/${kbId}/logic/release-history${scope ? `?scope=${encodeURIComponent(scope)}` : ''}`)}
        >
          {t('logicRules.releaseHistory')}
        </Typography.Link>
      </Space>
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}

      {pendingChange ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('logicRules.pendingChange', {
            current: preview?.ruleCountCurrent ?? 0,
            next: preview?.ruleCountNext ?? 0,
          })}
        />
      ) : null}

      <Descriptions bordered size="small" column={2} style={{ marginBottom: 16 }}>
        <Descriptions.Item label={t('logicRules.field.release')}>
          {short(state?.resolvedRelease?.id)}
          {state?.resolvedRelease?.status
            ? <Tag style={{ marginLeft: 8 }}>{state.resolvedRelease.status}</Tag>
            : null}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.rulesetHash')}>
          <Typography.Text code>{short(state?.resolvedRelease?.rulesetHash)}</Typography.Text>
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.ruleCount')}>
          {state?.resolvedRelease?.ruleCount ?? '-'}
          {/* 平铺表里还含草稿规则：不标注的话"卡片 1 条 / 表 2 行"看起来像 bug */}
          <Tooltip title={t('logicRules.ruleCountHint')}>
            <Typography.Text type="secondary" style={{ marginLeft: 6 }}>
              {t('logicRules.ruleCountScope')}
            </Typography.Text>
          </Tooltip>
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.sources')}>
          {(state?.resolvedRelease?.sourceManifest ?? []).length}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.revision')}>
          {short(state?.applicabilityRevision?.id)}
          {state?.applicabilityRevision?.status
            ? <Tag style={{ marginLeft: 8 }}>{state.applicabilityRevision.status}</Tag>
            : null}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.drift')}>
          {state?.ruleMetadataDrift?.driftRuleCount
            ? (
              <Tag color="warning">
                {t('logicRules.driftCount', { count: state.ruleMetadataDrift.driftRuleCount })}
              </Tag>
            )
            : <Tag color="success">{t('logicRules.driftNone')}</Tag>}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.conflicts')}>
          {(() => {
            // 三个数含义完全不同，以前加在一起叫"未裁决"，于是出现
            // "1 处冲突/未裁决" 但下面表格显示"已裁决"的自相矛盾。
            const conflicts = state?.conflicts;
            const unresolvedCount = conflicts?.unresolved.length ?? 0;
            const totalConflicts = conflicts?.conflicts.length ?? 0;
            const rejectedCount = conflicts?.rejected.length ?? 0;
            if (unresolvedCount) {
              return (
                <Tooltip title={t('logicRules.conflictUnresolvedHint')}>
                  <Tag color="error">
                    {t('logicRules.conflictUnresolved', { count: unresolvedCount })}
                  </Tag>
                </Tooltip>
              );
            }
            if (totalConflicts) {
              return (
                <Tooltip title={t('logicRules.conflictResolvedHint')}>
                  <Tag color="warning">
                    {t('logicRules.conflictAllResolved', { count: totalConflicts })}
                  </Tag>
                </Tooltip>
              );
            }
            if (rejectedCount) {
              return <Tag color="error">{t('logicRules.conflictRejected', { count: rejectedCount })}</Tag>;
            }
            return <Tag color="success">{t('logicRules.conflictNone')}</Tag>;
          })()}
        </Descriptions.Item>
        <Descriptions.Item label={t('logicRules.field.humanSelected')}>
          {state?.conflicts?.humanSelected ?? 0}
        </Descriptions.Item>
      </Descriptions>

      <Collapse
        size="small"
        style={{ marginBottom: 16 }}
        items={[{
          key: 'conflicts',
          label: (
            <Space size={8} wrap>
              <Typography.Text strong>{t('logicRules.conflictsTitle')}</Typography.Text>
              {conflicts.length
                ? <Tag color="error">{conflicts.length}</Tag>
                : <Tag color="success">{t('logicRules.conflictNone')}</Tag>}
            </Space>
          ),
          children: conflicts.length ? (
            <>
              <Table<LogicRuleConflict>
                size="small"
                rowKey="ruleId"
                dataSource={conflicts}
                pagination={false}
                style={{ marginBottom: 4 }}
                columns={[
                  {
                    title: t('logicRules.column.ruleId'),
                    key: 'rule',
                    width: 220,
                    render: (_: unknown, row: LogicRuleConflict) => (
                      <Space direction="vertical" size={0}>
                        <Typography.Text code>{row.ruleId}</Typography.Text>
                        <Typography.Text type="secondary">{row.title}</Typography.Text>
                      </Space>
                    ),
                  },
                  {
                    title: t('logicRules.column.candidates'),
                    key: 'candidates',
                    render: (_: unknown, row: LogicRuleConflict) => (
                      <Space direction="vertical" size={4}>
                        {row.candidates.map((candidate) => (
                          <Space key={candidate.regulationId} size={6} wrap>
                            <Typography.Link onClick={() => setConflictTarget(row)}>
                              {candidate.regulationName}
                            </Typography.Link>
                            <Tag>{candidate.action}</Tag>
                            <Typography.Text type="secondary">{candidate.predicate}</Typography.Text>
                            {row.selectedRegulationId === candidate.regulationId
                              ? <Tag color="success">{t('logicRules.chosen')}</Tag>
                              : (
                                <Button
                                  size="small"
                                  type="link"
                                  disabled={!canWrite || busy}
                                  onClick={() => void handleSelect(row.ruleId, candidate.regulationId)}
                                >
                                  {t('logicRules.chooseThis')}
                                </Button>
                              )}
                          </Space>
                        ))}
                      </Space>
                    ),
                  },
                  {
                    title: t('logicRules.column.status'),
                    key: 'status',
                    width: 150,
                    render: (_: unknown, row: LogicRuleConflict) => (
                      row.resolved
                        ? <Tag color="success">{t('logicRules.resolved')}</Tag>
                        : (
                          <Space direction="vertical" size={0}>
                            <Tag color="warning">{t('logicRules.unresolved')}</Tag>
                            {row.staleReason ? (
                              <Typography.Text type="secondary">
                                {t('logicRules.staleReason', { reason: row.staleReason })}
                              </Typography.Text>
                            ) : null}
                          </Space>
                        )
                    ),
                  },
                ]}
              />
              <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 16 }}>
                {t('logicRules.selectionHint')}
              </Typography.Text>
            </>
          ) : (
            <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 16 }}>
              {t('logicRules.conflictNoneHint')}
            </Typography.Text>
          ),
        }]}
      />

      <Collapse
        size="small"
        style={{ marginTop: 16 }}
        items={[{
          key: 'effective-rules',
          label: (
            <Space size={8} wrap>
              <Typography.Text strong>{t('logicRules.rulesTitle')}</Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                {t('logicRules.effectiveOnlyHint', { count: effectiveRows.length })}
              </Typography.Text>
            </Space>
          ),
          children: (
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Space wrap>
                <Input
                  allowClear
                  prefix={<SearchOutlined />}
                  style={{ width: 280 }}
                  placeholder={t('logicRules.ruleSearchPlaceholder')}
                  value={ruleKeyword}
                  onChange={(event) => setRuleKeyword(event.target.value)}
                />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t('logicRules.detailHint')}
                </Typography.Text>
              </Space>
              <Table<LogicFlatRule>
                size="small"
                rowKey={(row) => `${row.regulationId}:${row.ruleId}`}
                loading={loading}
                dataSource={searchedRules}
                columns={ruleColumns}
                pagination={{
                  defaultPageSize: 20,
                  pageSizeOptions: [20, 50, 100],
                  showSizeChanger: true,
                  showTotal: (total) => t('logicRules.totalRules', { count: total }),
                }}
                scroll={{ x: 1400 }}
                locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicRules.empty')} /> }}
              />
            </Space>
          ),
        }]}
      />

      <Modal
        open={publishOpen}
        onCancel={() => { if (!publishBusy) setPublishOpen(false); }}
        width={760}
        title={t('logicRules.publishModalTitle')}
        okText={t('logicRules.publishConfirm')}
        cancelText={t('common.cancel')}
        confirmLoading={publishBusy}
        okButtonProps={{ disabled: !canWrite || !scope }}
        onOk={() => void confirmPublish()}
      >
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Alert type="info" showIcon message={t('logicRules.publishModalHint')} />
          <Table<LogicRuleSource>
            size="small"
            rowKey="regulationId"
            dataSource={publishDraft}
            columns={sourceColumns}
            pagination={false}
            locale={{ emptyText: t('logicRules.empty') }}
          />
          {preview && !preview.unchanged ? (
            <Typography.Text type="secondary">
              {t('logicRules.publishModalPreview', {
                current: preview.ruleCountCurrent,
                next: preview.ruleCountNext,
              })}
            </Typography.Text>
          ) : null}
          {conflicts.length ? (
            <Alert
              type="warning"
              showIcon
              message={t('logicRules.publishModalConflict', { count: conflicts.length })}
            />
          ) : null}
        </Space>
      </Modal>

      <Modal
        open={previewOpen}
        onCancel={() => setPreviewOpen(false)}
        footer={null}
        width={720}
        title={t('logicRules.previewTitle')}
      >
        {previewLoading ? <Spin /> : null}
        {preview ? (
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label={t('logicRules.field.status')}>{preview.status}</Descriptions.Item>
              <Descriptions.Item label={t('logicRules.field.unchanged')}>
                {preview.unchanged ? t('common.yes') : t('common.no')}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRules.field.ruleCount')}>
                {preview.ruleCountCurrent} → {preview.ruleCountNext}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRules.field.sources')}>
                {preview.sourceCount}
              </Descriptions.Item>
            </Descriptions>
            {preview.status === 'no_enabled_source'
              ? <Alert type="warning" showIcon message={preview.message || preview.status} />
              : null}
            {preview.onlyInCurrent.length ? (
              <div>
                <Typography.Text strong>{t('logicRules.onlyInCurrent')}</Typography.Text>
                <div><Typography.Text code>{preview.onlyInCurrent.join(', ')}</Typography.Text></div>
              </div>
            ) : null}
            {preview.onlyInNext.length ? (
              <div>
                <Typography.Text strong>{t('logicRules.onlyInNext')}</Typography.Text>
                <div><Typography.Text code>{preview.onlyInNext.join(', ')}</Typography.Text></div>
              </div>
            ) : null}
            {(preview.conflicts.length || preview.unresolved.length) ? (
              <Alert
                type="error"
                showIcon
                message={t('logicRules.conflictCount', {
                  count: preview.conflicts.length + preview.unresolved.length,
                })}
              />
            ) : null}
          </Space>
        ) : null}
      </Modal>

      <LogicConflictDrawer
        open={conflictTarget !== null}
        onClose={() => setConflictTarget(null)}
        conflict={conflictTarget}
        canWrite={canWrite}
        busy={busy}
        onSelect={(ruleId, regulationId) => void handleSelect(ruleId, regulationId)}
      />

      <LogicRuleDetailDrawer
        open={ruleDetailOpen}
        onClose={() => setRuleDetailOpen(false)}
        rule={ruleDetail}
        regulationName={ruleDetailMeta.name}
        regulationStatus={ruleDetailMeta.status}
        drift={ruleDetailMeta.drift}
      />
      {ruleDetailLoading ? null : null}
    </div>
  );
}
