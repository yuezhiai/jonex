/**
 * 服务配置弹窗 —— 「API 接入」页签按开放 API 契约只读展示。
 *
 * 现场问题是这个页签还在用旧 `service_api_keys` 表格（可新增/删除 Key），
 * 与开放 API Key 管理（ecosystem-management）双份并存。改造后：
 * - 不再展示「接口信息（只读）」明细，只保留端点表与调用示例；
 * - 端点表列为：接口名称、请求方式、接口地址、复制，接口地址按当前服务真实
 *   service_id 展示；配置了对外基址 base_url 时前置拼成完整 URL，未配置时保留
 *   相对路径，不拼页面 origin；
 * - 缺少 `mcp:service:view` 时整块隐藏并给说明（不用前端常量拼地址兜底）；
 * - 授权计数与「前往 API Key 管理」缺 `openapi:key:view` 时隐藏；
 * - 不再出现 Key 表格 / 新增 / 删除按钮，也不再调用旧 `service_api_keys` 接口。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

import ServiceConfigModal from './ServiceConfigModal';
import type { DomainServiceItem } from '../../types/domainService';

const { tMock, navigateCrossAppMock, detailMock, summaryMock, copyMock } = vi.hoisted(() => ({
  tMock: (key: string, params?: Record<string, unknown>) =>
    params ? `${key}(${JSON.stringify(params)})` : key,
  navigateCrossAppMock: vi.fn(() => true),
  detailMock: vi.fn(),
  summaryMock: vi.fn(),
  copyMock: vi.fn((_text: string) => true),
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: tMock }) }));

vi.mock('copy-to-clipboard', () => ({ default: copyMock }));

// 只替掉整页导航那一层，getShellContext 仍走真实实现（usePermission 据此读权限）
vi.mock('@jonex/shell-sdk', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@jonex/shell-sdk')>()),
  navigateCrossApp: navigateCrossAppMock,
}));

vi.mock('@/api/mcpService', () => ({
  getMcpServiceDetail: detailMock,
  getAuthorizedKeySummary: summaryMock,
}));

const SERVICE: DomainServiceItem = {
  id: 'svc_1',
  name: '采购合同检索服务',
  description: null,
  space_id: 'space_1',
  domain_type: 'retrieval',
  status: 'active',
  api_key_encrypted: null,
  kb_ids: [],
  created_at: null,
  updated_at: null,
};

const API_ENDPOINTS = [
  {
    key: 'open_api_search',
    title: '检索',
    method: 'POST',
    path: '/open/v1/services/svc_1/search',
  },
  {
    key: 'open_api_query',
    title: '查询',
    method: 'POST',
    path: '/open/v1/services/svc_1/query',
  },
  {
    key: 'open_api_submit_document',
    title: '提交文档',
    method: 'POST',
    path: '/open/v1/services/svc_1/documents',
  },
  {
    key: 'open_api_get_document',
    title: '查询文档',
    method: 'GET',
    path: '/open/v1/services/svc_1/documents/{doc_id}',
  },
  {
    key: 'open_api_delete_document',
    title: '删除文档',
    method: 'DELETE',
    path: '/open/v1/services/svc_1/documents/{doc_id}',
  },
];

function makeDetail(baseUrl: string | null = null) {
  return {
    id: 'svc_1',
    status: 'published',
    enabled: 1,
    access: {
      api: {
        endpoint: '/open/v1/services/svc_1/search',
        method: 'POST',
        auth: 'bearer',
        auth_header: 'Authorization: Bearer yxa_...',
        sample_payload: { query: '...', top_k: 10, with_answer: false },
        base_url: baseUrl,
        endpoints: API_ENDPOINTS,
      },
      mcp: null,
    },
  };
}

const DETAIL = makeDetail();

const SUMMARY = { mcp_key_count: 2, open_api_key_count: 3, total: 5 };

/** 端点表里带真实 service_id 的检索地址（可能带配置的公开基址前缀） */
const ENDPOINT_RE = /\/open\/v1\/services\/svc_1\/search$/;

/** 给 shell 下发权限（usePermission 读 window.__SHELL_CONTEXT__） */
function grantPermissions(permissions: string[]) {
  (window as unknown as Record<string, unknown>).__SHELL_CONTEXT__ = {
    mode: 'hosted',
    getCurrentUser: () => ({ id: 'u1', permissions }),
  };
}

function renderModal(target: DomainServiceItem = SERVICE) {
  render(
    <ServiceConfigModal open canManage={false} srvConfigTarget={target} onCancel={vi.fn()} />,
  );
}

beforeEach(() => {
  detailMock.mockResolvedValue(DETAIL);
  summaryMock.mockResolvedValue(SUMMARY);
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  delete (window as unknown as Record<string, unknown>).__SHELL_CONTEXT__;
});

describe('ServiceConfigModal —— API 接入只读', () => {
  it('缺少 mcp:service:view 时不展示端点表，也不请求详情', async () => {
    grantPermissions([]);
    renderModal();

    expect(await screen.findByText('domainManagement.apiAccessNoPerm')).toBeTruthy();
    expect(detailMock).not.toHaveBeenCalled();
    expect(summaryMock).not.toHaveBeenCalled();
    expect(screen.queryByText(ENDPOINT_RE)).toBeNull();
  });

  it('缺少 openapi:key:view 时隐藏授权计数与跳转入口，仍展示端点表', async () => {
    grantPermissions(['mcp:service:view']);
    renderModal();

    expect((await screen.findAllByText(ENDPOINT_RE)).length).toBeGreaterThan(0);
    expect(screen.getByText('domainManagement.apiKeySummaryNoPerm')).toBeTruthy();
    expect(screen.queryByText('domainManagement.goToOpenApiKeys')).toBeNull();
    expect(summaryMock).not.toHaveBeenCalled();
  });

  it('具备两个权限码时展示端点表、调用示例与授权计数，并可跳转', async () => {
    grantPermissions(['mcp:service:view', 'openapi:key:view']);
    renderModal();

    expect((await screen.findAllByText(ENDPOINT_RE)).length).toBeGreaterThan(0);
    // 新版列顺序：接口名称、请求方式、接口地址、复制
    expect(screen.getByText('domainManagement.openApiColumnName')).toBeTruthy();
    expect(screen.getByText('domainManagement.apiMethod')).toBeTruthy();
    expect(screen.getByText('domainManagement.openApiColumnAddress')).toBeTruthy();
    expect(screen.getByText('domainManagement.openApiColumnCopy')).toBeTruthy();
    // 旧的「接口信息（只读）」字段全部移除
    expect(screen.queryByText('domainManagement.apiAccessReadonlyTitle')).toBeNull();
    expect(screen.queryByText('domainManagement.apiAuth')).toBeNull();
    expect(screen.queryByText('domainManagement.apiAuthHeader')).toBeNull();
    expect(screen.queryByText('domainManagement.apiSamplePayload')).toBeNull();
    expect(screen.queryByText('Authorization: Bearer yxa_...')).toBeNull();

    expect(await screen.findByText(/^domainManagement\.authorizedKeySummary/)).toBeTruthy();
    // 计数参数来自汇总接口（开放 API 3 + MCP 2）
    expect(screen.getByText(/"open":3/)).toBeTruthy();
    expect(screen.getByText(/"mcp":2/)).toBeTruthy();

    fireEvent.click(screen.getByText('domainManagement.goToOpenApiKeys'));
    expect(navigateCrossAppMock).toHaveBeenCalledWith('/apps/ecosystem-management/open-api-keys');
  });

  it('仅有 openapi:key:view 时保留跳转入口，但不请求接口信息与计数', async () => {
    grantPermissions(['openapi:key:view']);
    renderModal();

    expect(screen.getByText('domainManagement.apiAccessNoPerm')).toBeTruthy();
    expect(screen.getByText('domainManagement.goToOpenApiKeys')).toBeTruthy();
    expect(screen.getByText('domainManagement.apiKeySummaryNoPerm')).toBeTruthy();
    expect(detailMock).not.toHaveBeenCalled();
    expect(summaryMock).not.toHaveBeenCalled();
  });

  it('不再渲染 Key 表格、新增与删除入口', async () => {
    grantPermissions(['mcp:service:view', 'openapi:key:view']);
    renderModal();

    await screen.findAllByText(ENDPOINT_RE);
    expect(screen.queryByText('domainManagement.apiKeyListTitle')).toBeNull();
    expect(screen.queryByText('domainManagement.addApiKey')).toBeNull();
    expect(screen.queryByText('domainManagement.srvConfigActions')).toBeNull();
  });

  it('端点表行内复制按钮复制该行完整接口地址', async () => {
    grantPermissions(['mcp:service:view']);
    renderModal();

    // 5 个端点行 + 1 个调用示例复制按钮
    const copyButtons = await screen.findAllByRole('button', { name: 'common.copy' });
    expect(copyButtons.length).toBe(6);
    fireEvent.click(copyButtons[0]);

    await waitFor(() => expect(copyMock).toHaveBeenCalledTimes(1));
    expect(copyMock.mock.calls[0][0]).toMatch(ENDPOINT_RE);
  });

  it('base_url 为 null 时端点表、复制与 curl 均保留相对路径，不拼页面 origin', async () => {
    grantPermissions(['mcp:service:view']);
    renderModal();

    const pageOrigin = window.location.origin;
    const endpointCells = await waitFor(() => {
      const cells = Array.from(document.querySelectorAll('.scm-endpoint-url'));
      expect(cells).toHaveLength(API_ENDPOINTS.length);
      return cells;
    });
    expect(endpointCells.map((cell) => cell.textContent)).toEqual(
      API_ENDPOINTS.map((endpoint) => endpoint.path),
    );
    expect(screen.getByText('/open/v1/services/svc_1/search')).toBeTruthy();
    endpointCells.forEach((cell) => {
      expect(cell.textContent).toMatch(/^\/open\/v1\//);
      expect(cell.textContent).not.toMatch(/https?:\/\//);
      expect(cell.textContent).not.toContain(pageOrigin);
    });

    const curl = document.querySelector('.scm-code')?.textContent;
    expect(curl).toBe(
      [
        "curl -X POST '/open/v1/services/svc_1/search' \\",
        "  -H 'Authorization: Bearer yxa_...' \\",
        "  -H 'Content-Type: application/json' \\",
        `  -d '{"query":"...","top_k":10,"with_answer":false}'`,
      ].join('\n'),
    );
    expect(curl).not.toMatch(/https?:\/\//);
    expect(curl).not.toContain(pageOrigin);

    // 5 个端点行 + 1 个 curl 示例复制按钮
    const copyButtons = screen.getAllByRole('button', { name: 'common.copy' });
    expect(copyButtons).toHaveLength(API_ENDPOINTS.length + 1);

    fireEvent.click(copyButtons[0]);
    await waitFor(() => expect(copyMock).toHaveBeenCalledTimes(1));
    expect(copyMock.mock.calls[0][0]).toBe('/open/v1/services/svc_1/search');
    expect(copyMock.mock.calls[0][0]).not.toMatch(/https?:\/\//);
    expect(copyMock.mock.calls[0][0]).not.toContain(pageOrigin);

    fireEvent.click(copyButtons[copyButtons.length - 1]);
    await waitFor(() => expect(copyMock).toHaveBeenCalledTimes(2));
    const copiedCurl = copyMock.mock.calls[1][0];
    expect(copiedCurl).toBe(curl);
    expect(copiedCurl.split('\n')[0]).toBe(
      "curl -X POST '/open/v1/services/svc_1/search' \\",
    );
    expect(copiedCurl).toContain('Authorization: Bearer yxa_...');
    expect(copiedCurl).not.toMatch(/https?:\/\//);
    expect(copiedCurl).not.toContain(pageOrigin);
  });

  it.each([
    ['https://api.example.com', 'https://api.example.com'],
    ['https://api.example.com/', 'https://api.example.com'],
    ['https://api.example.com///', 'https://api.example.com'],
  ])(
    '配置 base_url 为 %s 时规范尾斜杠并拼接完整地址',
    async (baseUrl, expectedOrigin) => {
      detailMock.mockResolvedValue(makeDetail(baseUrl));
      grantPermissions(['mcp:service:view']);
      renderModal();

      const expectedSearchUrl = `${expectedOrigin}/open/v1/services/svc_1/search`;
      expect(await screen.findByText(expectedSearchUrl)).toBeTruthy();
      const endpointCells = Array.from(document.querySelectorAll('.scm-endpoint-url'));
      expect(endpointCells.map((cell) => cell.textContent)).toEqual(
        API_ENDPOINTS.map((endpoint) => `${expectedOrigin}${endpoint.path}`),
      );
      endpointCells.forEach((cell) => {
        expect(cell.textContent).not.toContain('//open/v1');
      });

      const curl = document.querySelector('.scm-code')?.textContent;
      expect(curl?.split('\n')[0]).toBe(
        `curl -X POST '${expectedSearchUrl}' \\`,
      );

      const copyButtons = screen.getAllByRole('button', { name: 'common.copy' });
      fireEvent.click(copyButtons[0]);
      await waitFor(() => expect(copyMock).toHaveBeenCalledTimes(1));
      expect(copyMock.mock.calls[0][0]).toBe(expectedSearchUrl);

      fireEvent.click(copyButtons[copyButtons.length - 1]);
      await waitFor(() => expect(copyMock).toHaveBeenCalledTimes(2));
      expect(copyMock.mock.calls[1][0]).toBe(curl);
    },
  );

  it('详情加载失败时展示错误与重试，重试后恢复', async () => {
    grantPermissions(['mcp:service:view']);
    detailMock.mockRejectedValueOnce(new Error('network down'));
    renderModal();

    expect(await screen.findByText('network down')).toBeTruthy();
    fireEvent.click(screen.getByText('common.retry'));

    expect((await screen.findAllByText(ENDPOINT_RE)).length).toBeGreaterThan(0);
    expect(detailMock).toHaveBeenCalledTimes(2);
  });

  it('服务未激活或已停用时给出不可用提示', async () => {
    grantPermissions(['mcp:service:view']);
    detailMock.mockResolvedValue({ ...DETAIL, enabled: 0 });
    renderModal();

    expect(await screen.findByText('domainManagement.serviceUnavailable')).toBeTruthy();
  });

  it('服务状态非 active 时给出不可用提示', async () => {
    grantPermissions(['mcp:service:view']);
    renderModal({ ...SERVICE, status: 'inactive' });

    expect(await screen.findByText('domainManagement.serviceUnavailable')).toBeTruthy();
  });
});
