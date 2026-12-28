import React, { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ControlOutlined } from '@ant-design/icons';
import { Alert, Button, Modal, Space, Spin, Tabs, Typography, message } from 'antd';
import type {
  CompileStep,
  EngineSetting,
  SaveCompileStepPayload,
  CompiledSchema,
  YamlImportResult,
} from '@/types/domainKnowledge';
import {
  getCompileSteps,
  createCompileStep,
  updateCompileStep,
  deleteCompileStep,
  getEngineSetting,
  saveEngineSetting,
  fetchCompiledSchemaForEditing,
  exportCompiledSchemaYaml,
  migrateCompiledSchemaIdentity,
  importCompiledSchemaYaml,
  listCompiledSchemaHistory,
  restoreCompiledSchemaHistorySnapshot,
  type CompiledSchemaSnapshotSummary,
} from '@/api/domainKnowledge';
import { getAbstractSchema } from '@/api/abstractSchema';
import AxiomTab from '../axioms/AxiomTab';
import ObjectDefinitionPage from './ObjectDefinitionPage';
import RelationDefinitionPage from './RelationDefinitionPage';
import ConstraintDefinitionPage from './ConstraintDefinitionPage';
import CompileStepSection from './CompileStepSection';
import EngineBasicSection from './EngineBasicSection';
import StepFormModal from './StepFormModal';
import SchemaLifecyclePanel from './SchemaLifecyclePanel';
import TemplateBindModal from './TemplateBindModal';
import ProceduralExtractSwitch from './ProceduralExtractSwitch';
import ExtractToolSwitch from './ExtractToolSwitch';
import './compile.scss';

import type { ApiError } from '@jonex/shared-lib';
import { getErrorMessage } from '@jonex/shared-lib';
interface Props {
  kbId: string;
  canWrite?: boolean;
}

export default function CompileTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();

  const [activeSubTab, setActiveSubTab] = useState('obj');
  const [steps, setSteps] = useState<CompileStep[]>([]);
  const [engine, setEngine] = useState<EngineSetting | null>(null);
  const [loadingCompiledSchema, setLoadingCompiledSchema] = useState(false);
  const [compiledSchema, setCompiledSchema] = useState<CompiledSchema | null>(null);

  // 异步响应统一按 kbId + 序号双重校验，切库后旧响应不得回写新 KB 状态。
  const kbIdRef = useRef(kbId);
  kbIdRef.current = kbId;
  const abstractSeqRef = useRef(0);
  const yamlImportSeqRef = useRef(0);
  const yamlFileInputRef = useRef<HTMLInputElement>(null);
  const yamlImportFileRef = useRef<File | null>(null);

  useEffect(() => {
    setCompiledSchema(null);
    // 切库：作废旧 KB 的抽象 schema 探针与 YAML 预演/导入，清空弹窗与 loading 标记。
    abstractSeqRef.current += 1;
    yamlImportSeqRef.current += 1;
    setAbstractActive(false);
    setYamlImporting(false);
    setYamlImportModal({ open: false, result: null, loading: false, error: null });
    yamlImportFileRef.current = null;
  }, [kbId]);

  // 生命周期面板的刷新触发器：页内所有写口都经 reloadCompiledSchema / onChanged
  // 自增，让新鲜度面板重拉（否则会一直显示编辑前的旧状态）。
  const [lifecycleRefreshKey, setLifecycleRefreshKey] = useState(0);
  // 定义页外部刷新触发器：仅在 YAML 导入 / 模板绑定等外部写口后自增。
  const [defsRefreshKey, setDefsRefreshKey] = useState(0);
  const [loadingSteps, setLoadingSteps] = useState(false);
  const [loadingEngine, setLoadingEngine] = useState(false);

  const [stepModal, setStepModal] = useState<{
    open: boolean;
    editing: CompileStep | null;
  }>({ open: false, editing: null });
  const [submitting, setSubmitting] = useState(false);
  const [bindModalOpen, setBindModalOpen] = useState(false);

  // YAML import state
  const [yamlImportModal, setYamlImportModal] = useState<{
    open: boolean;
    result: YamlImportResult | null;
    loading: boolean;
    error: string | null;
  }>({ open: false, result: null, loading: false, error: null });
  const [yamlExporting, setYamlExporting] = useState(false);
  const [yamlImporting, setYamlImporting] = useState(false);
  const [historyModalOpen, setHistoryModalOpen] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyItems, setHistoryItems] = useState<CompiledSchemaSnapshotSummary[]>([]);
  const [historyRestoringId, setHistoryRestoringId] = useState<string | null>(null);

  // ── v2 收口：抽象 schema active 探针 ──────────────────
  // 该 KB 一旦有 active 且非空的抽象 schema，检索/编译链路读的就是它；本页编辑的
  // 定义层写入会被后端以 1003 拦截。顶部保留横幅说明，入口不额外隐藏（由后端兜底）。
  const [abstractActive, setAbstractActive] = useState(false);
  useEffect(() => {
    const requestedKbId = kbId;
    const seq = ++abstractSeqRef.current;
    const isCurrent = () =>
      seq === abstractSeqRef.current && kbIdRef.current === requestedKbId;
    getAbstractSchema(requestedKbId)
      .then((s) => {
        if (!isCurrent()) return;
        setAbstractActive(s?.status === 'active' && (s.schema?.entities?.length ?? 0) > 0);
      })
      .catch(() => {
        if (!isCurrent()) return;
        setAbstractActive(false);
      });
  }, [kbId]);

  const loadSteps = useCallback(() => {
    setLoadingSteps(true);
    getCompileSteps(kbId)
      .then(setSteps)
      .catch((e) => message.error(getErrorMessage(e, t('compile.loadStepsFailed'))))
      .finally(() => setLoadingSteps(false));
  }, [kbId, t]);

  const loadEngine = useCallback(() => {
    setLoadingEngine(true);
    getEngineSetting(kbId)
      .then(setEngine)
      .catch((e) => message.error(getErrorMessage(e, t('compile.loadEngineFailed'))))
      .finally(() => setLoadingEngine(false));
  }, [kbId, t]);

  const schemaRequestSeq = useRef(0);

  const loadCompiledSchema = useCallback(() => {
    const requestedKb = kbId;
    const seq = ++schemaRequestSeq.current;
    setLoadingCompiledSchema(true);
    fetchCompiledSchemaForEditing(requestedKb)
      .then((data) => {
        if (seq === schemaRequestSeq.current && kbIdRef.current === requestedKb) {
          setCompiledSchema(data);
        }
      })
      .catch((e) => {
        if (seq === schemaRequestSeq.current && kbIdRef.current === requestedKb) {
          message.error(getErrorMessage(e, 'Failed to load compiled schema'));
        }
      })
      .finally(() => {
        if (seq === schemaRequestSeq.current && kbIdRef.current === requestedKb) {
          setLoadingCompiledSchema(false);
        }
      });
  }, [kbId]);

  useEffect(() => {
    loadSteps();
    loadEngine();
    loadCompiledSchema();
  }, [loadSteps, loadEngine, loadCompiledSchema]);

  // 外部写口（YAML 导入 / 模板绑定）完成后：刷新生命周期、重拉 compiled schema、
  // 并通知三个定义页重新拉取各自的数据。
  const reloadCompiledSchema = useCallback(() => {
    setLifecycleRefreshKey((k) => k + 1);
    setDefsRefreshKey((k) => k + 1);
    loadCompiledSchema();
  }, [loadCompiledSchema]);

  // 定义页内增删改成功后：刷新生命周期面板、compiled schema 元信息，并通知
  // 其它已挂载的子页签重拉数据（关系/约束/对象/公理之间存在交叉引用）。
  const handleDefinitionsChanged = useCallback(() => {
    setLifecycleRefreshKey((k) => k + 1);
    setDefsRefreshKey((k) => k + 1);
    loadCompiledSchema();
  }, [loadCompiledSchema]);

  const submitStep = async (payload: SaveCompileStepPayload) => {
    setSubmitting(true);
    try {
      if (stepModal.editing) {
        await updateCompileStep(kbId, stepModal.editing.id, payload);
        message.success(t('compile.stepUpdated'));
      } else {
        await createCompileStep(kbId, payload);
        message.success(t('compile.stepCreated'));
      }
      setStepModal({ open: false, editing: null });
      loadSteps();
    } catch (e) {
      message.error(getErrorMessage(e, t('compile.saveStepFailed')));
    } finally {
      setSubmitting(false);
    }
  };

  const removeStep = (s: CompileStep) => {
    Modal.confirm({
      title: t('compile.deleteStep'),
      content: t('compile.confirmDeleteStep', { name: s.name }),
      okText: t('compile.confirmDelete'),
      cancelText: t('common.cancel'),
      okButtonProps: { danger: true },
      onOk: async () => {
        await deleteCompileStep(kbId, s.id);
        message.success(t('compile.stepDeleted'));
        loadSteps();
      },
    });
  };

  const handleSaveEngine = async (model: string) => {
    try {
      const next = await saveEngineSetting(kbId, model);
      setEngine(next);
      message.success(t('compile.engineSaved'));
    } catch (e) {
      message.error(getErrorMessage(e, t('compile.saveEngineFailed')));
    }
  };

  // ─── YAML 导出/导入 ────────────────────────────────

  const cancelYamlImport = () => {
    // 作废在途预演/导入请求：迟到响应不得重新弹窗或写入已关闭的弹窗。
    yamlImportSeqRef.current += 1;
    setYamlImportModal({ open: false, result: null, loading: false, error: null });
    setYamlImporting(false);
    yamlImportFileRef.current = null;
  };

  const handleExportYaml = async () => {
    setYamlExporting(true);
    try {
      let result = await exportCompiledSchemaYaml(kbId);
      if (result.identity_migration_required) {
        const version = compiledSchema?.schema_version;
        if (version == null) {
          message.error(t('compile.identityMigrationMissingVersion'));
          return;
        }
        setYamlExporting(false);
        const confirmed = await new Promise<boolean>((resolve) => {
          Modal.confirm({
            title: t('compile.identityMigrationTitle'),
            content: t('compile.identityMigrationContent', {
              count: result.missing_identity?.length ?? 0,
            }),
            okText: t('compile.identityMigrationConfirm'),
            cancelText: t('compile.yamlImportCancel'),
            onOk: () => resolve(true),
            onCancel: () => resolve(false),
          });
        });
        if (!confirmed) return;
        setYamlExporting(true);
        const migration = await migrateCompiledSchemaIdentity(kbId, version);
        result = await exportCompiledSchemaYaml(kbId);
        reloadCompiledSchema();
        if (migration.identity_mappings?.length) {
          message.success(
            t('compile.identityMigrationDone', { count: migration.identity_mappings.length }),
          );
        }
      }
      const yamlText = result.yaml_text ?? '';
      if (!yamlText) {
        message.error(t('compile.yamlExportFailed'));
        return;
      }
      const blob = new Blob([yamlText], { type: 'application/x-yaml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = result.filename || `compiled-schema-${kbId}.yaml`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
      if ((result.excluded_items?.length ?? 0) > 0) {
        message.info(
          t('compile.yamlExportExcludedInfo', { count: result.excluded_items?.length ?? 0 }),
        );
      }
      message.success(
        t('compile.yamlExportSuccess', { profile: result.profile || 'release' }),
      );
    } catch (e) {
      message.error(getErrorMessage(e, t('compile.yamlExportFailed')));
    } finally {
      setYamlExporting(false);
    }
  };

  const loadCompiledSchemaHistory = useCallback(() => {
    setHistoryLoading(true);
    listCompiledSchemaHistory(kbId, 20)
      .then((res) => setHistoryItems(res.items || []))
      .catch((e: unknown) => message.error(getErrorMessage(e, t('compile.history.loadFailed'))))
      .finally(() => setHistoryLoading(false));
  }, [kbId, t]);

  const openHistoryModal = () => {
    setHistoryModalOpen(true);
    loadCompiledSchemaHistory();
  };

  const handleRestoreSnapshot = (snapshot: CompiledSchemaSnapshotSummary) => {
    const schemaVersion = compiledSchema?.schema_version;
    if (schemaVersion == null) {
      message.error(t('compile.history.restoreFailed'));
      return;
    }
    Modal.confirm({
      title: t('compile.history.restoreConfirmTitle'),
      content: t('compile.history.restoreConfirmContent', { version: snapshot.schema_version }),
      okText: t('compile.history.restore'),
      cancelText: t('common.cancel'),
      onOk: async () => {
        setHistoryRestoringId(snapshot.id);
        try {
          const res = await restoreCompiledSchemaHistorySnapshot(kbId, snapshot.id, schemaVersion);
          message.success(t('compile.history.restoreSuccess', { version: res.schema_version ?? '' }));
          setHistoryModalOpen(false);
          reloadCompiledSchema();
        } catch (e) {
          message.error(getErrorMessage(e, t('compile.history.restoreFailed')));
        } finally {
          setHistoryRestoringId(null);
        }
      },
    });
  };

  const handleImportYamlClick = () => {
    yamlFileInputRef.current?.click();
  };

  const doImport = async (dryRun: boolean) => {
    const requestedKb = kbId;
    const file = yamlImportFileRef.current;
    const schemaVersion = compiledSchema?.schema_version;
    const seq = ++yamlImportSeqRef.current;
    const isCurrent = () =>
      seq === yamlImportSeqRef.current && kbIdRef.current === requestedKb;
    if (!file || schemaVersion == null) {
      const msg = file
        ? '编译 schema 尚未加载完成，请刷新后重试'
        : t('compile.yamlImportSelectFile');
      message.error(msg);
      setYamlImportModal((prev) => (
        prev.open ? { ...prev, loading: false, error: msg } : prev
      ));
      return;
    }

    if (!dryRun) {
      if (abstractActive) {
        message.warning(t('compile.abstractTakesOver'));
        setYamlImportModal((prev) => ({ ...prev, loading: false }));
        return;
      }
      setYamlImporting(true);
    }
    try {
      const result = await importCompiledSchemaYaml(requestedKb, schemaVersion, file, dryRun);
      if (!isCurrent()) return;
      if (dryRun) {
        setYamlImportModal({ open: true, result, loading: false, error: null });
      } else {
        message.success(t('compile.yamlImportSuccess'));
        setYamlImportModal({ open: false, result: null, loading: false, error: null });
        yamlImportFileRef.current = null;
        reloadCompiledSchema();
      }
    } catch (e) {
      if (!isCurrent()) return;
      const isAbstractConflict = (e as ApiError)?.errorDetails?.reason === 'abstract_schema_active';
      const isConflict = (e as ApiError)?.status === 409 || (e as ApiError)?.bizCode === 1003 || (e as ApiError & { code?: number })?.code === 1003;
      const rawDetails = (e as ApiError)?.errorDetails || {};
      const detailItems: string[] = [
        ...(Array.isArray(rawDetails.errors) ? rawDetails.errors : []),
        ...(Array.isArray(rawDetails.issues)
          ? rawDetails.issues.map((issue: any) => `${(issue as { code?: string })?.code || '校验失败'}（${issue?.severity || 'Violation'}）`)
          : []),
      ].map(String);
      const baseMsg = isAbstractConflict
        ? (getErrorMessage(e, t('compile.abstractTakesOver')))
        : isConflict
          ? t('compile.yamlImportConflict')
          : (getErrorMessage(e, t('compile.yamlImportFailed')));
      const errMsg = detailItems.length > 0
        ? `${baseMsg}：${detailItems.slice(0, 8).join('；')}`
        : baseMsg;
      setYamlImportModal((prev) => (
        prev.open ? { ...prev, loading: false, error: errMsg } : prev
      ));
    } finally {
      if (!dryRun && isCurrent()) {
        setYamlImporting(false);
      }
    }
  };

  const handleYamlFileSelected = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;

    yamlImportFileRef.current = file;
    setYamlImportModal({ open: true, result: null, loading: true, error: null });
    await doImport(true);
    e.target.value = '';
  };

  const handleYamlImportConfirm = async () => {
    if (abstractActive) {
      message.warning(t('compile.abstractTakesOver'));
      return;
    }
    setYamlImportModal((prev) => ({ ...prev, loading: true, error: null }));
    await doImport(false);
  };

  const tabItems = [
    {
      key: 'obj',
      label: t('compile.tabObjectDef'),
      children: (
        <ObjectDefinitionPage
          key={kbId}
          kbId={kbId}
          canWrite={canWrite}
          refreshKey={defsRefreshKey}
          onChanged={handleDefinitionsChanged}
        />
      ),
    },
    {
      key: 'rel',
      label: t('compile.tabRelationDef'),
      children: (
        <RelationDefinitionPage
          key={kbId}
          kbId={kbId}
          canWrite={canWrite}
          refreshKey={defsRefreshKey}
          onChanged={handleDefinitionsChanged}
        />
      ),
    },
    {
      key: 'constraint',
      label: t('compile.tabConstraintDef'),
      children: (
        <ConstraintDefinitionPage
          key={kbId}
          kbId={kbId}
          canWrite={canWrite}
          refreshKey={defsRefreshKey}
          onChanged={handleDefinitionsChanged}
        />
      ),
    },
    {
      // 公理是 KB 级结构声明，不属于 compiled schema 行；放在编译配置的
      // 子页签里展示，与概念对齐模式无关。
      key: 'axioms',
      label: t('compile.tabAxioms'),
      children: (
        <AxiomTab
          key={kbId}
          kbId={kbId}
          canWrite={canWrite}
          refreshKey={defsRefreshKey}
          onChanged={handleDefinitionsChanged}
        />
      ),
    },
  ];

  return (
    <div className="compile-tab">
      {/* KB 级 compiled schema 生命周期：新鲜度/影响面 + 预览重编译/重置 */}
      <div className="compile-top">
        <SchemaLifecyclePanel
          kbId={kbId}
          canWrite={canWrite}
          refreshKey={lifecycleRefreshKey}
          onChanged={reloadCompiledSchema}
        />

        {/* v2 收口横幅：抽象 schema 接管后，定义层写入会被后端拦截 */}
        {abstractActive ? (
          <Alert
            className="compile-abstract-alert"
            type="warning"
            showIcon
            message={t('compile.abstractTakesOver')}
            description={t('compile.abstractTakesOverBody')}
          />
        ) : null}

        <section className="compile-settings-strip">
          <div className="compile-settings-label">
            <span className="compile-settings-label-icon"><ControlOutlined /></span>
            <span>{t('compile.extractSettings')}</span>
          </div>
          <div className="compile-settings-items">
            <ProceduralExtractSwitch kbId={kbId} canWrite={canWrite} />
            <ExtractToolSwitch kbId={kbId} canWrite={canWrite} />
          </div>
        </section>
      </div>

      <div className="compile-workspace">
        <Tabs
          activeKey={activeSubTab}
          onChange={setActiveSubTab}
          items={tabItems}
          tabBarExtraContent={{
            right: (
              <div className="compile-tab-actions">
                {activeSubTab !== 'axioms' ? (
                  <Button
                    disabled={!canWrite}
                    title={canWrite ? undefined : t('domainSpace.noManagePermission')}
                    onClick={() => setBindModalOpen(true)}
                  >
                    {t('compile.binding.button')}
                  </Button>
                ) : null}
                <Button icon={<span>&#x23F1;</span>} onClick={openHistoryModal}>
                  {t('compile.history.button')}
                </Button>
                <Button icon={<span>&#x1F4E4;</span>} loading={yamlExporting} onClick={handleExportYaml}>
                  {t('compile.exportYaml')}
                </Button>
                <Button
                  icon={<span>&#x1F4E5;</span>}
                  disabled={!canWrite}
                  title={canWrite ? undefined : t('domainSpace.noManagePermission')}
                  onClick={handleImportYamlClick}
                >
                  {t('compile.importYaml')}
                </Button>
                <input
                  ref={yamlFileInputRef}
                  type="file"
                  accept=".yaml,.yml"
                  style={{ display: 'none' }}
                  onChange={handleYamlFileSelected}
                />
              </div>
            ),
          }}
        />
      </div>

      {/* 编译步骤设置、编译设置暂时隐藏（保留代码以便后续再开） */}
      {false && (
        <>
          <CompileStepSection
            data={steps}
            loading={loadingSteps}
            onCreate={() => setStepModal({ open: true, editing: null })}
            onEdit={(s) => setStepModal({ open: true, editing: s })}
            onDelete={removeStep}
          />
          <EngineBasicSection engine={engine} loading={loadingEngine} onSave={handleSaveEngine} />
        </>
      )}

      <StepFormModal
        open={stepModal.open}
        editing={stepModal.editing}
        submitting={submitting}
        onCancel={() => setStepModal({ open: false, editing: null })}
        onSubmit={submitStep}
      />

      <TemplateBindModal
        open={bindModalOpen}
        kbId={kbId}
        currentScenarioId={compiledSchema?.template_scenario_id ?? null}
        onClose={() => setBindModalOpen(false)}
        onBound={() => reloadCompiledSchema()}
      />

      {/* YAML 导入预览/确认弹窗 */}
      <Modal
        title={t('compile.yamlImportTitle')}
        open={yamlImportModal.open}
        onCancel={cancelYamlImport}
        footer={
          <Space>
            <Button onClick={cancelYamlImport}>
              {t('compile.yamlImportCancel')}
            </Button>
            <Button
              type="primary"
              loading={yamlImportModal.loading || yamlImporting}
              disabled={
                yamlImportModal.loading ||
                !!yamlImportModal.error ||
                (!!yamlImportModal.result?.errors && yamlImportModal.result.errors.length > 0) ||
                (yamlImportModal.result?.axioms?.issues || []).some(
                  (issue) => issue.severity === 'Violation',
                )
              }
              onClick={handleYamlImportConfirm}
            >
              {t('compile.yamlImportConfirm')}
            </Button>
          </Space>
        }
      >
        {yamlImportModal.loading ? (
          <div style={{ textAlign: 'center', padding: 40 }}>
            <Spin />
            <div style={{ marginTop: 12 }}>
              <Typography.Text type="secondary">
                {yamlImportModal.result ? t('compile.yamlImportConfirm') + '...' : t('compile.importYaml') + '...'}
              </Typography.Text>
            </div>
          </div>
        ) : yamlImportModal.error ? (
          <Alert type="error" message={t('compile.yamlImportFailed')} description={yamlImportModal.error} showIcon />
        ) : yamlImportModal.result ? (
          <div>
            {yamlImportModal.result.errors && yamlImportModal.result.errors.length > 0 && (
              <Alert
                type="error"
                message={t('compile.yamlImportErrorsTitle')}
                description={
                  <ul style={{ margin: 0, paddingLeft: 20 }}>
                    {yamlImportModal.result.errors.map((err, idx) => (
                      <li key={idx}>{err}</li>
                    ))}
                  </ul>
                }
                showIcon
                style={{ marginBottom: 16 }}
              />
            )}
            {(() => {
              const summary = yamlImportModal.result.summary || {};
              const counts = {
                entities: summary.entity_types_count ?? yamlImportModal.result.counts?.entities,
                attributes: summary.attributes_count ?? yamlImportModal.result.counts?.attributes,
                relations: summary.relation_types_count ?? yamlImportModal.result.counts?.relations,
                constraints: summary.constraints_count ?? yamlImportModal.result.counts?.constraints,
              };
              const axiomIssues = yamlImportModal.result.axioms?.issues || [];
              return (
                <>
                  {axiomIssues.length > 0 && (
                    <Alert
                      type="error"
                      message="公理 / 规则校验问题"
                      description={
                        <ul style={{ margin: 0, paddingLeft: 20 }}>
                          {axiomIssues.map((issue, idx) => (
                            <li key={`${issue.code || 'issue'}-${idx}`}>
                              {issue.code || '校验失败'}（{issue.severity || 'Violation'}）
                            </li>
                          ))}
                        </ul>
                      }
                      showIcon
                      style={{ marginBottom: 16 }}
                    />
                  )}
                  <Typography.Title level={5}>{t('compile.yamlImportSummary')}</Typography.Title>
                  <div style={{ paddingLeft: 8 }}>
                    {counts.entities != null && (
                      <div>{t('compile.yamlImportCountEntities', { count: counts.entities })}</div>
                    )}
                    {counts.attributes != null && (
                      <div>{t('compile.yamlImportCountAttributes', { count: counts.attributes })}</div>
                    )}
                    {counts.relations != null && (
                      <div>{t('compile.yamlImportCountRelations', { count: counts.relations })}</div>
                    )}
                    {counts.constraints != null && (
                      <div>{t('compile.yamlImportCountConstraints', { count: counts.constraints })}</div>
                    )}
                    {summary.axioms_count != null && (
                      <div>{t('compile.yamlImportCountAxioms', { count: summary.axioms_count })}</div>
                    )}
                  </div>
                  {summary.profile && (
                    <div style={{ marginTop: 12 }}>
                      <Typography.Text strong>{t('compile.yamlImportV3Report')}</Typography.Text>
                      <div style={{ paddingLeft: 8, marginTop: 4 }}>
                        <div>
                          {t('compile.yamlImportLossless', {
                            value: yamlImportModal.result.lossless
                              ? t('compile.yamlImportLosslessYes')
                              : t('compile.yamlImportLosslessNo'),
                          })}
                        </div>
                        <div>
                          {t('compile.yamlImportExcluded', {
                            count: yamlImportModal.result.excluded_items?.length ?? 0,
                          })}
                        </div>
                        <div>
                          {t('compile.yamlImportPreservedExtensions', {
                            count: yamlImportModal.result.preserved_extensions?.length ?? 0,
                          })}
                        </div>
                        <div>
                          {t('compile.yamlImportIdentityMappings', {
                            count: yamlImportModal.result.identity_mappings?.length ?? 0,
                          })}
                        </div>
                      </div>
                      {(yamlImportModal.result.blocking_unsupported_sections?.length ?? 0) > 0 && (
                        <Alert
                          type="error"
                          showIcon
                          style={{ marginTop: 8 }}
                          message={t('compile.yamlImportBlockingSectionsTitle')}
                          description={
                            <ul style={{ margin: 0, paddingLeft: 18 }}>
                              {(yamlImportModal.result.blocking_unsupported_sections ?? []).map((item, idx) => (
                                <li key={idx}>{item}</li>
                              ))}
                            </ul>
                          }
                        />
                      )}
                      {(yamlImportModal.result.warnings?.length ?? 0) > 0 && (
                        <Alert
                          type="warning"
                          showIcon
                          style={{ marginTop: 8 }}
                          message={t('compile.yamlImportWarningsTitle')}
                          description={
                            <ul style={{ margin: 0, paddingLeft: 18 }}>
                              {(yamlImportModal.result.warnings ?? []).map((item, idx) => (
                                <li key={idx}>{item}</li>
                              ))}
                            </ul>
                          }
                        />
                      )}
                    </div>
                  )}
                </>
              );
            })()}
          </div>
        ) : null}
      </Modal>

      <Modal
        title={t('compile.history.title')}
        open={historyModalOpen}
        onCancel={() => setHistoryModalOpen(false)}
        footer={
          <Button onClick={() => setHistoryModalOpen(false)}>
            {t('common.close')}
          </Button>
        }
      >
        {historyLoading ? (
          <div style={{ textAlign: 'center', padding: 24 }}><Spin /></div>
        ) : historyItems.length === 0 ? (
          <Typography.Text type="secondary">{t('compile.history.empty')}</Typography.Text>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            {historyItems.map((item) => (
              <div
                key={item.id}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  gap: 12,
                  padding: '8px 10px',
                  border: '1px solid var(--yx-border)',
                  borderRadius: 6,
                }}
              >
                <div style={{ fontSize: 12 }}>
                  <div>
                    <strong>{t('compile.history.version', { version: item.schema_version })}</strong>
                    {' · '}{item.source}
                    {item.saved_by ? ` · ${item.saved_by}` : ''}
                  </div>
                  <div style={{ color: 'var(--yx-text-secondary)' }}>
                    {item.created_at || '-'} · {t('compile.history.counts', {
                      entities: item.entity_count,
                      relations: item.relation_count,
                      constraints: item.constraint_count,
                    })}
                  </div>
                </div>
                <Button
                  size="small"
                  disabled={!canWrite}
                  loading={historyRestoringId === item.id}
                  onClick={() => handleRestoreSnapshot(item)}
                >
                  {t('compile.history.restore')}
                </Button>
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  );
}
