import { useCallback, useEffect, useState } from 'react';
import { Descriptions, Drawer, Empty, Space, Spin, Table, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';

import { getLogicResolvedRulesetRelease, type LogicResolvedRelease } from '@/api/logicEngine';

interface Props {
  open: boolean;
  onClose: () => void;
  releaseId: string;
}

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * 历史解析版本的内容：以前历史列表只有"36 条"这种摘要，
 * 想问"上一版到底生效了哪些规则"只能去查库。
 */
export default function LogicReleaseContentDrawer({ open, onClose, releaseId }: Props) {
  const { t } = useTranslation();
  const [release, setRelease] = useState<LogicResolvedRelease | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!releaseId) return;
    setLoading(true);
    setError('');
    try {
      setRelease(await getLogicResolvedRulesetRelease(releaseId));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [releaseId]);

  useEffect(() => {
    if (open) void load();
    else setRelease(null);
  }, [open, load]);

  const manifest = (release?.resolutionManifest ?? {}) as Record<string, unknown>;
  const conflicts = (manifest.conflicts as Record<string, unknown>[] | undefined) ?? [];
  const renamed = (manifest.renamed as Record<string, unknown>[] | undefined) ?? [];
  const unresolved = (manifest.unresolved as string[] | undefined) ?? [];

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={900}
      title={t('logicRelease.title', { id: releaseId.slice(0, 8) })}
    >
      {loading ? <Spin /> : null}
      {error ? <Typography.Text type="danger">{error}</Typography.Text> : null}
      {!loading && release ? (
        <Space direction="vertical" size={16} style={{ width: '100%' }}>
          <Descriptions bordered size="small" column={2}>
            <Descriptions.Item label={t('logicRelease.status')}>
              <Tag color={release.status === 'published' ? 'success' : 'default'}>{release.status}</Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRelease.ruleCount')}>{release.ruleCount}</Descriptions.Item>
            <Descriptions.Item label={t('logicRelease.rulesetHash')}>
              <Typography.Text code>{release.rulesetHash.slice(0, 12)}</Typography.Text>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRelease.publishedAt')}>
              {release.publishedAt ? release.publishedAt.replace('T', ' ').slice(0, 19) : '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRelease.sourceCount')} span={2}>
              {release.sourceManifest.length}
            </Descriptions.Item>
          </Descriptions>

          {renamed.length ? (
            <div>
              <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRelease.renamed')}</Typography.Title>
              <Table
                size="small"
                rowKey={(row) => String(row.new_rule_id)}
                pagination={false}
                dataSource={renamed}
                columns={[
                  { title: t('logicRelease.originalId'), dataIndex: 'original_rule_id', key: 'original_rule_id' },
                  { title: t('logicRelease.newId'), dataIndex: 'new_rule_id', key: 'new_rule_id' },
                  {
                    title: t('logicRelease.source'),
                    dataIndex: 'regulation_id',
                    key: 'regulation_id',
                    render: (value: string) => <Typography.Text code>{(value || '').slice(0, 8)}</Typography.Text>,
                  },
                ]}
              />
            </div>
          ) : null}

          {conflicts.length || unresolved.length ? (
            <div>
              <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRelease.conflicts')}</Typography.Title>
              <Table
                size="small"
                rowKey={(row) => String(row.rule_id)}
                pagination={false}
                dataSource={conflicts}
                columns={[
                  { title: t('logicRules.column.rule'), dataIndex: 'rule_id', key: 'rule_id' },
                  { title: t('logicRules.column.candidates'), dataIndex: 'candidates', key: 'candidates' },
                  {
                    title: t('logicRules.column.status'),
                    key: 'resolved',
                    render: (_: unknown, row: Record<string, unknown>) => (
                      row.resolved
                        ? <Tag color="success">{t('logicRules.resolved')}</Tag>
                        : <Tag color="warning">{t('logicRules.unresolved')}</Tag>
                    ),
                  },
                ]}
              />
            </div>
          ) : null}

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRelease.rules')}</Typography.Title>
            <Table
              size="small"
              rowKey="id"
              dataSource={release.rules}
              pagination={{ defaultPageSize: 20, pageSizeOptions: [20, 50, 100], showSizeChanger: true }}
              locale={{ emptyText: t('logicRules.empty') }}
              columns={[
                { title: t('logicRules.column.rule'), dataIndex: 'id', key: 'id', width: 200 },
                { title: t('logicRules.column.title'), dataIndex: 'title', key: 'title' },
                { title: t('logicRules.column.predicate'), dataIndex: 'predicate', key: 'predicate', width: 110 },
                {
                  title: t('logicRuleDetail.action'),
                  dataIndex: 'action',
                  key: 'action',
                  width: 110,
                  render: (value: string) => (
                    <Tag color={value === 'reject' ? 'error' : value === 'pass' ? 'success' : 'warning'}>{value}</Tag>
                  ),
                },
              ]}
            />
          </div>
        </Space>
      ) : null}
      {!loading && !release && !error ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('common.noData')} />
      ) : null}
    </Drawer>
  );
}
