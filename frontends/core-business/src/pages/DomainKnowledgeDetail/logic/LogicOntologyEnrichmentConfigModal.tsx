import { useCallback, useEffect, useState } from 'react';
import { Alert, Button, Collapse, Input, Modal, Select, Space, Tooltip, Typography, message } from 'antd';
import { QuestionCircleOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';

import {
  getLogicOntologyEnrichmentConfig,
  setLogicOntologyEnrichmentConfig,
  type LogicOntologyEnrichmentConfig,
} from '@/api/logicEngine';

interface Props {
  open: boolean;
  onClose: () => void;
  kbId: string;
  /** 配置是 (KB, scope) 维度的一条记录：一个审查库只有一条 */
  scope: string;
  onSaved?: (config: LogicOntologyEnrichmentConfig) => void;
}

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

interface FieldLabelProps {
  text: string;
  help: string;
  secondary?: boolean;
}

/** 字段标题 + 问号说明：详细口径放 tooltip，弹窗正文保持一行一字段 */
function FieldLabel({ text, help, secondary }: FieldLabelProps) {
  return (
    <Space size={4}>
      <Typography.Text type={secondary ? 'secondary' : undefined}>{text}</Typography.Text>
      <Tooltip title={<span style={{ display: 'block', maxWidth: 420 }}>{help}</span>}>
        <QuestionCircleOutlined style={{ color: 'var(--yx-text-muted)', cursor: 'help' }} />
      </Tooltip>
    </Space>
  );
}

/**
 * OWL 语义增强配置（知识库 × 审查领域级）。
 *
 * 从材料结果抽屉里搬出来的：配置一条就作用于该库该领域的**全部批次与材料**，
 * 埋在单份材料的抽屉里会让人误以为是给那份材料配的。
 */
export default function LogicOntologyEnrichmentConfigModal({
  open, onClose, kbId, scope, onSaved,
}: Props) {
  const { t } = useTranslation();
  const [config, setConfig] = useState<LogicOntologyEnrichmentConfig | null>(null);
  const [mappingsText, setMappingsText] = useState('{}');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!scope) return;
    setError('');
    try {
      const next = await getLogicOntologyEnrichmentConfig(kbId, scope);
      setConfig(next);
      setMappingsText(JSON.stringify(next.mappings ?? {}, null, 2));
    } catch (err) {
      setError(errorText(err));
    }
  }, [kbId, scope]);

  useEffect(() => {
    if (open) void load();
  }, [open, load]);

  const handleSave = async () => {
    if (!config) return;
    let mappings: Record<string, unknown>;
    try {
      mappings = JSON.parse(mappingsText) as Record<string, unknown>;
    } catch {
      message.error(t('logicFileDetail.ontologyMappingInvalid'));
      return;
    }
    setBusy(true);
    try {
      const saved = await setLogicOntologyEnrichmentConfig(kbId, scope, { ...config, mappings });
      setConfig(saved);
      setMappingsText(JSON.stringify(saved.mappings ?? {}, null, 2));
      message.success(t('logicFileDetail.ontologyConfigSaved'));
      onSaved?.(saved);
      onClose();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Modal
      open={open}
      title={t('logicFileDetail.ontologyConfigTitle')}
      onCancel={onClose}
      onOk={() => void handleSave()}
      okButtonProps={{ loading: busy }}
      okText={t('logicFileDetail.ontologyConfigSave')}
      width={720}
    >
      <Space direction="vertical" style={{ width: '100%' }} size={10}>
        <Alert type="info" showIcon message={t('logicFileDetail.ontologyConfigSummary')} />
        {error ? <Alert type="error" showIcon message={error} /> : null}
        <FieldLabel text={t('logicFileDetail.ontologyMode')} help={t('logicFileDetail.ontologyModeHelp')} />
        <Select
          value={config?.mode ?? 'off'}
          onChange={(mode) => setConfig((current) => current ? {
            ...current,
            mode: mode as LogicOntologyEnrichmentConfig['mode'],
          } : current)}
          options={[
            { value: 'off', label: 'off' },
            { value: 'shadow', label: 'shadow' },
            { value: 'assist', label: 'assist' },
          ]}
        />
        <FieldLabel
          text={t('logicFileDetail.ontologyMinConfidence')}
          help={t('logicFileDetail.ontologyMinConfidenceHelp')}
          secondary
        />
        <Input
          type="number"
          min="0"
          max="1"
          step="0.05"
          value={config?.minConfidence ?? 0.8}
          onChange={(event) => setConfig((current) => current ? {
            ...current,
            minConfidence: Number(event.target.value),
          } : current)}
        />
        <FieldLabel
          text={t('logicFileDetail.ontologyConflictCodes')}
          help={t('logicFileDetail.ontologyConflictCodesHelp')}
          secondary
        />
        <Input
          value={(config?.enabledConflictCodes ?? []).join(', ')}
          onChange={(event) => setConfig((current) => current ? {
            ...current,
            enabledConflictCodes: event.target.value.split(',').map((item) => item.trim()).filter(Boolean),
          } : current)}
          placeholder="ontology_disjoint_type"
        />
        <FieldLabel
          text={t('logicFileDetail.ontologyMappings')}
          help={t('logicFileDetail.ontologyMappingsHelp')}
          secondary
        />
        <Input.TextArea
          value={mappingsText}
          onChange={(event) => setMappingsText(event.target.value)}
          autoSize={{ minRows: 8, maxRows: 16 }}
        />
        <Collapse
          ghost
          size="small"
          items={[{
            key: 'help',
            label: t('logicFileDetail.ontologyConfigHelpTitle'),
            children: (
              <Space direction="vertical" size={6} style={{ width: '100%' }}>
                <Typography.Text type="secondary">{t('logicFileDetail.ontologyConfigHelpMode')}</Typography.Text>
                <Typography.Text type="secondary">{t('logicFileDetail.ontologyConfigHelpConfidence')}</Typography.Text>
                <Typography.Text type="secondary">{t('logicFileDetail.ontologyConfigHelpCodes')}</Typography.Text>
                <Typography.Text type="secondary">{t('logicFileDetail.ontologyConfigHelpMappings')}</Typography.Text>
              </Space>
            ),
          }]}
        />
      </Space>
    </Modal>
  );
}
