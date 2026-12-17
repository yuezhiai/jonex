import { Descriptions, Drawer, Empty, Space, Table, Tag, Tooltip, Typography } from 'antd';
import { useTranslation } from 'react-i18next';

import type { LogicRuleDetail, LogicRuleDrift } from '@/api/logicEngine';

interface Props {
  open: boolean;
  onClose: () => void;
  rule: LogicRuleDetail | null;
  /** 来源规制名 + 状态（两个列表都能带上） */
  regulationName?: string;
  regulationStatus?: string;
  /** 元数据漂移明细：只有平铺清单会算，规则文件详情里没有 */
  drift?: LogicRuleDrift | null;
}

const ACTION_COLOR: Record<string, string> = {
  reject: 'error',
  pass: 'success',
  manual_review: 'warning',
  not_applicable: 'default',
};

/**
 * 规则详情：两个规则列表（规则页平铺清单 / 规制文件的规则表）共用。
 *
 * 之前两个列表都只有一行字，看不到"这条规则到底比了什么" —— check 的 args、
 * when 条件、证据事实、样例、条款原文都在 payload 里，却没有地方展示。
 */
export default function LogicRuleDetailDrawer({
  open, onClose, rule, regulationName, regulationStatus, drift,
}: Props) {
  const { t } = useTranslation();

  const metadata = rule?.metadata;
  const assessment = metadata
    ? { source: metadata.extractionSource, confidence: metadata.extractionConfidence, version: metadata.extractorVersion }
    : null;
  const applicability = metadata?.applicability;
  const applicabilityText = !applicability || applicability.inheritRegulation
    ? t('logicRules.applicabilityInherit')
    : applicability.documentCategoryCodes.length
      ? applicability.documentCategoryCodes.join(', ')
      : t('logicRules.applicabilityGeneral');

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={860}
      title={
        rule ? (
          <Space size={8} wrap>
            <Typography.Text code>{rule.id}</Typography.Text>
            <span>{rule.title}</span>
          </Space>
        ) : t('logicRuleDetail.title')
      }
    >
      {!rule ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('common.noData')} />
      ) : (
        <Space direction="vertical" size={16} style={{ width: '100%' }}>
          <Descriptions bordered size="small" column={2}>
            <Descriptions.Item label={t('logicRuleDetail.regulation')}>
              <Space size={6} wrap>
                <span>{regulationName || '-'}</span>
                {regulationStatus ? <Tag>{regulationStatus}</Tag> : null}
              </Space>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.enabled')}>
              <Tag color={rule.enabled ? 'success' : 'default'}>
                {rule.enabled ? t('logicRules.enabled') : t('logicRules.disabled')}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.action')}>
              <Tag color={ACTION_COLOR[rule.action] ?? 'default'}>
                {t(`logicRegulation.ruleAction.${rule.action}`, { defaultValue: rule.action })}
              </Tag>
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.missingFact')}>
              {t(`logicRegulation.ruleAction.${rule.missingFact}`, { defaultValue: rule.missingFact || '-' })}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.minimumConfidence')}>
              {rule.minimumConfidence ? rule.minimumConfidence.toFixed(2) : t('logicRuleDetail.noThreshold')}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.kinds')}>
              {metadata?.ruleKinds?.length
                ? <Space size={4} wrap>{metadata.ruleKinds.map((kind) => <Tag key={kind}>{kind}</Tag>)}</Space>
                : '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.assessment')}>
              {assessment?.source
                ? (
                  <Space size={6} wrap>
                    <Tag>{assessment.source}</Tag>
                    <span>{assessment.confidence ?? '-'}</span>
                    <Typography.Text type="secondary">v{assessment.version || '-'}</Typography.Text>
                  </Space>
                )
                : '-'}
            </Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.applicability')}>{applicabilityText}</Descriptions.Item>
            <Descriptions.Item label={t('logicRuleDetail.flags')} span={2}>
              {metadata?.reviewFlags?.length
                ? <Space size={4} wrap>{metadata.reviewFlags.map((flag) => <Tag key={flag} color="orange">{flag}</Tag>)}</Space>
                : '-'}
            </Descriptions.Item>
          </Descriptions>

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.check')}</Typography.Title>
            <Typography.Text type="secondary">{t('logicRuleDetail.checkHint')}</Typography.Text>
            <pre style={{ background: '#fafafa', padding: 12, marginTop: 8, maxHeight: 260, overflow: 'auto' }}>
              {JSON.stringify({ predicate: rule.check?.predicate, args: rule.check?.args, params: rule.check?.params, checks: rule.check?.checks }, null, 2)}
            </pre>
            {rule.when?.length ? (
              <>
                <Typography.Text type="secondary">{t('logicRuleDetail.when')}</Typography.Text>
                <pre style={{ background: '#fafafa', padding: 12, marginTop: 8, maxHeight: 160, overflow: 'auto' }}>
                  {JSON.stringify(rule.when, null, 2)}
                </pre>
              </>
            ) : null}
          </div>

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.evidence')}</Typography.Title>
            {rule.evidence?.length
              ? <Space size={4} wrap>{rule.evidence.map((path) => <Tag key={path}>{path}</Tag>)}</Space>
              : <Typography.Text type="secondary">-</Typography.Text>}
          </div>

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.samples')}</Typography.Title>
            <Table
              size="small"
              rowKey={(_, index) => String(index)}
              pagination={false}
              dataSource={rule.samples ?? []}
              locale={{ emptyText: t('logicRuleDetail.noSamples') }}
              columns={[
                { title: t('logicRuleDetail.sampleIndex'), key: 'index', width: 80, render: (_: unknown, __: unknown, index: number) => index + 1 },
                { title: t('logicRuleDetail.sampleExpected'), dataIndex: 'expected', key: 'expected', width: 120 },
                {
                  title: t('logicRuleDetail.sampleBody'),
                  key: 'body',
                  render: (_: unknown, sample: Record<string, unknown>) => (
                    <Typography.Text code style={{ fontSize: 12 }}>
                      {JSON.stringify(sample)}
                    </Typography.Text>
                  ),
                },
              ]}
            />
          </div>

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.sourceClause')}</Typography.Title>
            {rule.ruleSource?.quote
              ? (
                <Space direction="vertical" size={6} style={{ width: '100%' }}>
                  <Space size={6} wrap>
                    {rule.ruleSource.locator ? <Tag>{rule.ruleSource.locator}</Tag> : null}
                    {rule.ruleSource.source === 'chunk_line'
                      ? <Tooltip title={t('logicRuleDetail.sourceFallbackHint')}><Tag color="warning">{t('logicRuleDetail.sourceFallback')}</Tag></Tooltip>
                      : <Tag color="success">{t('logicRuleDetail.sourceModel')}</Tag>}
                  </Space>
                  <Typography.Paragraph style={{ marginBottom: 0 }}>{rule.ruleSource.quote}</Typography.Paragraph>
                </Space>
              )
              : <Typography.Text type="secondary">{t('logicRegulation.sourceClauseMissing')}</Typography.Text>}
          </div>

          {drift ? (
            <div>
              <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.drift')}</Typography.Title>
              <Descriptions bordered size="small" column={1}>
                <Descriptions.Item label={t('logicRuleDetail.driftFields')}>{drift.driftFields.join(', ')}</Descriptions.Item>
                <Descriptions.Item label={t('logicRuleDetail.baselineKinds')}>{drift.baselineRuleKinds.join(', ') || '-'}</Descriptions.Item>
                <Descriptions.Item label={t('logicRuleDetail.storedKinds')}>{drift.storedRuleKinds.join(', ') || '-'}</Descriptions.Item>
                <Descriptions.Item label={t('logicRuleDetail.suppressedKinds')}>{drift.suppressedRuleKinds.join(', ') || '-'}</Descriptions.Item>
                <Descriptions.Item label={t('logicRuleDetail.addedKinds')}>{drift.addedRuleKinds.join(', ') || '-'}</Descriptions.Item>
              </Descriptions>
            </div>
          ) : null}

          <div>
            <Typography.Title level={5} style={{ marginTop: 0 }}>{t('logicRuleDetail.diagnostics')}</Typography.Title>
            <Descriptions bordered size="small" column={1}>
              <Descriptions.Item label={t('logicRuleDetail.missingFactPath')}>{rule.missingFact || '-'}</Descriptions.Item>
              <Descriptions.Item label={t('logicRuleDetail.note')}>{metadata?.note || '-'}</Descriptions.Item>
              <Descriptions.Item label={t('logicRuleDetail.kindOverrides')}>
                {metadata?.ruleKindOverrides?.length
                  ? (
                    <Space direction="vertical" size={2}>
                      {metadata.ruleKindOverrides.map((item, index) => (
                        <Typography.Text key={index} style={{ fontSize: 12 }}>
                          {item.kind} · {item.reason || '-'} {item.by ? `(${item.by})` : ''}
                        </Typography.Text>
                      ))}
                    </Space>
                  )
                  : '-'}
              </Descriptions.Item>
            </Descriptions>
          </div>
        </Space>
      )}
    </Drawer>
  );
}
