import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Descriptions, Empty, Modal, Popconfirm, Segmented, Select, Space, Spin, Switch,
  Table, Tag, Tooltip, Typography, message,
} from 'antd';
import { ReloadOutlined, ThunderboltOutlined, UploadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import LogicConflictDrawer from './LogicConflictDrawer';
import LogicReleaseContentDrawer from './LogicReleaseContentDrawer';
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
  rollbackLogicResolvedRelease,
  setLogicRuleSourceEnabled,
  switchLogicRuleSourceRelease,
  type LogicCurrentRulesetState,
  type LogicFlatRule,
  type LogicKbRuleset,
  type LogicReleaseHistoryRow,
  type LogicReleaseUpdatePreview,
  type LogicRuleConflict,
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
  const [rules, setRules] = useState<LogicFlatRule[]>([]);
  const [state, setState] = useState<LogicCurrentRulesetState | null>(null);
  const [sources, setSources] = useState<LogicRuleSources | null>(null);
  const [kbRuleset, setKbRuleset] = useState<LogicKbRuleset | null>(null);
  const [preview, setPreview] = useState<LogicReleaseUpdatePreview | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  // 规则表的状态过滤：all（默认）/ published / draft
  const [ruleStatusFilter, setRuleStatusFilter] = useState<'all' | 'published' | 'draft'>('all');
  // 规则详情抽屉：平铺清单只有摘要，明细（check/when/证据/样例/条款原文）按需拉
  const [ruleDetail, setRuleDetail] = useState<LogicRuleDetail | null>(null);
  const [ruleDetailOpen, setRuleDetailOpen] = useState(false);
  const [ruleDetailMeta, setRuleDetailMeta] = useState<{ name: string; status: string; drift: LogicRuleDrift | null }>({ name: '', status: '', drift: null });
  const [ruleDetailLoading, setRuleDetailLoading] = useState(false);
  // 冲突对比抽屉：裁决前要能看清各来源的实际定义差异
  const [conflictTarget, setConflictTarget] = useState<LogicRuleConflict | null>(null);
  // 历史解析版本的内容抽屉（点版本号打开）
  const [releaseViewOpen, setReleaseViewOpen] = useState(false);
  const [releaseViewId, setReleaseViewId] = useState('');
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

  const handleToggleSource = (regulationId: string, enabled: boolean) =>
    withBusy(async () => {
      await setLogicRuleSourceEnabled(kbId, { scope, regulationId, enabled });
      message.success(t('logicRules.prepared'));
    });

  const handleSwitchRelease = (regulationId: string, releaseId: string) =>
    withBusy(async () => {
      await switchLogicRuleSourceRelease(kbId, { scope, regulationId, releaseId });
      message.success(t('logicRules.prepared'));
    });

  const handlePublish = () =>
    withBusy(async () => {
      const result = await publishLogicResolvedRelease(kbId, {
        scope, expectedReleaseId: currentReleaseId,
      });
      message.success(
        result.reused
          ? t('logicRules.publishNoChange')
          : t('logicRules.published', { release: short(result.release.id) }),
      );
    });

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

  // 草稿 / 已发布必须一眼分清：默认"全部"，但可一键只看其中一边。
  // 之前两张表混排、状态是裸 draft，用户分不清哪条真的在跑。
  const publishedRules = rules.filter((row) => row.published);
  const draftRules = rules.filter((row) => !row.published);
  const visibleRules = ruleStatusFilter === 'published'
    ? publishedRules
    : ruleStatusFilter === 'draft'
      ? draftRules
      : rules;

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
      render: (_: unknown, row: { regulationId: string }) => (
        <Typography.Text code>{short(row.regulationId)}</Typography.Text>
      ),
    },
    {
      title: t('logicRules.column.enabled'),
      key: 'enabled',
      width: 100,
      render: (_: unknown, row: { regulationId: string; enabled: boolean }) => (
        <Switch
          size="small"
          checked={row.enabled}
          disabled={!canWrite || busy}
          onChange={(checked) => void handleToggleSource(row.regulationId, checked)}
        />
      ),
    },
    {
      title: t('logicRules.sourceRelease'),
      key: 'release',
      width: 220,
      render: (_: unknown, row: { regulationId: string; bindingReleaseId: string; availableReleases: LogicRuleSourceRelease[] }) => (
        row.availableReleases.length > 1
          ? (
            <Select
              size="small"
              style={{ width: 200 }}
              value={row.bindingReleaseId}
              disabled={!canWrite || busy}
              onChange={(value) => void handleSwitchRelease(row.regulationId, value)}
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

  const historyColumns = [
    {
      title: t('logicRules.field.release'),
      key: 'id',
      render: (_: unknown, row: LogicReleaseHistoryRow) => (
        <Space size={4}>
          <Typography.Link code onClick={() => { setReleaseViewId(row.id); setReleaseViewOpen(true); }}>
            {short(row.id)}
          </Typography.Link>
          {row.id === currentReleaseId ? <Tag color="success">{t('logicRules.current')}</Tag> : null}
        </Space>
      ),
    },
    { title: t('logicRules.column.status'), dataIndex: 'status', key: 'status', width: 110 },
    { title: t('logicRules.field.ruleCount'), dataIndex: 'ruleCount', key: 'ruleCount', width: 70 },
    {
      title: t('logicRules.field.publishedAt'),
      key: 'publishedAt',
      width: 170,
      render: (_: unknown, row: LogicReleaseHistoryRow) => (
        row.publishedAt ? row.publishedAt.slice(0, 19).replace('T', ' ') : '-'
      ),
    },
    {
      title: t('logicRules.column.action'),
      key: 'action',
      width: 120,
      render: (_: unknown, row: LogicReleaseHistoryRow) => (
        <Popconfirm
          title={t('logicRules.rollbackConfirm')}
          okButtonProps={{ danger: true }}
          disabled={!canWrite || busy || row.id === currentReleaseId}
          onConfirm={() => void handleRollback(row.id)}
        >
          <Button
            type="link"
            size="small"
            danger
            disabled={!canWrite || busy || row.id === currentReleaseId}
          >
            {t('logicRules.rollback')}
          </Button>
        </Popconfirm>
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
          onClick={() => void handlePublish()}
        >
          {t('logicRules.publish')}
        </Button>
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

      <Typography.Title level={5}>{t('logicRules.sourcesTitle')}</Typography.Title>
      <Table<LogicRuleSources['sources'][number]>
        size="small"
        rowKey="regulationId"
        loading={loading}
        dataSource={sources?.sources ?? []}
        columns={sourceColumns}
        pagination={false}
        style={{ marginBottom: 8 }}
        locale={{ emptyText: t('logicRules.empty') }}
      />
      <Typography.Text type="secondary" style={{ display: 'block', marginBottom: 16 }}>
        {t('logicRules.prepareHint')}
      </Typography.Text>

      <Space style={{ marginBottom: 8 }} wrap>
        <Typography.Title level={5} style={{ margin: 0 }}>
          {t('logicRules.conflictsTitle')}
        </Typography.Title>
        {conflicts.length
          ? <Tag color="error">{conflicts.length}</Tag>
          : <Tag color="success">{t('logicRules.conflictNone')}</Tag>}
      </Space>
      {conflicts.length ? (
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
      )}

      <Typography.Title level={5}>{t('logicRules.releaseHistory')}</Typography.Title>
      <Table<LogicReleaseHistoryRow>
        size="small"
        rowKey="id"
        loading={loading}
        dataSource={state?.releaseHistory ?? []}
        columns={historyColumns}
        pagination={false}
        style={{ marginBottom: 16 }}
        locale={{ emptyText: t('logicRules.empty') }}
      />

      <Space style={{ marginTop: 8, marginBottom: 8 }} wrap>
        <Typography.Title level={5} style={{ margin: 0 }}>
          {t('logicRules.rulesTitle')}
        </Typography.Title>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>
          {t('logicRules.detailHint')}
        </Typography.Text>
        <Segmented
          size="small"
          value={ruleStatusFilter}
          onChange={(value) => setRuleStatusFilter(value as 'all' | 'published' | 'draft')}
          options={[
            { value: 'all', label: t('logicRules.filterAll', { count: rules.length }) },
            { value: 'published', label: t('logicRules.filterPublished', { count: publishedRules.length }) },
            { value: 'draft', label: t('logicRules.filterDraft', { count: draftRules.length }) },
          ]}
        />
      </Space>
      <Table<LogicFlatRule>
        size="small"
        rowKey={(row) => `${row.regulationId}:${row.ruleId}`}
        loading={loading}
        // 草稿行整行淡化：扫一眼就知道哪些还没进执行
        onRow={(row) => (
          row.published
            ? {}
            : { style: { background: 'rgba(0,0,0,0.02)', color: 'rgba(0,0,0,0.45)' } }
        )}
        dataSource={visibleRules}
        columns={ruleColumns}
        // 分页 + 可切换每页条数：43 条还好，几百条时一屏到底没法用（也没法定位到某条）
        pagination={{
          defaultPageSize: 20,
          pageSizeOptions: [20, 50, 100],
          showSizeChanger: true,
          showTotal: (total) => t('logicRules.totalRules', { count: total }),
        }}
        scroll={{ x: 1400 }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicRules.empty')} /> }}
      />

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

      <LogicReleaseContentDrawer
        open={releaseViewOpen}
        onClose={() => setReleaseViewOpen(false)}
        releaseId={releaseViewId}
      />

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
