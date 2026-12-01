import { useEffect, useState } from 'react';
import { listMcpServices } from '@/api/mcpServices';
import type { McpServiceItem } from '@/api/mcpServices';
import { listKnowledgeBases, listSpaces, type KnowledgeBaseBrief } from '@/api/spaces';

/** MCP Key 抽屉的数据源：知识库、空间名称、当前空间下的领域服务 */
export default function useMcpKeyDrawerData(currentSpaceId: string | null) {
  const [services, setServices] = useState<McpServiceItem[]>([]);
  const [kbList, setKbList] = useState<KnowledgeBaseBrief[]>([]);
  const [spaceNameMap, setSpaceNameMap] = useState<Record<string, string>>({});

  useEffect(() => {
    listKnowledgeBases()
      .then(setKbList)
      .catch(() => setKbList([]));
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
      setServices([]);
      return;
    }
    listMcpServices({ space_id: currentSpaceId })
      .then((response) => setServices(response.items || []))
      .catch(() => setServices([]));
  }, [currentSpaceId]);

  return { services, kbList, spaceNameMap };
}
