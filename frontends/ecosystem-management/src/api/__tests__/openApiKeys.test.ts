import { beforeEach, describe, expect, it, vi } from 'vitest';

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
}));

vi.mock('../request', () => ({ default: mocks }));

import {
  getAuthorizedKeySummary,
  getOpenApiKey,
  isValidOpenApiKeyId,
  recreateOpenApiKey,
  reviewOpenApiKey,
  revokeOpenApiKey,
  toggleOpenApiKey,
  updateOpenApiKey,
} from '../openApiKeys';

beforeEach(() => {
  Object.values(mocks).forEach((fn) => fn.mockReset().mockResolvedValue({}));
});

const RAW_KEY_ID = '../keys?x=1#frag';
const ENCODED_KEY_ID = encodeURIComponent(RAW_KEY_ID);
const RAW_SERVICE_ID = 'svc/../../admin?x=1';

describe('openApiKeys API 路径参数编码', () => {
  it('keyId 在所有接口中均经 encodeURIComponent 编码', async () => {
    await getOpenApiKey(RAW_KEY_ID);
    await updateOpenApiKey(RAW_KEY_ID, {});
    await toggleOpenApiKey(RAW_KEY_ID);
    await revokeOpenApiKey(RAW_KEY_ID);
    await recreateOpenApiKey(RAW_KEY_ID, {});
    await reviewOpenApiKey(RAW_KEY_ID, { decision: 'keep' });

    expect(mocks.get).toHaveBeenCalledWith(
      `/platform/open-api-keys/${ENCODED_KEY_ID}`,
    );
    expect(mocks.put).toHaveBeenCalledWith(
      `/platform/open-api-keys/${ENCODED_KEY_ID}`,
      {},
    );
    expect(mocks.post.mock.calls.map((call) => call[0])).toEqual([
      `/platform/open-api-keys/${ENCODED_KEY_ID}/toggle`,
      `/platform/open-api-keys/${ENCODED_KEY_ID}/revoke`,
      `/platform/open-api-keys/${ENCODED_KEY_ID}/recreate`,
      `/platform/open-api-keys/${ENCODED_KEY_ID}/review`,
    ]);
    expect(mocks.post.mock.calls[0][0]).not.toContain(RAW_KEY_ID);
  });

  it('serviceId 在授权汇总接口中经 encodeURIComponent 编码', async () => {
    await getAuthorizedKeySummary(RAW_SERVICE_ID);
    expect(mocks.get).toHaveBeenCalledWith(
      `/platform/mcp-services/${encodeURIComponent(RAW_SERVICE_ID)}/authorized-key-summary`,
    );
  });
});

describe('isValidOpenApiKeyId', () => {
  it('只接受 32 位小写 hex', () => {
    expect(isValidOpenApiKeyId('0123456789abcdef0123456789abcdef')).toBe(true);
    expect(isValidOpenApiKeyId('0123456789ABCDEF0123456789abcdef')).toBe(false);
    expect(isValidOpenApiKeyId('0123456789abcdef0123456789abcde')).toBe(false);
    expect(isValidOpenApiKeyId('0123456789abcdef0123456789abcdef\n')).toBe(false);
    expect(isValidOpenApiKeyId('../0123456789abcdef0123456789abcdef')).toBe(false);
  });
});
