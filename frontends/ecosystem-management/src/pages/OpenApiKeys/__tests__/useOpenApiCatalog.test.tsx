import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getOpenApiCatalog } from '@/api/openApiCatalog';
import { listKnowledgeBases } from '@/api/spaces';
import useOpenApiCatalog from '../useOpenApiCatalog';

vi.mock('@/api/openApiCatalog', () => ({
  getOpenApiCatalog: vi.fn(),
}));

vi.mock('@/api/spaces', () => ({
  listKnowledgeBases: vi.fn(),
}));

const mockedGet = vi.mocked(getOpenApiCatalog);
const mockedListKnowledgeBases = vi.mocked(listKnowledgeBases);

const baseItem = {
  id: 'svc_1',
  name: '检索服务',
  space_id: 'space_1',
  space_name: '研发空间',
  enabled: 1,
  service_status: 'active',
  selectable: true,
  kbs: [],
};

const spaces = [{ id: 'space_1', name: '研发空间' }];

const baseAccess = {
  endpoint: '/open/v1/services/svc_1/search',
  method: 'POST',
  auth: 'bearer',
};

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

beforeEach(() => {
  mockedGet.mockReset();
  mockedListKnowledgeBases.mockReset();
  mockedListKnowledgeBases.mockResolvedValue([]);
});

describe('useOpenApiCatalog', () => {
  it('使用权威 kbs 配对并合并去重知识库，同时暴露可授权空间', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: 'https://api.example.com',
      spaces,
      total: 2,
      items: [
        {
          ...baseItem,
          kbs: [{ id: 'kb_1', name: '制度库' }],
          access: { base_url: null } as never,
        },
        {
          ...baseItem,
          id: 'svc_2',
          name: '第二服务',
          kbs: [
            { id: 'kb_1', name: '制度库' },
            { id: 'kb_2', name: '产品库' },
          ],
        },
      ],
    });

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(mockedGet).toHaveBeenCalledWith('space_1');
    expect(result.current.error).toBeNull();
    expect(result.current.baseUrl).toBe('https://api.example.com');
    expect(result.current.spaceName).toBe('研发空间');
    expect(result.current.spaces).toEqual(spaces);
    expect(result.current.knowledgeBases).toEqual([
      { id: 'kb_1', name: '制度库' },
      { id: 'kb_2', name: '产品库' },
    ]);
    expect(result.current.services[0].kb_ids).toEqual(['kb_1']);
    expect(result.current.services[0].base_url).toBe('https://api.example.com');
    expect(result.current.services[0].kb_pairs).toEqual([{ id: 'kb_1', name: '制度库' }]);
  });

  it('缺 kbs 时进入目录错误态，不做旧字段回退', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      spaces,
      total: 1,
      items: [{ ...baseItem, kbs: undefined as never }],
    });

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.error).toBe('开放 API 目录数据不完整，请刷新后重试');
    expect(result.current.services).toEqual([]);
  });

  it('缺 spaces 时进入目录错误态', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      total: 1,
      items: [{ ...baseItem, kbs: [{ id: 'kb_1', name: '制度库' }] }],
    } as never);

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.error).toBe('开放 API 目录数据不完整，请刷新后重试');
    expect(result.current.services).toEqual([]);
  });

  it('目录请求失败给出错误态，reload 成功后恢复', async () => {
    mockedGet
      .mockRejectedValueOnce(new Error('目录接口 404'))
      .mockResolvedValueOnce({
        space_id: 'space_1',
        spaces,
        total: 1,
        items: [{ ...baseItem, kbs: [{ id: 'kb_1', name: '制度库' }] }],
      });

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.error).toBe('目录接口 404');
    expect(result.current.services).toEqual([]);

    act(() => result.current.reload());
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.error).toBeNull();
    expect(result.current.services).toHaveLength(1);
  });

  it('spaceId 为空时不发请求', async () => {
    const { result } = renderHook(() => useOpenApiCatalog(null));
    expect(mockedGet).not.toHaveBeenCalled();
    expect(result.current.loading).toBe(false);
    expect(result.current.services).toEqual([]);
  });

  it('response.base_url 与 access.base_url 均为 null 时统一暴露 null', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: null,
      spaces,
      total: 1,
      items: [
        {
          ...baseItem,
          kbs: [],
          access: { ...baseAccess, base_url: null },
        },
      ],
    });

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.error).toBeNull();
    expect(result.current.baseUrl).toBeNull();
    expect(result.current.services[0].base_url).toBeNull();
  });

  it('base_url 字段缺失时回落为 null', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      spaces,
      total: 2,
      items: [
        { ...baseItem, kbs: [] },
        {
          ...baseItem,
          id: 'svc_2',
          name: '第二服务',
          kbs: [],
          access: baseAccess,
        },
      ],
    } as never);

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.error).toBeNull();
    expect(result.current.baseUrl).toBeNull();
    expect(result.current.services[0].access).toBeNull();
    expect(result.current.services[0].base_url).toBeNull();
    expect(result.current.services[1].base_url).toBeNull();
  });

  it('服务级 base_url 优先于目录级，服务级缺失时回落到目录级', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      base_url: 'https://catalog.example.com',
      spaces,
      total: 3,
      items: [
        {
          ...baseItem,
          kbs: [],
          access: { ...baseAccess, base_url: 'https://svc.example.com' },
        },
        {
          ...baseItem,
          id: 'svc_2',
          name: '第二服务',
          kbs: [],
          access: { ...baseAccess, base_url: null },
        },
        {
          ...baseItem,
          id: 'svc_3',
          name: '第三服务',
          kbs: [],
        },
      ],
    });

    const { result } = renderHook(() => useOpenApiCatalog('space_1'));
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.baseUrl).toBe('https://catalog.example.com');
    expect(result.current.services.map((service) => service.base_url)).toEqual([
      'https://svc.example.com',
      'https://catalog.example.com',
      'https://catalog.example.com',
    ]);
  });

  it('includeAllKbs 时合并空间全部知识库并保留绑定库顺序，用于未关联知识库分组', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      spaces,
      total: 1,
      items: [
        {
          ...baseItem,
          kbs: [{ id: 'kb_1', name: '制度库' }],
        },
      ],
    });
    mockedListKnowledgeBases.mockResolvedValue([
      { id: 'kb_1', name: '制度库' },
      { id: 'kb_unbound', name: '未关联库', space_id: 'space_1' },
    ]);

    const { result } = renderHook(() =>
      useOpenApiCatalog('space_1', 'zh', { includeAllKbs: true }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(mockedListKnowledgeBases).toHaveBeenCalledWith('space_1');
    expect(result.current.error).toBeNull();
    expect(result.current.knowledgeBases).toEqual([
      { id: 'kb_1', name: '制度库' },
      { id: 'kb_unbound', name: '未关联库' },
    ]);
  });

  it('空间知识库清单拉取失败时保留目录内绑定知识库，不影响资源授权目录', async () => {
    mockedGet.mockResolvedValue({
      space_id: 'space_1',
      spaces,
      total: 1,
      items: [
        {
          ...baseItem,
          kbs: [{ id: 'kb_1', name: '制度库' }],
        },
      ],
    });
    mockedListKnowledgeBases.mockRejectedValue(new Error('知识库列表不可用'));

    const { result } = renderHook(() =>
      useOpenApiCatalog('space_1', 'zh', { includeAllKbs: true }),
    );
    await waitFor(() => expect(result.current.loading).toBe(false));

    expect(result.current.error).toBeNull();
    expect(result.current.knowledgeBases).toEqual([{ id: 'kb_1', name: '制度库' }]);
  });
});
