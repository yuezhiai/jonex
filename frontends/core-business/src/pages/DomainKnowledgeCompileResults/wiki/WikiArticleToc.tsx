import React, { useEffect, useId, useMemo, useRef, useState, type RefObject } from 'react';
import { CaretRightOutlined } from '@ant-design/icons';
import { useTranslation } from 'react-i18next';
import { findWikiScrollPane } from '@/components/wikiSection';
import type { WikiTocItem } from './wikiMarkdown';
import styles from './WikiArticleToc.module.scss';

export const ARTICLE_START = 'wiki-article-start';

interface Section extends WikiTocItem {
  children: Section[];
}

function sectionTree(items: WikiTocItem[]) {
  const top: Section[] = [];
  const ancestors: Section[] = [];
  for (const item of items) {
    while (ancestors.length && ancestors[ancestors.length - 1].level >= item.level) ancestors.pop();
    const node = { ...item, children: [] };
    const parent = ancestors[ancestors.length - 1];
    (parent?.children ?? top).push(node);
    ancestors.push(node);
  }
  return top;
}

export default function WikiArticleToc({
  items,
  articleRef,
}: {
  items: WikiTocItem[];
  articleRef: RefObject<HTMLDivElement>;
}) {
  const { t } = useTranslation();
  const listId = useId();
  const [visible, setVisible] = useState(true);
  const [active, setActive] = useState(ARTICLE_START);
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(new Set());
  const clicked = useRef<string | null>(null);
  const sections = useMemo(() => sectionTree(items), [items]);

  useEffect(() => {
    const article = articleRef.current;
    if (!article) return;
    let frame = 0;
    const track = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        const scroller = findWikiScrollPane(article.parentElement);
        const scrollPane = scroller !== document.scrollingElement ? scroller : null;
        const scrollTop = scroller?.scrollTop ?? 0;
        const top = Math.max(0, scrollPane?.getBoundingClientRect().top ?? 0);
        const height = scrollPane?.clientHeight ?? window.innerHeight;
        const atEnd = scroller && scrollTop > 0 && scrollTop + height >= scroller.scrollHeight - 1;
        if (clicked.current) {
          const target = article.querySelector('#' + clicked.current);
          if (target) {
            const offset = target.getBoundingClientRect().top - top;
            const margin = parseFloat(getComputedStyle(target).scrollMarginTop);
            // A section near the end may be visible without reaching its anchor offset.
            if (Math.abs(offset - margin) <= 2 || (atEnd && offset >= 0 && offset < height)) return;
          }
          clicked.current = null;
        }
        const readingLine = top + (atEnd ? height : 62);
        let current = ARTICLE_START;
        for (const heading of article.querySelectorAll('[data-wiki-section]')) {
          if (heading.getBoundingClientRect().top <= readingLine) current = heading.id;
        }
        setActive(current);
      });
    };
    track();
    window.addEventListener('scroll', track, { capture: true, passive: true });
    window.addEventListener('resize', track);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener('scroll', track, true);
      window.removeEventListener('resize', track);
    };
  }, [articleRef, items]);

  const anchor = (id: string, title: string) => (
    <button type="button" className={styles.sectionLink} aria-current={active === id ? 'location' : undefined} onClick={() => {
      const target = articleRef.current?.querySelector<HTMLElement>('#' + CSS.escape(id));
      if (!target) return;
      clicked.current = id;
      setActive(id);
      target.scrollIntoView({ block: 'start', inline: 'nearest' });
    }}>
      {title}
    </button>
  );

  const renderSection = (section: Section) => {
    const open = !collapsed.has(section.id);
    const branchId = `${listId}-${section.id}`;
    return (
      <li key={section.id}>
        <div className={styles.section}>
          {section.children.length > 0 && (
            <button
              type="button"
              className={styles.branchToggle}
              aria-expanded={open}
              aria-controls={branchId}
              aria-label={t('domainKnowledge.wikiReader.tocToggleSection', { title: section.text })}
              onClick={() => setCollapsed((previous) => {
                const next = new Set(previous);
                if (next.has(section.id)) next.delete(section.id);
                else next.add(section.id);
                return next;
              })}
            >
              <CaretRightOutlined />
            </button>
          )}
          {anchor(section.id, section.text)}
        </div>
        {section.children.length > 0 && (
          <ul className={styles.children} id={branchId} hidden={!open}>
            {section.children.map(renderSection)}
          </ul>
        )}
      </li>
    );
  };

  return (
    <nav className={styles.toc} aria-label={t('domainKnowledge.wikiReader.inPageToc')}>
      <div className={styles.tocHeader}>
        <span>{t('domainKnowledge.wikiReader.inPageToc')}</span>
        <button type="button" aria-expanded={visible} aria-controls={listId} onClick={() => setVisible(!visible)}>
          {t(visible ? 'domainKnowledge.wikiReader.tocHide' : 'domainKnowledge.wikiReader.tocShow')}
        </button>
      </div>
      <ul id={listId} className={styles.entries} hidden={!visible}>
        <li><div className={styles.section}>{anchor(ARTICLE_START, t('domainKnowledge.wikiReader.tocStart'))}</div></li>
        {sections.map(renderSection)}
      </ul>
    </nav>
  );
}
