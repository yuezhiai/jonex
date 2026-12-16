"""Link a delivered original Markdown table to its own published coordinates."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3

from jonex_wiki.adapters.agent_table_read import RANGE_CELL_LIMIT
from jonex_wiki.domain.engine.query.table_reader import read_merge_ranges, stream_cells
from jonex_wiki.domain.reading.publication_source_reads import complete_source_read

_MAX_SOURCE_TABLES = 16
_MAX_GRID_BYTES = 8 * 1024 * 1024
_MAX_OBSERVATION_CHARS = 12_000
_SEPARATOR = re.compile(r":?-{3,}:?")


def _observation_was_delivered(ledger, path, text, offset, observation):
    first = text.count("\n", 0, offset) + 1
    lines = observation.splitlines()
    if any(seen_path == path and all(numbered.get(number) == line
            for number, line in enumerate(lines, first))
            for selections in ledger.selected_calls.values() for seen_path, numbered in selections):
        return True
    return complete_source_read(ledger.access.root, path, text, ledger.outputs.values())


def _markdown_rows(observation):
    """Read only a single, rectangular pipe table with an explicit header."""
    rows = [(index, [cell.strip() for cell in line.strip()[1:-1].split("|")])
            for index, line in enumerate(observation.splitlines())
            if line.strip().startswith("|") and line.strip().endswith("|") and "\\|" not in line]
    if len(rows) < 3 or rows[-1][0] - rows[0][0] + 1 != len(rows):
        return []
    width = len(rows[0][1])
    if width < 2 or (len(rows) - 1) * width > RANGE_CELL_LIMIT:
        return []
    if any(len(values) != width for _, values in rows) or not all(_SEPARATOR.fullmatch(cell) for cell in rows[1][1]):
        return []
    return [rows[0], *rows[2:]]


def _grid_agrees(db, table, rows):
    first_row, first_column = table["row_start"], table["column_start"]
    height, width = len(rows), len(rows[0][1])
    if table["row_end"] != first_row + height - 1 or table["column_end"] != first_column + width - 1:
        return False
    if read_merge_ranges(db, table):
        return False
    cells = stream_cells(db, table)
    if len(cells) != height * width:
        return False
    for index, cell in enumerate(cells):
        row, column = divmod(index, width)
        if (cell["row_index"], cell["column_index"]) != (first_row + row, first_column + column):
            return False
        if (cell["formula"] or cell["date_candidate"] or cell["hidden_row"] or cell["hidden_column"]
                or cell["number_format"] not in (None, "", "General", "@")):
            return False
        if cell["raw_value"] is None or str(cell["raw_value"]) != rows[row][1][column]:
            return False
    return True


def verified_source_table(ledger, source_id, text, *, start=None, quote=None):
    """Find one exact registered source observation and verify the native grid."""
    owner = ledger.access.by_source[source_id]
    ids, table_path = owner.get("table_ids"), owner.get("tables")
    if not isinstance(table_path, str) or not isinstance(ids, list) or not 0 < len(ids) <= _MAX_SOURCE_TABLES:
        return None
    recorded_sha = owner.get("tables_sha256")
    if quote is None and (len(ids) != 1 or not recorded_sha):
        return None
    if recorded_sha is not None and recorded_sha != ledger.access.files.get(table_path):
        return None
    try:
        ledger.access.path(table_path, max_bytes=_MAX_GRID_BYTES)
        with closing(ledger.access._db(table_path)) as db:
            db.row_factory = sqlite3.Row
            placeholders = ",".join("?" for _ in ids)
            registered = db.execute(
                "SELECT t.*, o.raw_item_json, o.status AS observation_status "
                "FROM logical_tables t JOIN table_observations o ON o.table_id=t.table_id "
                f"WHERE t.table_id IN ({placeholders})", ids,
            )
            matches = []
            for table in registered:
                raw = json.loads(table["raw_item_json"])["text"].strip()
                if not raw or len(raw) > _MAX_OBSERVATION_CHARS:
                    continue
                offset = text.find(raw)
                end = offset + len(raw)
                if offset < 0 or (quote is not None and not (
                        quote in raw and offset <= start < start + len(quote) <= end)):
                    continue
                if (offset and text[offset - 1] != "\n") or (end < len(text) and text[end] != "\n"):
                    continue
                if text.find(raw, offset + 1) >= 0:
                    return None
                matches.append((table, raw, offset))
                if len(matches) > 1:
                    return None
            if not matches:
                return None
            table, raw, offset = matches[0]
            if table["status"] != "accepted" or table["observation_status"] != "accepted":
                return None
            rows = _markdown_rows(raw)
            if not rows or not _grid_agrees(db, table, rows):
                return None
            return {"owner": owner, "table": dict(table), "path": table_path}, raw, offset, rows
    except (OSError, TypeError, ValueError, KeyError, AttributeError, RuntimeError, sqlite3.Error):
        return None


def match_delivered_table(ledger, source_id, path, text, start, quote):
    """Bind a delivered original quote to the corresponding native coordinates."""
    proof = verified_source_table(ledger, source_id, text, start=start, quote=quote)
    if proof is None:
        return None
    entry, raw, offset, rows = proof
    if not _observation_was_delivered(ledger, path, text, offset, raw):
        return None
    first = text.count("\n", offset, start)
    last = first + quote.count("\n")
    table = entry["table"]
    coordinates = {line: table["row_start"] + row for row, (line, _) in enumerate(rows)}
    if (first == 0 and rows[0][0] == 1 and last == rows[-1][0]
            and quote == raw and raw.partition("\n")[0] == table["title"]):
        first = rows[0][0]
    if first not in coordinates or last not in coordinates:
        return None
    return entry, coordinates[first], coordinates[last]
