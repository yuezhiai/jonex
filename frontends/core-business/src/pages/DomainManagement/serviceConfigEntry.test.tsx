/**
 * 领域服务列表的「服务配置」入口权限回归。
 *
 * 测试反馈：普通成员（canManageServices=false）但具备 mcp:service:view 时，
 * 【服务配置】按钮被空间写权限禁用，只读弹窗打不开，弹窗内 canManage=false 隐藏
 * MCP 接入 Tab 的逻辑在 UI 上不可达。要求入口对所有可查看服务的成员开放，
 * 弹窗内 HTML 权限逐块控制；增删改/启停仍只给空间管理者。
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';

import DomainManagement from './index';
import DomainManagementServices from '@/pages/DomainManagementServices';
import type { DomainServiceItem } from '../../types/domainService';

const { listServicesMock, detailMock, summaryMock } = vi.hoisted(() => ({
  listServicesMock: vi.fn(),
  detailMock: vi.fn(),
  summaryMock: vi.fn(),
}));

vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

vi.mock('copy-to-clipboard', () => ({ default: vi.fn(() => true) }));

vi.mock('@/store', () => ({
  useStore: () => ({
    global: {
      currentSpaceId: 'space_1',
      currentSpace: { id: 'space_1', name: '空间', can_write_space: false },
      spaces: [{ id: 'space_1', name: '空间' }],
      spacesLoaded: true,
      loadSpaces: vi.fn(),
    },
  }),
}));

vi.mock('@/hooks/useSpaceUrlSync', () => ({ default: () => undefined }));

vi.mock('../../api/domainService', () => ({
  listServices: listServicesMock,
  createService: vi.fn(),
  updateService: vi.fn(),
  deleteService: vi.fn(),
}));

vi.mock('../../api/domainKnowledge', () => ({
  getDomainKnowledgeList: vi.fn(() => Promise.resolve({ list: [] })),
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

beforeEach(() => {
  listServicesMock.mockResolvedValue({ items: [SERVICE], total: 1 });
  detailMock.mockResolvedValue({
    id: 'svc_1',
    status: 'published',
    enabled: 1,
    access: {
      api: {
        endpoint: '/open/v1/services/svc_1/search',
        method: 'POST',
        auth: 'bearer',
        auth_header: 'Authorization: Bearer yxa_...',
        sample_payload: {},
        base_url: null,
        endpoints: [{ key: 'open_api_search', title: '检索', method: 'POST', path: '/open/v1/services/svc_1/search' }],
      },
      mcp: null,
    },
  });
  summaryMock.mockResolvedValue({ mcp_key_count: 0, open_api_key_count: 0, total: 0 });
  (window as unknown as Record<string, unknown>).__SHELL_CONTEXT__ = {
    mode: 'hosted',
    getCurrentUser: () => ({ id: 'u1', permissions: ['mcp:service:view', 'openapi:key:view'] }),
  };
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  delete (window as unknown as Record<string, unknown>).__SHELL_CONTEXT__;
});

describe('服务配置入口（canManageServices=false）', () => {
  it('领域管理页：服务配置可点击，弹窗只展示 API 接入 Tab，管理动作仍禁用', async () => {
    render(<DomainManagement />);

    const configButton = await screen.findByRole('button', {
      name: 'domainManagement.srvConfigTitle',
    });
    expect((configButton as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(configButton);

    expect(await screen.findByText('domainManagement.apiAccessTitle')).toBeTruthy();
    expect(screen.queryByText('domainManagement.mcpAccessTitle')).toBeNull();

    expect(
      (screen.getByRole('button', { name: 'domainManagement.disable' }) as HTMLButtonElement).disabled,
    ).toBe(true);
  });

  it('领域服务页：配置入口可点击，弹窗只展示 API 接入 Tab', async () => {
    render(<DomainManagementServices />);

    const configLink = await screen.findByText('domainManagement.config');
    fireEvent.click(configLink);

    await waitFor(() => {
      expect(screen.getByText('domainManagement.apiAccessTitle')).toBeTruthy();
    });
    expect(screen.queryByText('domainManagement.mcpAccessTitle')).toBeNull();
  });
});
