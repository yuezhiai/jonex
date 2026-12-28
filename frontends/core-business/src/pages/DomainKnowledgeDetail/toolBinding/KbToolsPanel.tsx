// 「本库工具」页签：本库登记的 API 工具（增删改、启停、试运行）+ 本租户已启用的平台工具（只读）。
import React, { useCallback, useState } from 'react';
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
import { ApiOutlined, DeleteOutlined, EditOutlined, PlayCircleOutlined, PlusOutlined, ReloadOutlined, ToolOutlined } from '@ant-design/icons';
import type { BindableTool, KbTool, KbToolRef } from '@/types/domainKnowledge';
import { getErrorMessage, useAsyncList } from '@jonex/shared-lib';
import { createKbToolRef, deleteKbToolRef, listKbToolRefs, updateKbToolRef } from '@/api/kbToolRef';
import { createKbTool, deleteKbTool, listKbTools, updateKbTool, type SaveKbToolPayload } from '@/api/kbTool';
import { listBindableTools } from '@/api/ontologyToolBinding';
import KbToolFormModal from './KbToolFormModal';
import KbToolTestModal from './KbToolTestModal';
import './kbToolsPanel.scss';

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
  const [refBusy, setRefBusy] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [editing, setEditing] = useState<KbTool | null>(null);
  const [formOpen, setFormOpen] = useState(false);
  const [testing, setTesting] = useState<KbTool | null>(null);

  const loadTools = useCallback(
    () => listKbTools(kbId).then((res) => res.items),
    [kbId],
  );
  const {
    items: tools,
    loading,
    error: toolsError,
    reload: load,
  } = useAsyncList<KbTool>(loadTools);

  const loadRefs = useCallback(() => listKbToolRefs(kbId), [kbId]);
  const {
    items: refs,
    error: refsError,
    reload: reloadRefs,
  } = useAsyncList<KbToolRef>(loadRefs);

  const loadPlatformTools = useCallback(
    () => listBindableTools(kbId).then((items) => items.filter((x) => x.source === 'platform')),
    [kbId],
  );
  const {
    items: platformTools,
    loading: platformLoading,
    error: platformError,
    reload: reloadPlatform,
  } = useAsyncList<BindableTool>(loadPlatformTools);

  const error = toolsError ? getErrorMessage(toolsError, t('kbTool.loadFailed')) : null;
  const platformErrorMsg = platformError ? getErrorMessage(platformError, t('kbTool.loadFailed')) : null;
  const refError = refsError ? getErrorMessage(refsError, t('kbTool.refLoadFailed')) : null;

  const refreshAll = useCallback(() => {
    load();
    reloadPlatform();
    reloadRefs();
  }, [load, reloadPlatform, reloadRefs]);

  const retryPlatform = useCallback(() => {
    reloadPlatform();
    reloadRefs();
  }, [reloadPlatform, reloadRefs]);

  const handleAddRef = async (tool: BindableTool) => {
    if (!tool.id) return;
    setRefBusy(tool.id);
    try {
      await createKbToolRef(kbId, tool.id);
      message.success(t('kbTool.refAdded'));
      reloadRefs();
    } catch (e) {
      message.error(getErrorMessage(e, t('kbTool.refAddFailed')));
    } finally {
      setRefBusy(null);
    }
  };

  const handleToggleRef = async (ref: KbToolRef, enabled: boolean) => {
    setRefBusy(ref.id);
    try {
      await updateKbToolRef(ref.id, kbId, { enabled });
      reloadRefs();
    } catch (e) {
      message.error(getErrorMessage(e, t('kbTool.refToggleFailed')));
    } finally {
      setRefBusy(null);
    }
  };

  const handleRemoveRef = async (ref: KbToolRef) => {
    setRefBusy(ref.id);
    try {
      await deleteKbToolRef(ref.id, kbId);
      message.success(t('kbTool.refRemoved'));
      reloadRefs();
    } catch (e) {
      message.error(getErrorMessage(e, t('kbTool.refRemoveFailed')));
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
    } catch (e) {
      message.error(getErrorMessage(e, t('common.saveFailed')));
    } finally {
      setTogglingId(null);
    }
  };

  const handleDelete = async (tool: KbTool) => {
    try {
      await deleteKbTool(tool.id);
      message.success(t('common.deleteSuccess'));
      load();
    } catch (e) {
      message.error(getErrorMessage(e, t('common.deleteFailed')));
    }
  };

  const disabledStyle = { opacity: 0.4, cursor: 'not-allowed' } as const;

  const columns: ColumnsType<KbTool> = [
    {
      title: t('kbTool.colName'),
      key: 'name',
      render: (_, r) => (
        <div className="kb-tool-identity">
          <div className="kb-tool-name-row">
            <Text strong>{r.name}</Text>
            <Tag>{r.kind || 'http'}</Tag>
            {runStateTags(r, t)}
          </div>
          <div className="kb-tool-code-row">
            <Text code className="kb-tool-code">{r.toolName}</Text>
            <Text code copyable={{ text: r.id }} className="kb-tool-id" type="secondary">
              ID: {r.id}
            </Text>
          </div>
        </div>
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
          <div className="kb-tool-runtime">
            <Space size={[4, 4]} wrap>
              <Tag color="geekblue">{b.method}</Tag>
              {modeTag}
              {b.authType && b.authType !== 'none' && (
                <Tag color={r.hasSecret ? 'green' : 'orange'}>
                  {r.hasSecret ? t('kbTool.authReady') : t('kbTool.authMissing')}
                </Tag>
              )}
            </Space>
            <Text type="secondary" ellipsis={{ tooltip: b.url }} className="kb-tool-url">
              {b.url}
            </Text>
          </div>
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
          <div className="kb-tool-inputs">
            {props.map((p) => (
              <Tag key={p}>{required.has(p) ? `${p}*` : p}</Tag>
            ))}
          </div>
        );
      },
    },
    {
      title: t('kbTool.colEnabled'),
      key: 'enabled',
      width: 84,
      align: 'center',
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
      width: 210,
      render: (_, r) => (
        <Space size={4} className="kb-tool-actions">
          <Button
            type="link"
            size="small"
            icon={<PlayCircleOutlined />}
            disabled={!canWrite}
            onClick={() => setTesting(r)}
          >
            {t('kbTool.test')}
          </Button>
          <Button
            type="link"
            size="small"
            icon={<EditOutlined />}
            disabled={!canWrite}
            onClick={() => {
              setEditing(r);
              setFormOpen(true);
            }}
          >
            {t('common.edit')}
          </Button>
          <Popconfirm
            title={t('kbTool.deleteTitle')}
            description={t('kbTool.deleteDesc')}
            okText={t('common.delete')}
            cancelText={t('common.cancel')}
            okButtonProps={{ danger: true }}
            disabled={!canWrite}
            onConfirm={() => handleDelete(r)}
          >
            <Button
              type="link"
              size="small"
              danger
              icon={<DeleteOutlined />}
              disabled={!canWrite}
            >
              {t('common.delete')}
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const platformColumns: ColumnsType<BindableTool> = [
    {
      title: t('kbTool.colName'),
      key: 'name',
      width: 300,
      render: (_, r) => (
        <div className="kb-platform-identity">
          <div className="kb-tool-name-row">
            <Text strong>{r.name}</Text>
            <Tag color={r.readOnly ? 'cyan' : 'volcano'}>
              {r.readOnly ? t('toolRuntime.readOnlyTag') : t('toolRuntime.writeTag')}
            </Tag>
          </div>
          <div className="kb-tool-code-row">
            <Text code className="kb-tool-code">{r.toolName}</Text>
            {r.id ? (
              <Text code copyable={{ text: r.id }} className="kb-tool-id" type="secondary">
                ID: {r.id}
              </Text>
            ) : null}
          </div>
        </div>
      ),
    },
    {
      title: t('kbTool.colDescription'),
      dataIndex: 'description',
      render: (v: string) => (
        <Text type="secondary" ellipsis={{ tooltip: v }} className="kb-platform-desc">
          {v || '-'}
        </Text>
      ),
    },
    {
      title: t('kbTool.colInputs'),
      key: 'inputs',
      width: 200,
      render: (_, r) => {
        const props = Object.keys((r.inputSchema?.properties || {}) as Record<string, unknown>);
        const required = new Set<string>((r.inputSchema?.required || []) as string[]);
        if (!props.length) return <Text type="secondary">-</Text>;
        return (
          <div className="kb-tool-inputs">
            {props.map((p) => (
              <Tag key={p}>{required.has(p) ? `${p}*` : p}</Tag>
            ))}
          </div>
        );
      },
    },
    {
      title: t('kbTool.colRef'),
      key: 'ref',
      width: 230,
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
          <div className="kb-ref-cell">
            <div className="kb-ref-controls">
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
                <Button type="link" size="small" danger disabled={!canWrite}>
                  {t('common.delete')}
                </Button>
              </Popconfirm>
            </div>
            <Text code copyable={{ text: ref.id }} className="kb-tool-id" type="secondary">
              {ref.id}
            </Text>
          </div>
        );
      },
    },
  ];

  return (
    <div className="kb-tools-panel">
      <Alert type="info" showIcon className="kb-tools-hint" message={t('kbTool.hint')} />

      <section className="kb-tools-card">
        <div className="kb-tools-card-head">
          <div className="kb-tools-card-title">
            <span className="kb-tools-title-icon"><ToolOutlined /></span>
            <h3>{t('kbTool.title')}</h3>
          </div>
          <Space>
            <Button
              icon={<ReloadOutlined />}
              loading={loading || platformLoading}
              onClick={refreshAll}
            >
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
        {error && (
          <Alert
            type="error"
            showIcon
            className="kb-tools-alert"
            message={error}
            action={<Button type="link" size="small" onClick={load}>{t('common.retry')}</Button>}
          />
        )}
        <Table<KbTool>
          rowKey="id"
          size="middle"
          className="kb-tools-table"
          columns={columns}
          dataSource={tools}
          loading={loading}
          pagination={false}
          locale={{ emptyText: <Empty description={t('kbTool.empty')} /> }}
        />
      </section>

      <section className="kb-tools-card is-secondary">
        <div className="kb-tools-card-head">
          <div className="kb-tools-card-title">
            <span className="kb-tools-title-icon is-secondary"><ApiOutlined /></span>
            <h3>{t('kbTool.platformTitle')}</h3>
          </div>
        </div>
        <Alert type="info" showIcon className="kb-tools-hint is-inline" message={t('kbTool.platformHint')} />
        {platformError && (
          <Alert
            type="error"
            showIcon
            className="kb-tools-alert"
            message={platformErrorMsg}
            action={<Button type="link" size="small" onClick={retryPlatform}>{t('common.retry')}</Button>}
          />
        )}
        {refError && (
          <Alert
            type="error"
            showIcon
            className="kb-tools-alert"
            message={refError}
            action={<Button type="link" size="small" onClick={reloadRefs}>{t('common.retry')}</Button>}
          />
        )}
        <Table<BindableTool>
          rowKey={(r) => r.id || (r.source + ':' + r.toolName)}
          size="small"
          className="kb-tools-table"
          columns={platformColumns}
          dataSource={platformTools}
          loading={platformLoading}
          pagination={false}
          scroll={{ x: 900 }}
          locale={{ emptyText: <Empty description={t('kbTool.platformEmpty')} /> }}
        />
      </section>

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
