"""Reader labels derived from the already published article and source headings."""

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
import hashlib
from html import unescape
import json
import re
import sqlite3
import unicodedata
from urllib.parse import urlsplit

from .article_links import MARKDOWN_LINK, resolve_link

_HEADING = re.compile(r"^ {0,3}(#{1,3})[ \t]+(.+?)\s*$")
_FENCE = re.compile(r"^ {0,3}([~\x60]{3,})")
_SECTION_NUMBER = re.compile(r"^\s*(?:(?:\d+\.)+\d+\s+|\d+[.)]\s+|第[\d一二三四五六七八九十]+[章节][ \t　]+)")
_PAGE = (r"(?:(?:教材)?(?:印刷)?\s*第\s*\d+(?:\s*页)?(?:\s*[-–—至到]\s*(?:第\s*)?\d+)?\s*页"
         r"|(?:printed\s+)?p(?:age)?\.?\s*\d+(?:\s*[-–]\s*(?:p(?:age)?\.?\s*)?\d+)?)")
_PAGE_TOKEN = re.compile(_PAGE, re.I)
_LOCATOR_END = re.compile(rf"\s*[（(]{_PAGE}[）)]$", re.I)
_FILE_PREFIX = re.compile(r"^(.+?\.(?:pdf|docx?|pptx?|xlsx?|md|txt|mp4|mov|wav|html?))\s*(?:[·:：]\s*|$)", re.I)
_FORMATTING = re.compile(r"</?(?:strong|b|em|i|span|u|sub|sup)\b[^>]*>", re.I)
_SUPERSCRIPT = re.compile(r"<(sub|sup)\b[^>]*>.*?</\1\s*>", re.I)
_CONTINUED = re.compile(r"\s*(?:\(continued\)|（续）|\(续\))$", re.I)
_STRUCTURE = {
    "abstract", "background", "body", "content", "contents", "executive summary", "introduction",
    "original sources and figures", "overview", "references", "sources", "summary",
    "前言", "原文图表", "原文与图表", "原文", "参考文献", "导语", "引言", "摘要", "正文", "概述", "来源", "目录",
    "综合文章", "综合条目", "附录", "附图",
}


def heading_text(value):
    value = MARKDOWN_LINK.sub(lambda match: match[1], str(value or ""))
    value = re.sub(r"[ \t]+#+$", "", value)
    value = unescape(_FORMATTING.sub("", value))
    value = re.sub(r"^\s*[•●▪]+\s*", "", value)
    return " ".join(_CONTINUED.sub("", value.replace(" <> ", " – ")).split()).strip()


def heading_key(value):
    value = unicodedata.normalize("NFKC", heading_text(value)).casefold()
    return " ".join(_SECTION_NUMBER.sub("", value).strip(" .:：·—-").split())


def is_topic(value):
    raw = str(value or "")
    if _SUPERSCRIPT.search(raw) and not _FORMATTING.sub("", _SUPERSCRIPT.sub("", raw)).strip():
        return False
    value = heading_key(raw)
    return bool(value and value not in _STRUCTURE and any(character.isalpha() for character in value)
                and _PAGE_TOKEN.sub("", value).strip(" .…,，、/·\t"))


def _headings(markdown):
    fence = ""
    for line in markdown.splitlines():
        delimiter = _FENCE.match(line)
        if delimiter:
            marker = delimiter[1]
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not line[delimiter.end():].strip():
                fence = ""
        elif not fence and (match := _HEADING.match(line)):
            if is_topic(match[2]):
                yield len(match[1]), heading_text(match[2])


def _heading_name(value):
    return _SECTION_NUMBER.sub("", heading_text(value)).strip()


def _file_title(value, source_names):
    value = _LOCATOR_END.sub("", heading_text(value))
    if match := _FILE_PREFIX.match(value):
        rest = value[match.end():].strip()
        if is_topic(rest):
            return _heading_name(rest), False
        return match[1].rsplit(".", 1)[0], True
    for source in source_names:
        stem = re.sub(r"\.[a-zA-Z0-9]{1,6}$", "", source).strip()
        if not stem:
            continue
        if heading_key(value) == heading_key(stem):
            # A meaningful article title can legitimately equal the file stem.
            # Replacing it with the first section makes sibling articles look alike.
            return value, not is_topic(value)
        prefix = re.match(re.escape(stem) + r"\s*[·:：]\s*", value, re.I)
        if prefix:
            rest = value[prefix.end():].strip()
            if is_topic(rest):
                return _heading_name(rest), False
            return stem, True
    return value, not is_topic(value)


def _common_heading(paths):
    if not paths:
        return ()
    first, *others = paths
    for length in range(len(first), 0, -1):
        candidate = first[:length]
        if all(tuple(map(heading_key, path[:length])) == tuple(map(heading_key, candidate)) for path in others):
            return candidate
    return ()


class ReaderSourceOutline:
    """Read the publication's original heading paths and page coordinates once."""

    def __init__(self, access):
        self.access = access
        self.units = {}
        self.page_topics = {}
        self.source_names = {}
        self.source_titles = {}
        if "catalog.sqlite" not in access.files:
            return
        try:
            with closing(access.locator_db()) as db:
                self._read_index(db)
        except (OSError, TypeError, ValueError, sqlite3.Error):
            # Earlier bundles can still use their saved outline and article heading.
            self.units.clear()
            self.page_topics.clear()

    def _read_index(self, db):
        self.source_names.update(db.execute("SELECT id, title FROM objects WHERE kind='source'"))
        spans = defaultdict(list)
        for source, start, end, path, raw in db.execute(
            "SELECT u.source_id,u.start_char,u.end_char,o.path,o.payload "
            "FROM units u JOIN objects o ON o.id=u.id AND o.kind='unit' ORDER BY u.source_id,u.start_char"
        ):
            scope = json.loads(raw).get("scope") or {}
            headings = tuple(_heading_name(value) for value in (scope.get("heading_path") or ()) if is_topic(value))
            if not headings:
                labels = tuple(_heading_name(value) for value in (scope.get("section_titles") or ()) if is_topic(value))
                headings = labels if len(labels) == 1 else ()
            if headings:
                self.units[path] = (source, headings)
            spans[source].append((start, end, headings))
        starts = {source: [start for start, _, _ in rows] for source, rows in spans.items()}
        for source, page, start, end in db.execute(
            "SELECT source_id,page_number,start_char,end_char FROM source_page_spans"
        ):
            rows = spans.get(source, ())
            cursor = max(0, bisect_right(starts.get(source, ()), start) - 1)
            overlapping = []
            while cursor < len(rows) and rows[cursor][0] < end:
                first, last, headings = rows[cursor]
                cursor += 1
                if last > start:
                    overlapping.append(headings)
            common = _common_heading(overlapping)
            if common:
                self.page_topics[source, page] = common

    def source_title(self, source):
        if source not in self.source_titles:
            filename = self.source_names.get(source, "") or ""
            title = ""
            path = self.access.article(source)
            if path in self.access.files:
                try:
                    with self.access.path(path).open(encoding="utf-8") as original:
                        for _, candidate in _headings(original.read(65_536)):
                            text, placeholder = _file_title(candidate, (filename,))
                            if not placeholder and is_topic(text):
                                title = text
                                break
                except (OSError, UnicodeError):
                    pass
            self.source_titles[source] = title
        return self.source_titles[source]

    def article(self, path, title, body, sources, owners):
        headings = list(_headings(body))
        names = tuple(self.source_names.get(source, "") or "" for source in sources)
        label, placeholder = _file_title(title, names)
        main_heading = next((_heading_name(text) for level, text in headings if level in (2, 3) and is_topic(text)
                             and not re.fullmatch(r"(?:.+)?(?:编译说明|转写说明|概况)", text)), "")
        if placeholder and main_heading:
            label = main_heading
        topic_paths = defaultdict(list)
        for match in MARKDOWN_LINK.finditer(body):
            target = resolve_link(path, match[2])
            if target in self.units:
                source, topic = self.units[target]
                topic_paths[source].append(topic)
                continue
            owner = owners.get(target)
            fragment = urlsplit(match[2]).fragment if target else ""
            if owner and fragment.startswith("page=") and fragment[5:].isdigit():
                source = owner[0]
                topic = self.page_topics.get((source, int(fragment[5:])))
                if topic:
                    topic_paths[source].append(topic)

        topics = []
        source_title = ""
        if len(sources) == 1:
            source = next(iter(sources))
            source_title = self.source_title(source)
            headings = _common_heading(topic_paths.get(source))
            candidates = ([source_title] if source_title else []) + list(headings)
            seen = set()
            for name in candidates:
                key = heading_key(name)
                if not key or key in seen:
                    continue
                seen.add(key)
                digest = hashlib.sha256("\n".join((str(source), *sorted(seen))).encode()).hexdigest()[:20]
                topics.append({"key": digest, "title": name})
        return {"title": label or main_heading or heading_text(title), "heading": main_heading,
                "topics": topics, "source": source_title}



def read_legacy_topics(view, pages):
    """Retain human headings with verified article links in older reading indexes."""
    index = "articles/authored/index.md"
    if index not in view.list_entries(index):
        return None
    by_path = {page["path"]: page for page in pages if page.get("type") == "article"}
    topics = []
    node = None
    for line in view.read_text(index).splitlines():
        header = _HEADING.match(line)
        if header and len(header[1]) in (2, 3):
            node = None
            label = heading_text(header[2])
            reference = MARKDOWN_LINK.fullmatch(header[2].strip())
            nested = resolve_link(index, reference[2]) if reference else None
            if not is_topic(header[2]) or nested and nested.endswith("/index.md"):
                continue
            key = hashlib.sha256(f"{len(topics)}:{label}".encode()).hexdigest()[:20]
            node = {"id": "published-topic-" + key, "kind": "topic", "title": label, "description": "",
                    "order": len(topics), "entries": [], "children": []}
            topics.append(node)
        elif node is not None and line.lstrip().startswith(("- ", "* ")):
            match = MARKDOWN_LINK.search(line)
            target = resolve_link(index, match[2]) if match else None
            page = by_path.get(target)
            if page and all(entry["path"] != target for entry in node["entries"]):
                node["entries"].append({"path": target, "title": page["title"], "role": "article", "note": "",
                                        "category": page.get("category", ""), "order": len(node["entries"])})
    topics = [topic for topic in topics if topic["entries"]]
    if not topics:
        return None
    covered = {entry["path"] for topic in topics for entry in topic["entries"]}
    return {"version": 1, "overview": "", "topics": topics, "page_count": len(pages), "covered_count": len(covered)}
