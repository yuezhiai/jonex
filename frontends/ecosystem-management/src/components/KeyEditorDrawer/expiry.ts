import dayjs, { type Dayjs } from 'dayjs';

export const EXPIRY_OPTIONS = [
  { value: '3m', months: 3 },
  { value: '6m', months: 6 },
  { value: '12m', months: 12 },
];

/** 计算有效期截止时间（ISO；永久 → null） */
export function calcExpiry(type: string, customDate?: Dayjs): string | null {
  if (type === 'forever') return null;
  if (type === 'custom') return customDate ? customDate.endOf('day').toISOString() : null;
  const option = EXPIRY_OPTIONS.find((item) => item.value === type);
  return option ? dayjs().add(option.months, 'month').endOf('day').toISOString() : null;
}

/** 展示用截止日期（YYYY-MM-DD；永久 → null） */
export function calcExpiryDate(type: string, customDate?: Dayjs): string | null {
  if (type === 'forever') return null;
  if (type === 'custom') return customDate ? customDate.format('YYYY-MM-DD') : null;
  const option = EXPIRY_OPTIONS.find((item) => item.value === type);
  return option ? dayjs().add(option.months, 'month').format('YYYY-MM-DD') : null;
}

/** 编辑态回填：有到期时间走自定义，无到期时间走永久 */
export function expiryFormValue(expiresAt: string | null | undefined): {
  type: 'forever' | 'custom';
  date?: Dayjs;
} {
  return expiresAt ? { type: 'custom', date: dayjs(expiresAt) } : { type: 'forever' };
}
