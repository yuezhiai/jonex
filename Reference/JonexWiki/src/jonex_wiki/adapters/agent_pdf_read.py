"""Selected reads of the original native PDF pages packaged by the resource catalog."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

PDF_PATH = re.compile(r"sources/([A-Za-z0-9._-]+)/pdf-text-layer\.json")
_SELECTION = re.compile(r"([1-9][0-9]{0,4})/([1-9][0-9]{0,6})(?::([1-9][0-9]{0,6}))?")
MAX_EXCERPT_CHARS = 2400
RESOURCE_PATH = "query/resources.json"


def pdf_selection(value):
    match = _SELECTION.fullmatch(value)
    if not match:
        raise ValueError("Use PDF PAGE/LINE or PAGE/FIRST:LAST.")
    page, first, last = int(match[1]), int(match[2]), int(match[3] or match[2])
    if not first <= last < first + 24:
        raise ValueError("Select up to 24 lines on a native PDF page.")
    return page, first, last


def _registered_json(root, entries, name):
    if name not in entries:
        raise ValueError("Native PDF resource is not registered.")
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("Native PDF resource is unavailable or exceeds its budget.")
    return json.loads(path.read_text("utf-8"))


class PdfTextSource:
    def __init__(self, root, entries, name):
        root = Path(root).resolve()
        match = PDF_PATH.fullmatch(name)
        if not match or match[1] in (".", ".."):
            raise ValueError("Choose a registered native PDF text path.")
        self.path = name
        self.document_id = match[1]
        index = _registered_json(root, entries, RESOURCE_PATH)
        doc = next((o for o in index["objects"] if o["kind"] == "document"
                    and o["document_id"] == self.document_id and o.get("native_text_path") == name), None)
        if doc is None:
            raise ValueError("No source object owns this native PDF text.")
        layer = _registered_json(root, entries, name)
        self.original_sha256 = layer.get("original_sha256")
        if not self.original_sha256 or self.original_sha256 != doc.get("source_sha256"):
            raise ValueError("Native PDF text does not match the source original.")
        self.pages = layer["pages"]
        self.evidence = {ev["locator"]["page_number"]: ev for ev in index["evidence"]
                         if ev.get("document_id") == self.document_id and ev.get("path") == name
                         and ev.get("locator", {}).get("kind") == "pdf_native_text"}

    def page(self, number):
        evidence = self.evidence.get(number)
        if not evidence:
            raise ValueError("Native PDF page is not registered.")
        page = self.pages[evidence["json_page"]]
        text = page["text"]
        checksum = hashlib.sha256(text.encode()).hexdigest()
        if (page["page_number"] != number or evidence["body_sha256"] != checksum
                or evidence["start_char"] != 0 or evidence["end_char"] != len(text)):
            raise ValueError("Native PDF page does not match the registered evidence.")
        return evidence, text

    def find(self, phrase, limit):
        needle = phrase.strip().casefold()
        if not needle or len(needle) > 256 or not 1 <= limit <= 20:
            raise ValueError("Supply a native PDF search phrase of 1–256 characters.")
        hits = []
        for number in self.evidence:
            evidence, text = self.page(number)
            matches = [(i, line) for i, line in enumerate(text.splitlines(), 1) if needle in line.casefold()]
            if not matches:
                continue
            line, sample = matches[0]
            hits.append({"path": self.path, "pdf_page": number, "line": line, "preview": sample.strip()[:280],
                         "line_matches_on_page": len(matches), "evidence_id": evidence["evidence_id"]})
            if len(hits) > limit:
                break
        return {"kind": "native_pdf_candidates", "hits": hits[:limit], "more": len(hits) > limit}

    def selected(self, locator):
        number, first, last = pdf_selection(locator)
        evidence, text = self.page(number)
        lines = text.splitlines()
        if last > len(lines):
            raise ValueError("Native PDF line is outside the registered page.")
        chosen = lines[first - 1:last]
        if sum(len(line) + 1 for line in chosen) > MAX_EXCERPT_CHARS:
            raise ValueError("Select a shorter native PDF line range.")
        return {"path": self.path, "pdf_page": number, "evidence_id": evidence["evidence_id"],
                "lines": list(enumerate(chosen, first))}
