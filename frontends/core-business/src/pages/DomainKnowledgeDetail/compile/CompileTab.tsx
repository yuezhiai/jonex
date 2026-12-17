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
  importCompiledSchemaYaml,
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
  const yamlFileInputRef = useRef<HTMLInputElement>(null);
  const [yamlImportModal, setYamlImportModal] = useState<{
    open: boolean;
    result: YamlImportResult | null;
    loading: boolean;
    error: string | null;
  }>({ open: false, result: null, loading: false, error: null });
  const [yamlExporting, setYamlExporting] = useState(false);
  const [yamlImporting, setYamlImporting] = useState(false);

  // ── v2 收口：抽象 schema active 探针 ──────────────────
  // 该 KB 一旦有 active 且非空的抽象 schema，检索/编译链路读的就是它；本页编辑的
  // 定义层写入会被后端以 1003 拦截。顶部保留横幅说明，入口不额外隐藏（由后端兜底）。
  const [abstractActive, setAbstractActive] = useState(false);
  useEffect(() => {
    getAbstractSchema(kbId)
      .then((s) => setAbstractActive(s?.status === 'active' && (s.schema.entities?.length ?? 0) > 0))
      .catch(() => setAbstractActive(false));
  }, [kbId]);

  const loadSteps = useCallback(() => {
    setLoadingSteps(true);
    getCompileSteps(kbId)
      .then(setSteps)
      .catch((e) => message.error(e?.message || t('compile.loadStepsFailed')))
      .finally(() => setLoadingSteps(false));
  }, [kbId, t]);

  const loadEngine = useCallback(() => {
    setLoadingEngine(true);
    getEngineSetting(kbId)
      .then(setEngine)
      .catch((e) => message.error(e?.message || t('compile.loadEngineFailed')))
      .finally(() => setLoadingEngine(false));
  }, [kbId, t]);

  const loadCompiledSchema = useCallback(() => {
    setLoadingCompiledSchema(true);
    fetchCompiledSchemaForEditing(kbId)
      .then(setCompiledSchema)
      .catch((e) => message.error(e?.message || 'Failed to load compiled schema'))
      .finally(() => setLoadingCompiledSchema(false));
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

  // 定义页内增删改成功后：只刷新生命周期面板与 compiled schema 元信息，
  // 避免触发定义页二次重拉（定义页自己会刷新）。
  const handleDefinitionsChanged = useCallback(() => {
    setLifecycleRefreshKey((k) => k + 1);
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
    } catch (e: any) {
      message.error(e?.message || t('compile.saveStepFailed'));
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
    } catch (e: any) {
      message.error(e?.message || t('compile.saveEngineFailed'));
    }
  };

  // ─── YAML 导出/导入 ────────────────────────────────

  const yamlImportFileRef = useRef<File | null>(null);

  const handleExportYaml = async () => {
    setYamlExporting(true);
    try {
      const result = await exportCompiledSchemaYaml(kbId);
      const blob = new Blob([result.yaml_text], { type: 'application/x-yaml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = result.filename || `compiled-schema-${kbId}.yaml`;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (e: any) {
      message.error(e?.message || t('compile.yamlImportFailed'));
    } finally {
      setYamlExporting(false);
    }
  };

  const handleImportYamlClick = () => {
    yamlFileInputRef.current?.click();
  };

  const doImport = async (dryRun: boolean) => {
    const file = yamlImportFileRef.current;
    const schemaVersion = compiledSchema?.schema_version;
    if (!file || schemaVersion == null) {
      message.error(t('compile.yamlImportSelectFile'));
      return;
    }

    if (!dryRun) {
      if (abstractActive) {
        message.warning(t('compile.abstractTakesOver'));
        return;
      }
      setYamlImporting(true);
    }
    try {
      const result = await importCompiledSchemaYaml(kbId, schemaVersion, file, dryRun);
      if (dryRun) {
        setYamlImportModal({ open: true, result, loading: false, error: null });
      } else {
        message.success(t('compile.yamlImportSuccess'));
        setYamlImportModal({ open: false, result: null, loading: false, error: null });
        yamlImportFileRef.current = null;
        reloadCompiledSchema();
      }
    } catch (e: any) {
      const errMsg = e?.message || t('compile.yamlImportFailed');
      if (dryRun) {
        setYamlImportModal((prev) => ({ ...prev, loading: false, error: errMsg }));
      } else {
        if (errMsg.includes('409') || errMsg.includes('conflict') || errMsg.includes('已被更新')) {
          message.error(t('compile.yamlImportConflict'));
        } else {
          message.error(errMsg);
        }
      }
    } finally {
      if (!dryRun) {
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
      children: <AxiomTab kbId={kbId} canWrite={canWrite} />,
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
        onCancel={() => {
          setYamlImportModal({ open: false, result: null, loading: false, error: null });
          yamlImportFileRef.current = null;
        }}
        footer={
          <Space>
            <Button
              onClick={() => {
                setYamlImportModal({ open: false, result: null, loading: false, error: null });
                yamlImportFileRef.current = null;
              }}
            >
              {t('compile.yamlImportCancel')}
            </Button>
            <Button
              type="primary"
              loading={yamlImportModal.loading || yamlImporting}
              disabled={
                yamlImportModal.loading ||
                !!yamlImportModal.error ||
                (!!yamlImportModal.result?.errors && yamlImportModal.result.errors.length > 0)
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
            <Typography.Title level={5}>{t('compile.yamlImportSummary')}</Typography.Title>
            <div style={{ paddingLeft: 8 }}>
              {yamlImportModal.result.counts?.entities != null && (
                <div>{t('compile.yamlImportCountEntities', { count: yamlImportModal.result.counts.entities })}</div>
              )}
              {yamlImportModal.result.counts?.attributes != null && (
                <div>{t('compile.yamlImportCountAttributes', { count: yamlImportModal.result.counts.attributes })}</div>
              )}
              {yamlImportModal.result.counts?.relations != null && (
                <div>{t('compile.yamlImportCountRelations', { count: yamlImportModal.result.counts.relations })}</div>
              )}
              {yamlImportModal.result.counts?.constraints != null && (
                <div>{t('compile.yamlImportCountConstraints', { count: yamlImportModal.result.counts.constraints })}</div>
              )}
            </div>
          </div>
        ) : null}
      </Modal>
    </div>
  );
}
