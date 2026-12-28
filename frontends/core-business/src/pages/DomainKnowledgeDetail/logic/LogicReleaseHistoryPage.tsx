import { useCallback, useEffect, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Button, Empty, Popconfirm, Space, Table, Tag, Typography, message } from 'antd';
import { ReloadOutlined } from '@ant-design/icons';
import { PageContent, PageHeader } from '@jonex/shared-lib';

import {
  getLogicCurrentRulesetState,
  listLogicSourceScopes,
  rollbackLogicResolvedRelease,
  type LogicCurrentRulesetState,
  type LogicReleaseHistoryRow,
} from '@/api/logicEngine';
import { getDomainKnowledgeDetail } from '@/api/domainKnowledge';

import LogicReleaseContentDrawer from './LogicReleaseContentDrawer';

const short = (value?: string | null) => (value ? value.slice(0, 8) : '-');
const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * 解析版本历史页（独立路由 `domain-knowledge/:id/logic/release-history`）。
 *
 * 原先是「规则」页签里的一张表；拆出来之后规则页只留「解析版本历史」入口链接，
 * 历史版本查看与回滚（同一份 state / 同一套乐观锁）都在这里。
 */
export default function LogicReleaseHistoryPage() {
  const { t } = useTranslation();
  const { id: kbId = '' } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [scope, setScope] = useState(() => searchParams.get('scope') || '');

  const [state, setState] = useState<LogicCurrentRulesetState | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [canWrite, setCanWrite] = useState(false);
  const [releaseViewOpen, setReleaseViewOpen] = useState(false);
  const [releaseViewId, setReleaseViewId] = useState('');

  // URL 没带 scope 时回退到 KB 的默认来源领域（与规则页签同一口径）
  useEffect(() => {
    if (scope || !kbId) return;
    let alive = true;
    void listLogicSourceScopes(kbId)
      .then((data) => {
        if (alive) setScope(data.defaultScope || data.scopes[0] || '');
      })
      .catch(() => {});
    return () => { alive = false; };
  }, [kbId, scope]);

  useEffect(() => {
    let alive = true;
    void getDomainKnowledgeDetail(kbId)
      .then((detail) => { if (alive) setCanWrite(detail.can_write === true); })
      .catch(() => {});
    return () => { alive = false; };
  }, [kbId]);

  const load = useCallback(async () => {
    if (!kbId || !scope) return;
    setLoading(true);
    setError(null);
    try {
      setState(await getLogicCurrentRulesetState(kbId, scope));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [kbId, scope]);

  useEffect(() => { void load(); }, [load]);

  const currentReleaseId = state?.resolvedRelease?.id ?? '';

  const handleRollback = async (targetReleaseId: string) => {
    setBusy(true);
    setError(null);
    try {
      const result = await rollbackLogicResolvedRelease(kbId, {
        scope, targetReleaseId, expectedReleaseId: currentReleaseId,
      });
      message.success(
        result.reused
          ? t('logicRules.publishNoChange')
          : t('logicRules.rolledBack', { release: short(result.release.id) }),
      );
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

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

  const backToRules = () => navigate(`/domain-knowledge/${kbId}/detail?tab=logicReviewCenter`);

  return (
    <>
      <PageHeader backTo={backToRules} title={t('logicRules.releaseHistory')} />
      <PageContent showCard={false}>
        <Space style={{ marginBottom: 12 }} wrap>
          {scope ? <Tag>{scope}</Tag> : null}
          <Button size="small" icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
            {t('logicCenter.refresh')}
          </Button>
        </Space>
        {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}
        <Table<LogicReleaseHistoryRow>
          size="small"
          rowKey="id"
          loading={loading}
          dataSource={state?.releaseHistory ?? []}
          columns={historyColumns}
          pagination={false}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicRules.empty')} /> }}
        />
      </PageContent>
      <LogicReleaseContentDrawer
        open={releaseViewOpen}
        onClose={() => setReleaseViewOpen(false)}
        releaseId={releaseViewId}
      />
    </>
  );
}
