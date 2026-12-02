import React, { useState, useEffect, useCallback } from 'react';
import { Input, Button, Table, Tag, Space, message, Result, Spin } from 'antd';
import { PlusOutlined, SearchOutlined, ReloadOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { useStore } from '@/store';
import useSpaceUrlSync from '@/hooks/useSpaceUrlSync';
import { PageContent, PageHeader } from '@jonex/shared-lib';
import type { ColumnsType } from 'antd/es/table';
import {
  listServices,
  createService,
  updateService,
  deleteService,
} from '../../api/domainService';
import {
  getServiceStatusMap,
  type DomainServiceItem,
  type DomainServiceFormData,
  type KnowledgeBaseOption,
} from '../../types/domainService';
import { getDomainKnowledgeList } from '../../api/domainKnowledge';
import ServiceFormModal from './ServiceFormModal';
import DeleteConfirmModal from './DeleteConfirmModal';
import ServiceConfigModal from './ServiceConfigModal';
import './index.scss';

const DomainManagement = function DomainManagement() {
  const { t } = useTranslation();
  const { global } = useStore();
  useSpaceUrlSync();
  // ── Data state ──
  const [services, setServices] = useState<DomainServiceItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [search, setSearch] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // ── Modal state ──
  const [formOpen, setFormOpen] = useState(false);
  const [editing, setEditing] = useState<DomainServiceItem | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<DomainServiceItem | null>(null);

  // Service Config modal（只读接入信息；Key 管理收敛到生态管理）
  const [srvConfigOpen, setSrvConfigOpen] = useState(false);
  const [srvConfigTarget, setSrvConfigTarget] = useState<DomainServiceItem | null>(null);

  const spaceMap = new Map(global.spaces.map((s) => [s.id, s.name]));
  // 从服务列表中构建 kb_id → kb_name 映射
  const kbNameMap = new Map<string, string>();
  services.forEach((s) => {
    s.kb_ids?.forEach((kid, i) => {
      if (!kbNameMap.has(kid) && s.kb_names?.[i]) {
        kbNameMap.set(kid, s.kb_names[i]);
      }
    });
  });

  // ── Data loading ──
  const loadServices = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await listServices(global.currentSpaceId || undefined, 0, 100);
      setServices(result.items);
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : t('common.loadFailed'));
    } finally {
      setLoading(false);
    }
  }, [global.currentSpaceId, t]);

  useEffect(() => {
    global.loadSpaces();
  }, []);

  // store 变化 → 加载
  useEffect(() => {
    if (global.spacesLoaded) loadServices();
  }, [global.currentSpaceId, global.spacesLoaded]);

  // ── Filtering（仅搜索关键字做前端筛选，空间已走服务端） ──
  const filtered = services.filter((s) => {
    if (search && !s.name.includes(search) && !(s.description || '').includes(search)) return false;
    return true;
  });

  // ── CRUD handlers ──
  // 空间管理权限（owner/租户管理员）：服务增删改、启停、配置均为管理动作（设计 2026-08-19）
  const canManageServices = global.currentSpace?.can_write_space ?? false;

  const openCreate = () => {
    setEditing(null);
    setFormOpen(true);
  };

  const openEdit = (item: DomainServiceItem) => {
    setEditing(item);
    setFormOpen(true);
  };

  const handleSave = async (values: { name: string; kb_ids: string[]; status: boolean }) => {
    if (!global.currentSpaceId) {
      message.warning(t('domainManagement.spaceRequired'));
      return;
    }
    setSubmitting(true);
    try {
      const data: DomainServiceFormData = {
        name: values.name.trim(),
        space_id: global.currentSpaceId!,
        status: values.status ? 'active' : 'inactive',
        kb_ids: values.kb_ids,
      };
      if (editing) {
        await updateService(editing.id, data);
        message.success(t('common.saveSuccess'));
      } else {
        await createService(data);
        message.success(t('common.saveSuccess'));
      }
      setFormOpen(false);
      await loadServices();
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.saveFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    setSubmitting(true);
    try {
      await deleteService(deleteTarget.id);
      message.success(t('common.deleteSuccess'));
      setDeleteTarget(null);
      await loadServices();
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.deleteFailed'));
    } finally {
      setSubmitting(false);
    }
  };

  const toggleServiceStatus = async (item: DomainServiceItem) => {
    const newStatus = item.status === 'active' ? 'inactive' : 'active';
    try {
      await updateService(item.id, { status: newStatus });
      setServices((prev) => prev.map((s) => (s.id === item.id ? { ...s, status: newStatus } : s)));
      message.success(newStatus === 'active' ? t('status.active') : t('status.inactive'));
    } catch (err: unknown) {
      message.error(err instanceof Error ? err.message : t('common.operationFailed'));
    }
  };

  // ── Service Config modal（只读接入信息）──
  const openSrvConfig = (item: DomainServiceItem) => {
    setSrvConfigTarget(item);
    setSrvConfigOpen(true);
  };

  // ── Knowledge base helpers ──
  const [availableKbs, setAvailableKbs] = useState<KnowledgeBaseOption[]>([]);

  useEffect(() => {
    if (!global.currentSpaceId) return;
    // 尝试从领域知识库 API 加载真实 KB 列表，失败则使用 MOCK 数据
    getDomainKnowledgeList({
      page: 1,
      pageSize: 100,
      spaceId: global.currentSpaceId,
    })
      .then((result) => {
        if (result.list && result.list.length > 0) {
          setAvailableKbs(result.list.map((kb) => ({ id: kb.id, name: kb.name })));
        }
      })
      .catch(() => {
        /* fallback to MOCK */
      });
  }, [global.currentSpaceId]);

  // ── Table columns ──
  const columns: ColumnsType<DomainServiceItem> = [
    {
      title: t('domainManagement.name'),
      dataIndex: 'name',
      key: 'name',
      width: 140,
    },
    {
      title: t('domainManagement.space'),
      dataIndex: 'space_id',
      key: 'space',
      width: 140,
      render: (id: string) => spaceMap.get(id) || id,
    },
    {
      title: t('domainManagement.kb'),
      key: 'kbs',
      width: 240,
      render: (_: unknown, r: DomainServiceItem) => (
        <div className="yx-kb-tags">
          {r.kb_ids && r.kb_ids.length > 0 ? (
            r.kb_ids.map((kbId) => (
              <span key={kbId} className="yx-kb-tag">
                {kbNameMap.get(kbId) || kbId}
              </span>
            ))
          ) : (
            <span className="yx-kb-tag">—</span>
          )}
        </div>
      ),
    },
    {
      title: t('domainManagement.status'),
      dataIndex: 'status',
      key: 'status',
      width: 90,
      render: (v: string) => {
        const cfg = getServiceStatusMap(t)[v];
        if (!cfg) return <Tag>{v}</Tag>;
        return <Tag color={v === 'active' ? 'success' : v === 'testing' ? 'warning' : 'error'}>{cfg.label}</Tag>;
      },
    },
    {
      title: t('domainManagement.actions'),
      key: 'actions',
      width: 240,
      render: (_: unknown, r: DomainServiceItem) => {
        const isActive = r.status === 'active';
        return (
          <Space size={4}>
            <Button
              type="link"
              size="small"
              disabled={!canManageServices}
              title={canManageServices ? undefined : t('domainSpace.noManagePermission')}
              onClick={() => openSrvConfig(r)}
            >
              {t('domainManagement.srvConfigTitle')}
            </Button>
            <Button
              type="link"
              size="small"
              disabled={!canManageServices}
              title={canManageServices ? undefined : t('domainSpace.noManagePermission')}
              onClick={() => toggleServiceStatus(r)}
            >
              {isActive ? t('domainManagement.disable') : t('domainManagement.enable')}
            </Button>
            <Button
              type="link"
              size="small"
              disabled={!canManageServices}
              title={canManageServices ? undefined : t('domainSpace.noManagePermission')}
              onClick={() => openEdit(r)}
            >
              {t('common.edit')}
            </Button>
            <Button
              type="link"
              size="small"
              danger
              disabled={!canManageServices}
              title={canManageServices ? undefined : t('domainSpace.noManagePermission')}
              onClick={() => setDeleteTarget(r)}
            >
              {t('common.delete')}
            </Button>
          </Space>
        );
      },
    },
  ];

  // ── Render ──
  if (loading && services.length === 0) {
    return (
      <div
        style={{
          display: 'flex',
          justifyContent: 'center',
          alignItems: 'center',
          minHeight: 300,
        }}
      >
        <Spin size="large" />
      </div>
    );
  }

  if (error) {
    return (
      <Result
        status="error"
        title={t('common.loadFailed')}
        subTitle={error}
        extra={
          <Button type="primary" icon={<ReloadOutlined />} onClick={() => loadServices()}>
            {t('common.retry')}
          </Button>
        }
      />
    );
  }

  return (
    <>
      <PageHeader title={t('domainManagement.title')} />
      <PageContent showCard={false}>
        <div className="yx-domain-management-page">
          {/* Card */}
          <div className="yx-card">
            <div className="yx-toolbar">
              <Input
                prefix={<SearchOutlined />}
                placeholder={t('domainManagement.search')}
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                style={{ width: 240 }}
              />
              <Button
                type="primary"
                icon={<PlusOutlined />}
                disabled={!canManageServices}
                title={canManageServices ? undefined : t('domainSpace.noManagePermission')}
                onClick={openCreate}
              >
                {t('domainManagement.create')}
              </Button>
            </div>

            <Table<DomainServiceItem>
              columns={columns}
              dataSource={filtered}
              rowKey="id"
              pagination={{
                total: filtered.length,
                pageSize: 10,
                showTotal: (total, range) =>
                  t('common.totalItemsRange', {
                    total,
                    from: range[0],
                    to: range[1],
                  }),
              }}
              size="middle"
              locale={{ emptyText: t('domainManagement.empty') }}
            />
          </div>

          {/* Create/Edit Modal */}
          <ServiceFormModal
            open={formOpen}
            editing={editing}
            spaceName={global.currentSpace?.name}
            availableKbs={availableKbs}
            submitting={submitting}
            onSubmit={handleSave}
            onCancel={() => setFormOpen(false)}
          />

          {/* Delete Confirm Modal */}
          <DeleteConfirmModal
            open={!!deleteTarget}
            deleteTarget={deleteTarget}
            submitting={submitting}
            onCancel={() => setDeleteTarget(null)}
            onConfirm={handleDelete}
          />

          {/* Service Config Modal */}
          <ServiceConfigModal
            open={srvConfigOpen}
            canManage={canManageServices}
            srvConfigTarget={srvConfigTarget}
            onCancel={() => setSrvConfigOpen(false)}
          />
        </div>
      </PageContent>
    </>
  );
};

export default DomainManagement;
