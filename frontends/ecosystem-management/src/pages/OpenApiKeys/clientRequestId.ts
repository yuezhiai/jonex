/** 创建请求幂等键：同一弹窗/页面生命周期内重试复用同一键 */
export function genClientRequestId(): string {
  try {
    return crypto.randomUUID();
  } catch {
    return `oak-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  }
}
