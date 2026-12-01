import { useEffect, useState } from 'react';
import { getMcpServiceDetail, listMcpServices } from '@/api/mcpServices';
import { listKnowledgeBases, listSpaces, type KnowledgeBaseBrief, type SpaceItem } from '@/api/spaces';

export interface CatalogService {
  id: string;
  name: string;
  space_id: string;
  /** MCP 发布态（published/unpublished/stopped）：仅 MCP Key 需要，开放 API 授权不看它 */
  is_published: boolean;
  status: string;
  /** 服务本体状态（active/inactive）与启用标记，开放 API 的可调用判据 */
  service_status: string;
  enabled: number;
  selectable: boolean;
  /** 服务当前关联的知识库；来自服务详情 */
  kb_ids: string[];
}

export interface CatalogData {
  spaces: SpaceItem[];
  services: CatalogService[];
  knowledgeBases: KnowledgeBaseBrief[];
}

const EMPTY: CatalogData = { spaces: [], services: [], knowledgeBases: [] };

/** 开放 API 创建/复核用的目录数据：空间 → 服务 → 服务关联知识库 */
export default function useOpenApiCatalog(spaceId: string | null) {
  const [data, setData] = useState<CatalogData>(EMPTY);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    listSpaces()
      .then((spaces) => {
        if (!cancelled) setData((prev) => ({ ...prev, spaces }));
      })
      .catch(() => {
        if (!cancelled) setData((prev) => ({ ...prev, spaces: [] }));
      });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!spaceId) {
      setData((prev) => ({ ...prev, services: [], knowledgeBases: [] }));
      return undefined;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    Promise.all([listMcpServices({ space_id: spaceId }), listKnowledgeBases(spaceId)])
      .then(async ([serviceResponse, kbs]) => {
        const items = serviceResponse.items || [];
        const details = await Promise.all(
          items.map((service) =>
            getMcpServiceDetail(service.id).catch(() => null),
          ),
        );
        if (cancelled) return;
        const services: CatalogService[] = items.map((service, index) => {
          // 开放 API 的可调用判据与服务检索同源：服务本体 status='active' 且 enabled≠0。
          // MCP 发布态（is_published / stopped）不是开放 API 的开关 —— 否则 REST 使用方
          // 会被迫先去「MCP 接入」配 Tool 并发布，运行时却根本不看发布记录。
          const serviceStatus = service.service_status ?? 'active';
          const enabled = service.enabled ?? 1;
          return {
            id: service.id,
            name: service.name,
            space_id: service.space_id,
            is_published: service.is_published,
            status: service.status,
            service_status: serviceStatus,
            enabled,
            selectable: serviceStatus === 'active' && enabled !== 0,
            kb_ids: details[index]?.kb_ids ?? [],
          };
        });
        setData((prev) => ({ ...prev, services, knowledgeBases: kbs }));
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setData((prev) => ({ ...prev, services: [], knowledgeBases: [] }));
        setError(err instanceof Error ? err.message : '加载领域服务失败');
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [spaceId]);

  return { ...data, loading, error };
}
