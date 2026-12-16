"""Bounded table reads for the standalone query command."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import shutil

FULL_TABLE_BYTES = 12_000
MAX_EXTREME_CELLS = 12_000
RANGE_CELL_LIMIT = 72
MAX_RANGES = 6
_TABLE_ID = re.compile(r"table-[A-Za-z0-9_-]{1,120}")
_COORDINATE = re.compile(r"(?:R([1-9][0-9]{0,6})C([1-9][0-9]{0,4})|([A-Z]{1,3})([1-9][0-9]{0,6}))", re.I)
if __package__:
    from .authored_facts import correction_data
else:
    from authored_facts import correction_data

_RUNTIME_FILES = (
    "domain/engine/query/table_reader.py",
    "domain/engine/compile/source_prep/blocks.py",
    "domain/engine/compile/source_prep/header_interpretation.py",
    "domain/engine/compile/source_prep/spreadsheet_view.py",
    "domain/engine/compile/source_prep/table_identity.py",
    "domain/engine/compile/source_prep/table_quality.py",
    "kernel/contracts.py",
    "kernel/query_images.py",
)


def install_support(package):
    """Make the existing native reader available in the restricted query process."""
    shutil.copyfile(__file__, package / "agent_table_read.py")
    library = package / "jonex_wiki"
    library.mkdir(exist_ok=True)
    (library / "__init__.py").touch()
    source = Path(__file__).resolve().parents[1]
    for name in _RUNTIME_FILES:
        target = library / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, target)


def coordinates(value):
    def point(token):
        match = _COORDINATE.fullmatch(token)
        if not match:
            raise ValueError("TABLE_RANGE_COORDINATE_INVALID")
        parsed_row, parsed_col, letters, workbook_row = match.groups()
        if not letters:
            return int(parsed_row), int(parsed_col)
        col = 0
        for letter in letters.upper():
            col = col * 26 + ord(letter) - ord("A") + 1
        return int(workbook_row), col

    first, _, last = value.strip().partition(":")
    row, col = point(first)
    row_end, col_end = point(last or first)
    if row_end < row or col_end < col:
        raise ValueError("TABLE_RANGE_ORDER_INVALID")
    return row, col, row_end, col_end


def _registered(root, entries, name):
    if not isinstance(name, str) or name not in entries:
        raise ValueError("TABLE_FILE_NOT_REGISTERED")
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("TABLE_FILE_NOT_REGISTERED")
    return path


def _cell(value):
    result = {"coordinate": value["coordinate"], "row": value["row_index"],
              "column": value["column_index"], "raw": value.get("raw_value")}
    for field in ("formula", "cached_value", "effective_value", "effective_coordinate",
                  "merge_anchor", "merge_role", "value_status",
                  "empty_kind", "hidden_row", "hidden_column", "absent", "normalized_value"):
        if value.get(field) is not None and value.get(field) is not False and value.get(field) != 0:
            result[field] = value[field]
    if value.get("raw_type") not in (None, "n", "s", "str"):
        result["type"] = value["raw_type"]
    if value.get("number_format") not in (None, "General"):
        result["format"] = value["number_format"]
    return result


def _range_payload(reader, table_id, coordinate, cursor):
    row, col, row_end, col_end = coordinates(coordinate)
    if col_end - col + 1 > RANGE_CELL_LIMIT:
        raise ValueError("TABLE_RANGE_TOO_WIDE")
    result = reader.read_raw({"table_id": table_id, "row_start": row, "row_end": row_end,
                              "column_start": col, "column_end": col_end},
                             cursor=cursor, max_cells=RANGE_CELL_LIMIT, page_bytes=11_000)
    return {"requested": coordinate, "cells": [_cell(c) for c in result["cells"]],
            "headers": result["header_context"], "notes": result["footnote_refs"],
            "header_status": result["coverage"]["context_status"],
            "coverage": result["coverage"]["rectangle_status"], "next_cursor": result["next_cursor"],
            "ambiguities": result["ambiguities"]}


def _sheet_range_payload(reader, table_id, coordinate):
    row, col, row_end, col_end = coordinates(coordinate)
    if (row_end - row + 1) * (col_end - col + 1) > RANGE_CELL_LIMIT:
        raise ValueError("TABLE_SHEET_RANGE_TOO_LARGE")
    result = reader.read_sheet_coordinates(table_id, row, col, row_end, col_end)
    return {"requested": coordinate, "cells": [_cell(c) for c in result["cells"]],
            "headers": result["headers"], "header_status": "source_labels",
            "notes": [], "coverage": result["coverage"], "next_cursor": None,
            "ambiguities": []}


def _qualified_labels(context):
    labels = {}
    for cell in context:
        if cell["kind"] != "label":
            continue
        point = cell.get("merge_anchor") or cell["coordinate"]
        value = cell.get("effective_value", cell.get("cached_value") or cell.get("raw_value"))
        key = (cell["field_id"], point, value)
        label = labels.setdefault(key, {"field": cell["field_id"], "coordinate": point,
                                       "value": value, "rows": []})
        label["rows"].append(cell["requested_row"])
    for label in labels.values():
        label["rows"].sort()
    return list(labels.values())


def _read_qualified(reader, table_id, fields, where, cursor, extreme, authored):
    constraints = {}
    for expression in where:
        name, separator, value = expression.partition("=")
        if not separator or not name.strip() or name in constraints:
            raise ValueError("TABLE_QUALIFIER_INVALID")
        constraints[name] = value
    result = reader.read(
        {"table_id": table_id, "target_fields": list(fields), "constraints": constraints},
        cursor=cursor, max_cells=MAX_EXTREME_CELLS if extreme else RANGE_CELL_LIMIT,
        page_bytes=4_000_000 if extreme else 48_000)
    context = result.get("context_items") or []
    coverage = result["coverage"]
    window = {"requested": list(fields), "headers": [_cell(i) for i in context if i["kind"] == "header"],
              "labels": _qualified_labels(context),
              "notes": result.get("footnote_refs") or [], "coverage": coverage["range_status"],
              "header_status": coverage["context_status"], "next_cursor": result.get("next_cursor"),
              "ambiguities": result.get("ambiguities") or [],
              "cells": [_cell(c) for c in result.get("cells") or []]}
    _apply_current_cells(window, authored)
    if extreme:
        _keep_extremum(result, window, extreme)
    if window["cells"] and (stub := result.get("source_header_stub")):
        window["source_header_stub"] = stub
    return window


def _apply_current_cells(window, authored):
    for cell in window.get("cells") or []:
        correction = authored.get((cell["row"], cell["column"]))
        if correction is not None:
            cell["current_value"] = correction["value"]
            cell["authored_citation"] = correction["citation"]
            if "calculation" in correction:
                cell["current_calculation"] = correction["calculation"]


def _keep_extremum(result, window, extreme):
    cells = window["cells"]
    window["cells"] = []
    window["next_cursor"] = None
    if (not result["coverage"].get("complete_for_read_request")
            or result["coverage"]["context_status"] != "complete"
            or result.get("requested_cell_count") != len(cells) or len(cells) > MAX_EXTREME_CELLS):
        window["ambiguities"].append("full_numeric_scope_unconfirmed")
        return
    values = []
    formats = set()
    for cell in cells:
        if cell.get("formula") and "cached_value" not in cell or cell.get("type") in {"e", "b"}:
            window["ambiguities"].append("unresolved_numeric_value")
            return
        text = cell.get("current_value", cell.get("effective_value",
                            cell.get("cached_value") if cell.get("formula") else cell.get("raw")))
        if text in (None, ""):
            continue
        if cell.get("normalized_value"):
            window["ambiguities"].append("non_numeric_date_value")
            return
        try:
            number = Decimal(str(text).replace(",", "") if "current_value" in cell else str(text))
        except InvalidOperation:
            window["ambiguities"].append("non_numeric_value")
            return
        if not number.is_finite():
            window["ambiguities"].append("non_finite_numeric_value")
            return
        formats.add(cell.get("format", "General"))
        values.append((number, cell))
    if not values or len(formats) != 1:
        window["ambiguities"].append("empty_or_mixed_numeric_formats")
        return
    choose = max if extreme == "max" else min
    value = choose(number for number, _ in values)
    matches = [cell for number, cell in values if number == value]
    window["cells"] = matches[:RANGE_CELL_LIMIT]
    window["extreme"] = {"operation": extreme, "value": str(value), "cells_scanned": len(cells),
                        "numeric_cells": len(values), "matches": len(matches),
                        "coordinates_truncated": len(matches) > RANGE_CELL_LIMIT}


def read_table(root, table_id, *, ranges=(), sheet=False, cursor=None,
               fields=(), where=(), extreme=None):
    """Read one selected table from the same immutable grid used by the API."""
    from jonex_wiki.domain.engine.query.table_reader import TableReader

    if not _TABLE_ID.fullmatch(table_id or "") or len(ranges) > MAX_RANGES:
        raise ValueError("TABLE_SELECTION_INVALID")
    if (sheet and (not ranges or cursor) or cursor and len(ranges) != 1 and not fields
            or ranges and (fields or where or extreme) or where and not fields
            or len(fields) > 8 or len(where) > 8):
        raise ValueError("TABLE_SELECTION_SCOPE_INVALID")
    if extreme and (extreme not in {"min", "max"} or len(fields) != 1 or cursor):
        raise ValueError("TABLE_EXTREME_SCOPE_INVALID")

    root = Path(root).resolve()
    manifest = root / "indexes/manifest.json"
    if not manifest.is_file():
        manifest = root / "manifest.json"
    manifest_data = json.loads(manifest.read_text(encoding="utf-8"))
    entries = manifest_data["files"]
    if not isinstance(entries, dict):
        entries = {item["path"]: item["sha256"] for item in entries}
    revision = (manifest_data.get("bundle_sha") or manifest_data.get("sha256")
                or manifest_data.get("revision_id") or root.name)
    registry = _registered(root, entries, "sources/registry.json")
    registered_sources = json.loads(registry.read_text(encoding="utf-8"))["sources"]
    owner = next((s for s in registered_sources if table_id in (s.get("table_ids") or [])), None)
    if not owner:
        raise ValueError("TABLE_ID_NOT_REGISTERED")
    authored = {(cell["row"], cell["column"]): cell for cell in correction_data(root, entries).get("native", [])
                if cell["table_id"] == table_id and cell["source_id"] == owner["source_id"]}
    table_path = owner["tables"]
    db_path = _registered(root, entries, table_path)
    reader = TableReader(db_path, revision_id=revision)
    result = {"table_id": table_id, "bundle": revision, "path": table_path,
              "source": owner.get("source_name"), "requested": list(ranges),
              "sheet_scope": sheet, "cursor": cursor, "fields": list(fields),
              "where": list(where), "extreme": extreme}
    native_text = f"sources/{owner.get('document_id')}/pdf-text-layer.json"
    if native_text in entries:
        result["native_pdf_text_path"] = native_text
    if fields:
        window = _read_qualified(reader, table_id, fields, where, cursor, extreme, authored)
        if len(json.dumps(window, ensure_ascii=False, separators=(",", ":")).encode()) > FULL_TABLE_BYTES:
            window = {"cells": [], "coverage": "delivery_budget"}
        result.update(mode="ranges", ranges=[window])
    elif ranges:
        read = _sheet_range_payload if sheet else _range_payload
        windows = []
        for selection in dict.fromkeys(ranges):
            window = read(reader, table_id, selection) if sheet else read(reader, table_id, selection, cursor)
            _apply_current_cells(window, authored)
            size = len(json.dumps([*windows, window], ensure_ascii=False, separators=(",", ":")).encode())
            if size > FULL_TABLE_BYTES:
                windows.append({"requested": selection, "cells": [], "coverage": "delivery_budget"})
                break
            windows.append(window)
        result.update(mode="ranges", ranges=windows)
    else:
        if authored:
            result["current_authored_cells"] = list(authored.values())[:12]
            result["current_authored_cells_total"] = len(authored)
        source_directory = hashlib.sha256(owner["source_id"].encode()).hexdigest()[:20]
        complete_path = f"full-tables/{source_directory}/{table_id}.md"
        if complete_path in entries:
            file = _registered(root, entries, complete_path)
            if file.stat().st_size <= FULL_TABLE_BYTES:
                result.update(mode="full", body=file.read_text("utf-8"), full_path=complete_path)
                return {"table_read": result}
        inspection = reader.inspect(table_id)
        keep = ("title", "sheet_name", "sheet_id", "bounds", "grid_state", "header_state", "fields",
                "source_locator", "raw_observation", "captions", "footnotes")
        result.update(mode="selection_required", inspection={k: inspection[k] for k in keep if k in inspection})
    return {"table_read": result}
