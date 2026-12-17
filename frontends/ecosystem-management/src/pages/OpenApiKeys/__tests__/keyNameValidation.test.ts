import { describe, expect, it } from 'vitest';
import {
  hasControlChars,
  isDuplicateKeyName,
  type ExistingKeyRef,
} from '../editor/keyNameValidation';

const keys: ExistingKeyRef[] = [
  { id: 'key_1', name: '生产 Key', status: 'active' },
  { id: 'key_2', name: '已撤销 Key', status: 'revoked' },
];

describe('keyNameValidation', () => {
  it('识别控制字符', () => {
    expect(hasControlChars('正常名称')).toBe(false);
    expect(hasControlChars('带\n换行')).toBe(true);
    expect(hasControlChars('带\t制表')).toBe(true);
  });

  it('同空间重名命中去空白后的同名 Key，撤销态释放名称', () => {
    expect(isDuplicateKeyName('生产 Key', keys)).toBe(true);
    expect(isDuplicateKeyName('  生产 Key  ', keys)).toBe(true);
    expect(isDuplicateKeyName('已撤销 Key', keys)).toBe(false);
    expect(isDuplicateKeyName('   ', keys)).toBe(false);
  });

  it('编辑场景排除自身', () => {
    expect(isDuplicateKeyName('生产 Key', keys, 'key_1')).toBe(false);
    expect(isDuplicateKeyName('生产 Key', keys, 'key_other')).toBe(true);
  });
});
