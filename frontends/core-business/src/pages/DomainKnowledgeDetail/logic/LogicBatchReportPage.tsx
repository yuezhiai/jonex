import { useEffect, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Empty } from 'antd';
import { PageContent, PageHeader } from '@jonex/shared-lib';

import { getDomainKnowledgeDetail } from '@/api/domainKnowledge';
import { listLogicBatches, type LogicBatch } from '@/api/logicEngine';

import LogicReviewTab from './LogicReviewTab';

/**
 * 批次审核报告页（独立路由）：
 * `domain-knowledge/:id/logic/batch-report?batch=<batchId>`
 *
 * URL 可分享 / 刷新可恢复；从「查看结果」进材料结果时带上 fromBatch，返回就回这里。
 */
export default function LogicBatchReportPage() {
  const { t } = useTranslation();
  const { id: kbId = '' } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const batchId = searchParams.get('batch') || '';

  const [batch, setBatch] = useState<LogicBatch | null>(null);
  const [canWrite, setCanWrite] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const detail = await getDomainKnowledgeDetail(kbId).catch(() => null);
        if (alive && detail) setCanWrite(detail.can_write === true);
        const list = await listLogicBatches(kbId);
        if (!alive) return;
        setBatch(list.find((item) => item.id === batchId) ?? null);
      } catch (err) {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      }
    })();
    return () => { alive = false; };
  }, [kbId, batchId]);

  const backToMaterials = () => navigate(`/domain-knowledge/${kbId}`);

  return (
    <>
      <PageHeader
        backTo={backToMaterials}
        title={t('logicReview.batchReportPageTitle', {
          name: batch?.name || batchId.slice(0, 8) || '—',
        })}
      />
      <PageContent showCard={false}>
        {!batchId ? (
          <Empty description={t('logicReview.batchMissing')} />
        ) : error ? (
          <Alert type="error" showIcon message={error} />
        ) : (
          <LogicReviewTab
            kbId={kbId}
            canWrite={canWrite}
            fixedBatchId={batchId}
            onOpenDocument={(documentId) => navigate(
              `/domain-knowledge/${kbId}/logic/material-result?material=${encodeURIComponent(documentId)}&batch=${encodeURIComponent(batchId)}&fromBatch=${encodeURIComponent(batchId)}`,
            )}
          />
        )}
      </PageContent>
    </>
  );
}
