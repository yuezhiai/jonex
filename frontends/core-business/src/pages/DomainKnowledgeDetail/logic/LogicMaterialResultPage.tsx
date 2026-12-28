import { useEffect, useState } from 'react';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { Alert, Empty } from 'antd';
import { PageContent, PageHeader } from '@jonex/shared-lib';

import { getDomainKnowledgeDetail } from '@/api/domainKnowledge';
import { getLogicDomainBinding, listLogicBatches, type LogicBatch } from '@/api/logicEngine';

import LogicFileDetailTab from './LogicFileDetailTab';

/**
 * 单份材料审核结果页（独立路由）：
 * `domain-knowledge/:id/logic/material-result?material=<docId>&batch=<batchId>[&fromBatch=<batchId>]`
 *
 * fromBatch 存在时，返回按钮回到批次审核报告；否则回知识库文档页（审核管理）。
 */
export default function LogicMaterialResultPage() {
  const { t } = useTranslation();
  const { id: kbId = '' } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const documentId = searchParams.get('material') || '';
  const batchParam = searchParams.get('batch') || '';
  const fromBatch = searchParams.get('fromBatch') || '';

  const [scope, setScope] = useState('');
  const [batchId, setBatchId] = useState(batchParam);
  const [canWrite, setCanWrite] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ready, setReady] = useState(false);

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const detail = await getDomainKnowledgeDetail(kbId).catch(() => null);
        if (alive && detail) setCanWrite(detail.can_write === true);
        let scopeValue = '';
        const batches = await listLogicBatches(kbId).catch(() => [] as LogicBatch[]);
        const batch = batchParam ? batches.find((item) => item.id === batchParam) : undefined;
        if (batch) {
          scopeValue = batch.scope || '';
          if (alive && !batchId) setBatchId(batch.id);
        }
        if (!scopeValue) {
          const binding = await getLogicDomainBinding(kbId).catch(() => null);
          scopeValue = binding?.scope || '';
        }
        if (alive) setScope(scopeValue);
      } catch (err) {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      } finally {
        if (alive) setReady(true);
      }
    })();
    return () => { alive = false; };
  }, [kbId, batchParam, batchId]);

  const goBack = () => {
    if (fromBatch) {
      navigate(`/domain-knowledge/${kbId}/logic/batch-report?batch=${encodeURIComponent(fromBatch)}`);
    } else {
      navigate(`/domain-knowledge/${kbId}`);
    }
  };

  return (
    <>
      <PageHeader backTo={goBack} title={t('logicReview.materialResultPageTitle')} />
      <PageContent showCard={false}>
        {!documentId ? (
          <Empty description={t('logicFileDetail.pickDocument')} />
        ) : error ? (
          <Alert type="error" showIcon message={error} />
        ) : ready && scope ? (
          <LogicFileDetailTab
            kbId={kbId}
            scope={scope}
            documentId={documentId}
            canWrite={canWrite}
            batchId={batchId || undefined}
          />
        ) : ready ? (
          <Empty description={t('logicCenter.domainRequired')} />
        ) : null}
      </PageContent>
    </>
  );
}
