"""Read source-backed portions of a large logical table for the question."""

import hashlib
import json
import re
import sqlite3
from collections import defaultdict

from jonex_wiki.domain.engine.compile.source_prep.header_interpretation import MAX_HEADER_ROWS
from jonex_wiki.domain.engine.query.table_reader import (
    _compact_grid, read_logical_table, read_merge_ranges,
)

_PERIOD = re.compile(r"(?<![a-z0-9])(?:19|20)\d\d\s*[-/]?\s*Q[1-4](?![a-z0-9])", re.I)
_PERIOD_CELL = re.compile(r"(?:19|20)\d\dQ[1-4]|N/A", re.I)


def _normal(value):
    from jonex_wiki.domain.reading.claims_evidence import normalized
    return " ".join(normalized(str(value)).split())


def project_large_table(db, table_id, question):
    """Select literal matching row groups, shared headers and requested periods.

    Values, formats and merges come from the same saved grid; this function
    does not compare numbers or calculate results.  When no source cell matches
    the question literally, the existing lexical ranking supplies candidates.
    """
    from jonex_wiki.domain.reading.claims_evidence import Ranking, terms

    db.row_factory = sqlite3.Row
    table = read_logical_table(db, table_id)
    first, last = int(table["row_start"]), int(table["row_end"])
    left = int(table["column_start"])
    stored = db.execute("SELECT payload_json FROM interpretations WHERE table_id=? ORDER BY version DESC LIMIT 1",
                        (table_id,)).fetchone()
    interpretation = json.loads(stored["payload_json"] or "{}") if stored else {}
    header = interpretation.get("header") or {}
    header_rows = set(header.get("header_rows") or []) if header.get("confirmed") else set()
    # Select labels first. Fetching and decoding every historical value into
    # Python before selecting rows dominated multi-user workbook queries.
    bounds = "sheet_id=? AND row_index BETWEEN ? AND ? AND column_index BETWEEN ? AND ?"
    args = (table["sheet_id"], first, last, left, table["column_end"])
    numbers = sorted(set(re.findall(r"(?<![A-Za-z0-9])\d+(?:\.\d+)?(?![A-Za-z0-9])", question)))
    occupied = [row[0] for row in db.execute(
        f"SELECT DISTINCT row_index FROM cells WHERE {bounds} "
        "AND (raw_value IS NOT NULL OR formula IS NOT NULL) ORDER BY row_index", args)]
    numeric = (" OR raw_value IN (" + ",".join("?" for _ in numbers) + ")") if numbers else ""
    cells = db.execute(
        f"SELECT row_index,column_index,raw_type,raw_value,formula FROM cells WHERE {bounds} "
        f"AND (row_index<? OR raw_type IN ('s','str','inlineStr'){numeric}) ORDER BY row_index,column_index",
        (*args, first + MAX_HEADER_ROWS, *numbers)).fetchall()
    byrow, text_cells = defaultdict(list), defaultdict(list)
    for cell in cells:
        value = cell["raw_value"]
        row = cell["row_index"]
        if value is None or cell["formula"]:
            continue
        textual = cell["raw_type"] in {"s", "str", "inlineStr"}
        if textual:
            text_cells[row].append((cell["column_index"], str(value)))
        if not _PERIOD_CELL.fullmatch(str(value)) and (textual or str(value) in numbers):
            byrow[row].append(str(value))
    header_signatures = {tuple(values) for row, values in text_cells.items()
                         if row < first + MAX_HEADER_ROWS and len(values) >= 3}
    repeated_headers = {row for row, values in text_cells.items()
                        if row >= first + MAX_HEADER_ROWS and tuple(values) in header_signatures}
    groups = []
    for row in sorted(occupied):
        if not groups or row - groups[-1][-1] >= 3 or row in repeated_headers:
            groups.append([])
        groups[-1].append(row)
    # A dense grid is a record table: select matching records, not the entire
    # contiguous sheet. Sparse grouped sheets keep their complete row groups.
    if len(groups) == 1:
        groups = [[row] for row in groups[0]]
    candidates = [{"key": str(index), "source": "table", "rows": rows,
                   "search": "\n".join(" ".join(byrow[row]) for row in rows)}
                  for index, rows in enumerate(groups)]
    query = _normal(question)
    hits = []
    for row, values in byrow.items():
        for value in values:
            value = _normal(value)
            if len(value) < 3:
                continue
            for match in re.finditer(r"(?<![a-z0-9])" + re.escape(value) + r"(?![a-z0-9])", query):
                hits.append((row, match.start(), match.end()))
    spans = {(start, end) for _, start, end in hits}
    maximal = {span for span in spans if not any(other != span and other[0] <= span[0]
                                                  and other[1] >= span[1] for other in spans)}
    row_spans = defaultdict(set)
    for row, start, end in hits:
        if (start, end) in maximal:
            row_spans[row].add((start, end))
    matches = [len(set().union(*(row_spans[row] for row in rows if row not in header_rows))) for rows in groups]
    best = max(matches, default=0)
    header_columns = {cell["column_index"] for cell in cells
                      if cell["row_index"] in header_rows and cell["raw_value"]
                      and set(terms(question)) & set(terms(str(cell["raw_value"]))) }
    all_rows = False
    if best:
        selected_groups = [groups[index] for index, count in enumerate(matches) if count == best]
    elif header_columns:
        selected_groups = [sorted(occupied)]
        all_rows = True
    else:
        selected_groups = [hit["rows"] for hit in Ranking(candidates).rank(question, {"table"}, 4)]
    # A field name can match every record of a dense sheet. Keep the header
    # and rank the data rows separately if transferring all of them would
    # discard the entire table. Repeated group labels use the same fallback.
    if (sum(len(value) for group in selected_groups for row in group for value in byrow[row]) > 12000
            or (best and len(selected_groups) > 4 and len(occupied) > 300 and len(groups) < len(occupied))):
        keys = tuple({word for word in terms(question) if len(word) >= 4})
        records = [hit for hit in candidates if not set(hit["rows"]) <= header_rows]
        ranked = Ranking(records).rank(question, {"table"}, 8)
        # A legal entity or account prefix can occur inside a long identifier.
        prefixes = [hit for hit in records if any(
            _normal(value).startswith(keys) for row in hit["rows"] for value in byrow[row])] if keys else []
        top = dict.fromkeys(hit["key"] for hit in prefixes + ranked)
        selected_groups = [groups[int(key)] for key in list(top)[:4]]
        all_rows = False
    rows = set(range(first, min(last, first + MAX_HEADER_ROWS - 1) + 1))
    for group in selected_groups:
        rows.update(group)

    def compact_period(value):
        return re.sub(r"[^a-z0-9]", "", _normal(value))

    periods = {compact_period(value) for value in _PERIOD.findall(question)}
    columns, period_rows, period_labels = {}, defaultdict(list), {}
    for cell in cells:
        if cell["row_index"] >= first + MAX_HEADER_ROWS:
            break
        if cell["raw_value"] is not None:
            value = compact_period(cell["raw_value"])
            if re.fullmatch(r"(?:19|20)\d\dq[1-4]", value):
                period_rows[cell["row_index"]].append(cell["column_index"])
                period_labels[(cell["row_index"], cell["column_index"])] = str(cell["raw_value"])
            if value in periods:
                columns[value] = (cell["row_index"], cell["column_index"])
    # Wide time series often repeat the same columns for every metric.
    # Preserve the entire first block instead of cutting it at a header limit.
    full_period_header = ""
    if period_rows:
        if len(groups) > 1 and not best and not all_rows:
            rows.update(groups[0])
        axis = max(period_rows.values(), key=len)
        if not periods and len(axis) > 8:
            years = set(re.findall(r"(?<!\d)(?:19|20)\d\d(?!\d)", question))
            labels = {compact_period(value): pos for pos, value in period_labels.items()}
            requested = [label for label in labels if label[:4] in years] if years else sorted(labels)[-2:]
            if not requested:
                requested = sorted(labels)[-2:]
                full_period_header = "\n\nRequested year absent. Showing the last two available quarters."
            columns.update({label: labels[label] for label in requested})
            periods.update(requested)
    keep = header_columns | {left} if all_rows and not periods else None
    if periods and period_rows:
        period_columns = {column for _row, column in columns.values()}
        missing_periods = periods - columns.keys()
        if missing_periods:
            axis_row = max(period_rows, key=lambda row: len(period_rows[row]))
            axis = sorted(period_rows[axis_row])
            period_columns.update(axis[-4:])
            full_period_header = ("\n\nQuarter headers in original source row " + str(axis_row) + ": " +
                                  " | ".join(period_labels[(axis_row, col)] for col in axis))
        elif len(periods) == 1:
            row, column = next(iter(columns.values()))
            axis = sorted(period_rows[row])
            if column in axis:
                position = axis.index(column)
                period_columns.update(axis[position + offset] for offset in (-4, -1, 1, 4)
                                      if 0 <= position + offset < len(axis))
        labels = defaultdict(set)
        for cell in cells:
            if cell["row_index"] not in rows:
                continue
            value = cell["raw_value"]
            if (cell["row_index"] >= first + MAX_HEADER_ROWS and value
                    and cell["raw_type"] in {"s", "str", "inlineStr"}
                    and not _PERIOD_CELL.fullmatch(str(value))
                    and re.search(r"[A-Za-z\u3400-\u9fff]", str(value))):
                labels[cell["column_index"]].add(value)
        keep = {column for column, values in labels.items() if len(values) > 1} | {left, *period_columns}
        keep.update(cell["column_index"] for cell in cells
                    if cell["row_index"] < first + MAX_HEADER_ROWS and cell["raw_value"]
                    and cell["raw_type"] in {"s", "str", "inlineStr"}
                    and not _PERIOD_CELL.fullmatch(str(cell["raw_value"])))
    # Use the existing (sheet_id, row_index, column_index) primary key. A
    # single JSON parameter also handles grids above SQLite's variable limit.
    clause = " AND column_index IN (SELECT value FROM json_each(?))" if keep else ""
    params = [*args, json.dumps(sorted(rows))]
    if keep:
        params.append(json.dumps(sorted(keep)))
    selected = [dict(row) for row in db.execute(
        f"SELECT * FROM cells WHERE {bounds} AND row_index IN (SELECT value FROM json_each(?))"
        + clause + " ORDER BY row_index,column_index", params)]
    merges = [dict(row) for row in read_merge_ranges(db, table)]
    sheet = db.execute("SELECT name,date_epoch FROM sheets WHERE sheet_id=?", (table["sheet_id"],)).fetchone()
    text = _compact_grid(selected, merges, epoch=sheet["date_epoch"] if sheet else None)
    if len(rows) < len(occupied) and header_rows:
        data_rows = len(set(occupied) - header_rows)
        text += (f"\n\nLogical table dimensions: {len(occupied)} nonempty rows including "
                 f"{len(occupied)-data_rows} header rows, {data_rows} data rows, "
                 f"{int(table['column_end']) - left + 1} columns. Only selected rows are displayed.")
        # A count of rows alone cannot distinguish unique keys from repeated entries.
        labels = [value for row, items in text_cells.items() if row not in header_rows
                  for col, value in items if col == left and value.strip()]
        if labels:
            text += (f" First column across all data rows: {len(labels)} nonblank text cells, "
                     f"{len(set(labels))} distinct text values.")
    text += full_period_header
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='table_observations'").fetchone():
        observation = db.execute("SELECT page_number,caption_json,footnote_json FROM table_observations "
                                 "WHERE table_id=?", (table_id,)).fetchone()
        if observation:
            for key in ("caption_json", "footnote_json"):
                values = json.loads(observation[key] or "[]")
                text += "\n" + "\n".join(str(value) for value in (values if isinstance(values, list) else [values]))
            if observation["page_number"]:
                text += "\n来源页：" + str(observation["page_number"])
    digest = hashlib.sha256(text.encode()).hexdigest()
    return text, digest, sorted(rows), "all_rows_selected_columns" if all_rows else "matching_row_groups"
