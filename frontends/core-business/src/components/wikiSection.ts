export function wikiSectionSlug(value: string) {
  return value.trim().toLowerCase().replace(/[^\p{L}\p{N}\p{M}_\s-]/gu, '').replace(/\s+/g, '-');
}

export function splitWikiSection(value: string) {
  const index = value.indexOf('#');
  if (index < 0) return { path: value, section: '' };
  const section = value.slice(index + 1);
  try { return { path: value.slice(0, index), section: decodeURIComponent(section) }; }
  catch { return { path: value.slice(0, index), section }; }
}

export function findWikiScrollPane(node: HTMLElement | null) {
  for (let pane = node; pane; pane = pane.parentElement) {
    if (pane.scrollHeight > pane.clientHeight && /^(auto|scroll)$/.test(getComputedStyle(pane).overflowY)) return pane;
  }
  return document.scrollingElement;
}
