import type { WikiContentComposition, WikiOutline, WikiOutlineNode, WikiReaderPage } from '@/types/domainKnowledge';

/** 内容编排里是否保存了非默认的自定义设置（决定阅读界面默认用「我的目录」还是「按主题」）。 */
export function hasCustomComposition(composition?: WikiContentComposition | null): boolean {
  if (!composition) return false;
  if (composition.directory !== 'auto' || composition.articles !== 'auto'
    || (composition.columns?.length ?? 0) > 0 || (composition.reader || '').trim()) return true;
  const plan = composition.plan;
  if (!plan) return false;
  return Boolean(
    plan.field || plan.secondary_field || plan.object_field || plan.cross_source
    || plan.secondary !== 'none' || plan.layout !== 'auto'
    || (plan.sections?.length ?? 0) > 0 || plan.multiple === false
    || Object.keys(plan.rules || {}).length > 0 || Object.keys(plan.pins || {}).length > 0,
  );
}

/** Project the saved reading outline to authored articles without changing it.
 * Source and table pages remain in the full catalog for explicit links.
 */
export function projectArticleReading(
  catalog: WikiReaderPage[], outline: WikiOutline | null, unlistedTitle: string, keepEmpty = false,
): { pages: WikiReaderPage[]; outline: WikiOutline | null } {
  const pages = catalog.filter((page) => page.type === 'article');
  if (!outline) return { pages, outline: null };

  const allowed = new Set(pages.map((page) => page.path));
  const seen = new Set<string>();
  const project = (node: WikiOutlineNode): WikiOutlineNode | null => {
    const entries = (node.entries || []).filter((entry) => {
      if (!allowed.has(entry.path)) return false;
      seen.add(entry.path);
      return true;
    });
    const children = (node.children || []).map(project).filter((child): child is WikiOutlineNode => child !== null);
    const intentional = keepEmpty && !node.entries?.length && !node.children?.length;
    return entries.length || children.length || intentional ? { ...node, entries, children } : null;
  };
  const topics = outline.topics.map(project).filter((topic): topic is WikiOutlineNode => topic !== null);
  const unlisted = pages.filter((page) => !seen.has(page.path));
  if (unlisted.length) {
    topics.push({
      id: '__authored_articles_unlisted__', kind: 'topic', title: unlistedTitle, description: '', order: topics.length,
      children: [], entries: unlisted.map((page, order) => ({
        path: page.path, title: page.title, role: 'article', category: page.category, note: '', order,
      })),
    });
  }
  return { pages, outline: { ...outline, topics, pageCount: pages.length, coveredCount: pages.length } };
}

/** Alternate navigation always points to original article paths and never enters the edit payload. */
export function alternateReading(pages: WikiReaderPage[], dimension: 'source' | 'topic', other: string): WikiOutline {
  const groups = new Map<string, WikiOutlineNode>();
  for (const page of pages) {
    const reading = page.reading;
    const title = (dimension === 'source' ? reading?.source :
      reading?.subject || reading?.topics?.[0]?.title || reading?.heading) || other;
    let node = groups.get(title);
    if (!node) {
      node = { id: `view-${dimension}-${encodeURIComponent(title)}`, kind: 'topic', title, description: '',
        order: groups.size + 1, entries: [], children: [] };
      groups.set(title, node);
    }
    node.entries.push({ path: page.path, title: page.title, category: page.category, role: 'article',
      note: '', order: node.entries.length + 1 });
  }
  return { version: 1, overview: '', topics: [...groups.values()], pageCount: pages.length, coveredCount: pages.length };
}
