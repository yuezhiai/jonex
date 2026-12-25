import { useCallback, useEffect, useState } from 'react';
import {
  getOpenApiCatalog,
  type OpenApiCatalogItem,
  type OpenApiCatalogKb,
  type OpenApiCatalogSpace,
  type OpenApiCatalogResponse,
} from '@/api/openApiCatalog';
import { listKnowledgeBases } from '@/api/spaces';
import type { ApiAccessInfo } from '@/api/mcpServices';

export interface CatalogService {
  id: string;
  name: string;
  space_id: string;
  space_name: string;
  /** 服务本体状态（active/inactive）与启用标记，开放 API 的可调用判据 */
  service_status: string;
  enabled: number;
  selectable: boolean;
  /** 服务当前关联的知识库（由权威配对 kb_pairs 派生） */
  kb_ids: string[];
  kb_pairs: OpenApiCatalogKb[];
  /** 开放 API 接入描述（端点与 auth），目录缺失时为 null */
  access: ApiAccessInfo | null;
  /** 对外公开 origin（服务级优先，缺失回落到目录级）；为 null 时展示相对路径 */
  base_url: string | null;
}

export interface CatalogKb {
  id: string;
  name: string;
}

export interface CatalogData {
  baseUrl: string | null;
  spaceName: string;
  spaces: OpenApiCatalogSpace[];
  services: CatalogService[];
  knowledgeBases: CatalogKb[];
  /** 目录缺少权威 kbs/spaces 配对时为 true，页面按错误态处理 */
  incomplete: boolean;
}

const EMPTY: CatalogData = {
  baseUrl: null,
  spaceName: '',
  spaces: [],
  services: [],
  knowledgeBases: [],
  incomplete: false,
};

const INVALID_CATALOG_MESSAGE = '开放 API 目录数据不完整，请刷新后重试';

function validateCatalogResponse(response: OpenApiCatalogResponse): void {
  if (!Array.isArray(response.spaces)) {
    throw new Error(INVALID_CATALOG_MESSAGE);
  }
  if (!Array.isArray(response.items)) {
    throw new Error(INVALID_CATALOG_MESSAGE);
  }
  response.items.forEach((item) => {
    if (!Array.isArray(item.kbs)) {
      throw new Error(INVALID_CATALOG_MESSAGE);
    }
  });
}

function toCatalogData(
  response: OpenApiCatalogResponse,
  extraKnowledgeBases: Array<{ id: string; name?: string | null }> | null = null,
): CatalogData {
  const items = response.items;
  const kbMap = new Map<string, string>();
  const services: CatalogService[] = items.map((item: OpenApiCatalogItem) => {
    const kbs = item.kbs.filter((kb) => !!kb && typeof kb.id === 'string');
    kbs.forEach((kb) => {
      if (!kbMap.has(kb.id)) kbMap.set(kb.id, kb.name || kb.id);
    });
    const serviceStatus = item.service_status ?? 'active';
    const enabled = item.enabled ?? 1;
    return {
      id: item.id,
      name: item.name,
      space_id: item.space_id,
      space_name: item.space_name ?? '',
      service_status: serviceStatus,
      enabled,
      selectable:
        typeof item.selectable === 'boolean'
          ? item.selectable
          : serviceStatus === 'active' && enabled !== 0,
      kb_ids: kbs.map((kb) => kb.id),
      kb_pairs: kbs,
      access: item.access ?? null,
      base_url: item.access?.base_url ?? response.base_url ?? null,
    };
  });
  // 目录只返回服务及其绑定知识库；补充空间知识库清单以展示「未关联知识库」分组
  (extraKnowledgeBases ?? []).forEach((kb) => {
    if (typeof kb.id !== 'string' || !kb.id) return;
    if (!kbMap.has(kb.id)) kbMap.set(kb.id, kb.name || kb.id);
  });
  return {
    baseUrl: response.base_url ?? null,
    spaceName: items.find((item) => item.space_name)?.space_name ?? '',
    spaces: response.spaces,
    services,
    knowledgeBases: Array.from(kbMap.entries()).map(([id, name]) => ({ id, name })),
    incomplete: false,
  };
}

export interface OpenApiCatalogOptions {
  /** 是否补充拉取空间知识库清单（用于未关联知识库分组；文档页等不需要） */
  includeAllKbs?: boolean;
}

/** 开放 API 创建/复核/详情/文档用的目录数据：服务、权威知识库配对与开放 API 接入信息 */
export default function useOpenApiCatalog(
  spaceId: string | null,
  locale?: string,
  options?: OpenApiCatalogOptions,
) {
  const includeAllKbs = options?.includeAllKbs ?? false;
  const [data, setData] = useState<CatalogData>(EMPTY);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [reloadToken, setReloadToken] = useState(0);
  const reload = useCallback(() => setReloadToken((token) => token + 1), []);

  useEffect(() => {
    if (!spaceId) {
      setData(EMPTY);
      setError(null);
      setLoading(false);
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    const allKbsPromise = includeAllKbs
      ? listKnowledgeBases(spaceId).catch(() => null)
      : Promise.resolve(null);
    Promise.all([getOpenApiCatalog(spaceId), allKbsPromise])
      .then(([response, allKbs]) => {
        if (cancelled) return;
        validateCatalogResponse(response);
        setData(toCatalogData(response, allKbs));
        setError(null);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setData(EMPTY);
        setError(err instanceof Error ? err.message : '加载开放 API 目录失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [spaceId, reloadToken, locale, includeAllKbs]);

  return { ...data, loading, error, reload };
}
