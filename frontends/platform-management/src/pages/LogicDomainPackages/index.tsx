import { useCallback, useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Alert, Button, Card, Divider, Drawer, Input, Modal, Popconfirm, Select, Space, Switch, Table, Tag, Typography,
  Upload,
  message,
} from 'antd';
import {
  CopyOutlined, DiffOutlined, EditOutlined, PlusOutlined, ReloadOutlined, UploadOutlined,
} from '@ant-design/icons';
import PackageCompareDrawer from './PackageCompareDrawer';
import { PageContent, PageHeader } from '@jonex/shared-lib';
import {
  deleteLogicDomainPackage,
  getLogicDomainPackage,
  listOntologyTemplateDomains,
  setLogicReviewProfileTemplate,
  createLogicDomainPackage,
  importLogicDomainPackage,
  addLogicReviewProfileRegulation,
  deleteLogicReviewProfileRegulation,
  listLogicReviewProfileRegulations,
  listLogicReviewProfiles,
  saveLogicDomainPackageVersion,
  setLogicDomainPackageEnabled,
  type LogicDomainPackage,
  type LogicDomainPackageDetail,
} from '@/api/logicDomainPackages';

/**
 * A domain package now owns only the scope-level constant configuration.
 * Review facts come from the bound KB's ontology; the fact-extraction profile is an
 * execution-side concern (deterministic reader first, model only for gaps).
 */
/** 「导入方案 YAML」示例：scope 是领域标识、name 是显示名称（都可省 → 用弹窗里的输入补） */
const IMPORT_YAML_EXAMPLE = `# 审查方案（领域包）：只定义这个领域的判定常量；事实词表来自绑定知识库的 ontology\nscope: food_label          # 领域标识（唯一键的一部分，建了不要改）\nname: 食品标签审核         # 显示名称（可选；为空时显示 scope）\npackage_version: 1         # 方案版本（同 scope 同版本内容变了会自动升一版）\nconstants:\n  nrv:\n    values:\n      energy_kj: 8400\n      protein_g: 60\n      sodium_mg: 2000\n  tolerance:\n    ratio: 1.2
`;

export default function LogicDomainPackages() {
  const { t } = useTranslation();
  const [items, setItems] = useState<LogicDomainPackage[]>([]);
  const [loading, setLoading] = useState(false);
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');
  const [editing, setEditing] = useState<LogicDomainPackageDetail | null>(null);
  const [constantsText, setConstantsText] = useState('{}');
  // 版本对照（事实词表来自 KB ontology，这里只比 constants）
  const [compareOpen, setCompareOpen] = useState(false);
  const [compareScope, setCompareScope] = useState('');
  const [editScope, setEditScope] = useState('');
  const [editName, setEditName] = useState('');
  const [editBusy, setEditBusy] = useState(false);
  const [creating, setCreating] = useState(false);
  // 导入方案 YAML（弹窗：scope/name 可在这里补 + YAML 内容）
  const [importOpen, setImportOpen] = useState(false);
  const [importScope, setImportScope] = useState('');
  const [importName, setImportName] = useState('');
  const [importYaml, setImportYaml] = useState('');
  const [importBusy, setImportBusy] = useState(false);
  const [createScope, setCreateScope] = useState('');
  const [createName, setCreateName] = useState('');
  const [createConstants, setCreateConstants] = useState('{}');
  const [createTemplateId, setCreateTemplateId] = useState('');
  const [createBaselineDrafts, setCreateBaselineDrafts] = useState<{ name: string; folder: string; yamlText: string }[]>([]);
  const [createBaselineAdding, setCreateBaselineAdding] = useState(false);
  const [createBaselineName, setCreateBaselineName] = useState('');
  const [createBaselineFolder, setCreateBaselineFolder] = useState('');
  const [createBaselineYaml, setCreateBaselineYaml] = useState('');
  // 基线规则包是方案定义的一部分：编辑抽屉里能看/加/删
  const [baselineAdding, setBaselineAdding] = useState(false);
  const [baselineName, setBaselineName] = useState('');
  const [baselineFolder, setBaselineFolder] = useState('');
  const [baselineYaml, setBaselineYaml] = useState('');
  // 审查方案是租户级数据：默认空间没有业务租户，引擎会拒绝
  const [tenantBlocked, setTenantBlocked] = useState(false);
  // 本体模板候选（只用来关联，不复制本体内容）
  const [templates, setTemplates] = useState<{ id: string; name: string }[]>([]);

  const load = useCallback(async () => {
    setLoading(true);
    setError('');
    try {
      setItems(await listLogicReviewProfiles({ includeDisabled: true }));
      setTemplates(await listOntologyTemplateDomains().catch(() => []));
      setTenantBlocked(false);
    } catch (err) {
      const msg = err instanceof Error ? err.message : t('reviewProfile.loadFailed');
      const blocked = /默认租户|tenant/i.test(msg);
      setTenantBlocked(blocked);
      setError(blocked ? '' : msg);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const parseConfig = (constants: string) => {
    try {
      return { constants: JSON.parse(constants || '{}') as Record<string, unknown> };
    } catch (err) {
      message.error(t('reviewProfile.jsonParseFailed') + (err instanceof Error ? err.message : ''));
      return null;
    }
  };

  const addCreateBaselineDraft = () => {
    if (!createBaselineName.trim() || !createBaselineYaml.trim()) {
      message.warning(t('reviewProfile.baselineRequired'));
      return;
    }
    setCreateBaselineDrafts((prev) => [...prev, {
      name: createBaselineName.trim(),
      folder: createBaselineFolder.trim(),
      yamlText: createBaselineYaml,
    }]);
    setCreateBaselineName('');
    setCreateBaselineFolder('');
    setCreateBaselineYaml('');
    setCreateBaselineAdding(false);
  };

  const submitCreate = async () => {
    const config = parseConfig(createConstants);
    if (!config) return;
    setEditBusy(true);
    try {
      const created = await createLogicDomainPackage({
        scope: createScope.trim(),
        name: createName.trim() || undefined,
        ...config,
      });
      if (createTemplateId) {
        await setLogicReviewProfileTemplate({ profileId: created.id, templateDomainId: createTemplateId });
      }
      for (const entry of createBaselineDrafts) {
        await addLogicReviewProfileRegulation({
          profileId: created.id,
          name: entry.name,
          folder: entry.folder,
          yamlText: entry.yamlText,
        });
      }
      message.success(t('reviewProfile.msgCreated', { scope: created.scope, version: created.packageVersion }));
      setCreating(false);
      setCreateScope('');
      setCreateName('');
      setCreateConstants('{}');
      setCreateTemplateId('');
      setCreateBaselineDrafts([]);
      setCreateBaselineAdding(false);
      setCreateBaselineName('');
      setCreateBaselineFolder('');
      setCreateBaselineYaml('');
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.createFailed'));
    } finally {
      setEditBusy(false);
    }
  };

  const openEditor = async (row: LogicDomainPackage, copyAsCustom = false) => {
    setBusyId(row.id);
    try {
      const detail = await getLogicDomainPackage(row.id);
      setEditing(detail);
      setConstantsText(JSON.stringify(detail.constants ?? {}, null, 2));
      setEditScope(copyAsCustom ? `${detail.scope}_custom` : detail.scope);
      setEditName(copyAsCustom ? `${detail.name || detail.scope}（复制）` : (detail.name || detail.scope));
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.detailLoadFailed'));
    } finally {
      setBusyId('');
    }
  };

  const linkTemplate = async (templateDomainId: string) => {
    if (!editing) return;
    setEditBusy(true);
    try {
      await setLogicReviewProfileTemplate({ profileId: editing.id, templateDomainId });
      message.success(t(templateDomainId ? 'reviewProfile.msgTemplateLinked' : 'reviewProfile.msgTemplateUnlinked'));
      await reloadEditing();
      await load();
    } catch (err) {
      message.error(err instanceof Error ? err.message : t('reviewProfile.linkFailed'));
    } finally {
      setEditBusy(false);
    }
  };

  const reloadEditing = async () => {
    if (!editing) return;
    const detail = await getLogicDomainPackage(editing.id);
    setEditing(detail);
  };

  const addBaselineEntry = async () => {
    if (!editing) return;
    if (!baselineName.trim() || !baselineYaml.trim()) {
      message.warning(t('reviewProfile.baselineRequired'));
      return;
    }
    setEditBusy(true);
    try {
      await addLogicReviewProfileRegulation({
        profileId: editing.id,
        name: baselineName.trim(),
        folder: baselineFolder.trim(),
        yamlText: baselineYaml,
      });
      message.success(t('reviewProfile.msgBaselineAdded'));
      setBaselineName('');
      setBaselineFolder('');
      setBaselineYaml('');
      setBaselineAdding(false);
      await reloadEditing();
      await load();
    } catch (err) {
      message.error(err instanceof Error ? err.message : t('reviewProfile.addFailed'));
    } finally {
      setEditBusy(false);
    }
  };

  const removeBaselineEntry = async (entryId: string) => {
    setEditBusy(true);
    try {
      await deleteLogicReviewProfileRegulation(entryId);
      message.success(t('reviewProfile.msgBaselineRemoved'));
      await reloadEditing();
      await load();
    } catch (err) {
      message.error(err instanceof Error ? err.message : t('reviewProfile.deleteFailed'));
    } finally {
      setEditBusy(false);
    }
  };
  const saveVersion = async () => {
    if (!editing) return;
    const config = parseConfig(constantsText);
    if (!config) return;
    setEditBusy(true);
    try {
      const saved = await saveLogicDomainPackageVersion({
        packageId: editing.id,
        ...config,
        scope: editScope.trim() || undefined,
        name: editName.trim() || undefined,
      });
      message.success(t('reviewProfile.msgSaved', { scope: saved.scope, version: saved.packageVersion }));
      setEditing(null);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.saveFailed'));
    } finally {
      setEditBusy(false);
    }
  };

  const toggleEnabled = async (row: LogicDomainPackage, enabled: boolean) => {
    setBusyId(row.id);
    try {
      await setLogicDomainPackageEnabled(row.id, enabled);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.statusFailed'));
    } finally {
      setBusyId('');
    }
  };

  const removePackage = async (row: LogicDomainPackage) => {
    setBusyId(row.id);
    try {
      if (row.enabled) await setLogicDomainPackageEnabled(row.id, false);
      await deleteLogicDomainPackage(row.id);
      message.success(t('reviewProfile.msgDeleted', { scope: row.scope, version: row.packageVersion }));
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.deleteBlocked'));
    } finally {
      setBusyId('');
    }
  };

  const openImport = () => {
    setImportScope('');
    setImportName('');
    setImportYaml('');
    setImportOpen(true);
  };

  const submitImport = async () => {
    const text = importYaml.trim();
    if (!text) {
      message.warning(t('reviewProfile.importRequired'));
      return;
    }
    setImportBusy(true);
    try {
      const imported = await importLogicDomainPackage(text, {
        scope: importScope.trim() || undefined,
        name: importName.trim() || undefined,
      });
      message.success(
        imported.autoBumped
          ? t('reviewProfile.msgImportedBumped', { scope: imported.scope, version: imported.packageVersion })
          : t('reviewProfile.msgImported', { scope: imported.scope, version: imported.packageVersion }),
      );
      setImportOpen(false);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : t('reviewProfile.importFailed'));
    } finally {
      setImportBusy(false);
    }
  };

  return (
    <PageContent>
      <PageHeader title={t('reviewProfile.title')} subtitle={t('reviewProfile.subtitle')} />
      <Card size="small" style={{ marginBottom: 12 }}>
        <Space wrap>
          <Button type="primary" icon={<UploadOutlined />} onClick={openImport}>{t('reviewProfile.importYaml')}</Button>
          <Button icon={<PlusOutlined />} onClick={() => setCreating(true)}>{t('reviewProfile.create')}</Button>
          <Button icon={<ReloadOutlined />} loading={loading} onClick={() => void load()}>{t('reviewProfile.refresh')}</Button>
        </Space>
      </Card>
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message={t('reviewProfile.infoAlert')}
      />
      {tenantBlocked ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('reviewProfile.tenantBlocked')}
        />
      ) : null}
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}
      <Table<LogicDomainPackage>
        rowKey="id"
        size="small"
        loading={loading}
        dataSource={items}
        pagination={false}
        locale={{ emptyText: t('reviewProfile.empty') }}
        columns={[
          {
            title: t('reviewProfile.colName'), key: 'name',
            render: (_: unknown, row: LogicDomainPackage) => row.name || row.scope,
          },
          {
            title: t('reviewProfile.colScope'), key: 'scope',
            render: (_: unknown, row: LogicDomainPackage) => <Typography.Text code>{row.scope}</Typography.Text>,
          },
          { title: t('reviewProfile.colVersion'), key: 'version', width: 90, render: (_, row) => `v${row.packageVersion}` },
          {
            title: t('reviewProfile.colHash'), key: 'hash', width: 170,
            render: (_, row) => <Typography.Text code>{row.contentHash.slice(0, 12) || '-'}</Typography.Text>,
          },
          {
            title: t('reviewProfile.colEnabled'), key: 'enabled', width: 110,
            render: (_, row) => <Switch size="small" checked={row.enabled} loading={busyId === row.id}
              onChange={(checked) => void toggleEnabled(row, checked)} />,
          },
          {
            title: t('reviewProfile.colCreatedAt'), key: 'createdAt', width: 190,
            render: (_, row) => (row.createdAt ? row.createdAt.replace('T', ' ').slice(0, 19) : '-'),
          },
          {
            title: t('reviewProfile.colActions'), key: 'actions', width: 220,
            render: (_, row) => (
              <Space size={4}>
                <Button size="small" icon={<EditOutlined />} loading={busyId === row.id} onClick={() => void openEditor(row)}>{t('reviewProfile.edit')}</Button>
                <Button size="small" icon={<CopyOutlined />} onClick={() => void openEditor(row, true)}>{t('reviewProfile.copyAsCustom')}</Button>
                <Button
                  size="small"
                  icon={<DiffOutlined />}
                  onClick={() => { setCompareScope(row.scope); setCompareOpen(true); }}
                >
                  {t('reviewProfile.compare')}
                </Button>
                <Popconfirm title={t('reviewProfile.confirmDelete')} onConfirm={() => void removePackage(row)}>
                  <Button size="small" danger>{t('reviewProfile.delete')}</Button>
                </Popconfirm>
              </Space>
            ),
          },
        ]}
      />
      <PackageCompareDrawer
        open={compareOpen}
        onClose={() => setCompareOpen(false)}
        scopes={Array.from(new Set(items.map((item) => item.scope))).sort()}
        defaultScope={compareScope}
      />

      <Drawer open={creating} onClose={() => setCreating(false)} width={720} title={t('reviewProfile.create')} extra={
        <Space><Button onClick={() => setCreating(false)}>{t('reviewProfile.cancel')}</Button><Button type="primary" loading={editBusy} onClick={() => void submitCreate()}>{t('reviewProfile.createBtn')}</Button></Space>
      }>
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Alert type="info" showIcon message={t('reviewProfile.editInfo')} />
          <Typography.Text>{t('reviewProfile.nameLabel')}</Typography.Text>
          <Input placeholder={t('reviewProfile.namePlaceholder')} value={createName} onChange={(event) => setCreateName(event.target.value)} />
          <Typography.Text>{t('reviewProfile.scopeName')}</Typography.Text>
          <Input placeholder={t('reviewProfile.scopePlaceholder')} value={createScope} onChange={(event) => setCreateScope(event.target.value)} />
          <Typography.Text>{t('reviewProfile.templateLabel')}</Typography.Text>
          <Select
            style={{ width: '100%' }}
            allowClear
            loading={editBusy}
            value={createTemplateId || undefined}
            placeholder={t('reviewProfile.templatePlaceholder')}
            onChange={(value) => setCreateTemplateId((value as string) || '')}
            options={templates.map((item) => ({ value: item.id, label: item.name }))}
          />
          <Typography.Text strong>{t('reviewProfile.constantsLabel')}</Typography.Text>
          <Input.TextArea rows={8} value={createConstants} onChange={(event) => setCreateConstants(event.target.value)} />
          <Divider style={{ margin: '8px 0' }}>{t('reviewProfile.baselineDivider')}</Divider>
          {createBaselineDrafts.length ? (
            <Space direction="vertical" style={{ width: '100%' }} size={4}>
              {createBaselineDrafts.map((entry, idx) => (
                <Space key={idx} style={{ width: '100%' }} align="center">
                  <Tag>{entry.folder || t('reviewProfile.ungrouped')}</Tag>
                  <Typography.Text>{entry.name}</Typography.Text>
                  <Button size="small" danger onClick={() => setCreateBaselineDrafts((prev) => prev.filter((_, i) => i !== idx))}>{t('reviewProfile.remove')}</Button>
                </Space>
              ))}
            </Space>
          ) : (
            <Typography.Text type="secondary">{t('reviewProfile.noBaseline')}</Typography.Text>
          )}
          {createBaselineAdding ? (
            <Space direction="vertical" style={{ width: '100%' }} size={8}>
              <Input placeholder={t('reviewProfile.baselineNamePlaceholder')} value={createBaselineName} onChange={(event) => setCreateBaselineName(event.target.value)} />
              <Input placeholder={t('reviewProfile.baselineFolderPlaceholder')} value={createBaselineFolder} onChange={(event) => setCreateBaselineFolder(event.target.value)} />
              <Input.TextArea rows={8} placeholder={t('reviewProfile.baselineYamlPlaceholder')} value={createBaselineYaml} onChange={(event) => setCreateBaselineYaml(event.target.value)} />
              <Space>
                <Button type="primary" onClick={addCreateBaselineDraft}>{t('reviewProfile.addToBaseline')}</Button>
                <Button onClick={() => setCreateBaselineAdding(false)}>{t('reviewProfile.cancel')}</Button>
              </Space>
            </Space>
          ) : (
            <Button size="small" onClick={() => setCreateBaselineAdding(true)}>{t('reviewProfile.addBaseline')}</Button>
          )}
        </Space>
      </Drawer>
      <Drawer open={editing !== null} onClose={() => setEditing(null)} width={720}
        title={editing ? t('reviewProfile.editTitle', { scope: editing.scope, version: editing.packageVersion }) : ''} extra={
          <Space><Button onClick={() => setEditing(null)}>{t('reviewProfile.cancel')}</Button><Button type="primary" loading={editBusy} onClick={() => void saveVersion()}>{t('reviewProfile.saveNewVersion')}</Button></Space>
        }>
        <Space direction="vertical" style={{ width: '100%' }} size={12}>
          <Alert type="info" showIcon message={t('reviewProfile.editInfo')} />
          <Typography.Text>{t('reviewProfile.nameLabel')}</Typography.Text>
          <Input placeholder={t('reviewProfile.namePlaceholder')} value={editName} onChange={(event) => setEditName(event.target.value)} />
          <Typography.Text>{t('reviewProfile.scopeName')}</Typography.Text>
          <Input value={editScope} onChange={(event) => setEditScope(event.target.value)} />
          <Typography.Text>{t('reviewProfile.templateLabel')}</Typography.Text>
          <Select
            style={{ width: '100%' }}
            allowClear
            loading={editBusy}
            value={editing?.templateDomainId || undefined}
            placeholder={t('reviewProfile.templatePlaceholder')}
            onChange={(value) => void linkTemplate((value as string) || '')}
            options={templates.map((item) => ({ value: item.id, label: item.name }))}
          />
          <Typography.Text strong>{t('reviewProfile.constantsLabel')}</Typography.Text>
          <Input.TextArea rows={8} value={constantsText} onChange={(event) => setConstantsText(event.target.value)} />
          <Divider style={{ margin: '8px 0' }}>{t('reviewProfile.baselineDivider')}</Divider>
          {((editing?.baseline ?? []).length) ? (
            <Space direction="vertical" style={{ width: '100%' }} size={4}>
              {(editing?.baseline ?? []).map((entry) => (
                <Space key={entry.id} style={{ width: '100%' }} align="center">
                  <Tag>{entry.folder || t('reviewProfile.ungrouped')}</Tag>
                  <Typography.Text>{entry.name}</Typography.Text>
                  <Typography.Text code>{entry.rulesHash.slice(0, 8)}</Typography.Text>
                  <Popconfirm title={t('reviewProfile.confirmRemoveBaseline')} onConfirm={() => void removeBaselineEntry(entry.id)}>
                    <Button size="small" danger>{t('reviewProfile.remove')}</Button>
                  </Popconfirm>
                </Space>
              ))}
            </Space>
          ) : (
            <Typography.Text type="secondary">{t('reviewProfile.noBaseline')}</Typography.Text>
          )}
          {baselineAdding ? (
            <Space direction="vertical" style={{ width: '100%' }} size={8}>
              <Input placeholder={t('reviewProfile.baselineNamePlaceholder')} value={baselineName} onChange={(event) => setBaselineName(event.target.value)} />
              <Input placeholder={t('reviewProfile.baselineFolderPlaceholder')} value={baselineFolder} onChange={(event) => setBaselineFolder(event.target.value)} />
              <Input.TextArea rows={8} placeholder={t('reviewProfile.baselineYamlPlaceholder')} value={baselineYaml} onChange={(event) => setBaselineYaml(event.target.value)} />
              <Space>
                <Button type="primary" loading={editBusy} onClick={() => void addBaselineEntry()}>{t('reviewProfile.addToBaseline')}</Button>
                <Button onClick={() => setBaselineAdding(false)}>{t('reviewProfile.cancel')}</Button>
              </Space>
            </Space>
          ) : (
            <Button size="small" onClick={() => setBaselineAdding(true)}>{t('reviewProfile.addBaseline')}</Button>
          )}
        </Space>
      </Drawer>

      <Modal
        open={importOpen}
        onCancel={() => { if (!importBusy) setImportOpen(false); }}
        width={720}
        title={t('reviewProfile.importTitle')}
        okText={t('reviewProfile.importOk')}
        cancelText={t('reviewProfile.cancel')}
        confirmLoading={importBusy}
        onOk={() => void submitImport()}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={10}>
          <Alert type="info" showIcon message={t('reviewProfile.importHint')} />
          <Typography.Text>{t('reviewProfile.nameLabel')}</Typography.Text>
          <Input
            placeholder={t('reviewProfile.namePlaceholder')}
            value={importName}
            onChange={(event) => setImportName(event.target.value)}
          />
          <Typography.Text>{t('reviewProfile.scopeName')}</Typography.Text>
          <Input
            placeholder={t('reviewProfile.scopePlaceholder')}
            value={importScope}
            onChange={(event) => setImportScope(event.target.value)}
          />
          <Space style={{ width: '100%', justifyContent: 'space-between' }}>
            <Typography.Text>{t('reviewProfile.importYamlLabel')}</Typography.Text>
            <Space>
              <Upload
                accept=".yaml,.yml"
                showUploadList={false}
                beforeUpload={(file) => {
                  void (file as File).text().then(setImportYaml);
                  return false;
                }}
              >
                <Button size="small">{t('reviewProfile.importPickFile')}</Button>
              </Upload>
              <Button size="small" onClick={() => setImportYaml(IMPORT_YAML_EXAMPLE)}>
                {t('reviewProfile.importExample')}
              </Button>
            </Space>
          </Space>
          <Input.TextArea
            rows={12}
            style={{ fontFamily: 'monospace' }}
            placeholder={t('reviewProfile.importPlaceholder')}
            value={importYaml}
            onChange={(event) => setImportYaml(event.target.value)}
          />
        </Space>
      </Modal>
    </PageContent>
  );
}
