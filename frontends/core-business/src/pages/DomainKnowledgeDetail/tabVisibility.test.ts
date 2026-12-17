import { describe, expect, it } from 'vitest';
import { hideTabsForKbType, resolveActiveTab, visibleTabs } from './tabVisibility';

const TABS = [
  { key: 'datasource' }, { key: 'parse' }, { key: 'schema' },
  { key: 'synonym' }, { key: 'lineage' }, { key: 'etl' },
  { key: 'governance' }, { key: 'verifiedQuery' },
  { key: 'abstractSchema' }, { key: 'reasoningRules' }, { key: 'permission' },
];

describe('visibleTabs', () => {
  it('hides structured tabs when disabled', () => {
    const keys = visibleTabs(TABS, false).map((t) => t.key);
    // datasource 不受结构化开关控制（数据源接入是基础知识库能力），恒展示。
    expect(keys).toEqual([
      'datasource', 'parse', 'synonym', 'reasoningRules', 'permission',
    ]);
  });
  it('keeps all tabs when enabled', () => {
    expect(visibleTabs(TABS, true).map((t) => t.key)).toEqual(TABS.map((t) => t.key));
  });
});

describe('resolveActiveTab', () => {
  it('falls back to the first visible tab', () => {
    expect(resolveActiveTab('schema', TABS, false)).toBe('datasource');
  });
  it('keeps the datasource tab even when structured is disabled', () => {
    expect(resolveActiveTab('datasource', TABS, false)).toBe('datasource');
  });
  it('keeps a visible active tab', () => {
    expect(resolveActiveTab('synonym', TABS, false)).toBe('synonym');
  });
});

describe('hideTabsForKbType', () => {
  const keys = (tabs: { key: string }[]) => tabs.map((tab) => tab.key);
  const FULL = [
    { key: 'datasource' }, { key: 'parse' }, { key: 'compile' }, { key: 'schema' },
    { key: 'models' }, { key: 'synonym' }, { key: 'toolBinding' }, { key: 'reasoningRules' },
    { key: 'governance' }, { key: 'verifiedQuery' }, { key: 'permission' },
    { key: 'logicRegulations' }, { key: 'logicReview' },
  ];

  it('规则型知识库保留工具页签（审查补抽用），隐藏推理规则/治理/预置答案/同义词', () => {
    const visible = hideTabsForKbType(FULL, 'jonex_logic', false);
    expect(keys(visible)).toEqual([
      'datasource', 'parse', 'compile', 'schema', 'models', 'toolBinding',
      'permission', 'logicRegulations', 'logicReview',
    ]);
  });

  it('llm-wiki 型只隐藏本体专属页签', () => {
    const visible = hideTabsForKbType(FULL, 'openkb', true);
    expect(keys(visible)).not.toContain('synonym');
    expect(keys(visible)).not.toContain('toolBinding');
    expect(keys(visible)).not.toContain('reasoningRules');
    // 治理/预置答案仍由结构化开关决定，这里不动
    expect(keys(visible)).toContain('governance');
    expect(keys(visible)).toContain('verifiedQuery');
  });

  it('其它类型不做裁剪', () => {
    expect(keys(hideTabsForKbType(FULL, 'lightrag', false))).toEqual(keys(FULL));
  });
});
