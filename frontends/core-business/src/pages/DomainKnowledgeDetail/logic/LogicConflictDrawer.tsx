import { useEffect, useMemo, useState } from 'react';
import { Button, Descriptions, Drawer, Empty, Space, Spin, Tag, Typography } from 'antd';
import { useTranslation } from 'react-i18next';

import { getLogicRegulation, type LogicRuleConflict, type LogicRuleDetail } from '@/api/logicEngine';

interface Props {
  open: boolean;
  onClose: () => void;
  conflict: LogicRuleConflict | null;
  canWrite?: boolean;
  busy?: boolean;
  onSelect: (ruleId: string, regulationId: string) => void;
}

interface CandidateState {
  regulationId: string;
  regulationName: string;
  regulationStatus: string;
  rule: LogicRuleDetail | null;
}

const errorText = (err: unknown): string => (err instanceof Error ? err.message : String(err));

/**
 * 冲突裁决对比：同一规则 ID 在几份规制里的**实际定义**并排看。
 *
 * 列表里每个候选只显示 action + 谓词 + 指纹，裁决时看不到各自到底比了什么、
 * 差在哪 —— 而"选哪一份"恰恰取决于这些差异。
 */
export default function LogicConflictDrawer({
  open, onClose, conflict, canWrite, busy, onSelect,
}: Props) {
  const { t } = useTranslation();
  const [candidates, setCandidates] = useState<CandidateState[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    if (!open || !conflict) {
      setCandidates([]);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError('');
    void (async () => {
      try {
        const loaded = await Promise.all(conflict.candidates.map(async (candidate) => {
          const detail = await getLogicRegulation(candidate.regulationId);
          return {
            regulationId: candidate.regulationId,
            regulationName: candidate.regulationName,
            regulationStatus: detail.regulation.status,
            rule: (detail.rules ?? []).find((item) => item.id === conflict.ruleId) ?? null,
          };
        }));
        if (!cancelled) setCandidates(loaded);
      } catch (err) {
        if (!cancelled) setError(errorText(err));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, [open, conflict]);

  // 哪些字段在各来源之间不一致：只给"真的不同"的字段挂标记，避免满屏"不同"
  const differing = useMemo(() => {
    const values = (pick: (rule: LogicRuleDetail | null) => string) => (
      candidates.map((item) => pick(item.rule))
    );
    const allEqual = (list: string[]) => list.every((item) => item === list[0]);
    return {
      action: !allEqual(values((rule) => rule?.action ?? '')),
      missingFact: !allEqual(values((rule) => rule?.missingFact ?? '')),
      predicate: !allEqual(values((rule) => JSON.stringify(rule?.check ?? {}))),
      evidence: !allEqual(values((rule) => JSON.stringify(rule?.evidence ?? []))),
      clause: !allEqual(values((rule) => rule?.ruleSource?.quote ?? '')),
    };
  }, [candidates]);

  const mark = (differ: boolean) => (
    differ ? <Tag color="warning">{t('logicConflict.differs')}</Tag> : null
  );

  return (
    <Drawer
      open={open}
      onClose={onClose}
      width={1000}
      title={conflict ? t('logicConflict.title', { rule: conflict.ruleId, name: conflict.title }) : t('logicConflict.titleShort')}
    >
      {loading ? <Spin /> : null}
      {error ? <Typography.Text type="danger">{error}</Typography.Text> : null}
      {!loading && !candidates.length ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={t('common.noData')} />
      ) : null}

      <Space direction="vertical" size={16} style={{ width: '100%' }}>
        {candidates.map((candidate) => {
          const chosen = conflict?.selectedRegulationId === candidate.regulationId;
          const rule = candidate.rule;
          return (
            <div
              key={candidate.regulationId}
              style={{
                border: '1px solid rgba(0,0,0,0.08)',
                borderRadius: 8,
                padding: 12,
                background: chosen ? 'rgba(22,119,255,0.04)' : undefined,
              }}
            >
              <Space style={{ width: '100%', justifyContent: 'space-between', marginBottom: 8 }} wrap>
                <Space size={8} wrap>
                  <Typography.Text strong>{candidate.regulationName}</Typography.Text>
                  {candidate.regulationStatus ? <Tag>{candidate.regulationStatus}</Tag> : null}
                  <Typography.Text type="secondary" code style={{ fontSize: 12 }}>
                    {candidate.regulationId.slice(0, 10)}
                  </Typography.Text>
                </Space>
                {chosen
                  ? <Tag color="success">{t('logicRules.chosen')}</Tag>
                  : (
                    <Button
                      size="small"
                      type="primary"
                      disabled={!canWrite || busy}
                      onClick={() => { if (conflict) onSelect(conflict.ruleId, candidate.regulationId); }}
                    >
                      {t('logicRules.chooseThis')}
                    </Button>
                  )}
              </Space>

              {rule ? (
                <Descriptions bordered size="small" column={1}>
                  <Descriptions.Item label={t('logicConflict.action')}>
                    <Space size={6}>
                      <span>{t(`logicRegulation.ruleAction.${rule.action}`, { defaultValue: rule.action })}</span>
                      {mark(differing.action)}
                    </Space>
                  </Descriptions.Item>
                  <Descriptions.Item label={t('logicConflict.missingFact')}>
                    <Space size={6}>
                      <span>{t(`logicRegulation.ruleAction.${rule.missingFact}`, { defaultValue: rule.missingFact || '-' })}</span>
                      {mark(differing.missingFact)}
                    </Space>
                  </Descriptions.Item>
                  <Descriptions.Item label={t('logicConflict.check')}>
                    <Space direction="vertical" size={4} style={{ width: '100%' }}>
                      {mark(differing.predicate)}
                      <Typography.Text code style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}>
                        {JSON.stringify(rule.check)}
                      </Typography.Text>
                    </Space>
                  </Descriptions.Item>
                  <Descriptions.Item label={t('logicConflict.evidence')}>
                    <Space size={6} wrap>
                      {(rule.evidence ?? []).map((path) => <Tag key={path}>{path}</Tag>)}
                      {mark(differing.evidence)}
                    </Space>
                  </Descriptions.Item>
                  <Descriptions.Item label={t('logicConflict.clause')}>
                    <Space direction="vertical" size={4} style={{ width: '100%' }}>
                      {mark(differing.clause)}
                      {rule.ruleSource?.quote
                        ? <Typography.Text style={{ whiteSpace: 'pre-wrap' }}>{rule.ruleSource.quote}</Typography.Text>
                        : <Typography.Text type="secondary">{t('logicRegulation.sourceClauseMissing')}</Typography.Text>}
                    </Space>
                  </Descriptions.Item>
                </Descriptions>
              ) : (
                <Typography.Text type="secondary">{t('logicConflict.ruleMissing')}</Typography.Text>
              )}
            </div>
          );
        })}
      </Space>
    </Drawer>
  );
}
