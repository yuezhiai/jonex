import { describe, expect, it } from 'vitest';
import { buildDocumentStageKeys } from './documentTabs';

describe('buildDocumentStageKeys', () => {
  it('jxa 文档把质量报告拆成独立 Tab（解析/质量/编译）', () => {
    expect(buildDocumentStageKeys('jonex_anything')).toEqual([
      'parse',
      'quality',
      'compile',
    ]);
  });

  it('非 jxa 文档没有质量观测，不显示质量 Tab', () => {
    expect(buildDocumentStageKeys('rag')).toEqual(['parse', 'compile']);
    expect(buildDocumentStageKeys(undefined)).toEqual(['parse', 'compile']);
    expect(buildDocumentStageKeys(null)).toEqual(['parse', 'compile']);
  });
});
