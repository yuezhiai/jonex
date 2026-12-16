import type { OpenApiPermissionCategory } from '@/api/openApiPermissions';

/** 权限码 → 展示名（后端已按当前语言下发，缺失时回落到权限码） */
export function buildPermissionNameMap(
  categories: OpenApiPermissionCategory[],
): Map<string, string> {
  const map = new Map<string, string>();
  categories.forEach((category) => {
    category.items.forEach((item) => {
      map.set(item.code, item.name || item.code);
    });
  });
  return map;
}

/** 权限集合比较忽略顺序：后端按目录顺序返回，前端勾选顺序不固定 */
export function samePermissionSet(a: string[], b: string[]): boolean {
  if (a.length !== b.length) return false;
  const set = new Set(a);
  return b.every((code) => set.has(code));
}

/** 接口权限目录中可授予的全部权限码（按目录顺序，过滤暂不可用项） */
export function grantablePermissionCodes(
  categories: OpenApiPermissionCategory[],
): string[] {
  const codes: string[] = [];
  categories.forEach((category) => {
    category.items.forEach((item) => {
      if (item.implemented !== false && item.grantable !== false) {
        codes.push(item.code);
      }
    });
  });
  return codes;
}
