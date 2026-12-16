import type { OpenApiPermissionLevel, OpenApiServiceGrant, OpenApiKbGrant } from '@/api/openApiKeys';

export type KbScopeMode = 'specified' | 'all';

/** 知识库授权在前端的唯一键：同一 KB 可挂在多个服务下，必须带 service_id */
export const grantKey = (serviceId: string, kbId: string): string => `${serviceId}::${kbId}`;

export function parseGrantKey(key: string): { serviceId: string; kbId: string } {
  const index = key.indexOf('::');
  return {
    serviceId: key.slice(0, index),
    kbId: key.slice(index + 2),
  };
}

export interface OpenApiGrantValue {
  selectedServices: Record<string, OpenApiPermissionLevel>;
  allowedKeys: string[];
  writeEnabled: boolean;
  writeKeys: string[];
}

export function toServiceGrants(
  selectedServices: Record<string, OpenApiPermissionLevel>,
): OpenApiServiceGrant[] {
  return Object.entries(selectedServices).map(([service_id, permission_level]) => ({
    service_id,
    permission_level,
  }));
}

/** 提交前收口：写入项必须同时落在允许列表且服务档位为 call */
export function sanitizeGrant(value: OpenApiGrantValue): OpenApiGrantValue {
  const allowed = new Set(value.allowedKeys);
  const writable = new Set(
    value.allowedKeys.filter(
      (key) => value.selectedServices[parseGrantKey(key).serviceId] === 'call',
    ),
  );
  const writeKeys = value.writeKeys.filter((key) => allowed.has(key) && writable.has(key));
  return {
    ...value,
    writeKeys,
    writeEnabled: writeKeys.length > 0,
  };
}

export function toKbGrants(value: OpenApiGrantValue): OpenApiKbGrant[] {
  const writeSet = new Set(value.writeKeys);
  return value.allowedKeys.map((key) => {
    const { serviceId, kbId } = parseGrantKey(key);
    return {
      service_id: serviceId,
      knowledge_base_id: kbId,
      can_write: writeSet.has(key) ? 1 : 0,
    };
  });
}

export function fromGrants(
  servicePermissions: OpenApiServiceGrant[],
  kbGrants: OpenApiKbGrant[],
): OpenApiGrantValue {
  const selectedServices: Record<string, OpenApiPermissionLevel> = {};
  servicePermissions.forEach((item) => {
    selectedServices[item.service_id] = item.permission_level;
  });
  const allowedKeys = kbGrants.map((item) =>
    grantKey(item.service_id, item.knowledge_base_id),
  );
  const writeKeys = kbGrants
    .filter((item) => item.can_write === 1)
    .map((item) => grantKey(item.service_id, item.knowledge_base_id));
  return {
    selectedServices,
    allowedKeys,
    writeEnabled: writeKeys.length > 0,
    writeKeys,
  };
}

/** 新建页基础信息草稿：弹窗「精细化授权」跳转整页时通过路由 state 带入 */
export interface OpenApiKeyBasicDraft {
  name?: string;
  note?: string;
  expiry_type?: string;
  /** 自定义有效期的 ISO 时间字符串 */
  expiry_custom?: string | null;
}
