import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { AxiosAdapter, AxiosResponse, InternalAxiosRequestConfig } from 'axios';
import apiClient from './request';
import { listAuditActionGroups, listAuditLogs } from './auditLogs';

function installLocalStorage(): void {
  const map = new Map<string, string>();
  const store = {
    getItem: (k: string) => (map.has(k) ? (map.get(k) as string) : null),
    setItem: (k: string, v: string) => void map.set(k, String(v)),
    removeItem: (k: string) => void map.delete(k),
    clear: () => map.clear(),
  };
  vi.stubGlobal('localStorage', store);
  vi.stubGlobal('window', { localStorage: store });
}

function makeResponse(config: InternalAxiosRequestConfig, data: unknown): AxiosResponse {
  return { data, status: 200, statusText: 'OK', headers: {}, config } as AxiosResponse;
}

type AdapterSlot = { adapter: AxiosAdapter | undefined };
const adapterSlot = () => apiClient.raw.defaults as unknown as AdapterSlot;
const originalAdapter = apiClient.raw.defaults.adapter;

let requests: Array<{ url: string; params: Record<string, unknown> }> = [];

function stubResponse(payload: unknown): void {
  const adapter: AxiosAdapter = async (config) => {
    requests.push({
      url: String(config.url ?? ''),
      params: (config.params ?? {}) as Record<string, unknown>,
    });
    return makeResponse(config, { success: true, code: 0, data: payload });
  };
  adapterSlot().adapter = adapter;
}

describe('auditLogs · 操作大类筛选契约', () => {
  beforeEach(() => {
    installLocalStorage();
    requests = [];
  });

  afterEach(() => {
    adapterSlot().adapter = originalAdapter as AxiosAdapter;
    vi.unstubAllGlobals();
  });

  it('列表请求透传 action_group 且保留分页参数', async () => {
    stubResponse({ total: 0, items: [] });

    await listAuditLogs({ page: 1, page_size: 20, action_group: 'open_api' });

    expect(requests).toHaveLength(1);
    expect(requests[0]).toEqual({
      url: '/platform/audit-logs',
      params: { page: 1, page_size: 20, action_group: 'open_api' },
    });
  });

  it('动作大类接口返回后端静态分组与中英文名', async () => {
    stubResponse({
      groups: [
        { group_code: 'open_api', label_zh: 'Open API', label_en: 'Open API' },
        { group_code: 'mcp', label_zh: 'MCP', label_en: 'MCP' },
      ],
    });

    const groups = await listAuditActionGroups();

    expect(requests[0].url).toBe('/platform/audit-logs/action-groups');
    expect(groups).toEqual([
      { group_code: 'open_api', label_zh: 'Open API', label_en: 'Open API' },
      { group_code: 'mcp', label_zh: 'MCP', label_en: 'MCP' },
    ]);
  });
});
