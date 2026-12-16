/** 对外基址缺失时保留相对路径，不拼页面 origin */
export function joinEndpoint(baseUrl: string | null | undefined, path: string): string {
  if (/^https?:\/\//i.test(path) || !baseUrl) return path;
  const origin = baseUrl.replace(/\/+$/, '');
  return `${origin}${path.startsWith('/') ? '' : '/'}${path}`;
}
