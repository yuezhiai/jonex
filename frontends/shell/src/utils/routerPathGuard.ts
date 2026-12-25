/**
 * Shell 路由匹配用的路径名规范化（防止编码换行符让整棵路由树匹配失败）。
 *
 * react-router 在匹配前会用 decodePath 把 pathname 逐段解码一次，而 shell 挂载子应用的
 * 路由 `apps/:appId/*` 中的通配符会编译成 `(.*)` —— JS 正则里的 `.` 不匹配行终止符
 * （LF、CR、U+2028、U+2029）。于是地址栏里形如 `...%0A` 的路径解码成真换行后，
 * 所有路由都匹配不上，Routes 渲染为空（白屏）。
 *
 * 这里把编码行终止符里的 `%` 再编码一次（`%0A` → `%250A`），路由匹配看到的是字面量
 * `%0A` 而非换行符；子应用拿到后该段仍是非法值（例如非法 Key ID），不会误发后端请求。
 * 正则只匹配百分号转义本身，`%250A` 不会再次命中，因此函数幂等。
 */
const ENCODED_LINE_TERMINATOR = /%(?:0A|0D|E2%80%A8|E2%80%A9)/gi;

export function normalizeRouterPathname(pathname: string): string {
  if (!pathname) return pathname;
  return pathname.replace(ENCODED_LINE_TERMINATOR, (escape) => `%25${escape.slice(1)}`);
}
