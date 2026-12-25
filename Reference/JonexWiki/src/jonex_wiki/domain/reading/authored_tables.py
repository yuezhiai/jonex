"""Bind edited Markdown cells to verified source coordinates."""

from collections import defaultdict
from decimal import Decimal, localcontext
import json
import re
import sqlite3
import unicodedata

from jonex_wiki.domain.engine.compile.source_prep.chunking import is_separator_row, split_table_row
from jonex_wiki.domain.engine.compile.table_navigation import full_table_path
from jonex_wiki.domain.engine.query.table_reader import TableReader
from jonex_wiki.domain.reading.article_links import authored_link_targets
from jonex_wiki.kernel.errors import ConflictError

_MAX_CELLS = 4096
_VALUE = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")
_SUM = re.compile(r"=?SUM\(\s*(\$?[A-Z]{1,3}\$?[1-9][0-9]*)\s*:\s*(\$?[A-Z]{1,3}\$?[1-9][0-9]*)\s*\)", re.I)


def _label(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def _number(value):
    text = str(value).strip()
    if len(text) <= 32 and _VALUE.fullmatch(text):
        return Decimal(text.replace(",", ""))
    return None


def _value(cell):
    return cell.get("cached_value") if cell.get("formula") else cell.get("raw_value")


def _linked_tables(path, body, known):
    lines = body.splitlines()
    latest = None
    fenced = False
    for index, line in enumerate(lines):
        text = line.strip()
        if text.startswith(("```", "~~~")):
            fenced = not fenced
        if fenced or not text:
            continue
        if text.startswith("|"):
            if latest and index + 1 < len(lines) and is_separator_row(split_table_row(lines[index + 1])):
                headers = tuple(map(_label, split_table_row(text)))
                rows = []
                for row_index in range(index + 2, len(lines)):
                    row = lines[row_index]
                    if not row.lstrip().startswith("|") or not row.rstrip().endswith("|"):
                        break
                    cells = split_table_row(row)
                    if len(cells) != len(headers):
                        break
                    rows.append((row_index, cells))
                if rows and len({ _label(row[0]) for _, row in rows }) == len(rows):
                    yield latest, headers, rows
            latest = None
        else:
            targets = list(authored_link_targets(path, text))
            latest = (targets[0] if len(targets) == 1 and targets[0] in known
                      and re.fullmatch(r"\[[^\]]+\]\([^\n]+\)", text) else None)


def _registered_tables(view):
    registered = set(view.list_entries("full-tables/"))
    if not registered:
        return {}
    sources = json.loads(view.read_bytes("sources/registry.json"))["sources"]
    result = {}
    for source in sources:
        if not source.get("tables"):
            continue
        for table_id in source.get("table_ids") or []:
            path = full_table_path(source["source_id"], table_id)
            if path in registered:
                result[path] = (source, table_id)
    return result


def _native_table(view, registered):
    source, table_id = registered
    try:
        grid = view.verified_file_path(source["tables"])
        reader = TableReader(grid, revision_id=view.manifest_hash)
        info = reader.inspect(table_id)
        bounds = info["bounds"]
        height = bounds["row_end"] - bounds["row_start"] + 1
        width = bounds["column_end"] - bounds["column_start"] + 1
        if (not info["grid_state"].get("complete") or not info["header_state"].get("confirmed")
                or info["header_state"].get("header_rows") != [bounds["row_start"]]
                or width < 2 or width * height > _MAX_CELLS):
            return None
        delivery = reader.read_raw(dict(bounds, table_id=table_id), max_cells=_MAX_CELLS, page_bytes=2_000_000)
    except (KeyError, OSError, ValueError, sqlite3.Error):
        return None
    cells = delivery["cells"]
    if (delivery["next_cursor"] or delivery["ambiguities"] or len(cells) != width * height
            or not delivery["coverage"].get("logical_unit_complete")
            or any(cell.get("merge_anchor") or cell.get("absent") for cell in cells)):
        return None
    by_point = {(cell["row_index"], cell["column_index"]): cell for cell in cells}
    by_col = {field["column_index"]: field for field in info["fields"]}
    header = tuple(_label(_value(by_point[bounds["row_start"], x]))
                   for x in range(bounds["column_start"], bounds["column_end"] + 1))
    labels = defaultdict(list)
    for index in range(bounds["row_start"] + 1, bounds["row_end"] + 1):
        labels[_label(_value(by_point[index, bounds["column_start"]]))].append(index)
    return {"cells": by_point, "labels": {label: rows[0] for label, rows in labels.items() if label and len(rows) == 1},
            "fields": by_col, "header": header, "first_column": bounds["column_start"],
            "source_id": source["source_id"], "document_id": source.get("document_id"),
            "table_id": table_id, "sheet_id": info["sheet_id"]}


def _known_cells(table, headers, rows):
    if not headers or not all(headers) or len(headers) != len(set(headers)):
        return
    for _, row_cells in rows:
        if _label(row_cells[0]) not in table["labels"]:
            return
    if headers[:len(table["header"])] != table["header"]:
        return
    for line, cells in rows:
        row = table["labels"][_label(cells[0])]
        for offset, value in enumerate(cells[1:len(table["header"])], 1):
            column = table["first_column"] + offset
            yield line, offset, value, table["cells"][row, column]


def _citation(path, revision, line):
    return {"path": path, "line": line + 1, "authored_revision_id": revision}


def _identity(table, cell):
    return {"source_id": table["source_id"], "document_id": table["document_id"],
            "table_id": table["table_id"], "sheet_id": table["sheet_id"],
            "field_id": table["fields"].get(cell["column_index"], {}).get("field_id"),
            "field_label": table["header"][cell["column_index"] - table["first_column"]],
            "row": cell["row_index"], "column": cell["column_index"], "coordinate": cell["coordinate"]}


def _sum_cells(table, applied):
    """Recompute a same-sheet native SUM with a checked, complete old cache."""
    by_address = {cell["coordinate"].upper(): point for point, cell in table["cells"].items()}
    for point, cell in table["cells"].items():
        match = _SUM.fullmatch(cell.get("formula") or "")
        if not match or point in applied:
            continue
        endpoints = [by_address.get(token.replace("$", "").upper()) for token in match.groups()]
        if None in endpoints:
            continue
        (r1, c1), (r2, c2) = endpoints
        points = [(r, c) for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]
        if not points or point in points or not set(points).intersection(applied):
            continue
        members = [table["cells"].get(p) for p in points]
        if any(not item or item.get("formula") or item.get("normalized_value") for item in members):
            continue
        values = [_number(_value(item)) for item in members]
        cached = _number(_value(cell))
        if cached is None or any(number is None for number in values):
            continue
        with localcontext() as context:
            context.prec = 64
            if sum(values) != cached:
                continue
            edited = [applied[p] for p in points if p in applied]
            value = sum(_number(applied[p]["value"]) if p in applied else original
                        for p, original in zip(points, values, strict=True))
        yield point, {**_identity(table, cell), "original": str(_value(cell)), "value": format(value, "f"),
                      "citation": edited[0]["citation"],
                      "calculation": {"operation": "sum", "inputs": [item["coordinate"] for item in members],
                                      "corrected_inputs": [item["coordinate"] for item in edited]}}


def _replace_cells(line, edits):
    separators = [match.end() for match in re.finditer(r"\|", line)
                  if len(re.search(r"\\*$", line[:match.start()]).group()) % 2 == 0]
    for offset, value in sorted(edits.items(), reverse=True):
        start, end = separators[offset], separators[offset + 1] - 1
        cell = line[start:end]
        leading = len(cell) - len(cell.lstrip())
        trailing = len(cell) - len(cell.rstrip())
        line = line[:start] + cell[:leading] + value + (cell[-trailing:] if trailing else "") + line[end:]
    return line


def _equivalent(a, b):
    return a == b or (_number(a) is not None and _number(a) == _number(b))


def project_table_edits(view, manuscripts, bodies, *, strict, candidates=None):
    """Apply only facts tied to the registered table, row, and unchanged field."""
    if not manuscripts:
        return {}, []
    registered = _registered_tables(view)
    if not registered:
        return {}, []
    tables = {}
    computed = defaultdict(dict)
    ambiguous = defaultdict(set)

    for path, manuscript in manuscripts.items():
        if path not in bodies or manuscript.get("orphaned"):
            continue
        old_tables = defaultdict(list)
        for source_path, header, rows in _linked_tables(path, manuscript["automatic_body"], registered):
            old_tables[source_path, header].append(rows)
        for source_path, header, new_rows in _linked_tables(path, bodies[path], registered):
            old_matches = old_tables[source_path, header]
            if len(old_matches) != 1 or old_matches[0] == new_rows:
                continue
            if source_path not in tables:
                tables[source_path] = _native_table(view, registered[source_path])
            table = tables[source_path]
            if table is None:
                continue
            original_cells = { (cell["row_index"], cell["column_index"]): value
                              for _, _, value, cell in _known_cells(table, header, old_matches[0]) }
            for line, _, value, cell in _known_cells(table, header, new_rows):
                point = cell["row_index"], cell["column_index"]
                previous = original_cells.get(point)
                if (previous is None or value == previous or cell.get("formula")
                        or cell.get("normalized_value") or cell.get("date_candidate")
                        or not _equivalent(previous, _value(cell)) or _equivalent(value, previous)):
                    continue
                actual = computed[source_path].get(point)
                if actual is not None and not _equivalent(actual["value"], value):
                    if strict:
                        raise ConflictError(f"人工稿对同一表格字段有不同改法：{table['table_id']} {cell['coordinate']}")
                    ambiguous[source_path].add(point)
                    continue
                computed[source_path][point] = {
                    **_identity(table, cell), "original": str(_value(cell)), "value": value,
                    "citation": _citation(path, manuscript["id"], line),
                }

    if not computed:
        return {}, []

    for source_path, by_point in computed.items():
        for point in ambiguous[source_path]:
            by_point.pop(point, None)
        by_point.update(list(_sum_cells(tables[source_path], by_point)))

    updated = {}
    for path in candidates(computed) if candidates else bodies:
        body = bodies[path]
        changes = defaultdict(dict)
        for source_path, header, rows in _linked_tables(path, body, computed):
            for line, offset, value, cell in _known_cells(tables[source_path], header, rows):
                correction = computed[source_path].get((cell["row_index"], cell["column_index"]))
                if correction and _equivalent(value, correction["original"]):
                    changes[line][offset] = correction["value"]
                    if "calculation" in correction and correction["citation"]["path"] == path:
                        correction["citation"] = {**correction["citation"], "line": line + 1}
        if changes:
            lines = body.splitlines(keepends=True)
            for index, edits in changes.items():
                lines[index] = _replace_cells(lines[index], edits)
            updated[path] = "".join(lines)
    rows = [row for key in sorted(computed) for _, row in sorted(computed[key].items())]
    for row in rows:
        citation = row["citation"]
        path, index = citation["path"], citation["line"] - 1
        citation["quote"] = updated.get(path, bodies[path]).splitlines()[index].strip()
    return updated, rows
