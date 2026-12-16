import type { WikiOutline, WikiOutlineNode, WikiReaderPage, WikiSourceImage } from '@/types/domainKnowledge';
import { readWikiBlocks } from './WikiArticleBlocks';

export const READING_TOPIC = 'reading-topic:';

const topicTitle = (value: string) => value.replace(/\s+\((?:[A-Z0-9]+-){2,}[A-Z0-9]+\)$/, '');
const headingKey = (value: string) => value.normalize('NFKC').trim().toLowerCase()
  .replace(/^(?:(?:\d+\.)+\d+|\d+[.)])\s+/, '').replace(/[\s:‐‑–—-]+/g, ' ');

type Group = { key: string; title: string; paths: string[]; depth: number };

/** Keep the saved directory and form reading groups from published source or article headings. */
export function presentReadingOutline(catalog: WikiReaderPage[], outline: WikiOutline | null, groupGeneratedOutline = false) {
  const pages = catalog.map(page => {
    const title = page.reading?.title || page.title;
    return title === page.title ? page : { ...page, title, aliases: [...page.aliases, page.title] };
  });
  const byPath = new Map(pages.map(page => [page.path, page]));
  const assigned = new Set<string>();
  const entry = (page: WikiReaderPage, order: number) => ({
    path: page.path, title: page.title, role: page.type, category: page.category, order, note: '',
  });

  const retained = (outline?.topics || []).filter(node => node.id !== '__authored_articles_unlisted__' &&
    !(groupGeneratedOutline && node.id.startsWith('composed-') &&
      ['综合文章', '其他条目'].includes(node.title) && !node.children.length));
  const rename = (node: WikiOutlineNode): WikiOutlineNode => ({
    ...node,
    entries: node.entries.map(item => {
      assigned.add(item.path);
      return { ...item, title: byPath.get(item.path)?.title || item.title };
    }),
    children: node.children.map(rename),
  });
  const topics = retained.map(rename);

  const makeGroups = (candidates: (page: WikiReaderPage) => { key: string; title: string }[]) => {
    const groups = new Map<string, Group>();
    for (const page of pages) {
      if (assigned.has(page.path)) continue;
      candidates(page).forEach((candidate, depth) => {
        const group = groups.get(candidate.key) || { ...candidate, paths: [], depth };
        if (group.paths[group.paths.length - 1] !== page.path) group.paths.push(page.path);
        groups.set(candidate.key, group);
      });
    }
    for (const group of [...groups.values()].sort((a, b) =>
      b.depth - a.depth || b.paths.length - a.paths.length || a.title.localeCompare(b.title))) {
      const available = group.paths.filter(path => !assigned.has(path));
      if (available.length < 2) continue;
      available.forEach(path => assigned.add(path));
      topics.push({ id: READING_TOPIC + encodeURIComponent(group.key), kind: 'topic', title: group.title,
        description: '', order: topics.length, children: [],
        entries: available.map((path, order) => entry(byPath.get(path)!, order)) });
    }
  };
  makeGroups(page => (page.reading?.topics || []).map(topic => ({ ...topic, key: 'source:' + topic.key })));
  makeGroups(page => {
    const labels = [page.reading?.heading, page.reading?.title && topicTitle(page.reading.title)]
      .filter((title): title is string => !!title);
    return labels.map(title => ({ title, key: 'heading:' + headingKey(title) }));
  });

  return {
    pages,
    standalone: pages.filter(page => !assigned.has(page.path)),
    outline: { version: outline?.version ?? 0, overview: outline?.overview ?? '', topics,
      pageCount: pages.length, coveredCount: pages.length },
  };
}

const NUMBERED_ASSET = /([图圖表]|\bfig(?:ure)?\.?|\btable)\s*(\d+(?:\s*[-－–—.．]\s*\d+)+)/gi;
const assetNumbers = (value: string) => [...new Set(Array.from(value.matchAll(NUMBERED_ASSET), match => {
  const kind = /^(?:表|table)$/i.test(match[1]) ? 'table' : 'figure';
  return kind + ':' + match[2].replace(/\s+/g, '').replace(/[-－–—.．]/g, '-');
}))];
const TABLE_LINK = /^\[([^\]\n]+)\]\(#wiki\/((?:wiki%2F)?(?:full-tables|tables)%2F[^\s)]+)\)$/i;

export function placeArticleAssets(markdown: string, images: WikiSourceImage[]) {
  const blocks = readWikiBlocks(markdown);
  const footer = blocks.find(block => block.kind === 'text' && block.label === 'heading' &&
    /^(?:原文与图表|Original sources and figures)$/i.test(markdown.slice(block.contentStart, block.end).trim()));
  if (!footer) return { body: markdown, appendix: '' };
  const body = markdown.slice(0, footer.start);
  const appendix = markdown.slice(footer.end);
  const resources = new Map<string, { start: number; end: number; markup: string }[]>();
  const available = new Map(images.map(image => ['#wiki-image/' + image.asset_id, image]));
  for (const block of blocks) {
    if (block.start <= footer.end) continue;
    const markup = markdown.slice(block.start, block.end);
    const label = block.kind === 'image' && available.has(block.source) ? block.caption : TABLE_LINK.exec(markup)?.[1];
    if (!label) continue;
    const numbers = assetNumbers(label).filter(number => number.startsWith(block.kind === 'image' ? 'figure:' : 'table:'));
    if (numbers.length !== 1) continue;
    const [number] = numbers;
    const list = resources.get(number) ?? [];
    list.push({ start: block.start - footer.end, end: block.end - footer.end, markup });
    resources.set(number, list);
  }
  const destinations = new Map<string, Map<number, number>>();
  let section = 0;
  for (const block of blocks) {
    if (block.start >= footer.start) break;
    if (block.kind !== 'text') continue;
    if (block.label === 'heading') {
      section = block.start;
      continue;
    }
    const text = markdown.slice(block.start, block.end).replace(/\]\([^)]+\)/g, ']');
    for (const number of assetNumbers(text)) {
      const positions = destinations.get(number) ?? new Map<number, number>();
      if (!positions.has(section)) positions.set(section, block.end);
      destinations.set(number, positions);
    }
  }
  const edits: { start: number; end: number; text: string }[] = [];
  const removed: { start: number; end: number }[] = [];
  for (const [number, candidates] of resources) {
    const positions = destinations.get(number);
    if (candidates.length !== 1 || positions?.size !== 1) continue;
    const [at] = positions.values();
    const [resource] = candidates;
    edits.push({ start: at, end: at, text: '\n\n' + resource.markup });
    removed.push(resource);
  }
  let visibleBody = body;
  let visibleAppendix = appendix;
  for (const edit of edits.sort((a, b) => b.start - a.start)) {
    visibleBody = visibleBody.slice(0, edit.start) + edit.text + visibleBody.slice(edit.end);
  }
  for (const edit of removed.sort((a, b) => b.start - a.start)) {
    visibleAppendix = visibleAppendix.slice(0, edit.start) + visibleAppendix.slice(edit.end);
  }
  return { body: visibleBody.trim(), appendix: visibleAppendix.trim() };
}
