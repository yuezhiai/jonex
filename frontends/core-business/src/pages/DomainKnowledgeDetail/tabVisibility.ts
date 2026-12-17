/**
 * 知识库详情页页签可见性。
 *
 * 「结构化」是知识库创建时的开关（schema / 血缘 / 治理等结构化能力的前提）：
 * 关闭后这些页签既不显示，也不应成为 activeTab —— 否则会渲染出一个用户点不到的页面。
 *
 * ⚠️ `datasource`（数据源）**不在此列**：数据源接入（文件上传 / API 拉取 / 对象存储 /
 * 入站推送）是知识库的基础能力，与「结构化数据支持」无关，任何知识库都要能接数据。
 * 该页签恒定展示，默认 activeTab 也仍是它。
 */
export const STRUCTURED_TAB_KEYS = new Set([
  'schema',
  'abstractSchema',
  'lineage',
  'etl',
  'governance',
  'verifiedQuery',
]);

export function visibleTabs<T extends { key: string }>(
  tabs: T[],
  structuredEnabled: boolean,
): T[] {
  return structuredEnabled ? tabs : tabs.filter((t) => !STRUCTURED_TAB_KEYS.has(t.key));
}

export function resolveActiveTab(
  active: string,
  tabs: { key: string }[],
  structuredEnabled: boolean,
): string {
  const visible = visibleTabs(tabs, structuredEnabled);
  if (visible.some((t) => t.key === active)) return active;
  return visible[0]?.key ?? active;
}

/**
 * 按库型裁剪页签：有些页签只对某类知识库成立，留着会让人以为"建了就生效"。
 *
 * - llm-wiki（openkb / jonex_wiki）：编译与检索都不读本体同义词/工具绑定/推理规则；
 * - jonex_logic（规则审查型）：审查走 logic_engine 求值 —— 本体 Action 绑定、
 *   推理规则（本体侧推理）、治理（结构化表列分级）、预置答案（NL→SQL 快路径）、
 *   同义词（lightrag 抽取链）都不参与，全部隐藏；保留数据源/解析/编译/模型对齐/
 *   规则四页签/权限设置。
 *   「工具」页签保留（审查缺口补抽要用本库工具 / 平台引用），但组件内对 jonex_logic
 *   隐藏「工具绑定」子页签（那需要本体 Action，规则型没有）。
 */
export const LLM_WIKI_HIDDEN_TAB_KEYS = new Set(['synonym', 'toolBinding', 'reasoningRules']);

export const LOGIC_HIDDEN_TAB_KEYS = new Set([
  'synonym',
  'reasoningRules',
  'governance',
  'verifiedQuery',
]);

export function hideTabsForKbType<T extends { key: string }>(
  tabs: T[],
  kbType: string | undefined,
  isLlmWiki: boolean,
): T[] {
  if (isLlmWiki) return tabs.filter((tab) => !LLM_WIKI_HIDDEN_TAB_KEYS.has(tab.key));
  if (kbType === 'jonex_logic') return tabs.filter((tab) => !LOGIC_HIDDEN_TAB_KEYS.has(tab.key));
  return tabs;
}
