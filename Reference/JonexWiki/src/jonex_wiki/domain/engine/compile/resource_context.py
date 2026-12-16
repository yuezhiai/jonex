"""Conservative source-only associations for figure references and table notes."""

import re

from jonex_wiki.domain.image_identity import plain

_REFERENCE = re.compile(
    r"(?<![\w])(?:fig(?:ure)?\.?|table)\s*([0-9]+(?:[.-][0-9]+)*)(?![\w])"
    r"|(?:图|表)\s*([0-9]+(?:[.-][0-9]+)*)(?![0-9])",
    re.IGNORECASE,
)
_SENTENCE_BREAK = re.compile(r"(?<=[。！？；!?])\s*|(?<=[.])\s+(?=[A-Z])|\n+")
_NOTES_MARKER = re.compile(r"(?:注(?:释)?|说明|notes?)\s*[:：]", re.IGNORECASE)
_NUMBERED_NOTE = re.compile(r"^\s*([1-9][0-9]{0,2})\s*[、.．)）]\s*\S")
_MAX_NOTE_CHARS = 4000


def _numbered_references(text):
    for match in _REFERENCE.finditer(text):
        label = match[0].lstrip().casefold()
        kind = "table" if label.startswith(("table", "表")) else "image"
        yield match, (kind, match[1] or match[2])


def numbered_figure_caption(text):
    labels = list(_numbered_references(text))
    if len(labels) == 1 and labels[0][0].start() == 0 and labels[0][1][0] == "image":
        return labels[0][1]
    return None


def _source_range(source_body, quote, page, basis):
    start = source_body.find(quote)
    if start < 0 or source_body.find(quote, start + 1) >= 0:
        return None
    return {"start_char": start, "end_char": start + len(quote), "page_number": page, "basis": basis}


def _sentence_slices(text):
    start = 0
    for boundary in [*_SENTENCE_BREAK.finditer(text), None]:
        end = len(text) if boundary is None else boundary.start()
        sentence = text[start:end].strip()
        # Keep the period in an explicit caption such as “Figure 2. Trend”.
        if boundary and re.fullmatch(r"(?:fig(?:ure)?\.?|table)\s*\d+\.", sentence, re.I):
            continue
        if sentence:
            yield sentence
        if boundary:
            start = boundary.end()


def _scoped_items(items):
    headings = []
    for item in items:
        level = item.get("text_level")
        if isinstance(level, int) and not isinstance(level, bool) and level > 0:
            headings = [(l, p) for l, p in headings if l < level]
            headings.append((level, item["position"]))
        yield tuple(headings), item


def figure_context(items, assets, source_body):
    """Bind exact sentences to unique, numbered, parser-qualified figure captions."""
    by_position = {asset["image_idx"]: asset for asset in assets}
    candidates = {}
    observations = list(_scoped_items(items))
    for scope, item in observations:
        asset = by_position.get(item["position"])
        if not asset:
            continue
        caption = asset.get("caption") or ""
        label = numbered_figure_caption(caption)
        if not label:
            continue
        candidates.setdefault((scope, label), []).append(asset)
        if asset.get("caption_source") == "verified_pdf_page_text":
            ref = _source_range(source_body, caption, asset.get("pdf_page"), "verified_pdf_page_caption")
            if ref:
                asset.setdefault("located_context", []).append(ref)
    for scope, item in observations:
        if item.get("type") not in {"text", "paragraph"} or item.get("text_level"):
            continue
        text = plain(item.get("text"), 8000)
        for sentence in _sentence_slices(text):
            labels = list(_numbered_references(sentence))
            if len(labels) != 1:
                continue
            assets_for_label = candidates.get((scope, labels[0][1]), ())
            if len(assets_for_label) != 1:
                continue
            ref = _source_range(source_body, sentence, _page_number(item), "explicit_figure_number")
            if ref:
                ranges = assets_for_label[0].setdefault("located_context", [])
                if not any(r["start_char"] == ref["start_char"] for r in ranges):
                    ranges.append(ref)


def _page_number(item):
    page = item.get("page_number")
    if type(page) is int and page > 0:
        return page
    index = item.get("page_idx")
    return index + 1 if type(index) is int and index >= 0 else None


def _normal_bbox(item):
    box = item.get("bbox")
    if (isinstance(box, (list, tuple)) and len(box) == 4
            and all(type(n) in (int, float) for n in box)
            and 0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000):
        return box
    return None


def table_note_candidates(items):
    """Keep numbered, expressly marked notes after a uniquely adjoining table.

    This identifies a reading lead and its physical page. It does not determine
    which rows, products or periods each source sentence governs.
    """
    notes = {}
    for position, item in enumerate(items[:-1]):
        if item.get("type") not in {"table", "complex_table"}:
            continue
        marker = items[position + 1]
        page, box, note_box = _page_number(item), _normal_bbox(item), _normal_bbox(marker)
        if (page is None or page != _page_number(marker) or not box or not note_box
                or not 0 <= note_box[1] - box[3] <= 100
                or not box[0] <= note_box[0] < box[2]
                or marker.get("type") not in {"text", "paragraph"}
                or not _NOTES_MARKER.fullmatch(plain(marker.get("text"), 80))):
            continue
        candidates = []
        chars = 0
        for expected, note in enumerate(items[position + 2:], 1):
            text = plain(note.get("text"), _MAX_NOTE_CHARS + 1)
            number = _NUMBERED_NOTE.match(text)
            if (_page_number(note) != page or note.get("type") not in {"text", "paragraph"}
                    or note.get("text_level") or not number or int(number[1]) != expected
                    or chars + len(text) > _MAX_NOTE_CHARS):
                break
            chars += len(text)
            candidates.append({"text": text, "page_number": page, "bbox": _normal_bbox(note)})
        if candidates:
            notes[position] = candidates
    return notes
