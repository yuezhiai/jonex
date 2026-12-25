import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { joinEndpoint } from '../endpointUtils';

let originReads = 0;

beforeEach(() => {
  originReads = 0;
  vi.stubGlobal('window', {
    location: {
      get origin() {
        originReads += 1;
        return 'https://page.example.com';
      },
    },
  });
});

afterEach(() => {
  expect(originReads).toBe(0);
  vi.unstubAllGlobals();
});

describe('joinEndpoint', () => {
  it('base_url 为空值（null / undefined / 空串）时保留相对路径', () => {
    expect(joinEndpoint(null, '/open/v1/services/svc_1/search')).toBe(
      '/open/v1/services/svc_1/search',
    );
    expect(joinEndpoint(undefined, '/open/v1/services/svc_1/search')).toBe(
      '/open/v1/services/svc_1/search',
    );
    expect(joinEndpoint('', '/open/v1/services/svc_1/search')).toBe(
      '/open/v1/services/svc_1/search',
    );
  });

  it('空 base_url 下即使路径是绝对地址也原样返回', () => {
    expect(joinEndpoint(null, 'https://api.example.com/open/v1/x')).toBe(
      'https://api.example.com/open/v1/x',
    );
  });

  it('路径本身是绝对地址时优先原样返回，不受 base_url 影响', () => {
    expect(
      joinEndpoint('https://api.example.com', 'https://other.example.com/open/v1/x'),
    ).toBe('https://other.example.com/open/v1/x');
    expect(
      joinEndpoint('https://api.example.com/', 'http://other.example.com/open/v1/x'),
    ).toBe('http://other.example.com/open/v1/x');
    expect(
      joinEndpoint('https://api.example.com', 'HTTPS://other.example.com/open/v1/x'),
    ).toBe('HTTPS://other.example.com/open/v1/x');
  });

  it('base_url 尾斜杠规范化后再拼接相对路径', () => {
    expect(joinEndpoint('https://api.example.com/', '/open/v1/services/svc_1/search')).toBe(
      'https://api.example.com/open/v1/services/svc_1/search',
    );
    expect(joinEndpoint('https://api.example.com///', '/open/v1/services/svc_1/search')).toBe(
      'https://api.example.com/open/v1/services/svc_1/search',
    );
    expect(joinEndpoint('https://api.example.com/gw/', '/open/v1/services/svc_1/search')).toBe(
      'https://api.example.com/gw/open/v1/services/svc_1/search',
    );
  });

  it('相对路径缺少前导斜杠时补齐分隔符', () => {
    expect(joinEndpoint('https://api.example.com', 'open/v1/services/svc_1/search')).toBe(
      'https://api.example.com/open/v1/services/svc_1/search',
    );
    expect(joinEndpoint('https://api.example.com/', 'open/v1/services/svc_1/search')).toBe(
      'https://api.example.com/open/v1/services/svc_1/search',
    );
  });

  it('任何输入组合都不使用 window.location.origin', () => {
    const origin = 'https://page.example.com';
    [
      joinEndpoint(null, '/open/v1/x'),
      joinEndpoint('', '/open/v1/x'),
      joinEndpoint('https://api.example.com', '/open/v1/x'),
      joinEndpoint('https://api.example.com/', 'open/v1/x'),
    ].forEach((result) => {
      expect(result).not.toContain(origin);
    });
  });
});
