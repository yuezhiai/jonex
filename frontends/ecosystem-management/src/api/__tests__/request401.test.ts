import { AxiosError } from 'axios';
import type { AxiosResponse, InternalAxiosRequestConfig } from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const sdk = vi.hoisted(() => ({
  emitSessionExpired: vi.fn(),
  readAccessToken: vi.fn(() => 'access-token'),
  refreshTokens: vi.fn(async () => true),
}));

vi.mock('@jonex/shell-sdk', () => sdk);

import { createRequest } from '@jonex/shared-lib';

function unauthorizedAdapter(onCall?: () => void) {
  return async (config: InternalAxiosRequestConfig): Promise<AxiosResponse> => {
    onCall?.();
    const response = {
      data: { code: 3008, message: '用户名或密码错误', data: null },
      status: 401,
      statusText: 'Unauthorized',
      headers: {},
      config,
    } as AxiosResponse;
    throw new AxiosError(
      'Request failed with status code 401',
      'ERR_BAD_REQUEST',
      config,
      undefined,
      response,
    );
  };
}

beforeEach(() => {
  sdk.emitSessionExpired.mockReset();
  sdk.refreshTokens.mockReset().mockResolvedValue(true);
  sdk.readAccessToken.mockReset().mockReturnValue('access-token');
});

describe('createRequest 401 处理', () => {
  it('步进认证密码错误 401 不触发 refresh 与会话失效', async () => {
    const calls = vi.fn();
    const client = createRequest();
    client.raw.defaults.adapter = unauthorizedAdapter(calls);

    await expect(client.post('/auth/step-up', { password: 'wrong' })).rejects.toMatchObject({
      status: 401,
    });

    expect(calls).toHaveBeenCalledTimes(1);
    expect(sdk.refreshTokens).not.toHaveBeenCalled();
    expect(sdk.emitSessionExpired).not.toHaveBeenCalled();
  });

  it('普通接口持续 401 最多重放一次，不无限 refresh', async () => {
    const calls = vi.fn();
    const client = createRequest();
    client.raw.defaults.adapter = unauthorizedAdapter(calls);

    await expect(client.get('/platform/open-api-keys')).rejects.toMatchObject({ status: 401 });

    expect(sdk.refreshTokens).toHaveBeenCalledTimes(1);
    expect(calls).toHaveBeenCalledTimes(2);
    expect(sdk.emitSessionExpired).toHaveBeenCalledTimes(1);
  });
});
