import type { ApiError } from '@jonex/shared-lib';

export function getApiErrorDetails(err: unknown): Record<string, unknown> {
  if (err && typeof err === 'object' && 'errorDetails' in err) {
    const details = (err as ApiError).errorDetails;
    if (details && typeof details === 'object') return details;
  }
  return {};
}

export function getApiErrorReason(err: unknown): string | null {
  const details = getApiErrorDetails(err);
  return typeof details.reason === 'string' ? details.reason : null;
}

export function getApiErrorPendingPermissions(
  err: unknown,
): { highRisk: string[]; write: string[] } {
  const details = getApiErrorDetails(err);
  const toStringList = (value: unknown): string[] =>
    Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : [];
  return {
    highRisk: toStringList(details.pending_high_risk),
    write: toStringList(details.pending_write),
  };
}

export function translateOpenApiError(
  t: (key: string) => string,
  err: unknown,
  fallback: string,
): string {
  const reason = getApiErrorReason(err);
  if (reason) {
    const key = `openApiKeys.errorReasons.${reason}`;
    const translated = t(key);
    if (translated && translated !== key) return translated;
  }
  return err instanceof Error && err.message ? err.message : fallback;
}
