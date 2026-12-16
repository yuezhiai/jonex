import { getOpenApiKeyQuota } from '@/api/openApiKeys';

/** 哪一层配额已满 */
export interface QuotaBlock {
  scope: 'tenant' | 'space';
  used: number;
  limit: number;
}

/**
 * 创建前的两级配额实时校验数据源。
 *
 * 返回 ``null`` 表示可创建；否则给出超限层级与用量，由调用方格式化提示。
 * 入口按钮与抽屉提交按钮共用同一口径，避免两处判断漂移。
 * 后端创建接口仍会兜底校验——这里只负责把失败提前、并说明卡在哪一层。
 */
export async function findQuotaBlock(spaceId: string): Promise<QuotaBlock | null> {
  const { tenant, space } = await getOpenApiKeyQuota(spaceId);
  if (tenant.limit > 0 && tenant.used >= tenant.limit) {
    return { scope: 'tenant', used: tenant.used, limit: tenant.limit };
  }
  if (space && space.limit > 0 && space.used >= space.limit) {
    return { scope: 'space', used: space.used, limit: space.limit };
  }
  return null;
}
