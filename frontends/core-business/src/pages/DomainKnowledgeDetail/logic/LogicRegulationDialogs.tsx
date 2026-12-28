import { useTranslation } from 'react-i18next';
import {
  Alert, Button, Descriptions, Drawer, Empty, Input, Modal, Select, Space, Spin, Steps, Table, Tag, Typography, Upload,
} from 'antd';
import { FileAddOutlined, RobotOutlined } from '@ant-design/icons';
import type { LogicExtractionResult, LogicFlatRule, LogicPreviewJob, LogicRegulationPreview } from '@/api/logicEngine';

/** 「导入规则集」弹窗的示例模板（rules.yaml）：与当前库 ontology 事实路径对齐 */
const IMPORT_RULE_EXAMPLE = `rule_set:\n  id: demo-rules-v1\n  version: 1\n  status: draft\nrules:\n  - id: R-001\n    title: 组织法定名称应标示\n    action: reject\n    missing_fact: manual_review\n    check:\n      predicate: exists\n      args:\n        - fact: entity.Organization.legal_name\n    evidence:\n      - entity.Organization.legal_name\n    samples:\n      - expected: pass
`;

export function RulesDrawer({
  open, onClose, rules, loading, ruleAction, onRuleActionChange, onRefresh,
}: {
  open: boolean;
  onClose: () => void;
  rules: LogicFlatRule[];
  loading: boolean;
  ruleAction: string;
  onRuleActionChange: (value: string) => void;
  onRefresh: () => void;
}) {
  const { t } = useTranslation();
  return (
      <Drawer
        open={open}
        onClose={onClose}
        title={t('logicRegulation.rulesTitle', { count: rules.length })}
        width={960}
      >
        <Space style={{ marginBottom: 12 }} wrap>
          <Select
            style={{ width: 180 }}
            allowClear
            placeholder={t('logicRegulation.filterAction')}
            value={ruleAction || undefined}
            onChange={(value) => {
              const next = (value as string) || "";
              onRuleActionChange(next);
            }}
            options={["pass", "reject", "manual_review", "not_applicable"].map((value) => ({ value, label: value }))}
          />
          <Button loading={loading} onClick={onRefresh}>
            {t('logicRegulation.refresh')}
          </Button>
        </Space>
        <Table<LogicFlatRule>
          size="small"
          rowKey={(row) => row.regulationId + ":" + row.ruleId}
          loading={loading}
          dataSource={rules}
          pagination={{ pageSize: 20, showSizeChanger: false }}
          locale={{ emptyText: t('logicRegulation.noRules') }}
          columns={[
            { title: t('logicRegulation.column.ruleId'), dataIndex: 'ruleId', key: 'ruleId', width: 130 },
            { title: t('logicRegulation.column.title'), dataIndex: 'title', key: 'title' },
            {
              title: t('logicRegulation.column.action'),
              dataIndex: 'action',
              key: 'action',
              width: 130,
              render: (value: string) => (
                <Tag color={value === 'reject' ? 'error' : value === 'pass' ? 'success' : 'warning'}>
                  {t(`logicRegulation.ruleAction.${value}`, { defaultValue: value })}
                </Tag>
              ),
            },
            { title: t('logicRegulation.column.predicate'), dataIndex: 'predicate', key: 'predicate', width: 110 },
            {
              title: t('logicRegulation.column.ruleKinds'),
              key: 'ruleKinds',
              width: 150,
              render: (_: unknown, row: LogicFlatRule) =>
                row.metadata?.ruleKinds?.length ? (
                  <Space size={4} wrap>
                    {row.metadata.ruleKinds.map((kind) => (
                      <Tag key={kind}>{kind}</Tag>
                    ))}
                  </Space>
                ) : (
                  '-'
                ),
            },
            {
              title: t('logicRegulation.column.extractionQuality'),
              key: 'extractionQuality',
              width: 150,
              render: (_: unknown, row: LogicFlatRule) => {
                const meta = row.metadata;
                if (!meta || (meta.extractionConfidence === null && !meta.reviewFlags.length)) return '-';
                return (
                  <Space size={4} wrap>
                    {meta.extractionConfidence !== null ? (
                      <Typography.Text>{meta.extractionConfidence.toFixed(2)}</Typography.Text>
                    ) : null}
                    {meta.reviewFlags.map((flag) => (
                      <Tag key={flag} color="warning">{flag}</Tag>
                    ))}
                  </Space>
                );
              },
            },
            { title: t('logicRegulation.column.regulation'), dataIndex: 'regulationName', key: 'regulationName', width: 180 },
            {
              title: t('logicRegulation.column.published'),
              dataIndex: 'published',
              key: 'published',
              width: 100,
              render: (value: boolean) => (value ? <Tag color="green">published</Tag> : <Tag>draft</Tag>),
            },
            {
              title: t('logicRegulation.column.samples'),
              dataIndex: 'samples',
              key: 'samples',
              width: 90,
            },
          ]}
        />
      </Drawer>

  );
}

export function ImportRegulationModal({
  open, loading, name, scope, yaml, onNameChange, onScopeChange, onYamlChange, onCancel, onOk,
}: {
  open: boolean;
  loading: boolean;
  name: string;
  scope: string;
  yaml: string;
  onNameChange: (value: string) => void;
  onScopeChange: (value: string) => void;
  onYamlChange: (value: string) => void;
  onCancel: () => void;
  onOk: () => void;
}) {
  const { t } = useTranslation();
  return (
      <Modal
        open={open}
        title={t('logicRegulation.importTitle')}
        onCancel={onCancel}
        onOk={onOk}
        confirmLoading={loading}
        okText={t('logicRegulation.importOk')}
        width={720}
      >
        <Space direction="vertical" style={{ width: '100%' }} size={8}>
          <Alert type="info" showIcon message={t('logicRegulation.importHint')} />
          <Input
            placeholder={t('logicRegulation.namePlaceholder')}
            value={name}
            onChange={(event) => onNameChange(event.target.value)}
          />
          <Input
            placeholder={t('logicRegulation.scopePlaceholder')}
            value={scope}
            onChange={(event) => onScopeChange(event.target.value)}
          />
          <Space style={{ width: '100%', justifyContent: 'space-between' }}>
            <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {t('logicRegulation.importYamlLabel')}
            </Typography.Text>
            <Button size="small" onClick={() => onYamlChange(IMPORT_RULE_EXAMPLE)}>
              {t('logicRegulation.importExample')}
            </Button>
          </Space>
          <Input.TextArea
            rows={16}
            style={{ fontFamily: 'monospace' }}
            placeholder={t('logicRegulation.yamlPlaceholder')}
            value={yaml}
            onChange={(event) => onYamlChange(event.target.value)}
          />
        </Space>
      </Modal>

  );
}

export function RegulationWizardModal({
  open, step, busy, preview, job, onClose, onPick, onRetry, onConfirm, onBackReset, onBackToStep0,
}: {
  open: boolean;
  step: number;
  busy: boolean;
  preview: LogicRegulationPreview | null;
  job: LogicPreviewJob | null;
  onClose: () => void;
  onPick: (file: File) => void;
  onRetry: () => void;
  onConfirm: () => void;
  onBackReset: () => void;
  onBackToStep0: () => void;
}) {
  const { t } = useTranslation();
  return (
      <Modal
        open={open}
        onCancel={onClose}
        title={t('logicRegulation.wizardTitle')}
        width={720}
        footer={
          <Space>
            <Button onClick={onClose}>{t('common.cancel')}</Button>
            {step === 0 ? null : (
              <Button onClick={onBackReset}>
                {t('logicRegulation.wizardBack')}
              </Button>
            )}
            <Button
              type="primary"
              loading={busy}
              disabled={step === 0 || !preview}
              onClick={onConfirm}
            >
              {t('logicRegulation.wizardConfirm')}
            </Button>
          </Space>
        }
      >
        <Steps
          size="small"
          current={step}
          style={{ marginBottom: 16 }}
          items={[
            { title: t('logicRegulation.wizardStepFile') },
            { title: t('logicRegulation.wizardStepPreview') },
            { title: t('logicRegulation.wizardStepSave') },
          ]}
        />

        {step === 0 ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Alert type="info" showIcon message={t('logicRegulation.wizardHint')} />
            <Upload
              accept=".pdf,.doc,.docx,.txt,.md,.html,.htm"
              showUploadList={false}
              beforeUpload={(file) => {
                onPick(file as unknown as File);
                return false;
              }}
            >
              <Button icon={<FileAddOutlined />} loading={busy}>
                {t('logicRegulation.wizardPick')}
              </Button>
            </Upload>
          </Space>
        ) : null}

        {step === 1 ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Alert
              type={job?.status === 'failed' ? 'error' : 'info'}
              showIcon
              message={
                job?.status === 'failed'
                  ? t('logicRegulation.wizardFailed')
                  : job?.stage === 'extracting'
                    ? t('logicRegulation.wizardExtracting')
                    : t('logicRegulation.wizardParsing')
              }
              description={
                job?.status === 'failed'
                  ? job?.error
                  : t('logicRegulation.wizardStageHint')
              }
            />
            {job?.status === 'failed' ? (
              <Space>
                <Button type="primary" loading={busy} onClick={onRetry}>
                  {t('logicRegulation.wizardRetry')}
                </Button>
                <Button onClick={onBackToStep0}>{t('logicRegulation.wizardBack')}</Button>
              </Space>
            ) : (
              <Spin />
            )}
          </Space>
        ) : null}

        {step === 2 && preview ? (
          <Space direction="vertical" style={{ width: '100%' }} size={12}>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label={t('logicRegulation.column.file')}>
                {preview.fileName}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentSize')}>
                {Math.max(1, Math.round(preview.fileSize / 1024))} KB
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.column.ruleCount')}>
                {preview.ruleCount}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.column.quality')}>
                Q{preview.qualityScore}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.contentHash')} span={2}>
                <Typography.Text code>{(preview.contentHash || '').slice(0, 16)}</Typography.Text>
              </Descriptions.Item>
            </Descriptions>
            {preview.issues.length ? (
              <Alert
                type="warning"
                showIcon
                message={t('logicRegulation.wizardIssues', { count: preview.issues.length })}
                description={
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {preview.issues.slice(0, 6).map((issue, index) => (
                      <li key={index}>
                        <Typography.Text code>{issue.code}</Typography.Text> {issue.message}
                      </li>
                    ))}
                  </ul>
                }
              />
            ) : null}
          </Space>
        ) : null}
      </Modal>

  );
}

export function ExtractRegulationDrawer({
  open, onClose, scope, text, uploading, extracting, result, onScopeChange, onTextChange, onUpload, onExtract,
}: {
  open: boolean;
  onClose: () => void;
  scope: string;
  text: string;
  uploading: boolean;
  extracting: boolean;
  result: LogicExtractionResult | null;
  onScopeChange: (value: string) => void;
  onTextChange: (value: string) => void;
  onUpload: (file: File) => void;
  onExtract: () => void;
}) {
  const { t } = useTranslation();
  const extractStats = result?.stats ?? {};
  return (
    <Drawer
      open={open}
      onClose={onClose}
      title={t('logicRegulation.extractTitle')}
      width={720}
    >
      <Space direction="vertical" style={{ width: '100%' }} size={12}>
        <Alert type="info" showIcon message={t('logicRegulation.extractHint')} />
        <Input
          placeholder={t('logicRegulation.scopePlaceholder')}
          value={scope}
          onChange={(event) => onScopeChange(event.target.value)}
        />
        <Input.TextArea
          rows={12}
          placeholder={t('logicRegulation.extractTextPlaceholder')}
          value={text}
          onChange={(event) => onTextChange(event.target.value)}
        />
        <Space wrap>
          <Upload
            accept=".pdf,.doc,.docx,.txt,.md,.html,.htm"
            showUploadList={false}
            beforeUpload={(file) => {
              onUpload(file as unknown as File);
              return false;
            }}
          >
            <Button icon={<FileAddOutlined />} loading={uploading}>
              {t('logicRegulation.uploadFile')}
            </Button>
          </Upload>
          <Button type="primary" icon={<RobotOutlined />} loading={extracting} onClick={onExtract}>
            {t('logicRegulation.extractRun')}
          </Button>
        </Space>
        {result ? (
          <>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label={t('logicRegulation.statRules')}>
                {String(extractStats.rules ?? 0)}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.statChunks')}>
                {String(extractStats.chunks ?? 0)}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.statInvalid')}>
                {String(extractStats.invalid ?? 0)}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.statUnsupported')}>
                {String(extractStats.unsupported ?? 0)}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.statGate')}>
                {String(extractStats.gate_issues ?? 0)}
              </Descriptions.Item>
              <Descriptions.Item label={t('logicRegulation.statHash')}>
                <Typography.Text code>{result.rulesetHash.slice(0, 8) || '-'}</Typography.Text>
              </Descriptions.Item>
            </Descriptions>
            {result.issues.length ? (
              <Alert
                type="warning"
                showIcon
                message={t('logicRegulation.issuesTitle', { count: result.issues.length })}
                description={
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {result.issues.slice(0, 8).map((issue, index) => (
                      <li key={index}>
                        <Typography.Text code>{issue.code}</Typography.Text> {issue.message}
                      </li>
                    ))}
                  </ul>
                }
              />
            ) : null}
            {result.gateIssues.length ? (
              <Alert
                type="warning"
                showIcon
                message={t('logicRegulation.gateTitle', { count: result.gateIssues.length })}
                description={
                  <ul style={{ margin: 0, paddingLeft: 18 }}>
                    {result.gateIssues.slice(0, 8).map((issue, index) => (
                      <li key={index}>
                        <Typography.Text code>{issue.code}</Typography.Text> {issue.ruleId} {issue.message}
                      </li>
                    ))}
                  </ul>
                }
              />
            ) : null}
          </>
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('logicRegulation.extractEmpty')} />
        )}
      </Space>
    </Drawer>
  );
}
