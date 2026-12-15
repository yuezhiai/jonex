/**
 * 生成本地唯一 ID（请求幂等键、树节点 id 等）。
 *
 * 不要直接写 `crypto.randomUUID()`：它只在安全上下文（https / localhost）暴露，
 * 平台默认 `ACCESS_MODE=http` 用内网 IP 访问时 `crypto.randomUUID` 是 undefined，
 * 调用会抛 TypeError。事件回调里抛出的错误接不住，用户侧表现就是「点了按钮没反应」。
 * 这里按 randomUUID → getRandomValues(UUID v4) → 时间戳+随机数 逐级回落。
 */
export function newLocalId(prefix = ''): string {
  const cryptoApi = globalThis.crypto;
  if (typeof cryptoApi?.randomUUID === 'function') {
    try {
      return `${prefix}${cryptoApi.randomUUID()}`;
    } catch {
      // 非安全上下文或实现受限，继续回落。
    }
  }
  if (typeof cryptoApi?.getRandomValues === 'function') {
    try {
      const bytes = cryptoApi.getRandomValues(new Uint8Array(16));
      bytes[6] = (bytes[6] & 0x0f) | 0x40;
      bytes[8] = (bytes[8] & 0x3f) | 0x80;
      const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
      return `${prefix}${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
    } catch {
      // 继续回落。
    }
  }
  return `${prefix}${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
}
