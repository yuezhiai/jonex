import React, { useState, useEffect, useCallback, useRef } from 'react';
import { Input, Button, message, Empty, Spin, Dropdown, Tooltip } from 'antd';
import {
  PlusOutlined,
  SearchOutlined,
  GlobalOutlined,
  SettingOutlined,
  EditOutlined,
  DeleteOutlined,
  EllipsisOutlined,
  ClockCircleOutlined,
  FileTextOutlined,
  DatabaseOutlined,
  LineChartOutlined,
} from '@ant-design/icons';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { useStore } from '@/store';
import { useQuota } from '@/hooks/useQuota';
import useSpaceUrlSync from '@/hooks/useSpaceUrlSync';
import { PageHeader, PageContent, getErrorMessage } from '@jonex/shared-lib';
import type { DomainKnowledgeItem, KnowledgeBaseType } from '@/types/domainKnowledge';
import {
  getDomainKnowledgeList,
  createKnowledgeInfo,
  updateKnowledgeInfo,
  deleteKnowledgeInfo,
  getKbTypeOptions,
} from '@/api/domainKnowledge';
import { listAccessMethods } from '@/api/dataSource';
import { bindLogicDomainPackage } from '@/api/logicEngine';
import { accessTypeDisplayName } from '@/utils/dataSourceDisplay';
import CreateEditModal from './CreateEditModal';
import DeleteConfirmModal from './DeleteConfirmModal';
import './index.scss';

// 一页取满后端 limit 上限（Query(le=100)），列表不再分页，底部分页器已移除
const PAGE_SIZE = 100;

// 描述被 CSS 截断为两行，仅溢出时 hover 出 tooltip：未溢出还弹会让用户以为内容被裁掉了
function OverflowTooltip({ text }: { text: string }) {
  const [open, setOpen] = useState(false);

  return (
    <Tooltip
      title={text}
      open={open}
      // 关闭交给触发器（含移入弹层后的离开），我们只负责「溢出才允许打开」
      onOpenChange={(next) => {
        if (!next) setOpen(false);
      }}
      styles={{
        root: { maxWidth: 480, maxHeight: 240, overflowY: 'auto' },
        container: { whiteSpace: 'pre-wrap', wordBreak: 'break-word' },
      }}
    >
      <div
        className="kb-card-desc"
        onMouseEnter={(e) => setOpen(e.currentTarget.scrollHeight > e.currentTarget.clientHeight + 1)}
      >
        {text}
      </div>
    </Tooltip>
  );
}

/** 知识库类型 → 展示文案键。**四类都要显式列出**：用三元兜底会把 openkb / jonex_logic
 *  都显示成「本体知识库」，用户会以为创建时选错了类型。 */
const KB_TYPE_LABEL_KEYS: Record<string, string> = {
  lightrag: 'domainKnowledge.kbTypeLightrag',
  openkb: 'domainKnowledge.kbTypeOpenkb',
  jonex_wiki: 'domainKnowledge.kbTypeJonexWiki',
  jonex_logic: 'domainKnowledge.kbTypeJonexLogic',
};

const DomainKnowledge = function DomainKnowledge() {
  const { global } = useStore();
  const { t } = useTranslation();
  const navigate = useNavigate();
  useSpaceUrlSync();

  // 租户级配额：知识库数量上限（达限禁用新建按钮；新建/删除后重新拉取刷新 used）
  const { getQuota, isReached, reload: reloadQuota } = useQuota();
  const kbQuota = getQuota('tenantKnowledgeBaseLimit');
  const kbReached = isReached('tenantKnowledgeBaseLimit');

  // [jonex] 禁用空间：管理员可见（本页能打开），但所有人都不可用。
  // 后端对空间内全部业务 action 返回 err.space.disabled，这里不再发无意义的请求，
  // 直接把页面切换成禁用态（横幅 + 空列表 + 写入口禁用）。
  const spaceDisabled = !!global.currentSpace && global.currentSpace.status !== 'active';

  // ── filter state ────────────────────────────────────
  const [keywordInput, setKeywordInput] = useState('');
  const [keyword, setKeyword] = useState('');

  // 动态获取接入方式名称映射（从 business_domain.data_access_methods）
  const [sourceTypeNames, setSourceTypeNames] = useState<Record<string, string>>({});

  const fetchSourceTypeNames = useCallback(async () => {
    try {
      const methods = await listAccessMethods();
      const map: Record<string, string> = {};
      methods.forEach((m) => {
        map[m.accessType] = m.name;
      });
      setSourceTypeNames(map);
    } catch {
      /* 获取失败时用 accessType 原文兜底 */
    }
  }, []);

  // ── list state ───────────────────────────────────────
  const [list, setList] = useState<DomainKnowledgeItem[]>([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [listError, setListError] = useState<string | null>(null);

  // ── create modal state ────────────────────────────────
  const [createOpen, setCreateOpen] = useState(false);
  const [createSubmitting, setCreateSubmitting] = useState(false);

  // [jonex] 本部署可创建的知识库类型（后端 env `KB_ENABLED_TYPES`）。
  // null = 尚未拿到 —— 弹窗此时**不过滤**（fail-open）；真正的闸门在后端 create，
  // 所以拉取失败不该把用户挡在「一个类型都建不了」的死路上（见 CreateEditModal 注释）。
  const [kbTypeConfig, setKbTypeConfig] = useState<{
    kbTypes: KnowledgeBaseType[];
    default: KnowledgeBaseType;
  } | null>(null);

  const fetchKbTypes = useCallback(async () => {
    try {
      const config = await getKbTypeOptions();
      if (config.kbTypes.length) setKbTypeConfig(config);
    } catch {
      /* 保持 null = 不过滤；后端 create 仍会拒掉被禁类型并给出可读错误 */
    }
  }, []);

  // ── edit & delete state ───────────────────────────────
  const [editingKb, setEditingKb] = useState<DomainKnowledgeItem | null>(null);
  const [deletingKb, setDeletingKb] = useState<DomainKnowledgeItem | null>(null);
  const [deleteSubmitting, setDeleteSubmitting] = useState(false);

  const debounceRef = useRef<ReturnType<typeof setTimeout>>();

  // ── URL sync ────────────────────────────────────────
  useSpaceUrlSync();

  // ── fetch helpers ────────────────────────────────────
  const fetchList = useCallback(
    async (kw: string) => {
      // 禁用空间不发起列表请求：后端必然 403，请求只会把「已禁用」渲染成一次报错。
      if (global.currentSpace?.status !== 'active') {
        setList([]);
        setTotal(0);
        setListError(null);
        setLoading(false);
        return;
      }
      setLoading(true);
      setListError(null);
      try {
        const result = await getDomainKnowledgeList({
          page: 1,
          pageSize: PAGE_SIZE,
          keyword: kw || undefined,
          spaceId: global.currentSpaceId || undefined,
        });
        setList(result.list);
        setTotal(result.pagination.total);
      } catch (err) {
        // 失败原因常驻在列表上方，比一闪而过的 toast 好读
        setListError(getErrorMessage(err, t('domainKnowledge.fetchListFailed')));
      } finally {
        setLoading(false);
      }
    },
    [global.currentSpaceId, global.currentSpace?.status],
  );

  // ── initial load ─────────────────────────────────────
  useEffect(() => {
    global.loadSpaces();
    fetchSourceTypeNames();
    fetchKbTypes();
  }, []);

  // ── debounced keyword input → keyword ────────────────
  useEffect(() => {
    if (debounceRef.current) clearTimeout(debounceRef.current);
    debounceRef.current = setTimeout(() => {
      setKeyword(keywordInput);
    }, 300);
    return () => {
      if (debounceRef.current) clearTimeout(debounceRef.current);
    };
  }, [keywordInput]);

  // ── 统一的列表请求触发器 ────────────────────────────────
  // 由 spaces 就绪、当前空间、关键词共同驱动，任一变化都发起请求。
  useEffect(() => {
    if (global.spacesLoaded) {
      fetchList(keyword);
    }
  }, [global.spacesLoaded, global.currentSpaceId, global.currentSpace?.status, keyword]);

  // ── create handler ───────────────────────────────────
  const handleCreate = async (values: {
    name: string;
    description?: string;
    kb_type?: KnowledgeBaseType;
    structured_enabled: boolean;
    /** 审核库创建时选定的审查领域（scope） */
    domain_scope?: string;
    /** 创建时一并绑定的方案版本 id */
    domain_package_id?: string;
    auto_publish_verified_tables?: boolean;
  }) => {
    setCreateSubmitting(true);
    try {
      const data = {
        name: values.name.trim(),
        space_id: global.currentSpaceId!,
        description: values.description?.trim() || undefined,
        structured_enabled: values.structured_enabled === true,
        auto_publish_verified_tables:
          values.auto_publish_verified_tables !== false,
      };
      if (editingKb) {
        // [jonex] 编辑时绝不能带 kb_type：类型创建后不可变，后端会抛 err.kb.kb_type_immutable
        await updateKnowledgeInfo(editingKb.id, data);
        message.success(t('domainKnowledge.knowledgeBaseUpdated'));
      } else {
        // [jonex] 兜底顺序：表单值 → 后端给的默认可用类型 → 'lightrag'。
        // 直接写死 'lightrag' 会在它被 KB_ENABLED_TYPES 禁掉时提交一个必被拒的值。
        const created = await createKnowledgeInfo({
          ...data,
          kb_type: values.kb_type ?? kbTypeConfig?.default ?? 'lightrag',
        });
        // 审核库的领域在创建时选定：建库成功就立刻绑定（两步，绑定失败不影响库本身，
        // 但要把话说清楚 —— 库已经建好，可以去「规则审查 → 审查领域」补绑）
        if (values.domain_scope && created?.id) {
          try {
            await bindLogicDomainPackage(created.id, values.domain_scope, values.domain_package_id);
          } catch (bindErr) {
            message.warning(
              t('domainKnowledge.reviewDomainBindFailed', {
                scope: values.domain_scope,
                reason: getErrorMessage(bindErr, ''),
              }),
            );
          }
        }
        message.success(t('domainKnowledge.knowledgeBaseCreated'));
      }
      setCreateOpen(false);
      setEditingKb(null);
      fetchList(keyword);
      if (!editingKb) reloadQuota(); // 新建会改变知识库数量配额 used，编辑不改变
    } catch (err) {
      message.error(
        getErrorMessage(err, editingKb ? t('domainKnowledge.updateFailed') : t('domainKnowledge.createFailed')),
      );
    } finally {
      setCreateSubmitting(false);
    }
  };

  const openCreateModal = () => {
    setEditingKb(null);
    setCreateOpen(true);
  };

  const openEditModal = (kb: DomainKnowledgeItem) => {
    setEditingKb(kb);
    setCreateOpen(true);
  };

  const handleDelete = async () => {
    if (!deletingKb) return;
    setDeleteSubmitting(true);
    try {
      await deleteKnowledgeInfo(deletingKb.id);
      message.success(t('common.deleteSuccess'));
      setDeletingKb(null);
      fetchList(keyword);
      reloadQuota(); // 删除会释放知识库数量配额 used
    } catch (err) {
      message.error(getErrorMessage(err, t('common.deleteFailed')));
    } finally {
      setDeleteSubmitting(false);
    }
  };

  // ── display list ──
  const displayList = list.map((item) => ({
    ...item,
    spaceName: global.currentSpace?.name || item.spaceName || '',
  }));

  // ── data source type display name ──
  const getSourceTypeDisplay = (type: string): string => {
    const localized = accessTypeDisplayName(type, t);
    return localized === type ? sourceTypeNames[type] || type : localized;
  };

  // ── render ───────────────────────────────────────────
  return (
    <>
      {/* Page Header：标题与当前空间筛选信息同行 */}
      <PageHeader
        title={t('navigation.domainKnowledge')}
        extra={
          <div className="yx-filter-row">
            <label>
              <GlobalOutlined style={{ color: 'var(--yx-accent)' }} /> {t('domainKnowledge.currentSpace')}
            </label>
            <span style={{ fontWeight: 500, color: 'var(--yx-brand-dark)' }}>
              {global.currentSpace?.name || t('domainKnowledge.notSelected')}
            </span>
            <span className="yx-filter-count">{t('domainKnowledge.knowledgeBaseCount', { total })}</span>
          </div>
        }
      />

      {/* Toolbar + Card Grid */}
      <PageContent showCard={false}>
        {spaceDisabled && (
          <div
            role="alert"
            style={{
              marginBottom: 16,
              padding: '10px 14px',
              borderRadius: 8,
              background: '#fff7e6',
              border: '1px solid #ffd591',
              color: '#ad6800',
              fontSize: 13,
              lineHeight: '20px',
            }}
          >
            {t('domainKnowledge.spaceDisabledHint')}
          </div>
        )}
        <div className="yx-toolbar">
          <Input
            className="kb-search"
            prefix={<SearchOutlined />}
            placeholder={t('domainKnowledge.searchPlaceholder')}
            value={keywordInput}
            onChange={(e) => {
              setKeywordInput(e.target.value);
            }}
            allowClear
          />
          {!global.currentSpaceId ? (
            <span className="kb-hint is-warn">{t('domainKnowledge.notSelected')}</span>
          ) : kbReached ? (
            <span className="kb-hint is-warn">
              {t('common.quotaKbReached', { limit: kbQuota?.limit ?? 0 })}
            </span>
          ) : (
            <Button
              className="kb-toolbar-create"
              type="primary"
              icon={<PlusOutlined />}
              disabled={!global.currentSpace?.can_write_space || spaceDisabled}
              onClick={openCreateModal}
            >
              {t('domainKnowledge.newKnowledgeBase')}
            </Button>
          )}
        </div>

        {listError && (
          <div className="kb-error">
            <span>{listError}</span>
            <Button size="small" onClick={() => fetchList(keyword)}>
              {t('common.retry')}
            </Button>
          </div>
        )}

        {/* Loading State */}
        {loading && list.length === 0 ? (
          <div className="kb-state">
            <Spin size="large" />
          </div>
        ) : list.length === 0 ? (
          /* Empty State */
          <div className="kb-state">
            <Empty
              description={
                spaceDisabled
                  ? t('domainKnowledge.spaceDisabled')
                  : t('domainKnowledge.emptyDescription')
              }
            >
              {!global.currentSpaceId ? (
                <div className="kb-hint is-warn is-block">
                  {t('domainKnowledge.notSelected')}
                </div>
              ) : spaceDisabled ? (
                <div className="kb-hint is-block is-muted">
                  {t('domainKnowledge.spaceDisabledHint')}
                </div>
              ) : kbReached ? (
                <div className="kb-hint is-warn is-block">
                  {t('common.quotaKbReached', { limit: kbQuota?.limit ?? 0 })}
                </div>
              ) : (
                <Button
                  className="kb-toolbar-create"
                  type="primary"
                  icon={<PlusOutlined />}
                  disabled={!global.currentSpace?.can_write_space || spaceDisabled}
                  onClick={openCreateModal}
                >
                  {t('domainKnowledge.newKnowledgeBase')}
                </Button>
              )}
            </Empty>
          </div>
        ) : (
          /* Card Grid */
          <div className="kb-card-grid">
            {displayList.map((item) => (
              <div className={`kb-card kb-type-${item.kbType || 'lightrag'}`} key={item.id}>
                {/* Card Top */}
                <div className="kb-card-top">
                  <div className="kb-card-icon">
                    <DatabaseOutlined />
                  </div>
                  <div className="kb-card-info">
                    <div className="kb-card-title">
                      <div className="kb-card-name" onClick={() => navigate(`/domain-knowledge/${item.id}`)}>
                        {item.name}
                      </div>
                      {/* [jonex] 知识库类型胶囊：三种类型行为差别大（引用溯源/编译结果页），需可一眼区分 */}
                      <span className="kb-card-type">
                        {t(KB_TYPE_LABEL_KEYS[item.kbType ?? 'lightrag'] ?? 'domainKnowledge.kbTypeLightrag')}
                      </span>
                    </div>
                    <div className="kb-card-meta">
                      <span>
                        <FileTextOutlined />{' '}
                        {t('domainKnowledge.docsWithCount', {
                          count: item.documentCount ?? 0,
                        })}
                      </span>
                      <span className="kb-meta-sep">·</span>
                      <span>
                        <ClockCircleOutlined /> {item.updatedAt || '—'}
                      </span>
                    </div>
                  </div>
                  {/* More Button + Dropdown */}
                  <Dropdown
                    menu={{
                      style: {
                        boxShadow:
                          '0 6px 16px 0 rgba(0,0,0,0.08), 0 3px 6px -4px rgba(0,0,0,0.12), 0 9px 28px 8px rgba(0,0,0,0.05)',
                        borderRadius: 8,
                      },
                      items: [
                        {
                          key: 'settings',
                          icon: <SettingOutlined />,
                          label: t('domainKnowledge.knowledgeBaseSettings'),
                          // 带上来源：设置页据此把「返回」指回本列表
                          onClick: () =>
                            navigate(`/domain-knowledge/${item.id}/detail`, {
                              state: { backTo: '/domain-knowledge' },
                            }),
                        },
                        {
                          key: 'tracking',
                          icon: <LineChartOutlined />,
                          label: t('route.tracking'),
                          // 追踪已收进知识库详情页的 tab，原地跳转并直接落在那一个 tab 上
                          onClick: () => navigate(`/domain-knowledge/${item.id}?tab=tracking`),
                        },
                        {
                          key: 'edit',
                          icon: <EditOutlined />,
                          label: t('common.edit'),
                          disabled: !item.can_write,
                          onClick: () => item.can_write && openEditModal(item),
                        },
                        { type: 'divider' },
                        {
                          key: 'delete',
                          icon: <DeleteOutlined />,
                          label: t('common.delete'),
                          danger: true,
                          disabled: !item.can_manage_permissions,
                          onClick: () => item.can_manage_permissions && setDeletingKb(item),
                        },
                      ],
                    }}
                    trigger={['hover']}
                    placement="bottomRight"
                  >
                    <EllipsisOutlined className="kb-card-menu" />
                  </Dropdown>
                </div>

                {/* Card Body - Description */}
                <div className="kb-card-body">
                  <OverflowTooltip text={item.description || t('domainKnowledge.noDescription')} />
                </div>

                {/* Card Tags Row */}
                <div className="kb-card-tags">
                  <div className="source-tags">
                    {item.grant_shared && (
                      <span className="source-tag is-shared">
                        {t('kbPermission.grantShared')}
                      </span>
                    )}
                    {(item.dataSourceTypes && item.dataSourceTypes.length > 0 ? item.dataSourceTypes : ['file']).map(
                      (type) => (
                        <span key={type} className="source-tag">
                          {getSourceTypeDisplay(type)}
                        </span>
                      ),
                    )}
                  </div>
                </div>
              </div>
            ))}
          </div>
        )}
      </PageContent>

      <CreateEditModal
        open={createOpen}
        editingKb={editingKb}
        submitting={createSubmitting}
        onOk={handleCreate}
        onCancel={() => setCreateOpen(false)}
        kbTypes={kbTypeConfig?.kbTypes}
        defaultKbType={kbTypeConfig?.default}
      />

      <DeleteConfirmModal
        open={!!deletingKb}
        deletingKb={deletingKb}
        submitting={deleteSubmitting}
        onConfirm={handleDelete}
        onCancel={() => setDeletingKb(null)}
      />
    </>
  );
};

export default DomainKnowledge;
