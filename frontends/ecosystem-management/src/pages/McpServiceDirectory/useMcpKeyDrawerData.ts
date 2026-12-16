import { useEffect, useState } from 'react';
import { getMcpServiceDetail, listMcpServices } from '@/api/mcpServices';
import type { McpServiceItem } from '@/api/mcpServices';
import { listKnowledgeBases, listSpaces, type KnowledgeBaseBrief } from '@/api/spaces';

/** 服务列表项 + 关联知识库（详情接口补充，知识库授权选项用它收敛范围） */
export type McpServiceWithKbs = McpServiceItem & { kb_ids: string[] };

/** MCP Key 抽屉的数据源：知识库、空间名称、当前空间下的领域服务（含关联知识库） */
export default function useMcpKeyDrawerData(currentSpaceId: string | null) {
  const [services, setServices] = useState<McpServiceWithKbs[]>([]);
  const [kbList, setKbList] = useState<KnowledgeBaseBrief[]>([]);
  const [spaceNameMap, setSpaceNameMap] = useState<Record<string, string>>({});

  useEffect(() => {
    listSpaces()
      .then((items) => {
        const map: Record<string, string> = {};
        items.forEach((space) => {
          map[space.id] = space.name ?? space.id;
        });
        setSpaceNameMap(map);
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (!currentSpaceId) {
      setKbList([]);
      return;
    }
    listKnowledgeBases(currentSpaceId)
      .then(setKbList)
      .catch(() => setKbList([]));
  }, [currentSpaceId]);

  useEffect(() => {
    if (!currentSpaceId) {
      setServices([]);
      return;
    }
    let cancelled = false;
    // 列表和详情一起取回来再落到 state：否则先渲染的服务没有 kb_ids，
    // 知识库选项会短暂为空，历史的已选值也会被误判成越界
    listMcpServices({ space_id: currentSpaceId })
      .then(async (response) => {
        const items = response.items || [];
        // 详情逐个补全，单个服务失败不影响其余服务
        const details = await Promise.all(
          items.map((service) =>
            getMcpServiceDetail(service.id, currentSpaceId).catch(() => null),
          ),
        );
        if (cancelled) return;
        setServices(
          items.map((service, index) => ({
            ...service,
            kb_ids: details[index]?.kb_ids ?? [],
          })),
        );
      })
      .catch(() => {
        if (!cancelled) setServices([]);
      });
    return () => {
      cancelled = true;
    };
  }, [currentSpaceId]);

  return { services, kbList, spaceNameMap };
}
