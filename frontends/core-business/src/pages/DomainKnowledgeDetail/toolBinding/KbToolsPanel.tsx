// 「本库工具」页签：本库登记的 API 工具（增删改、启停、试运行）+ 本租户已启用的平台工具（只读）。
import React, { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Alert,
  Button,
  Empty,
  Popconfirm,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import { DeleteOutlined, EditOutlined, PlayCircleOutlined, PlusOutlined, ReloadOutlined, ToolOutlined } from '@ant-design/icons';
import type { BindableTool, KbTool, KbToolRef } from '@/types/domainKnowledge';
import { createKbToolRef, deleteKbToolRef, listKbToolRefs, updateKbToolRef } from '@/api/kbToolRef';
import { createKbTool, deleteKbTool, listKbTools, updateKbTool, type SaveKbToolPayload } from '@/api/kbTool';
import { listBindableTools } from '@/api/ontologyToolBinding';
import KbToolFormModal from './KbToolFormModal';
import KbToolTestModal from './KbToolTestModal';

const { Text } = Typography;

interface Props {
  kbId: string;
  canWrite: boolean;
}

/** 统一工具视图五状态（设计 §7.2）：不合并成单一 executable 布尔。 */
export function runStateTags(r: { kind?: string; runState?: { runner_available: boolean; configured: boolean; reachable: boolean; enabled: boolean }; testState?: string; testStateRaw?: string }, t: (k: string) => string) {
  const rs = r.runState;
  if (!rs) return null;
  const tags = [];
  if (!rs.runner_available) tags.push(<Tag color="default">{t('kbTool.runState.registerOnly')}</Tag>);
  if (!rs.configured) tags.push(<Tag color="orange">{t('kbTool.runState.notConfigured')}</Tag>);
  if (rs.reachable) {
    tags.push(<Tag color="green">{t('kbTool.runState.reachable')}</Tag>);
  } else if (r.testState === 'stale') {
    tags.push(<Tag color="orange">{t('kbTool.runState.stale')}</Tag>);
  } else if (r.testState === 'failed') {
    tags.push(<Tag color="red">{t('kbTool.runState.failed')}</Tag>);
  } else if (rs.runner_available) {
    tags.push(<Tag>{t('kbTool.runState.untested')}</Tag>);
  }
  if (!rs.enabled) tags.push(<Tag>{t('kbTool.runState.disabled')}</Tag>);
  return tags;
}

export default function KbToolsPanel({ kbId, canWrite }: Props) {
  const { t } = useTranslation();
  const [tools, setTools] = useState<KbTool[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [platformTools, setPlatformTools] = useState<BindableTool[]>([]);
  const [refs, setRefs] = useState<KbToolRef[]>([]);
  const [refBusy, setRefBusy] = useState<string | null>(null);
  const [platformLoading, setPlatformLoading] = useState(true);
  const [platformError, setPlatformError] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [editing, setEditing] = useState<KbTool | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [testing, setTesting] = useState<KbTool | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    setError(null);
    listKbTools(kbId)
      .then((res) => setTools(res.items))
      .catch((e: any) => setError(e?.message || t('kbTool.loadFailed')))
      .finally(() => setLoading(false));
  }, [kbId, t]);

  const loadRefs = useCallback(() => {
    listKbToolRefs(kbId)
      .then(setRefs)
      .catch(() => setRefs([]));
  }, [kbId]);

  const loadPlatform = useCallback(() => {
    setPlatformLoading(true);
    setPlatformError(null);
    listBindableTools(kbId)
      .then((items) => setPlatformTools(items.filter((x) => x.source === 'platform')))
      .catch((e: any) => setPlatformError(e?.message || t('kbTool.loadFailed')))
      .finally(() => setPlatformLoading(false));
    loadRefs();
  }, [kbId, t, loadRefs]);

  useEffect(() => {
    load();
    loadPlatform();
  }, [load, loadPlatform]);

  const handleAddRef = async (tool: BindableTool) => {
    if (!tool.id) return;
    setRefBusy(tool.id);
    try {
      await createKbToolRef(kbId, tool.id);
      message.success(t('kbTool.refAdded'));
      loadRefs();
    } catch (e: any) {
      message.error(e?.message || t('kbTool.refAddFailed'));
    } finally {
      setRefBusy(null);
    }
  };

  const handleToggleRef = async (ref: KbToolRef, enabled: boolean) => {
    setRefBusy(ref.id);
    try {
      await updateKbToolRef(ref.id, kbId, { enabled });
      loadRefs();
    } catch (e: any) {
      message.error(e?.message || t('kbTool.refToggleFailed'));
    } finally {
      setRefBusy(null);
    }
  };

  const handleRemoveRef = async (ref: KbToolRef) => {
    setRefBusy(ref.id);
    try {
      await deleteKbToolRef(ref.id, kbId);
      message.success(t('kbTool.refRemoved'));
      loadRefs();
    } catch (e: any) {
      message.error(e?.message || t('kbTool.refRemoveFailed'));
    } finally {
      setRefBusy(null);
    }
  };

  const handleSubmit = async (payload: SaveKbToolPayload) => {
    if (editing) {
      await updateKbTool(editing.id, payload);
    } else {
      await createKbTool(kbId, payload);
    }
    message.success(t('common.saveSuccess'));
    load();
  };

  const handleToggle = async (tool: KbTool, enabled: boolean) => {
    setTogglingId(tool.id);
    try {
      await updateKbTool(tool.id, { enabled });
      message.success(t('common.saveSuccess'));
      load();
    } catch (e: any) {
      message.error(e?.message || t('common.saveFailed'));
    } finally {
      setTogglingId(null);
    }
  };

  const handleDelete = async (tool: KbTool) => {
    try {
      await deleteKbTool(tool.id);
      message.success(t('common.deleteSuccess'));
      load();
    } catch (e: any) {
      message.error(e?.message || t('common.deleteFailed'));
    }
  };

  const disabledStyle = { opacity: 0.4, cursor: 'not-allowed' } as const;

  const columns: ColumnsType<KbTool> = [
    {
      title: t('kbTool.colName'),
      key: 'name',
      render: (_, r) => (
        <Space direction="vertical" size={0}>
          <Space size={4} wrap>
            <Text strong>{r.name}</Text>
            <Tag>{r.kind || 'http'}</Tag>
            {runStateTags(r, t)}
          </Space>
          <Text code style={{ fontSize: 12 }}>
            {r.toolName}
          </Text>
          <Text code copyable={{ text: r.id }} style={{ fontSize: 11 }} type="secondary">
            ID: {r.id}
          </Text>
        </Space>
      ),
    },
    {
      title: t('kbTool.colRuntime'),
      key: 'runtime',
      render: (_, r) => {
        const b = r.runtimeBrief;
        const modeTag = r.readOnly
          ? <Tag color="cyan">{t('toolRuntime.readOnlyTag')}</Tag>
          : <Tag color="volcano">{t('toolRuntime.writeTag')}</Tag>;
        if (!b) return <Space size={4}><Tag>{t('kbTool.noRuntime')}</Tag>{modeTag}</Space>;
        if (b.type === 'echo') return <Space size={4}><Tag color="purple">echo</Tag>{modeTag}</Space>;
        return (
          <Space direction="vertical" size={2} style={{ maxWidth: 320 }}>
            <Space size={4}>
              <Tag color="geekblue">{b.method}</Tag>
              {modeTag}
              {b.authType && b.authType !== 'none' && (
                <Tag color={r.hasSecret ? 'green' : 'orange'}>
                  {r.hasSecret ? t('kbTool.authReady') : t('kbTool.authMissing')}
                </Tag>
              )}
            </Space>
            <Text type="secondary" ellipsis={{ tooltip: b.url }} style={{ fontSize: 12, maxWidth: 320 }}>
              {b.url}
            </Text>
          </Space>
        );
      },
    },
    {
      title: t('kbTool.colInputs'),
      key: 'inputs',
      render: (_, r) => {
        const props = Object.keys((r.inputSchema?.properties || {}) as Record<string, unknown>);
        const required = new Set<string>((r.inputSchema?.required || []) as string[]);
        if (!props.length) return <Text type="secondary">-</Text>;
        return (
          <Space size={[4, 4]} wrap>
            {props.map((p) => (
              <Tag key={p}>{required.has(p) ? `${p}*` : p}</Tag>
            ))}
          </Space>
        );
      },
    },
    {
      title: t('kbTool.colEnabled'),
      key: 'enabled',
      width: 90,
      render: (_, r) => (
        <Switch
          size="small"
          checked={r.enabled}
          disabled={!canWrite}
          loading={togglingId === r.id}
          onChange={(checked) => handleToggle(r, checked)}
        />
      ),
    },
    {
      title: t('common.actions'),
      key: 'actions',
      width: 220,
      render: (_, r) => (
        <Space size={12}>
          <a
            className="yx-table-action"
            style={canWrite ? undefined : disabledStyle}
            onClick={() => canWrite && setTesting(r)}
          >
            <PlayCircleOutlined /> {t('kbTool.test')}
          </a>
          <a
            className="yx-table-action"
            style={canWrite ? undefined : disabledStyle}
            onClick={() => {
              if (!canWrite) return;
              setEditing(r);
              setFormOpen(true);
            }}
          >
            <EditOutlined /> {t('common.edit')}
          </a>
          <Popconfirm
            title={t('kbTool.deleteTitle')}
            description={t('kbTool.deleteDesc')}
            okText={t('common.delete')}
            cancelText={t('common.cancel')}
            okButtonProps={{ danger: true }}
            disabled={!canWrite}
            onConfirm={() => handleDelete(r)}
          >
            <a className="yx-table-action" style={canWrite ? { color: '#ef4444' } : { color: '#ef4444', ...disabledStyle }}>
              <DeleteOutlined /> {t('common.delete')}
            </a>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const platformColumns: ColumnsType<BindableTool> = [
    {
      title: t('kbTool.colName'),
      key: 'name',
      render: (_, r) => (
        <Space direction="vertical" size={0}>
          <Text strong>{r.name}</Text>
          <Text code style={{ fontSize: 12 }}>
            {r.toolName}
          </Text>
          {r.id ? (
            <Text code copyable={{ text: r.id }} style={{ fontSize: 11 }} type="secondary">
              ID: {r.id}
            </Text>
          ) : null}
        </Space>
      ),
    },
    {
      title: t('kbTool.colDescription'),
      dataIndex: 'description',
      render: (v: string) => (
        <Text type="secondary" ellipsis={{ tooltip: v }} style={{ maxWidth: 420 }}>
          {v || '-'}
        </Text>
      ),
    },
    {
      title: t('kbTool.colRef'),
      key: 'ref',
      width: 200,
      render: (_, r) => {
        const ref = refs.find((x) => x.toolId === r.id);
        if (!ref) {
          return (
            <Tooltip title={canWrite ? undefined : t('domainSpace.noManagePermission')}>
              <Button
                size="small"
                icon={<PlusOutlined />}
                disabled={!canWrite || !r.id}
                loading={refBusy === r.id}
                onClick={() => void handleAddRef(r)}
              >
                {t('kbTool.refAdd')}
              </Button>
            </Tooltip>
          );
        }
        return (
          <Space direction="vertical" size={2}>
            <Text code copyable={{ text: ref.id }} style={{ fontSize: 11 }} type="secondary">
              {ref.id}
            </Text>
            <Space size={4}>
            <Tag color={ref.enabled ? 'green' : 'default'}>
              {ref.enabled ? t('kbTool.refEnabled') : t('kbTool.refDisabled')}
            </Tag>
            <Switch
              size="small"
              checked={ref.enabled}
              disabled={!canWrite}
              loading={refBusy === ref.id}
              onChange={(checked) => void handleToggleRef(ref, checked)}
            />
            <Popconfirm
              title={t('kbTool.refRemoveTitle')}
              okText={t('common.delete')}
              cancelText={t('common.cancel')}
              okButtonProps={{ danger: true }}
              disabled={!canWrite}
              onConfirm={() => void handleRemoveRef(ref)}
            >
              <a className="yx-table-action" style={canWrite ? { color: '#ef4444' } : { color: '#ef4444', ...disabledStyle }}>
                {t('common.delete')}
              </a>
            </Popconfirm>
            </Space>
          </Space>
        );
      },
    },
  ];

  return (
    <div>
      <div className="yx-kb-flex-header">
        <h3 className="yx-kb-section-title">
          <ToolOutlined className="yx-kb-icon-blue" /> {t('kbTool.title')}
        </h3>
        <Space>
          <Button icon={<ReloadOutlined />} onClick={load}>
            {t('common.refresh')}
          </Button>
          <Tooltip title={canWrite ? undefined : t('domainSpace.noManagePermission')}>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              disabled={!canWrite}
              onClick={() => {
                setEditing(null);
                setFormOpen(true);
              }}
            >
              {t('kbTool.create')}
            </Button>
          </Tooltip>
        </Space>
      </div>
      <Alert type="info" showIcon style={{ marginBottom: 12 }} message={t('kbTool.hint')} />
      {error && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={error}
          action={<a onClick={load}>{t('common.retry')}</a>}
        />
      )}
      <Table<KbTool>
        rowKey="id"
        size="middle"
        columns={columns}
        dataSource={tools}
        loading={loading}
        pagination={false}
        locale={{ emptyText: <Empty description={t('kbTool.empty')} /> }}
      />

      <h3 className="yx-kb-section-title" style={{ marginTop: 28 }}>
        {t('kbTool.platformTitle')}
      </h3>
      <Alert type="info" showIcon style={{ marginBottom: 12 }} message={t('kbTool.platformHint')} />
      {platformError && (
        <Alert
          type="error"
          showIcon
          style={{ marginBottom: 12 }}
          message={platformError}
          action={<a onClick={loadPlatform}>{t('common.retry')}</a>}
        />
      )}
      <Table<BindableTool>
        rowKey={(r) => r.id || (r.source + ':' + r.toolName)}
        size="small"
        columns={platformColumns}
        dataSource={platformTools}
        loading={platformLoading}
        pagination={false}
        locale={{ emptyText: <Empty description={t('kbTool.platformEmpty')} /> }}
      />

      <KbToolFormModal
        open={formOpen}
        kbId={kbId}
        tool={editing}
        onClose={() => {
          setFormOpen(false);
          setEditing(null);
        }}
        onSubmit={handleSubmit}
      />
      <KbToolTestModal open={!!testing} tool={testing} onClose={() => setTesting(null)} />
    </div>
  );
}
