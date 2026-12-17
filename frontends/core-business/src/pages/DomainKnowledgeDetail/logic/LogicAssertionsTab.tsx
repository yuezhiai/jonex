import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Empty, Input, Modal, Popconfirm, Space, Table, Tag, Typography, message } from 'antd';
import { ExperimentOutlined, PlusOutlined, ReloadOutlined, PlayCircleOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import {
  createLogicAssertion,
  deleteLogicAssertion,
  getLogicAssertion,
  listLogicAssertions,
  runLogicAssertions,
  type LogicAssertion,
  type LogicAssertionRun,
} from '@/api/logicEngine';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

export default function LogicAssertionsTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();
  const [items, setItems] = useState<LogicAssertion[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [run, setRun] = useState<LogicAssertionRun | null>(null);
  const [running, setRunning] = useState(false);
  const [createOpen, setCreateOpen] = useState(false);
  const [name, setName] = useState('');
  const [sampleText, setSampleText] = useState('');
  const [creating, setCreating] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setItems(await listLogicAssertions(kbId));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setLoading(false);
    }
  }, [kbId]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleCreate = async () => {
    if (!sampleText.trim()) {
      message.warning(t('logicAssertion.sampleRequired'));
      return;
    }
    setCreating(true);
    try {
      await createLogicAssertion(kbId, {
        name: name.trim() || t('logicAssertion.unnamed'),
        sampleText,
      });
      message.success(t('logicAssertion.created'));
      setCreateOpen(false);
      setName('');
      setSampleText('');
      await load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setCreating(false);
    }
  };

  const handleRun = async () => {
    setRunning(true);
    setError(null);
    try {
      const result = await runLogicAssertions(kbId);
      setRun(result);
      if (result.failed === 0) {
        message.success(t('logicAssertion.allPassed', { total: result.total }));
      } else {
        message.warning(t('logicAssertion.someFailed', { failed: result.failed, total: result.total }));
      }
    } catch (err) {
      setError(errorText(err));
    } finally {
      setRunning(false);
    }
  };

  const handleDelete = async (id: string) => {
    try {
      await deleteLogicAssertion(id);
      message.success(t('logicAssertion.deleted'));
      await load();
    } catch (err) {
      setError(errorText(err));
    }
  };

  // 查看：样本文本 + 基线（overall + 逐规则 verdict）
  const [detail, setDetail] = useState<LogicAssertion | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const openDetail = async (row: LogicAssertion) => {
    setDetailLoading(true);
    setDetail(null);
    try {
      setDetail(await getLogicAssertion(row.id));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setDetailLoading(false);
    }
  };

  const columns = [
    { title: t('logicAssertion.column.name'), dataIndex: 'name', key: 'name' },
    { title: t('logicAssertion.column.scope'), dataIndex: 'scope', key: 'scope' },
    {
      title: t('logicAssertion.column.expected'),
      key: 'expected',
      render: (_: unknown, row: LogicAssertion) => {
        const decisions = Object.entries(row.expected?.decisions ?? {});
        return (
          <Space size={4} wrap>
            {row.expected?.overall ? <Tag color="blue">{row.expected.overall}</Tag> : null}
            {decisions.slice(0, 3).map(([ruleId, verdict]) => (
              <Tag key={ruleId}>
                {ruleId}: {verdict}
              </Tag>
            ))}
            {decisions.length > 3 ? (
              <Typography.Text type="secondary">{t('logicAssertion.more', { count: decisions.length - 3 })}</Typography.Text>
            ) : null}
          </Space>
        );
      },
    },
    {
      title: t('logicAssertion.column.actions'),
      key: 'actions',
      render: (_: unknown, row: LogicAssertion) => (
        <Space size={4}>
          <Button size="small" onClick={() => void openDetail(row)}>
            {t('logicAssertion.view')}
          </Button>
          <Popconfirm
          title={t('logicAssertion.deleteConfirm')}
          onConfirm={() => void handleDelete(row.id)}
          okText={t('common.ok')}
          cancelText={t('common.cancel')}
        >
          <Button size="small" danger disabled={!canWrite}>
            {t('logicAssertion.delete')}
          </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div className="yx-logic-assertions">
      <Space style={{ marginBottom: 12 }} wrap>
        <Button icon={<PlusOutlined />} disabled={!canWrite} onClick={() => setCreateOpen(true)}>
          {t('logicAssertion.create')}
        </Button>
        <Button
          type="primary"
          icon={<PlayCircleOutlined />}
          loading={running}
          disabled={items.length === 0}
          onClick={() => void handleRun()}
        >
          {t('logicAssertion.run')}
        </Button>
        <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>
          {t('logicAssertion.refresh')}
        </Button>
      </Space>

      {error ? (
        <Alert type="error" showIcon message={t('logicAssertion.loadFailed')} description={error} style={{ marginBottom: 12 }} />
      ) : null}

      <Table<LogicAssertion>
        size="small"
        rowKey="id"
        loading={loading}
        dataSource={items}
        columns={columns}
        pagination={false}
        locale={{ emptyText: t('logicAssertion.empty') }}
      />

      <Modal
        open={detail !== null || detailLoading}
        onCancel={() => setDetail(null)}
        title={detail ? t('logicAssertion.detailTitle', { name: detail.name }) : ''}
        footer={null}
        width={900}
      >
        {detailLoading ? <Typography.Text type="secondary">loading…</Typography.Text> : null}
        {detail ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Space wrap>
              <Typography.Text type="secondary">{t('logicAssertion.column.scope')}:</Typography.Text>
              <Tag>{detail.scope || '-'}</Tag>
              <Typography.Text type="secondary">{t('logicAssertion.column.expected')}:</Typography.Text>
              {detail.expected?.overall ? <Tag color="blue">{detail.expected.overall}</Tag> : <Tag>-</Tag>}
              <Typography.Text type="secondary">
                {t('logicAssertion.ruleCount', { count: Object.keys(detail.expected?.decisions ?? {}).length })}
              </Typography.Text>
            </Space>
            <Typography.Text strong>{t('logicAssertion.sampleText')}</Typography.Text>
            <pre style={{ whiteSpace: 'pre-wrap', background: '#fafafa', padding: 12, maxHeight: 220, overflow: 'auto' }}>
              {detail.sampleText || '-'}
            </pre>
            {(() => {
              // 优先用本次内存里的复算结果；没有就用后端持久化的最近一次（刷新后仍在）
              const live = run?.results.find((item) => item.assertionId === detail.id);
              const persisted = detail.lastRun
                ? {
                    passed: detail.lastRun.passed === true,
                    diffs: detail.lastRun.diffs ?? [],
                    actualOverall: detail.lastRun.actualOverall ?? null,
                  }
                : null;
              const result = live
                ? {
                    passed: live.passed,
                    diffs: live.diffs,
                    actualOverall: live.actualOverall ?? null,
                  }
                : persisted;
              if (!result) {
                return (
                  <Alert
                    type="info"
                    showIcon
                    message={t('logicAssertion.noRunYet')}
                  />
                );
              }
              return (
                <Space direction="vertical" style={{ width: '100%' }} size={8}>
                  <Space wrap>
                    <Typography.Text strong>{t('logicAssertion.lastRun')}</Typography.Text>
                    <Tag color={result.passed ? 'success' : 'error'}>
                      {result.passed ? t('logicAssertion.passed') : t('logicAssertion.failed')}
                    </Tag>
                    {result.actualOverall ? <Tag>actual: {result.actualOverall}</Tag> : null}
                    <Tag>{t('logicAssertion.diffCount', { count: result.diffs.length })}</Tag>
                  </Space>
                  {result.diffs.length ? (
                    <Table
                      size="small"
                      rowKey={(row) => `${row.kind}-${row.ruleId ?? row.expected ?? ''}`}
                      pagination={false}
                      dataSource={result.diffs}
                      columns={[
                        { title: t('logicAssertion.column.diffKind'), dataIndex: 'kind', key: 'kind', width: 160 },
                        {
                          title: t('logicAssertion.column.ruleId'),
                          dataIndex: 'ruleId',
                          key: 'ruleId',
                          width: 180,
                          render: (value: string | undefined) => value || '-',
                        },
                        {
                          title: t('logicAssertion.column.expected'),
                          dataIndex: 'expected',
                          key: 'expected',
                          render: (value: string | null | undefined) => value || '-',
                        },
                        {
                          title: t('logicAssertion.column.actual'),
                          dataIndex: 'actual',
                          key: 'actual',
                          render: (value: string | null | undefined) => value || '-',
                        },
                      ]}
                    />
                  ) : null}
                </Space>
              );
            })()}

            <Typography.Text strong>{t('logicAssertion.baselineDecisions')}</Typography.Text>
            <Table
              size="small"
              rowKey="ruleId"
              pagination={{ pageSize: 12, showSizeChanger: false }}
              dataSource={Object.entries(detail.expected?.decisions ?? {}).map(([ruleId, verdict]) => ({
                ruleId,
                verdict,
              }))}
              columns={[
                { title: t('logicAssertion.column.ruleId'), dataIndex: 'ruleId', key: 'ruleId', width: 200 },
                {
                  title: t('logicAssertion.column.verdict'),
                  dataIndex: 'verdict',
                  key: 'verdict',
                  render: (value: string) => (
                    <Tag color={value === 'pass' ? 'success' : value === 'reject' ? 'error' : 'warning'}>{value}</Tag>
                  ),
                },
              ]}
            />
          </Space>
        ) : null}
      </Modal>

      {run ? (
        <div style={{ marginTop: 16 }}>
          <Typography.Title level={5}>{t('logicAssertion.resultTitle')}</Typography.Title>
          <Space style={{ marginBottom: 8 }}>
            <Tag color="default">total {run.total}</Tag>
            <Tag color="success">passed {run.passed}</Tag>
            <Tag color={run.failed ? 'error' : 'default'}>failed {run.failed}</Tag>
          </Space>
          {run.results.length === 0 ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicAssertion.noResult')} />
          ) : (
            <Table
              size="small"
              rowKey="assertionId"
              dataSource={run.results}
              pagination={false}
              columns={[
                { title: t('logicAssertion.column.name'), dataIndex: 'name', key: 'name' },
                {
                  title: t('logicAssertion.column.result'),
                  key: 'passed',
                  render: (_: unknown, row) => (
                    <Tag color={row.passed ? 'success' : 'error'}>{row.passed ? 'pass' : 'fail'}</Tag>
                  ),
                },
                {
                  title: t('logicAssertion.column.diffs'),
                  key: 'diffs',
                  render: (_: unknown, row) =>
                    row.diffs.length === 0 ? (
                      <Typography.Text type="secondary">-</Typography.Text>
                    ) : (
                      <Space direction="vertical" size={0}>
                        {row.diffs.slice(0, 4).map((diff, index) => (
                          <Typography.Text key={index} style={{ fontSize: 12 }}>
                            <Tag>{diff.kind}</Tag>
                            {diff.ruleId ? diff.ruleId + ' · ' : ''}
                            {t('logicAssertion.expectActual', { expected: diff.expected ?? '-', actual: diff.actual ?? '-' })}
                          </Typography.Text>
                        ))}
                        {row.diffs.length > 4 ? (
                          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                            {t('logicAssertion.more', { count: row.diffs.length - 4 })}
                          </Typography.Text>
                        ) : null}
                      </Space>
                    ),
                },
              ]}
            />
          )}
        </div>
      ) : null}

      <Modal
        open={createOpen}
        title={t('logicAssertion.createTitle')}
        onCancel={() => setCreateOpen(false)}
        onOk={() => void handleCreate()}
        confirmLoading={creating}
        okText={t('logicAssertion.createOk')}
        width={720}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={8}>
          <Alert type="info" showIcon message={t('logicAssertion.createHint')} />
          <Input
            placeholder={t('logicAssertion.namePlaceholder')}
            value={name}
            onChange={(event) => setName(event.target.value)}
          />
          <Input.TextArea
            rows={12}
            placeholder={t('logicAssertion.samplePlaceholder')}
            value={sampleText}
            onChange={(event) => setSampleText(event.target.value)}
          />
          <Typography.Text type="secondary">
            <ExperimentOutlined /> {t('logicAssertion.baselineHint')}
          </Typography.Text>
        </Space>
      </Modal>
    </div>
  );
}
