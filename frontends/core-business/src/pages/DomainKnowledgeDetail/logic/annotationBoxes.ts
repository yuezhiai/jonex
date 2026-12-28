import type { LogicDocumentChunkSpans } from '@/api/logicEngine';

export interface AnnotationQuoteEntry {
  quote: string;
  ruleId: string;
  title: string;
  decision?: string;
}

export interface AnnotationBoxRule {
  ruleId: string;
  title: string;
  decision?: string;
}

export interface AnnotationBox {
  bbox: number[];
  rules: AnnotationBoxRule[];
}

const normalizeText = (text: string) => text.replace(/\s+/g, '').toLowerCase();

/**
 * 引文 → span → bbox：先把引文在解析文本里定位成区间，与 span 的 text_start/text_end 求交；
 * image/table 这类没有 text 偏移的 span 用 span 原文与引文做（去空白后的）包含匹配兜底。
 * 同一个 span 出现在多个 chunk 里（同 bbox）→ 按 bbox 合并、规则取并集。
 */
export function buildAnnotationBoxes(
  docSpans: LogicDocumentChunkSpans[],
  quoteEntries: AnnotationQuoteEntry[],
  docText = '',
): AnnotationBox[] {
  if (!docSpans.length || !quoteEntries.length) return [];
  const starts: number[] = [];
  let cursor = 0;
  for (const chunk of docSpans) {
    starts.push(cursor);
    cursor += chunk.content.length + 1; // parsed_text 是 chunk 以 \n 拼接
  }
  const quoteRanges: Array<{
    start: number; end: number; ruleId: string; title: string; decision?: string; quoteNorm: string;
  }> = [];
  for (const entry of quoteEntries) {
    const quote = (entry.quote || '').trim();
    if (quote.length < 2) continue;
    const quoteNorm = normalizeText(quote);
    let found = false;
    if (docText) {
      let from = 0;
      for (;;) {
        const at = docText.indexOf(quote, from);
        if (at < 0) break;
        found = true;
        quoteRanges.push({
          start: at, end: at + quote.length,
          ruleId: entry.ruleId, title: entry.title, decision: entry.decision, quoteNorm,
        });
        from = at + Math.max(1, quote.length);
      }
    }
    if (!found) {
      quoteRanges.push({
        start: -1, end: -1,
        ruleId: entry.ruleId, title: entry.title, decision: entry.decision, quoteNorm,
      });
    }
  }
  if (!quoteRanges.length) return [];
  const byBox = new Map<string, { bbox: number[]; rules: Map<string, AnnotationBoxRule> }>();
  docSpans.forEach((chunk, index) => {
    const base = starts[index] || 0;
    for (const span of chunk.spans) {
      let hits: typeof quoteRanges = [];
      if (docText && span.textStart != null && span.textEnd != null) {
        const s0 = base + span.textStart;
        const s1 = base + span.textEnd;
        hits = quoteRanges.filter((range) => range.start >= 0 && s0 < range.end && range.start < s1);
      }
      if (!hits.length && span.text) {
        const spanNorm = normalizeText(span.text);
        if (spanNorm.length >= 2) {
          hits = quoteRanges.filter((range) => range.quoteNorm.length >= 2
            && (range.quoteNorm.includes(spanNorm) || spanNorm.includes(range.quoteNorm)));
        }
      }
      if (!hits.length) continue;
      const key = span.bbox.join(',');
      let box = byBox.get(key);
      if (!box) {
        box = { bbox: span.bbox, rules: new Map() };
        byBox.set(key, box);
      }
      for (const hit of hits) {
        if (!box.rules.has(hit.ruleId)) {
          box.rules.set(hit.ruleId, { ruleId: hit.ruleId, title: hit.title, decision: hit.decision });
        }
      }
    }
  });
  return Array.from(byBox.values()).map((box) => ({ bbox: box.bbox, rules: Array.from(box.rules.values()) }));
}
