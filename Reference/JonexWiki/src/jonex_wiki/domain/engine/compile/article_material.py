"""Collect known facts, narrow original excerpts and source assets for writing."""

from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
import json
import hashlib
from pathlib import PurePosixPath
import re
import sqlite3

from jonex_wiki.domain.engine.compile.source_prep.blocks import locate_parser_items
from jonex_wiki.domain.engine.compile.table_navigation import full_table_path


_FIGURE = re.compile(r"(?:图|fig(?:ure)?[.]?)\s*(\d+(?:\s*[.－–—-]\s*\d+)*)", re.I)
_TABLE = re.compile(r"(?:表|table)\s*(\d+(?:\s*[.－–—-]\s*\d+)+)", re.I)
_SOURCE = "sources/articles/"


def _numbers(pattern, text):
    return {tuple(re.findall(r"\d+", match)) for match in pattern.findall(text)}


def _table_excerpt(text):
    """Use the logical rows for writing. Leave native metadata and formatting in the full table."""
    rows = [line for line in text.splitlines() if line.lstrip().startswith("|")]
    if not rows:
        return text[:2800]
    body = "\n".join(rows)
    if len(body) <= 2800:
        return body
    # Native sheets prepend a row number, including on footnotes and exceptions.
    note = re.compile(r"^\s*\|\s*(?:\d+\s*\|\s*)?(?:\(?[a-z0-9]\)|[*†‡]|notes?\b|limitations?\b|注|说明|局限)", re.I)
    notes = [line for line in rows[-20:] if note.match(line) and line not in rows[:8]]
    tail = "\n".join(notes[:3])[:1200]
    head = "\n".join(rows[:8])[:2797 - len(tail)]
    return head + "\n…" + ("\n" + tail if tail else "")


def _missing_spans(first, last, covered):
    for start, end in sorted(covered):
        if end <= first or start >= last:
            continue
        if first < start:
            yield first, start
        first = max(first, end)
        if first >= last:
            return
    if first < last:
        yield first, last


def collect_article_material(bundle, *, registered, table_briefs=None, effective=None):
    """Read a sealed source candidate once. Locations refer to its canonical text."""
    bundle = bundle.resolve()
    replacements, span_changes = effective or ({}, {})

    def read(relative):
        file = (bundle / relative).resolve()
        if relative not in registered or not file.is_relative_to(bundle):
            return ""
        if relative in replacements:
            return replacements[relative]
        try:
            return file.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ""

    def objects(relative, key):
        body = read(relative)
        return json.loads(body).get(key, []) if body else []

    sources, units, spans = {}, defaultdict(list), defaultdict(list)
    references = defaultdict(list)
    if "catalog.sqlite" in registered:
        with closing(sqlite3.connect((bundle / "catalog.sqlite").as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            sources.update({sid: (title, path) for sid, title, path in db.execute(
                "SELECT id,title,path FROM objects WHERE kind='source' AND path IS NOT NULL")})
            for sid, uid, title, first, last in db.execute(
                "SELECT u.source_id,u.id,o.title,u.start_char,u.end_char FROM units u "
                "JOIN objects o ON o.id=u.id AND o.kind='unit' ORDER BY u.source_id,u.start_char"
            ):
                units[sid].append((uid, title, first, last))
            for sid, first, last, page in db.execute(
                    "SELECT source_id,start_char,end_char,page_number FROM source_page_spans ORDER BY start_char"):
                spans[sid].append((first, last, page))
            for uid, path in db.execute(
                "SELECT c.unit,o.path FROM context_tasks c JOIN units a ON a.id=c.unit "
                "JOIN units b ON b.id=c.target AND a.source_id=b.source_id AND a.source_revision=b.source_revision "
                "JOIN objects o ON o.id=b.id AND o.kind='unit' WHERE c.kind='explicit_reference' "
                "AND c.required=1 AND c.unit<>c.target ORDER BY c.id"
            ):
                if path in registered:
                    references[uid].append(path)

    docs = {}
    for source in objects("sources/registry.json", "sources"):
        sid = source["source_id"]
        sources.setdefault(sid, (sid, f"{_SOURCE}{sid}.md"))
        docs[source["document_id"]] = sid
    tables, figures, facts = defaultdict(list), defaultdict(list), defaultdict(dict)
    resources = objects("query/resources.json", "objects")
    labels = {r["document_id"]: r.get("label", "") for r in resources if r.get("kind") == "document"}
    source_labels = {sid: labels.get(doc) for doc, sid in docs.items()}
    for row in resources:
        sid = docs.get(row.get("document_id"))
        if sid and row.get("kind") == "table" and row.get("table_id"):
            table = full_table_path(sid, row["table_id"])
            if text := read(table):
                sample = _table_excerpt(text)
                title = row.get("label") or "Table"
                checksum = hashlib.sha256(text.encode()).hexdigest()
                tables[sid].append((table, row["table_id"], title,
                                    (row.get("native_locator") or {}).get("page_number"), sample, checksum))
                if table_briefs is not None:
                    sheet = re.search(r"^工作表：(.*)$", text, re.M)
                    table_briefs[sid].append({"id": row["table_id"], "source_id": sid,
                                              "source": labels.get(row["document_id"], ""),
                                              "sheet": sheet[1].strip() if sheet else "",
                                              "title": title, "outline": sample, "_content_sha256": checksum})
    for item in objects("query/media_catalog.json", "assets"):
        if item.get("path") in registered and (item.get("caption") or item.get("source_marker")):
            figures[item["source_path"]].append(item)

    records = defaultdict(list)
    for line in read("claims/index.jsonl").splitlines():
        if not line.strip():
            continue
        claim = json.loads(line)
        for loc in claim.get("source_locations", ()):
            if loc.get("status") == "located":
                key = loc["source_id"], loc["start_char"], loc["end_char"]
                if identifier := claim.get("fact_id") or claim.get("record_id"):
                    records[key].append(identifier)
                facts[key[0]].setdefault(key[1:], loc.get("group"))

    for sid, (name, path) in sources.items():
        raw = read(path)
        if not raw and not tables[sid]:
            continue
        digest = read(f"sources/digests/{PurePosixPath(path).stem}.json")
        chunks = json.loads(digest).get("source_metadata", {}).get("chunks", ()) if digest else ()
        times = [(a, b, row["time_start"]) for a, b, row in locate_parser_items(raw, chunks)
                 if type(row.get("time_start")) in {int, float} and row["time_start"] >= 0] if chunks else []
        pages = spans[sid]
        # Join mechanical continuations of one chapter. Keep independent headings separate.
        sections = []
        for uid, title, first, last in units[sid]:
            # A punctuation-only OCR heading with no words under it does not
            # start a reader article. Keep the entire span in the preceding one.
            fragment = (not re.search(r"\w", title.rsplit(" · ", 1)[-1])
                        and not re.search(r"\w{2}", raw[first:last]))
            if sections and (fragment or (sections[-1]["title"] == title and sections[-1]["end"] == first)):
                sections[-1]["end"] = last
                sections[-1]["followups"].extend(references[uid])
            else:
                sections.append(dict(title=title, start=first, end=last, followups=list(references[uid])))
        if not sections:
            sections.append(dict(title=name, start=0, end=len(raw), followups=[]))
        starts = [section["start"] for section in sections]
        rows = defaultdict(list)
        located = facts[sid]
        for (a, b), group in sorted(located.items()):
            if 0 <= a < b <= len(raw):
                rows[max(0, bisect_right(starts, a) - 1)].append((a, b, group))
        placed = set()
        included_tables = set()
        for i, section in enumerate(sections):
            first, last = section["start"], section["end"]
            parts = rows[i]
            # Repeated sentences can share a record id. Keep their other occurrences in context.
            parts.extend((a, b, None) for a, b in _missing_spans(first, last, [(a,b) for a,b,_ in parts])
                         if raw[a:b].strip())
            items = []
            ordered = sorted(parts, key=lambda part: part[0])
            for n, (a, b, group) in enumerate(ordered):
                if group is None and n + 1 < len(ordered) and ordered[n + 1][0] >= b:
                    # Reattach an unindexed prefix such as a section number to its sentence.
                    group = ordered[n + 1][2]
                fragment = ""
                page = bisect_right(pages, (a, len(raw) + 1, float("inf"))) - 1
                if page >= 0 and a < pages[page][1]:
                    fragment = f"#page={pages[page][2]}"
                for left, right, seconds in times:
                    if left <= a < right:
                        fragment = f"#t={seconds:.6f}".rstrip("0").rstrip(".")
                        break
                previous = items[-1] if items else None
                if (previous and previous["fragment"] == fragment and group is not None
                        and group == previous["group"] and b - previous["start"] <= 2400
                        and not raw[previous["end"]:a].strip()):
                    previous["records"].extend(records.get((sid, a, b), ()))
                    previous["end"] = max(b, previous["end"])
                    continue
                items.append(dict(kind="claim" if group is not None else "excerpt", path=path, fragment=fragment,
                                  source=sid, start=a, end=b, group=group, records=list(records.get((sid, a, b), ()))))
            for item in items:
                start, stop = item["start"], item["end"]
                excerpt = raw[start:stop]
                for change in reversed(span_changes.get(sid, ())):
                    a = change["start"]
                    b = a + len(change["original"])
                    if a < stop and b >= start:
                        excerpt = (excerpt[:max(0,a-start)] + (change["value"] if a >= start else "")
                                   + excerpt[max(0,b-start):])
                item["text"] = excerpt.strip()
                if span_changes.get(sid) and item["text"] != raw[start:stop].strip():
                    # Used solely to compare the old automatic input. Never sent to the writer.
                    item["_prior_text"] = raw[start:stop].strip()
            cue = section["title"] + "\n" + "\n".join(item["text"] for item in items)
            labels = _numbers(_TABLE, cue)
            for target, table_id, label, page, sample, checksum in tables[sid]:
                if (len(sections) == 1 or labels & _numbers(_TABLE, label)
                        or (i == len(sections) - 1 and table_id not in included_tables)
                        or any(row["fragment"] == f"#page={page}" for row in items)
                        or (not located and i == 0)):
                    included_tables.add(table_id)
                    items.append(dict(kind="table", text=sample, path=target, fragment="",
                                      label=label, source=sid, table_id=table_id, _content_sha256=checksum))
            images = []
            for image in figures[path]:
                if image["path"] in placed:
                    continue
                caption = (image.get("caption") or "").strip()
                marker = image.get("source_marker")
                numbers = _numbers(_FIGURE, caption)
                hit = next((n for n, item in enumerate(items, 1) if marker and marker in item["text"]), None)
                if not hit and caption:
                    hit = next((n for n, item in enumerate(items, 1)
                                if numbers & _numbers(_FIGURE, item["text"]) or caption in item["text"]), None)
                if hit:
                    placed.add(image["path"])
                    images.append({"path": image["path"], "caption": caption or image.get("label") or name,
                                   "evidence": hit})
                    item = items[hit - 1]
                    if marker and item["text"] == f"![]({marker})":
                        item["kind"] = "image"
                        item["text"] = caption or image.get("label") or name
            if items:
                yield {"title": section["title"], "source_label": source_labels.get(sid) or name,
                       "seed": f"{path}#{first}", "items": items, "figures": images,
                       "followups": list(dict.fromkeys(section["followups"]))}
