"""Verify native table citations from the known reader's complete tool output."""

from __future__ import annotations

import hashlib
import json
from contextlib import closing
import re
import sqlite3

from jonex_wiki.adapters.agent_table_read import coordinates, read_table
from jonex_wiki.domain.engine.models.query_models import VerifiedCitation

_LOCATOR = re.compile(r"(table-[\w-]+)\s+(\S+)", re.ASCII)


def confirmed_table_read(ledger, finder_result):
    """Match the reported tool data against a read of this publication."""
    if not isinstance(finder_result, dict):
        return
    reported = finder_result.get("table_read")
    if not isinstance(reported, dict):
        return
    tid = reported.get("table_id")
    if not isinstance(tid, str) or reported.get("bundle") != ledger.bundle_sha:
        return
    try:
        paths = [ledger.access.path(reported["path"])]
        if reported.get("mode") == "full":
            paths.append(ledger.access.path(reported["full_path"]))
        identity = tuple((s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)
                         for s in (path.stat() for path in paths))
        # The entire native result is the key, including filters, bounds,
        # coverage, cursor, headers, cells and any authored overlays.
        key = hashlib.sha256(json.dumps(finder_result, sort_keys=True, separators=(",", ":")).encode()).digest()
        if ledger.confirmed_native_tables.get(key) == identity:
            ledger.confirmed_native_tables.move_to_end(key)
            ledger.reused_native_table_verifications += 1
            return reported
        confirmed = read_table(ledger.access.root, tid, ranges=reported.get("requested") or [],
                               sheet=bool(reported.get("sheet_scope")), cursor=reported.get("cursor"),
                               fields=reported.get("fields") or [], where=reported.get("where") or [],
                               extreme=reported.get("extreme"))
    except (KeyError, OSError, TypeError, ValueError, sqlite3.Error):
        return
    if confirmed != finder_result:
        return
    ledger.remember_native_table(key, identity)
    return reported


def observe_table_ranges(ledger, finder_result):
    reported = confirmed_table_read(ledger, finder_result)
    if reported is None:
        return
    if reported.get("mode") == "full":
        ledger._remember_full_file(reported["body"])
        return
    if reported.get("mode") == "ranges":
        tid = reported["table_id"]
        ledger.table_ranges.setdefault(tid, [])
        for window in reported["ranges"]:
            if not window.get("cells") or window.get("ambiguities"):
                continue
            if window not in ledger.table_ranges[tid]:
                ledger.table_ranges[tid].append(window)


def _printed_cell(cell):
    raw = cell.get("cached_value") if cell.get("formula") else cell.get("raw")
    if cell.get("merge_role") == "covered":
        raw = cell.get("effective_value")
    if cell.get("value_status") == "formula_without_cached_value":
        value = "（公式无缓存值）"
    else:
        value = "（空）" if raw is None or raw == "" else str(raw)
    return f"{cell['coordinate']} {value}"


def table_range_citations(ledger, item):
    """A citation covers only cell coordinates present in an observed response."""
    locator = _LOCATOR.fullmatch(str(item.get("locator") or ""))
    if not locator:
        return []
    tid, label = locator.groups()
    scopes = ledger.table_ranges.get(tid, ())
    if not scopes:
        return []
    path = ledger._relative(item.get("path"))
    owner = next((o for o in ledger.access.sources if tid in (o.get("table_ids") or [])), None)
    if not owner or path != owner.get("tables"):
        return []
    try:
        r1, c1, r2, c2 = coordinates(label)
    except ValueError:
        return []
    requested = (r2 - r1 + 1) * (c2 - c1 + 1)
    if requested > 72:
        return []
    quote = item.get("quote")
    if quote is not None and (not isinstance(quote, str) or not quote):
        return []
    for evidence in scopes:
        cells = {(cell["row"], cell["column"]): cell for cell in evidence["cells"]
                   if r1 <= cell["row"] <= r2 and c1 <= cell["column"] <= c2 }
        if len(cells) != requested:
            continue
        excerpt = "\n".join(_printed_cell(cells[point]) for point in sorted(cells))
        if quote is not None and quote not in excerpt:
            continue
        try:
            with closing(ledger.access._db(path)) as db:
                table = db.execute("SELECT sheet_id,row_start,column_start,row_end,column_end "
                                   "FROM logical_tables WHERE table_id=?", (tid,)).fetchone()
        except (OSError, ValueError, sqlite3.Error):
            return []
        if table is None:
            return []
        sheet, first_row, first_col, last_row, last_col = table
        if not (first_row <= r1 <= r2 <= last_row and first_col <= c1 <= c2 <= last_col):
            # The existing citation reader opens a logical table. A cross-region
            # selection can be read, but needs a reader that follows sheet bounds.
            return []
        identity = "table_" + hashlib.sha256(
            f"{ledger.bundle_sha}\0{tid}\0{r1}:{c1}:{r2}:{c2}\0{excerpt}".encode()).hexdigest()[:32]
        return [VerifiedCitation(
            claim_id=identity, passage_id=identity, source_id=owner["source_id"],
            document_id=owner.get("document_id") or owner["source_id"], chunk_id=tid,
            excerpt=quote or excerpt, page_path=f"wiki/tables/{tid}.md",
            evidence_ref={"kind": "table_range", "path": path, "table_id": tid, "sheet_id": sheet,
                          "row_start": r1, "row_end": r2, "column_start": c1, "column_end": c2,
                          "revision_id": ledger.revision_id, "bundle_sha": ledger.bundle_sha,
                          "verification": "delivered_table_cell_coordinates"})]
    return []
