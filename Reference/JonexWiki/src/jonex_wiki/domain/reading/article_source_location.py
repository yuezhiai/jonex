"""Project article citations to verified locations in a published source."""
import hashlib
import json
import math
import re
from urllib.parse import parse_qs, urlsplit

from jonex_wiki.domain.engine.compile.source_prep.blocks import locate_parser_items, unique_source_start
from jonex_wiki.domain.reading.direct_file_evidence import _metadata


_QUOTE = re.compile(r"[“「『]([^”」』\n]{10,160})[”」』]")
_PAGE = re.compile(r"第\s*([0-9]{1,7})\s*页")
_PRINTED_PAGE = re.compile(r"^[#\s]*(?:原件|教材|印刷)?\s*第\s*([0-9]{1,7})\s*页[：:\s]*$")
_TIME = re.compile(r"(?<![0-9:])(?:[0-9]{1,2}:)?[0-9]{1,2}:[0-5][0-9](?![0-9:])")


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
    # Digests describe parser coordinates in the pinned source generation.
    # Locate their original anchors first, then move them into current text.
    old, offsets = body, None
    if access.fact_view is not None:
        from jonex_wiki.adapters.fact_overlay import _base, _slices, descriptor
        from jonex_wiki.domain.engine.compile.effective_material import _SpanOffsets
        info = descriptor(access.fact_view).get(source_id)
        if info:
            base = _base(access.fact_view)
            old = base.read_text(original)
            offsets = _SpanOffsets(_slices(source_id, info, old, body))
    digest = json.loads(access.read_text(digest_path, structural=True))
    if digest.get("source_id") != source_id:
        return body, []
    rows = {}
    chunks = digest.get("source_metadata", {}).get("chunks", [])
    for start, end, span in locate_parser_items(old, chunks):
        if offsets is not None:
            start, end = offsets.move(start), offsets.move(end, end=True)
        page, time = span.get("page_number"), span.get("time_start")
        page = page if type(page) is int and page > 0 else None
        time = time if _number(time) and time >= 0 else None
        if page is not None or time is not None:
            rows[(start, end, page, time)] = span
    return body, sorted(rows.items(), key=lambda item: item[0][0])


def locate_article_source(access, source_id, target, href, label, cache):
    if source_id not in cache:
        cache[source_id] = _source_items(access, source_id)
    body, rows = cache[source_id]
    start, end = 0, len(body)
    is_section = target.startswith("wiki/source-articles/")
    if is_section:
        scope = _metadata(access.read_text(target, structural=True)).get("scope") or {}
        start, end = scope.get("article_start"), scope.get("article_end")
        original_body, offsets = body, None
        if access.fact_view is not None:
            from jonex_wiki.adapters.fact_overlay import _base, descriptor, move_map
            info = descriptor(access.fact_view).get(source_id)
            if info:
                original_body = _base(access.fact_view).read_text(access.article(source_id))
                offsets = move_map(info)
        if not (type(start) is int and type(end) is int and 0 <= start < end <= len(original_body)
                and hashlib.sha256(original_body.encode()).hexdigest() == scope.get("article_sha256")):
            return {}
        if offsets is not None:
            start, end = offsets.move(start), offsets.move(end, end=True)
    candidates = [(bounds, span) for bounds, span in rows if bounds[0] < end and bounds[1] > start]
    fragment = parse_qs(urlsplit(href).fragment)
    # New articles point into the registered original. Page/time are derived from its parser
    # ranges, never from arbitrary text or a model-provided page number.
    if "span" in fragment:
        match = re.fullmatch(r"(\d{1,10})-(\d{1,10})", fragment["span"][0])
        if not match or len(fragment["span"]) != 1:
            return {}
        a, b = map(int, match.groups())
        if not start <= a < b <= end:
            return {}
        containing = next((entry for entry in candidates if entry[0][0] <= a < entry[0][1]), None)
        (_, _, page, time), span = containing or ((a, b, None, None), {})
        b = min(b, a + 2400)
        return _context(body, a, b, page, time, span, True, max(start, a - 160), min(end, b + 160))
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
        hit = unique_source_start(body, quote, max(a, start), min(b, end))
        if hit is None:
            return {}
        a, b = hit, hit + len(quote)
        highlight_block = True
    a, b = max(a, start), min(b, end, max(a, start) + 900)
    neighbors = [bounds for bounds, _ in rows if bounds[2:] == (page, time)]
    left = max(a - 450, min(bounds[0] for bounds in neighbors))
    right = min(b + 450, max(bounds[1] for bounds in neighbors))
    return _context(body, a, b, page, time, span, highlight_block, left, right, seconds)


def _context(body, a, b, page, time, span, highlight_block, left, right, seconds=None):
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
