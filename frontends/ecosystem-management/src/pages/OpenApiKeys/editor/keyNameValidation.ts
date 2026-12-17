import type { OpenApiKeyStatus } from '@/api/openApiKeys';

/** 与后端 ``MAX_KEY_NAME_LENGTH`` 对齐；同租户同空间重名由后端返回告警。 */
export const MAX_KEY_NAME_LENGTH = 64;

/** 与后端 DTO 备注长度上限对齐。 */
export const MAX_KEY_NOTE_LENGTH = 512;

/** 与后端一致：禁止控制字符（换行、制表、NUL 等）。 */
export function hasControlChars(value?: string): boolean {
  if (!value) return false;
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i);
    if (code <= 0x1f || code === 0x7f) return true;
  }
  return false;
}

export interface ExistingKeyRef {
  id: string;
  name: string;
  status: OpenApiKeyStatus;
}

/**
 * 同空间是否已存在同名 Key（与后端口径一致：撤销态释放名称，排除当前 Key 自身）。
 * 仅作提交前预校验，并发场景仍由后端兜底。
 */
export function isDuplicateKeyName(
  value: string | undefined,
  existingKeys: ReadonlyArray<ExistingKeyRef>,
  excludeKeyId?: string,
): boolean {
  const trimmed = (value ?? '').trim();
  if (!trimmed) return false;
  return existingKeys.some(
    (key) =>
      key.id !== excludeKeyId &&
      key.status !== 'revoked' &&
      key.name === trimmed,
  );
}
