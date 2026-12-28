import { useCallback, useEffect, useState } from 'react';
import {
  Alert, Button, Empty, Input, Modal, Select, Space, Tabs, Tag, Tooltip, Typography, message,
} from 'antd';
import { useTranslation } from 'react-i18next';

import {
  bindLogicDomainPackage,
  getLogicDomainBinding,
  getLogicKbConstants,
  saveLogicKbConstants,
  getLogicOntologyEnrichmentConfig,
  type LogicOntologyEnrichmentConfig,
  listLogicDomainPackageVersions,
  listLogicDomainPackages,
  listLogicSourceScopes,
  type LogicDomainBinding,
  type LogicDomainPackage,
} from '@/api/logicEngine';

import LogicAssertionsTab from './LogicAssertionsTab';
import LogicOntologyEnrichmentConfigModal from './LogicOntologyEnrichmentConfigModal';
import LogicRegulationsTab from './LogicRegulationsTab';
import LogicRulesTab from './LogicRulesTab';

interface Props {
  kbId: string;
  canWrite?: boolean;
}

type Section = 'rules' | 'assertions' | 'regulations';

/** 需要 scope 的几个子页：计划与适用范围版本都是 (KB, scope) 维度的 */
const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * 规则审查的父页签：把文件 / 文件详情 / 规则 / 审查 / 断言 / 对照 / 规制收成一处。
 *
 * 跨子页签的选中态（scope、文档、要看的批次）由这一层持有 —— 文件详情里的「重新审查」
 * 要能切到审查页并选中刚入队的批次，状态放在各自子组件里就接不起来。
 *
 * 注意：文件 / 文件详情 / 规则用这里的 scope；审查页有它自己的 scope 选择器（它驱动
 * 批次创建），两者互不干扰，也不会同时出现在一个子页里。
 */
export default function LogicReviewCenterTab({ kbId, canWrite = false }: Props) {
  const { t } = useTranslation();
  const [section, setSection] = useState<Section>('rules');
  const [scope, setScope] = useState('');
  const [scopes, setScopes] = useState<string[]>([]);
  const [scopesLoading, setScopesLoading] = useState(false);
  // 领域包：领域（scope）由它推导；同领域内可换版本
  const [packages, setPackages] = useState<LogicDomainPackage[]>([]);
  const [binding, setBinding] = useState<LogicDomainBinding | null>(null);
  // 换领域时 +1：所有子页重挂，避免旧领域的规则集/批次留在屏幕上
  const [domainVersion, setDomainVersion] = useState(0);
  const [error, setError] = useState<string | null>(null);
  // 语义增强配置是 (KB, scope) 一条：入口放在这里（审查执行的主控台），
  // 不放单份材料的结果抽屉 —— 那里的动作会作用到全库所有批次。
  const [enrichment, setEnrichment] = useState<LogicOntologyEnrichmentConfig | null>(null);
  const [enrichmentOpen, setEnrichmentOpen] = useState(false);

  // 审查常量（KB 自己那份，绑定后不再跟方案版本走）：弹窗里按 JSON 编辑
  const [constantsOpen, setConstantsOpen] = useState(false);
  const [constantsText, setConstantsText] = useState('');
  const [constantsLoading, setConstantsLoading] = useState(false);
  const [constantsBusy, setConstantsBusy] = useState(false);
  const [constantsError, setConstantsError] = useState('');

  const openKbConstants = async () => {
    setConstantsOpen(true);
    setConstantsLoading(true);
    setConstantsError('');
    try {
      const data = await getLogicKbConstants(kbId);
      setConstantsText(JSON.stringify(data.constants ?? {}, null, 2));
    } catch (err) {
      setConstantsError(errorText(err));
      setConstantsText('');
    } finally {
      setConstantsLoading(false);
    }
  };

  const saveKbConstants = async () => {
    let parsed: unknown;
    try {
      parsed = JSON.parse(constantsText);
    } catch {
      setConstantsError(t('logicCenter.kbConstantsInvalidJson'));
      return;
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      setConstantsError(t('logicCenter.kbConstantsInvalidJson'));
      return;
    }
    setConstantsBusy(true);
    setConstantsError('');
    try {
      await saveLogicKbConstants(kbId, parsed as Record<string, unknown>);
      message.success(t('logicCenter.kbConstantsSaved'));
      setConstantsOpen(false);
    } catch (err) {
      setConstantsError(errorText(err));
    } finally {
      setConstantsBusy(false);
    }
  };

  const loadScopes = useCallback(async () => {
    setScopesLoading(true);
    setError(null);
    try {
      const data = await listLogicSourceScopes(kbId);
      // 候选领域 = **所有有包的 scope**（后端只回 enabled 的包）；本租户已在用的排前面。
      // 只按"已发布规制"过滤会让新建的库没有可选项（那时候一份规制都还没有）。
      const allPackages = await listLogicDomainPackages().catch(() => [] as LogicDomainPackage[]);
      const installed = Array.from(new Set(allPackages.map((item) => item.scope)));
      const recommended = new Set(data.selectableDomains);
      setScopes([
        ...installed.filter((item) => recommended.has(item)).sort(),
        ...installed.filter((item) => !recommended.has(item)).sort(),
        ...data.scopes.filter((item) => !installed.includes(item)),
      ]);
      setScope((prev) => prev || data.defaultScope || data.scopes[0] || '');
      const domain = await getLogicDomainBinding(kbId).catch(() => null);
      setBinding(domain);
      // 包版本要列**全部版本**（含已被新版取代的），否则换回旧版本没有入口
      const list = domain?.bound && domain.scope
        ? await listLogicDomainPackageVersions(domain.scope).catch(() => [] as LogicDomainPackage[])
        : await listLogicDomainPackages().catch(() => [] as LogicDomainPackage[]);
      setPackages(list);
    } catch (err) {
      setError(errorText(err));
      setScopes([]);
    } finally {
      setScopesLoading(false);
    }
    const targetScope = binding?.bound ? binding.scope : scope;
    if (targetScope) {
      try {
        setEnrichment(await getLogicOntologyEnrichmentConfig(kbId, targetScope));
      } catch {
        setEnrichment(null);
      }
    }
  }, [kbId, binding?.bound, binding?.scope, scope]);

  useEffect(() => {
    void loadScopes();
  }, [loadScopes]);

  const handleSectionChange = (next: Section) => {
    setSection(next);
  };

  const items = [
    {
      key: 'rules',
      label: t('logicCenter.section.rules'),
      children: <LogicRulesTab key={`rules-${domainVersion}`} kbId={kbId} scope={scope} canWrite={canWrite} />,
    },
    {
      key: 'assertions',
      label: t('logicCenter.section.assertions'),
      children: <LogicAssertionsTab key={`assertions-${domainVersion}`} kbId={kbId} canWrite={canWrite} />,
    },
    {
      key: 'regulations',
      label: t('logicCenter.section.regulations'),
      children: <LogicRegulationsTab key={`regulations-${domainVersion}`} kbId={kbId} canWrite={canWrite} />,
    },
  ];

  return (
    <div>
      {/* 审查领域与方案版本在**创建知识库时**选定：这里只展示，不提供修改入口。
          换领域等于换库；方案版本由平台侧发布新版本后按需切换（见平台「审查方案」页）。 */}
      <Space style={{ marginBottom: 12 }} wrap>
        <Typography.Text type="secondary">{t('logicCenter.domainLabel')}</Typography.Text>
        {binding?.bound ? (
          <>
            <Tag color="blue">{binding.name || binding.scope}</Tag>
            {binding.name && binding.name !== binding.scope ? (
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>{binding.scope}</Typography.Text>
            ) : null}
          </>
        ) : (
          <Tag color="red">{t('logicCenter.domainUnbound')}</Tag>
        )}
        {binding?.bound ? (
          <Button size="small" disabled={!canWrite} onClick={() => void openKbConstants()}>
            {t('logicCenter.kbConstants')}
          </Button>
        ) : null}
        {binding?.bound && binding.templateDomainId ? (
          <>
            <Typography.Text type="secondary">{t('logicCenter.templateLabel')}</Typography.Text>
            <Tag>{binding.templateDomainId}</Tag>
          </>
        ) : null}
        <Typography.Text type="secondary">{t('logicCenter.domainInitHint')}</Typography.Text>
      </Space>
      {binding && !binding.bound ? (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={t('logicCenter.domainMissing')}
        />
      ) : null}

      {/* 语义增强：库级(scope)配置的状态条。它和解析版本、来源准备同层级，
          决定下一轮审查怎么增强，所以放在审查主控台而不是某份材料的抽屉里 */}
      {binding?.bound ? (
        <Space style={{ marginBottom: 12, width: '100%' }} wrap>
          <Typography.Text type="secondary">{t('logicCenter.enrichmentLabel')}</Typography.Text>
          <Tag color={enrichment?.mode === 'assist' ? 'orange' : enrichment?.mode === 'shadow' ? 'blue' : 'default'}>
            {enrichment?.mode ?? 'off'}
          </Tag>
          {enrichment && enrichment.mode !== 'off' ? (
            <Typography.Text type="secondary">
              {t('logicCenter.enrichmentDetail', {
                confidence: enrichment.minConfidence,
                codes: enrichment.enabledConflictCodes.length,
              })}
            </Typography.Text>
          ) : null}
          <Tooltip title={t('logicCenter.enrichmentScopeHint')}>
            <Typography.Text type="secondary" style={{ cursor: 'help' }}>
              {t('logicCenter.enrichmentScope')}
            </Typography.Text>
          </Tooltip>
          <Button size="small" disabled={!canWrite} onClick={() => setEnrichmentOpen(true)}>
            {t('logicCenter.enrichmentConfig')}
          </Button>
        </Space>
      ) : null}

      <LogicOntologyEnrichmentConfigModal
        open={enrichmentOpen}
        onClose={() => setEnrichmentOpen(false)}
        kbId={kbId}
        scope={binding?.scope || scope}
        onSaved={(next) => setEnrichment(next)}
      />
      {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}
      {binding !== null && !binding.bound && !scope ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={t('logicCenter.domainRequired')}
        />
      ) : (
      <Tabs
        size="small"
        activeKey={section}
        onChange={(key) => handleSectionChange(key as Section)}
        items={items}
      />
      )}

      <Modal
        open={constantsOpen}
        onCancel={() => { if (!constantsBusy) setConstantsOpen(false); }}
        title={t('logicCenter.kbConstantsTitle')}
        width={720}
        onOk={() => void saveKbConstants()}
        okText={t('common.save')}
        cancelText={t('common.cancel')}
        confirmLoading={constantsBusy}
        okButtonProps={{ disabled: constantsLoading || !canWrite }}
      >
        <Space direction="vertical" size={8} style={{ width: '100%' }}>
          <Alert type="info" showIcon message={t('logicCenter.kbConstantsHint')} />
          {constantsError ? <Alert type="error" showIcon message={constantsError} /> : null}
          <Input.TextArea
            rows={18}
            style={{ fontFamily: 'monospace' }}
            value={constantsText}
            onChange={(event) => setConstantsText(event.target.value)}
            disabled={constantsLoading}
          />
        </Space>
      </Modal>
    </div>
  );
}
