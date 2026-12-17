import { useEffect, useState } from 'react';
import { listOpenApiKeys } from '@/api/openApiKeys';
import type { ExistingKeyRef } from './editor/keyNameValidation';

/**
 * 预取当前空间已有 Key（含已撤销），供名称重名校验使用。
 * 列表请求失败时返回空列表，由后端创建/更新接口兜底拦截。
 */
export default function useExistingOpenApiKeys(
  spaceId: string | null,
  enabled = true,
): ExistingKeyRef[] {
  const [keys, setKeys] = useState<ExistingKeyRef[]>([]);

  useEffect(() => {
    if (!enabled || !spaceId) {
      setKeys([]);
      return;
    }
    let cancelled = false;
    listOpenApiKeys({ space_id: spaceId })
      .then((response) => {
        if (cancelled) return;
        setKeys(
          (response.items ?? []).map((item) => ({
            id: item.id,
            name: item.name,
            status: item.status,
          })),
        );
      })
      .catch(() => {
        if (!cancelled) setKeys([]);
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, spaceId]);

  return keys;
}
