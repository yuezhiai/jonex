/**
 * 「本体 + 数据」检索模式（2026-10-27 恢复，与纯「数据检索」并存）。
 *
 * 钉死三件事：
 * - 模式列表顺序：ontologyData（本体 + 数据）必须紧排在 data（数据检索）**之前**；
 * - ontologyData 档复用 fast 的默认严格配置、且可配置（齿轮可见）；
 * - 中英文 i18n 文案都存在，且原「数据检索」文案保持不变（两档并存）。
 */
import React from 'react';
import { fireEvent, render } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import SearchPanel, { DEFAULT_CONFIG_BY_MODE, MODE_META } from './SearchPanel';
import { getWikiFollowupSessionId } from './searchPanelUtils';
import { DEFAULT_FAST_STRICT_CONFIG } from '@/api/knowledgeSearch';
import type { KnowledgeSearchDomain, SearchSession } from '@/types/knowledgeSearch';
import zh from '@/locales/zh.json';
import en from '@/locales/en.json';

describe('Wiki 追问卡片范围', () => {
  const session: SearchSession = {
    id: 'current', query: 'Previous question', domainId: 'scope', mode: 'wiki',
    wiki: true, wikiKnowledgeBaseId: 'wiki-kb', wikiSessionId: 'server-id',
    rawAnswer: 'Previous answer', status: 'done', errorMessage: '',
  };
  const domain: KnowledgeSearchDomain = {
    id: 'scope', name: 'Scope', kind: 'space', kb_ids: ['wiki-kb'], kb_types: ['jonex_wiki'],
  };

  it('接受当前范围的单库 Wiki 卡片，已有引用并非前置条件', () => {
    expect(getWikiFollowupSessionId(session, domain, 'wiki')).toBe('server-id');
    expect(getWikiFollowupSessionId({ ...session, mode: 'fast' }, domain, 'fast')).toBe('server-id');
    const mixed: KnowledgeSearchDomain = {
      ...domain, kb_ids: ['wiki-kb', 'other'], kb_types: ['jonex_wiki', 'lightrag'],
    };
    expect(getWikiFollowupSessionId(session, mixed, 'wiki')).toBe('server-id');
    expect(getWikiFollowupSessionId({ ...session, mode: 'fast' }, mixed, 'fast')).toBeUndefined();
  });

  it('历史快照、未完成卡片、失败结果和已换范围不成为追问前序', () => {
    expect(getWikiFollowupSessionId({ ...session, wikiSessionId: undefined }, domain, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId({ ...session, wikiKnowledgeBaseId: undefined }, domain, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId({ ...session, status: 'searching' }, domain, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId({
      ...session, queryOutcomes: [{ kb_id: 'wiki-kb', stop_reason: 'engine_error' }],
    }, domain, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId(session, { ...domain, kb_ids: ['another-kb'] }, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId(session, { ...domain, id: 'another-scope' }, 'wiki')).toBeUndefined();
    expect(getWikiFollowupSessionId(session, domain, 'fast')).toBeUndefined();
  });

  it('追问聚焦现有输入框，取消后保留已输入的问题', () => {
    const props: React.ComponentProps<typeof SearchPanel> = {
      selectedDomain: domain.id, visibleDomains: [domain], query: 'New draft',
      isSearching: false, searchMode: 'wiki', strictConfig: DEFAULT_FAST_STRICT_CONFIG,
      onSearchModeChange: vi.fn(), onStrictConfigChange: vi.fn(), onDomainChange: vi.fn(),
      onQueryChange: vi.fn(), onSearch: vi.fn(), onStop: vi.fn(),
    };
    const onCancel = vi.fn();
    const view = render(<SearchPanel {...props} />);
    const input = view.getByRole('textbox') as HTMLTextAreaElement;
    view.rerender(<SearchPanel {...props} followup={{ sessionId: 'server-id', question: session.query, onCancel }} />);
    expect(view.getByRole('textbox')).toBe(input);
    expect(input.ownerDocument.activeElement).toBe(input);

    fireEvent.click(view.getByRole('button', { name: 'knowledgeSearch.cancelFollowup' }));
    expect(onCancel).toHaveBeenCalledOnce();
    view.rerender(<SearchPanel {...props} />);
    expect(view.queryByRole('button', { name: 'knowledgeSearch.cancelFollowup' })).toBeNull();
    expect(input.value).toBe('New draft');
  });
});

describe('SearchPanel 模式列表', () => {
  it('顺序为 fast → deep → wiki → ontologyData → data（本体 + 数据在数据检索上方）', () => {
    expect(MODE_META.map((item) => item.mode)).toEqual(['fast', 'deep', 'wiki', 'ontologyData', 'data']);

    const ontologyIndex = MODE_META.findIndex((item) => item.mode === 'ontologyData');
    const dataIndex = MODE_META.findIndex((item) => item.mode === 'data');
    expect(ontologyIndex).toBeGreaterThan(-1);
    expect(ontologyIndex).toBe(dataIndex - 1);
  });

  it('ontologyData 档的文案 key 与可配置标记正确', () => {
    const meta = MODE_META.find((item) => item.mode === 'ontologyData');
    expect(meta).toEqual({
      mode: 'ontologyData',
      labelKey: 'knowledgeSearch.ontologyDataSearch',
      descKey: 'knowledgeSearch.ontologyDataSearchDesc',
      configurable: true,
    });
  });

  it('ontologyData 档复用 fast 的默认严格配置', () => {
    expect(DEFAULT_CONFIG_BY_MODE.ontologyData).toBe(DEFAULT_FAST_STRICT_CONFIG);
  });

  it('Wiki 搜索不再提供额外思考档位配置', () => {
    expect(MODE_META.find((item) => item.mode === 'wiki')?.configurable).toBe(false);
  });
});

describe('i18n：本体 + 数据文案', () => {
  it('中文文案存在，且数据检索文案保留', () => {
    expect(zh.knowledgeSearch.ontologyDataSearch).toBe('本体 + 数据');
    expect(zh.knowledgeSearch.ontologyDataSearchDesc).toBe('本体检索后追加数据库查询结果');
    expect(zh.knowledgeSearch.dataSearch).toBe('数据检索');
  });

  it('英文文案存在，且数据检索文案保留', () => {
    expect(en.knowledgeSearch.ontologyDataSearch).toBe('Ontology + Data');
    expect(en.knowledgeSearch.ontologyDataSearchDesc).toBe('Ontology search with database results appended');
    expect(en.knowledgeSearch.dataSearch).toBe('Data Search');
  });
});
