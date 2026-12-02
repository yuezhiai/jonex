"""Project article citations to verified locations in a published source."""
import hashlib
import json
import math
import re
from urllib.parse import parse_qs, urlsplit

from jonex_wiki.domain.engine.compile.source_prep.blocks import _item_text
from jonex_wiki.domain.reading.direct_file_evidence import _metadata


_QUOTE = re.compile(r"[“「『]([^”」』\n]{10,160})[”」』]")
_PAGE = re.compile(r"第\s*([0-9]{1,7})\s*页")
_PRINTED_PAGE = re.compile(r"^[#\s]*(?:原件|教材|印刷)?\s*第\s*([0-9]{1,7})\s*页[：:\s]*$")
_TIME = re.compile(r"(?<![0-9:])(?:[0-9]{1,2}:)?[0-9]{1,2}:[0-5][0-9](?![0-9:])")


def _unique_start(body, text, start, end):
    offset = body.find(text, start, end)
    return offset if offset >= 0 and body.find(text, offset + 1, end) < 0 else None


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _source_items(access, source_id):
    original = access.article(source_id)
    if not original:
        return "", []
    body = access.read_text(original)
    slug = original.removeprefix("sources/articles/").removesuffix(".md")
    digest_path = f"sources/digests/{slug}.json"
    if digest_path not in access.files:
        return body, []
    digest = json.loads(access.read_text(digest_path))
    if digest.get("source_id") != source_id:
        return body, []
    rows = {}
    for chunk in digest.get("source_metadata", {}).get("chunks", []):
        meta = chunk.get("metadata") or {}
        start, end = meta.get("char_start"), meta.get("char_end")
        snapshot = meta.get("snapshot_text")
        if not (isinstance(snapshot, str) and type(start) is int and type(end) is int
                and 0 <= start < end <= len(body) and body[start:end] == snapshot):
            start, end = 0, len(body)
        for span in meta.get("source_locations") or [meta]:
            page, time = span.get("page_number"), span.get("time_start")
            page = page if type(page) is int and page > 0 else None
            time = time if _number(time) and time >= 0 else None
            raw = span.get("raw_item") or meta.get("raw_item")
            if (page is None and time is None) or not isinstance(raw, dict):
                continue
            text = _item_text(dict(raw)).strip()
            if not text:
                continue
            offset = _unique_start(body, text, start, end)
            if offset is None and (start or end < len(body)):
                # A parser block may cross two packed chunk boundaries.
                offset = _unique_start(body, text, 0, len(body))
            if offset is not None:
                rows[(offset, offset + len(text), page, time)] = span
    return body, sorted(rows.items(), key=lambda item: item[0][0])


def locate_article_source(access, source_id, target, href, label, cache):
    if source_id not in cache:
        cache[source_id] = _source_items(access, source_id)
    body, rows = cache[source_id]
    if not rows:
        return {}
    start, end = 0, len(body)
    is_section = target.startswith("wiki/source-articles/")
    if is_section:
        scope = _metadata(access.read_text(target)).get("scope") or {}
        start, end = scope.get("article_start"), scope.get("article_end")
        if not (type(start) is int and type(end) is int and 0 <= start < end <= len(body)
                and hashlib.sha256(body.encode()).hexdigest() == scope.get("article_sha256")):
            return {}
    candidates = [(bounds, span) for bounds, span in rows if bounds[0] < end and bounds[1] > start]
    fragment = parse_qs(urlsplit(href).fragment)
    pages, times = fragment.get("page", []), fragment.get("t", [])
    seconds_hint = float(times[0]) if len(times) == 1 and re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,6})?", times[0]) else None
    seconds = None
    quote = None
    highlight_block = is_section
    timestamp = _TIME.search(label) if any(bounds[3] is not None for bounds, _ in candidates) else None
    if len(pages) == 1 and re.fullmatch(r"[0-9]{1,8}", pages[0]):
        candidates = [item for item in candidates if item[0][2] == int(pages[0])]
    elif seconds_hint is not None or timestamp:
        if seconds_hint is None:
            seconds = 0
            for value in timestamp[0].split(":"):
                seconds = seconds * 60 + int(value)
        else:
            seconds = seconds_hint
        candidates = [item for item in candidates
                      if item[0][3] is not None and _number(item[1].get("time_end"))
                      and item[0][3] <= seconds < item[1]["time_end"]]
    elif match := _QUOTE.search(label):
        quote = match[1]
        candidates = [item for item in candidates if match[1] in body[item[0][0]:item[0][1]]]
        if len(candidates) != 1:
            return {}
    elif requested := _PAGE.search(label):
        physical = {bounds[2] for bounds, _ in candidates if bounds[2] is not None
                    and (marker := _PRINTED_PAGE.fullmatch(body[bounds[0]:bounds[1]]))
                    and requested[1] == marker[1]}
        if len(physical) != 1:
            return {}
        candidates = [item for item in candidates if item[0][2] in physical]
    elif not is_section and len({item[0][2:] for item in candidates}) != 1:
        return {}
    if not candidates:
        return {}
    (a, b, page, time), span = candidates[0]
    if quote is not None:
        hit = _unique_start(body, quote, max(a, start), min(b, end))
        if hit is None:
            return {}
        a, b = hit, hit + len(quote)
        highlight_block = True
    a, b = max(a, start), min(b, end, max(a, start) + 900)
    neighbors = [bounds for bounds, _ in rows if bounds[2:] == (page, time)]
    left = max(a - 450, min(bounds[0] for bounds in neighbors))
    right = min(b + 450, max(bounds[1] for bounds in neighbors))
    location = {
        "context_segments": [
            {"text": body[x:y], "highlight": mark}
            for x, y, mark in ((left, a, False), (a, b, highlight_block), (b, right, False)) if x < y
        ],
    }
    if page is not None:
        location["page_number"] = page
        box = span.get("bbox")
        if (highlight_block and isinstance(box, (list, tuple)) and len(box) == 4
                and all(_number(v) and 0 <= v <= 1000 for v in box)
                and box[0] < box[2] and box[1] < box[3]):
            location["spans"] = [{"page_idx": page - 1, "bbox": box, "origin": "top-left"}]
    if time is not None:
        location["time_start"] = seconds if seconds is not None else time
        stop = span.get("time_end")
        if _number(stop) and stop > location["time_start"]:
            location["time_end"] = stop
    return location
