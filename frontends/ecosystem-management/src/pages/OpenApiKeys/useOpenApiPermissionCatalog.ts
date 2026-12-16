import { useCallback, useEffect, useState } from 'react';
import {
  getOpenApiPermissionCatalog,
  type OpenApiPermissionCategory,
} from '@/api/openApiPermissions';

export interface PermissionCatalogData {
  categories: OpenApiPermissionCategory[];
  total: number;
}

const EMPTY: PermissionCatalogData = { categories: [], total: 0 };

/** 接口权限目录：6 类 23 项，展示名由后端按当前语言下发 */
export default function useOpenApiPermissionCatalog(enabled = true, locale?: string) {
  const [data, setData] = useState<PermissionCatalogData>(EMPTY);
  const [loading, setLoading] = useState(enabled);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const reload = useCallback(() => setReloadToken((token) => token + 1), []);

  useEffect(() => {
    if (!enabled) {
      setLoading(false);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    getOpenApiPermissionCatalog()
      .then((response) => {
        if (cancelled) return;
        setData({ categories: response?.categories ?? [], total: response?.total ?? 0 });
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setData(EMPTY);
        setError(err instanceof Error ? err.message : '加载接口权限目录失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [enabled, reloadToken, locale]);

  return { ...data, loading, error, reload };
}
