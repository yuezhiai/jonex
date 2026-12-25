import type { TenantSuperKeyItem } from '@/api/openApiKeys';

/** 超管 Key 停用原因 → i18n 文案键；未知值统一落到兜底文案。 */
export function disabledReasonI18nKey(reason: string | null | undefined): string {
  switch (reason) {
    case 'manual':
      return 'openApiKeys.super.disabledReasonManual';
    case 'no_tenant_admin':
      return 'openApiKeys.super.disabledReasonNoTenantAdmin';
    default:
      return 'openApiKeys.super.disabledReasonUnknown';
  }
}

/** 是否因租户无可用租户管理员被系统自动停用（启用前需先恢复租户管理员）。 */
export function isNoTenantAdminDisabled(
  item: Pick<TenantSuperKeyItem, 'status' | 'disabled_reason'> | null | undefined,
): boolean {
  return item?.status === 'disabled' && item.disabled_reason === 'no_tenant_admin';
}
