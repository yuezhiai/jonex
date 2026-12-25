"""Compile-time page graph + link/mention index for the reading API.

The platform used to build "what links here" at request time by scanning the
published ``wiki/*.md`` tree and re-parsing every frontmatter.  This module
moves that work into the compile step so the result becomes part of the
published bundle (``indexes/links.json`` and the ``page_graph`` block of
``query/navigation.json``) and is shared by the standalone service and the
platform integration.

The rendered frontmatter is the engine's own machine-written record (see
``rendering._render_page``): ``links``/``related``/``source_ids`` are
single-line JSON arrays and ``version`` is a bare integer, so they are parsed
with ``json.loads`` exactly like ``page_source_ids_from_markdown`` already
does.  Titles and aliases come from the structured ``page_index`` instead.

Two edge kinds, matching the platform frontend blue-link contract
(``wikiMarkdown.autoLinkMentions``):

- ``link``: a page's ``links[].target_id`` (compile-time navigation edges),
  reversed into in-links.
- ``mention``: the first occurrence of another page's title/alias inside a
  page body (>= 3 chars; ASCII names require word boundaries).

Raw content pages (keep-and-search) never enter the reading tree, so they are
excluded from the backlink index — the same prefixes the platform adapter used
to filter at runtime, now centralized for compile + read reuse.
"""

from __future__ import annotations

import json
import re
from zlib import crc32
from collections import Counter, defaultdict
from itertools import pairwise
from typing import Any, Dict, List, Tuple

from jonex_wiki.domain.engine.models.query_models import PageIndexEntry

# Raw content pages produced by the parser/compiler (full-article splits,
# complete-table cells, source-evidence spans).  They are searchable but do not
# appear in the Wiki reading tree, so they are excluded from backlinks.
RAW_PAGE_PREFIXES: Tuple[str, ...] = (
    "source-articles/",
    "raw-tables/",
    "source-evidence/",
)

_MENTION_MIN_LEN = 3

_FIELD_RE = re.compile(r"^(links|related|source_ids|version):\s*(.*?)\s*$", re.MULTILINE)
_ASCII_WORD = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789")
_WORDS = re.compile(r"[A-Za-z0-9]+")
_PROTECTED = re.compile(r"\[[^\]]*\]\([^)]*\)|`[^`]*`")
_FENCE = re.compile(r"^\s*```")
_HEADING = re.compile(r"^\s*#{1,6}\s")
_WIKILINK = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]*)?\]\]")
_LEGACY_DIGITS = 2048 // 4


def _mention_filter(text: str) -> int:
    """Stable 2048-bit trigram filter: false positives only cause extra reads.

    Every literal match contains every trigram of its name. Store their bits
    so a new title/alias can find possible old pages without opening every
    Markdown file. Exact matching below remains the authority.
    """
    value = 0
    for gram in {text[i:i + 3] for i in range(len(text) - 2)}:
        value |= 1 << (crc32(gram.encode("utf-8")) & 2047)
    return value


def _literal_mention_matches(text: str, name: str, ascii_name: bool) -> bool:
    """Match the old escaped literal with its exact ASCII boundary rule."""
    position = text.find(name)
    if not ascii_name:
        return position >= 0
    while position >= 0:
        end = position + len(name)
        if ((position == 0 or text[position - 1] not in _ASCII_WORD)
                and (end == len(text) or text[end] not in _ASCII_WORD)):
            return True
        position = text.find(name, position + 1)
    return False


def _visible_segments(body):
    """Use exactly the same boundaries for indexing and literal matching."""
    in_fence = False
    for line in body.splitlines():
        if _FENCE.match(line):
            in_fence = not in_fence
        elif not in_fence and not _HEADING.match(line):
            yield from filter(None, _PROTECTED.split(line))


def _wiki_targets(body):
    for match in _WIKILINK.finditer(body):
        target = match.group(1).strip().split("#")[0]
        if target:
            yield target if target.endswith(".md") else target + ".md"


def _filter_value(body, words, links):
    """Keep legacy trigrams in the low 2048 bits, add bounded exact-token hints.

    Every ASCII name match has whole ASCII words, even for hyphenated names.
    A wiki link, in contrast, matches a normalized path, even inside a heading.
    Collisions can only add candidates. Use the legacy form on oversized pages.
    """
    bits = _mention_filter(body)
    if len(words) > 512 or len(links) > 512:
        return format(bits, "x")
    keys = {crc32(word.encode()) for word in words}
    keys.update(crc32(("#" + target).encode()) for target in links)
    if len(keys) > 512:
        return format(bits, "x")
    return "1" + "".join(f"{key:08x}" for key in sorted(keys)) + f"{bits:0512x}"


def _adjacency(segment):
    """Necessary adjacent ASCII word pairs, including punctuation in between."""
    value = 0
    previous = None
    for match in _WORDS.finditer(segment):
        if previous is not None:
            value |= 1 << (crc32(segment[previous.start():match.end()].encode()) & 2047)
        previous = match
    return value


def _name_targets(reading_names):
    names = defaultdict(set)
    for path, (title, aliases) in reading_names.items():
        for name in (title, *aliases):
            name = (name or "").strip()
            if len(name) >= _MENTION_MIN_LEN:
                names[name].add(path)
    return names


def _resolve_terms(names, changed_targets, filters, terms, paths):
    """Only lossless terms create edges. Fingerprints exclusively reject candidates."""
    tokens, phrases, literal = set(), defaultdict(list), set()
    for name in names:
        if _WORDS.fullmatch(name):
            tokens.add(name)
            continue
        words = _WORDS.findall(name) if name.isascii() else []
        if words:
            phrases[max(words, key=len)].append((_mention_filter(name), _adjacency(name)))
        else:
            literal.add(_mention_filter(name))
    scanned, hits, links = set(), defaultdict(set), defaultdict(set)
    for path in paths:
        vocabulary, adjacency, targets = terms[path]
        words = vocabulary.split()
        bits = int(filters[path][-_LEGACY_DIGITS:], 16)
        pairs = int(adjacency, 16)
        if (any(bits & mask == mask for mask in literal)
                or any(bits & mask == mask and pairs & pair == pair
                       for word in words for mask, pair in phrases.get(word, ()))):
            scanned.add(path)
            continue
        for name in tokens.intersection(words):
            hits[name].add(path)
        for target in changed_targets.intersection(targets):
            links[target].add(path)
    return scanned, hits, links


def _scan_old_pages(names, changed_targets, filters, unchanged):
    """Only a new name or explicit link can add an edge from an unchanged page."""
    indexed = defaultdict(set)
    literal = set()
    legacy = set()
    for name in names:
        mask = _mention_filter(name)
        legacy.add(mask)
        words = _WORDS.findall(name) if name.isascii() else []
        if words:
            indexed[crc32(max(words, key=len).encode())].add(mask)
        else:
            literal.add(mask)
    for target in changed_targets:
        indexed[crc32(("#" + target).encode())].add(0)
        legacy.add(_mention_filter(target.removesuffix(".md")))
    cache = {}
    for path in unchanged:
        raw = filters[path]
        if raw not in cache:
            bits = int(raw[-_LEGACY_DIGITS:], 16)
            prefix = raw[:-_LEGACY_DIGITS]
            if prefix.startswith("1") and (len(prefix) - 1) % 8 == 0:
                hits = any(bits & mask == mask for mask in literal)
                if not hits:
                    hits = any(bits & mask == mask
                               for i in range(1, len(prefix), 8)
                               for mask in indexed.get(int(prefix[i:i+8], 16), ()))
            else:
                hits = any(bits & mask == mask for mask in legacy)
            cache[raw] = hits
        if cache[raw]:
            yield path


def is_raw_page(path: str) -> bool:
    """True for directory pages and raw keep-and-search content pages."""
    return (
        path == "index.md"
        or path.endswith("/index.md")
        or path.startswith(RAW_PAGE_PREFIXES)
    )


def _parse_frontmatter_fields(md: str) -> Dict[str, Any]:
    """Extract ``links``/``related``/``source_ids``/``version`` from the
    rendered frontmatter.  Unparseable fields fall back to empty values."""
    result: Dict[str, Any] = {
        "links": [],
        "related": [],
        "source_ids": [],
        "version": 0,
    }
    if not md.startswith("---"):
        return result
    fence = md.find("\n---", 3)
    if fence < 0:
        return result
    for key, raw_value in _FIELD_RE.findall(md, 0, fence):
        try:
            result[key] = json.loads(raw_value)
        except (ValueError, TypeError):
            continue
    return result


def _strip_frontmatter(md: str) -> str:
    """Return the body after the first YAML frontmatter block (``---``)."""
    if not md.startswith("---"):
        return md
    lines = md.splitlines()
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[i + 1 :])
    return md


def _items(field):
    from jonex_wiki.domain.engine.json_artifacts import DeferredPartitionField
    return field.iter_items() if isinstance(field, DeferredPartitionField) else field.items()


def _keys(field):
    from jonex_wiki.domain.engine.json_artifacts import DeferredPartitionField
    return field.member_keys() if isinstance(field, DeferredPartitionField) else field.keys()


def _sorted_unique(values):
    return all(a < b for a, b in pairwise(values))


def build_page_graph_and_links(
    page_index: Dict[str, PageIndexEntry],
    rendered: Dict[str, str],
    *,
    previous: Dict[str, Any] | None = None,
    previous_page_index: Dict[str, PageIndexEntry] | None = None,
    changed_paths: set[str] | None = None,
    unchanged_keys: dict[str, set[str]] | None = None,
) -> Dict[str, Any]:
    """Build ``{"page_graph", "in_links", "mentions"}`` from the corpus.

    ``page_index`` is the full published page index (raw pages included).
    ``rendered`` is ``path -> rendered markdown (with frontmatter)``.
    """
    reading: Dict[str, PageIndexEntry] = {
        path: entry for path, entry in page_index.items() if not is_raw_page(path)
    }
    prior_index = previous_page_index or {}
    previous_names = getattr(prior_index, "projections", None)
    if previous_names is None:
        old_reading = {path: (entry.title, tuple(entry.aliases))
                       for path, entry in prior_index.items() if not is_raw_page(path)}
    else:
        old_reading = {path: names for path, names in previous_names.items() if not is_raw_page(path)}
    reading_names = {path: (entry.title, tuple(entry.aliases)) for path, entry in reading.items()}
    from jonex_wiki.domain.engine.json_artifacts import DeferredPartitionField
    old_filters = (previous or {}).get("mention_filters") or {}
    old_terms = (previous or {}).get("mention_terms") or {}
    old_hits = (previous or {}).get("mention_name_hits")
    incremental = (previous is not None and previous_page_index is not None
                   and changed_paths is not None and isinstance(old_hits, (dict, DeferredPartitionField))
                   and "mentions" in previous and "in_links" in previous
                   and old_reading.keys() <= set(_keys(old_filters)))
    # Rows retained from checksum-verified partitions stay immutable. A
    # posting list is copied or converted to a set only upon actual change.
    stable = defaultdict(set)
    if unchanged_keys is not None:
        unchanged_keys.clear()
    changed_targets = {path for path, entry in reading.items()
                       if path not in old_reading or reading_names[path] != old_reading[path]}
    names = _name_targets(reading_names)
    new_names = set(names)
    if incremental:
        new_names = names.keys() - _name_targets(old_reading).keys() if changed_targets else set()
    full_scan_paths = (reading.keys() & (changed_paths | (reading.keys() - old_reading.keys()))
                       if incremental else set(reading))
    unchanged = reading.keys() - full_scan_paths
    scan_paths = full_scan_paths.copy()
    name_hits, resolved_links = {}, defaultdict(set)
    same_reading = (incremental and not full_scan_paths and not changed_targets
                    and reading.keys() == old_reading.keys()
                    and reading.keys() <= set(_keys(previous.get("page_graph", {}))))
    mention_filters = ({path: value for path, value in _items(old_filters)
                        if same_reading or path in unchanged} if incremental else {})
    mention_terms = ({path: value for path, value in _items(old_terms)
                      if same_reading or path in unchanged} if incremental else {})
    stable["mention_filters"].update(mention_filters)
    stable["mention_terms"].update(mention_terms)

    def update_hits(name, sources):
        current = name_hits.get(name)
        if current is None:
            current = set()
            name_hits[name] = current
        elif isinstance(current, list):
            current = set(current)
            name_hits[name] = current
            stable["mention_name_hits"].discard(name)
        current.update(sources)

    if incremental and not same_reading:
        for name, sources in _items(old_hits):
            if name in names:
                retained = [path for path in sources if path in unchanged]
                if len(retained) == len(sources) and _sorted_unique(sources):
                    name_hits[name] = sources
                    stable["mention_name_hits"].add(name)
                else:
                    name_hits[name] = set(retained)
        if changed_targets:
            exact = unchanged.intersection(mention_terms)
            candidates, hits, resolved_links = _resolve_terms(
                new_names, changed_targets, mention_filters, mention_terms, exact)
            scan_paths.update(candidates)
            for name, sources in hits.items():
                update_hits(name, sources)
            scan_paths.update(_scan_old_pages(new_names, changed_targets, mention_filters, unchanged - exact))
    from jonex_wiki.kernel.telemetry import count_work
    count_work("reading_new_literal_names", len(new_names))
    count_work("reading_reused_literal_names", len(names) - len(new_names))
    count_work("reading_pages_previous", len(old_reading))
    count_work("reading_pages_new", len(reading.keys() - old_reading.keys()))
    count_work("reading_pages_removed", len(old_reading.keys() - reading.keys()))
    if not incremental:
        reason = ("no_parent" if previous is None else
                  "no_render_delta" if changed_paths is None else
                  "missing_name_dependencies" if old_hits is None else "missing_filters")
        count_work("reading_index_" + reason)
    else:
        count_work("reading_pages_changed", len(reading.keys() & old_reading.keys() & changed_paths))
    count_work("reading_pages_reused", len(reading) - len(scan_paths))
    count_work("reading_pages_scanned", len(scan_paths))
    # An unchanged body already has all edges to unchanged names. Only new or
    # renamed targets need matching there, even when a broad Bloom filter hits.
    count_work("reading_pages_full_scan", len(full_scan_paths))
    count_work("reading_pages_target_scan", len(scan_paths - full_scan_paths))
    count_work("reading_pages_exact_term_hits", len(set().union(*hits.values(), *resolved_links.values()))
               if incremental and changed_targets else 0)

    # 1. page_graph covers every page (raw pages remain readable), rebuilt from
    #    the engine's own rendered frontmatter.
    page_graph = dict.fromkeys(page_index)

    def graph_row(md):
        fields = _parse_frontmatter_fields(md)
        return {"version": fields["version"], "related_pages": fields["related"],
                "links": fields["links"], "source_ids": fields["source_ids"]}

    if incremental:
        for path, value in _items(previous.get("page_graph", {})):
            if path in page_index and path not in changed_paths:
                page_graph[path] = value
                stable["page_graph"].add(path)
    for path in page_index:
        if page_graph[path] is None:
            page_graph[path] = {} if path in scan_paths else graph_row(rendered.get(path, ""))

    if same_reading:
        result = {"page_graph": page_graph, "mention_filters": mention_filters, "mention_terms": mention_terms}
        for field in ("in_links", "mentions", "mention_name_hits"):
            value = previous[field]
            result[field] = dict(_items(value)) if isinstance(value, DeferredPartitionField) else value
            stable[field].update(result[field])
        if unchanged_keys is not None:
            unchanged_keys.update(stable)
        return result

    # Raw-only changes do not rescan the reading tree. In that common case
    # avoid building candidates for every title/alias in the entire KB.
    anchored = defaultdict(list)
    changed_anchored = defaultdict(list)
    if scan_paths:
        # Every literal match contains its anchor. A rare three-character
        # substring narrows candidates without changing boundary verification.
        grams = {name: {name[i:i + 3] for i in range(len(name) - 2)} for name in names}
        counts = Counter(gram for keys in grams.values() for gram in keys)
        for name in names:
            anchor = min(grams[name], key=lambda gram: (counts[gram], gram))
            anchored[anchor].append((name, name.isascii()))
            if name in new_names:
                changed_anchored[anchor].append((name, name.isascii()))
        del grams, counts

    mentions: Dict[str, List[str]] = {}
    if incremental:
        for target, sources in _items(previous.get("mentions", {})):
            if target not in reading or target in changed_targets:
                continue
            retained = [source for source in sources if source in unchanged]
            if len(retained) == len(sources) and _sorted_unique(sources):
                mentions[target] = sources
                stable["mentions"].add(target)
            else:
                mentions[target] = retained

    def extend_mentions(target, sources):
        if target in stable["mentions"]:
            mentions[target] = list(mentions[target])
            stable["mentions"].remove(target)
        mentions.setdefault(target, []).extend(sources)

    for target, sources in resolved_links.items():
        extend_mentions(target, sources)
    for path in reading:
        if path not in scan_paths:
            continue
        md = rendered.get(path, "")
        if not page_graph[path]:
            page_graph[path] = graph_row(md)
        body = _strip_frontmatter(md)
        candidates = anchored if path in full_scan_paths else changed_anchored
        used: set = set()
        words = set()
        adjacency = 0
        for segment in _visible_segments(body):
            if path in full_scan_paths and len(words) <= 512:
                words.update(_WORDS.findall(segment))
                adjacency |= _adjacency(segment)
            for gram in {segment[i:i + 3] for i in range(len(segment) - 2)}:
                for name, ascii_name in candidates.get(gram, ()):
                    if name not in used and _literal_mention_matches(segment, name, ascii_name):
                        used.add(name)
                        update_hits(name, (path,))
        # wikilinks (e.g. "## Related pages") also count as mentions, matching
        # the frontend contract.
        targets = dict.fromkeys(_wiki_targets(body))
        if path in full_scan_paths:
            mention_filters[path] = _filter_value(body, words, targets)
        if (path in full_scan_paths and len(words) <= 512 and len(targets) <= 512
                and sum(map(len, words)) + sum(map(len, targets)) <= 8192):
            mention_terms[path] = [" ".join(sorted(words)), format(adjacency, "x"), sorted(targets)]
        for target in targets:
            if target in reading:
                extend_mentions(target, (path,))

    # 2. in_links: reverse compile-time navigation edges, reading tree only.
    # Edges to a newly added target may already exist in an old page. Reverse
    # the small cached graph; body text is still read only for affected pages.
    in_links: Dict[str, List[Dict[str, str]]] = {}
    for path in reading:
        for link in page_graph[path]["links"]:
            if not isinstance(link, dict):
                continue
            target = link.get("target_id")
            if not target or target == path or target not in reading:
                continue
            entry = {"path": path}
            why_visit = link.get("why_visit")
            if why_visit:
                entry["why_visit"] = why_visit
            in_links.setdefault(target, []).append(entry)

    # Unchanged targets already retain old edges. Rebind old matches only
    # for changed targets, and add newly scanned body matches for the rest.
    for name, sources in name_hits.items():
        fresh_sources = full_scan_paths.intersection(sources)
        for target in names[name]:
            origins = sources if not incremental or target in changed_targets else fresh_sources
            if origins:
                extend_mentions(target, (source for source in origins if source != target))

    # Replace one target at a time instead of duplicating the whole reverse graph.
    for target in list(mentions):
        paths = mentions[target]
        if not paths:
            del mentions[target]
            stable["mentions"].discard(target)
        elif target not in stable["mentions"]:
            mentions[target] = sorted(set(paths))
    for target, entries in in_links.items():
        entries.sort(key=lambda e: e["path"])
    for name in list(name_hits):
        sources = name_hits[name]
        if not sources:
            del name_hits[name]
            stable["mention_name_hits"].discard(name)
        elif name not in stable["mention_name_hits"]:
            name_hits[name] = sorted(sources)
    if incremental:
        for target, entries in _items(previous.get("in_links", {})):
            if in_links.get(target) == entries:
                stable["in_links"].add(target)
    if unchanged_keys is not None:
        unchanged_keys.update(stable)
    return {"page_graph": page_graph, "in_links": in_links, "mentions": mentions,
            "mention_filters": mention_filters, "mention_terms": mention_terms,
            "mention_name_hits": name_hits}
