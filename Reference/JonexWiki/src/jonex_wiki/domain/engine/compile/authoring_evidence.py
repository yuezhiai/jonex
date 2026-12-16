"""Prepare short, locatable source passages from the sealed writing Bundle."""

from contextlib import closing
from decimal import Decimal, ROUND_HALF_UP, localcontext
import hashlib
import json
from pathlib import Path
import re
import sqlite3

from jonex_wiki.domain.engine.compile.authoring_illustration import caption_only_illustration
from jonex_wiki.domain.engine.compile.source_prep.chunking import is_separator_row, split_table_row
from jonex_wiki.domain.engine.compile.source_prep.reading_materials import _heading_scan
from jonex_wiki.domain.engine.compile.source_section_references import classify_compiled_reference
from jonex_wiki.domain.engine.compile.table_navigation import full_table_file, full_table_path
from jonex_wiki.domain.engine.query.table_reader import TableReader
from jonex_wiki.domain.reading.article_links import authored_link_targets


_MAX_HANDOFF_BYTES = 12 * 1024
_MAX_TOPIC_BYTES = 3 * 1024
_MAX_WIDENED_UNIT_BYTES = 16 * 1024
_MAX_WIDENED_PACKET_BYTES = 48 * 1024
_MAX_HANDOFF_TABLE_CELLS = 72
_MAX_NATIVE_TABLE_BYTES = 12 * 1024
_EXTERNAL_CONTEXT = re.compile(r"!\[|<table|\n\s*\||(?:full-tables|raw-tables|articles/tables)/", re.I)
_YEAR_UNIT = re.compile(r"([12][0-9]{3})\s*\(([^()\r\n]{1,24})\)")
_DECIMAL_VALUE = re.compile(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?")


def _inside_bundle(bundle: Path, relative: str) -> Path | None:
    path = (bundle / relative).resolve()
    return path if path.is_relative_to(bundle) and path.is_file() else None


def _paragraph_ranges(text, start, end, locations, max_bytes):
    if len(text[start:end].encode()) <= (_MAX_TOPIC_BYTES if max_bytes is None else max_bytes):
        return [(start, end)], True
    ranges = set()
    for left, right in locations:
        if not start <= left < right <= end:
            continue
        before = text.rfind("\n\n", start, left)
        after = text.find("\n\n", right, end)
        left, right = (start if before < 0 else before + 2), (end if after < 0 else after)
        if max_bytes is None or len(text[left:right].encode()) <= max_bytes:
            ranges.add((left, right))
    ordered = sorted(ranges)
    if max_bytes is not None:
        return ordered, False

    # Overlapping original paragraphs can contain several located records.
    # Keep their union once while preserving the original wording and order.
    merged = []
    for left, right in ordered:
        if merged and left <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], right))
        else:
            merged.append((left, right))
    return merged, merged == [(start, end)]


def _nonoverlapping_unit(db, path, source_id, revision, start, end):
    """Prove that expanding this canonical interval will not duplicate another unit."""
    neighbor = db.execute(
        "SELECT 1 FROM units u LEFT JOIN objects o ON o.kind='unit' AND o.id=u.id "
        "WHERE u.source_id=? AND u.source_revision=? AND u.start_char<? AND u.end_char>? "
        "AND (o.path IS NULL OR o.path<>?) LIMIT 1",
        (source_id, revision, end, start, path),
    ).fetchone()
    return neighbor is None


def _page_numbers(db, source_id, revision, start, end):
    return [page for page, in db.execute(
        "SELECT DISTINCT page_number FROM source_page_spans WHERE source_id=? "
        "AND source_revision=? AND start_char<? AND end_char>? ORDER BY page_number",
        (source_id, revision, end, start),
    )]


def _period_comparisons(rows, bounds, header):
    if len(rows[0]) != 3 or header.get("header_rows") != [bounds["row_start"]]:
        return {}
    earlier, later = (_YEAR_UNIT.fullmatch(value) for value in rows[0][1:])
    if not earlier or not later or earlier[2] != later[2] or earlier[1] >= later[1]:
        return {}
    unit = earlier[2]
    if any(marker in unit.casefold() for marker in ("%", "‰", "percent", "百分")):
        return {}
    changes = []
    for offset, (label, old, new) in enumerate(rows[1:], 1):
        if not label or not all(len(value) <= 16 and _DECIMAL_VALUE.fullmatch(value) for value in (old, new)):
            return {}
        old_value, new_value = (Decimal(value.replace(",", "")) for value in (old, new))
        delta = new_value - old_value
        change = {"row": bounds["row_start"] + offset, "label": label, "earlier": old, "later": new,
                  "change": format(delta, "f")}
        if old_value > 0 and new_value >= 0:
            with localcontext() as context:
                context.prec = 48
                percent = (delta * 100 / old_value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            change["percent_change"] = format(percent, "f")
        changes.append(change)
    if len({change["label"] for change in changes}) != len(changes):
        return {}
    return {"period_headers": rows[0][1:], "unit": unit, "rows": changes}


def _verified_table(reader, table_id, observed):
    lines = observed.splitlines()
    selected = [index for index, line in enumerate(lines) if line.lstrip().startswith("|")]
    if len(selected) < 3 or selected[-1] - selected[0] + 1 != len(selected):
        return None
    rows = [split_table_row(lines[index]) for index in selected]
    if not is_separator_row(rows[1]) or any(len(row) != len(rows[0]) for row in rows):
        return None
    del rows[1]
    if len(rows) * len(rows[0]) > _MAX_HANDOFF_TABLE_CELLS:
        return None
    info = reader.inspect(table_id)
    bounds, header = info["bounds"], info["header_state"]
    if (not info["grid_state"].get("complete") or not header.get("confirmed")
            or bounds["row_end"] - bounds["row_start"] + 1 != len(rows)
            or bounds["column_end"] - bounds["column_start"] + 1 != len(rows[0])):
        return None
    delivery = reader.read_raw(dict(bounds, table_id=table_id), max_cells=_MAX_HANDOFF_TABLE_CELLS)
    cells = delivery["cells"]
    if (delivery["next_cursor"] or delivery["ambiguities"] or not delivery["coverage"]["logical_unit_complete"]
            or any(cell.get("merge_anchor") or cell.get("formula") or cell.get("absent") for cell in cells)
            or [str(cell["raw_value"]) if cell["raw_value"] is not None else "" for cell in cells]
            != [value for row in rows for value in row]):
        return None
    result = {"title": info["title"], "bounds": bounds, "grid": rows}
    if info.get("page_number") and info.get("region"):
        result.update(page=info["page_number"], bbox=info["region"])
    notes = [note["text"] for note in delivery["footnote_refs"]
             if note["text"] not in observed and note["text"] != info["title"]]
    if notes:
        result["notes"] = notes
    if comparisons := _period_comparisons(rows, bounds, header):
        result["comparisons"] = comparisons
    return result


def _verified_native_table_artifact(reader, native, table_file, *, source_id, table_id, database, checksum):
    """Keep verified native merges and notes without flattening them into a guessed grid."""
    if not checksum or table_file.stat().st_size > _MAX_NATIVE_TABLE_BYTES:
        return None
    info = reader.inspect(table_id)
    bounds = info.get("bounds") or {}
    if not info.get("grid_state", {}).get("complete") or not bounds:
        return None
    rows = bounds["row_end"] - bounds["row_start"] + 1
    columns = bounds["column_end"] - bounds["column_start"] + 1
    if not 0 < rows * columns <= _MAX_HANDOFF_TABLE_CELLS:
        return None
    delivery = reader.read_raw(dict(bounds, table_id=table_id), max_cells=_MAX_HANDOFF_TABLE_CELLS)
    if (delivery.get("next_cursor") or delivery.get("ambiguities")
            or not delivery.get("coverage", {}).get("logical_unit_complete")):
        return None
    if not any(cell.get("merge_anchor") for cell in delivery.get("cells", ())):
        return None
    data = table_file.read_bytes()
    if hashlib.sha256(data).hexdigest() != checksum:
        return None
    with closing(sqlite3.connect(native.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if data != full_table_file(db, source_id, table_id, database):
            return None
    _, separator, body = data.decode("utf-8").partition("\n---\n\n")
    if not separator or not body.strip():
        return None
    return {"title": info["title"], "bounds": bounds, "original_table_body": body}


def _native_table_context(bundle, db, unit, source_id, revision, text, start, end, verified):
    selected = []
    entries = None
    for table_id, raw_basis, raw_owner in db.execute(
        "SELECT t.id,r.basis,s.payload FROM objects u JOIN resource_links r ON r.unit=u.id "
        "JOIN objects t ON t.id=r.resource AND t.kind='table' "
        "JOIN objects s ON s.id=t.parent AND s.kind='source' "
        "WHERE u.kind='unit' AND u.path=? AND s.id=? AND r.status='located' ORDER BY t.id",
        (unit, source_id),
    ):
        if not raw_basis.startswith("{"):
            continue
        basis, owner = json.loads(raw_basis), json.loads(raw_owner)
        if (basis.get("kind") not in {"exact_native_table_observation", "trusted_parse_table_anchor"}
                or basis.get("source_id") != source_id
                or basis.get("canonical_text_digest") != revision):
            continue
        left, right = basis["start_char"], basis["end_char"]
        if not start <= left < right <= end or re.search(r"!\[|<img\b", text[left:right], re.I):
            continue
        database = owner.get("tables")
        digest = basis.get("tables_sha256")
        path = full_table_path(source_id, table_id)
        if not database or not digest or digest != owner.get("tables_sha256"):
            continue
        if entries is None:
            manifest = _inside_bundle(bundle, "indexes/manifest.json")
            entries = json.loads(manifest.read_text())["files"] if manifest else {}
        native = _inside_bundle(bundle, database)
        table_file = _inside_bundle(bundle, path)
        if not native or entries.get(database) != digest or path not in entries or not table_file:
            continue
        if database not in verified:
            with native.open("rb") as stream:
                verified[database] = hashlib.file_digest(stream, "sha256").hexdigest()
        if verified[database] != digest:
            continue
        reader = TableReader(native, revision_id=revision)
        value = _verified_table(reader, table_id, text[left:right])
        if value is None:
            value = _verified_native_table_artifact(reader, native, table_file, source_id=source_id,
                                                    table_id=table_id, database=database, checksum=entries[path])
        if value is not None:
            selected.append((left, right, dict(value, path=path, database=database)))
    if not selected:
        return [], None, False
    cursor = start
    outside = ["\n"]
    for left, right, _ in sorted(selected, key=lambda item: item[0]):
        if left < cursor:
            return [], None, False
        outside.append(text[cursor:left])
        cursor = right
    outside.append(text[cursor:end])
    outside_table = "".join(outside)
    tables = [value for _, _, value in selected]
    illustration = None
    if len(tables) == 1 and "![" in outside_table:
        proof = caption_only_illustration(bundle, db, unit, source_id, revision, text, outside_table,
                                          tables[0], entries, verified)
        if proof is not None:
            illustration, outside_table = proof
    covered = not _EXTERNAL_CONTEXT.search(outside_table)
    if illustration is not None and covered:
        illustration["source_prose"] = outside_table
    else:
        illustration = None
    if illustration is None:
        for value in tables:
            value.pop("grid", None)
    return tables, illustration, covered


def _attach_tables(bundle, db, passage, source_id, revision, text, left, right, verified):
    if not _EXTERNAL_CONTEXT.search("\n" + passage["excerpt"]):
        return True
    if "|" not in passage["excerpt"]:
        return False
    try:
        tables, illustration, covered = _native_table_context(bundle, db, passage["path"], source_id, revision,
                                                               text, left, right, verified)
    except (AttributeError, KeyError, OSError, ValueError, sqlite3.Error):
        return False
    if tables:
        passage["native_tables"] = tables
    if illustration:
        passage["native_illustration"] = illustration
    return covered


def _whole_source_passage(bundle, db, title, seed, verified):
    """Offer an entire short source without relying on claim coverage."""
    source_id = title.removeprefix("Source ")
    if source_id == title or not source_id or _inside_bundle(bundle, seed) is None:
        return None
    registry = _inside_bundle(bundle, "sources/registry.json")
    if registry is None:
        return None
    matching = [entry for entry in json.loads(registry.read_text())["sources"]
                if entry["source_id"] == source_id
                and (entry.get("source_page") or f"sources/articles/{source_id}.md") == seed]
    if len(matching) != 1:
        return None
    rows = db.execute(
        "SELECT o.path,s.path,u.start_char,u.end_char,u.source_revision,"
        "json_extract(s.payload,'$.source_metadata.upload_seq'),"
        "EXISTS(SELECT 1 FROM context_tasks c WHERE c.unit=u.id AND c.required=1 "
        "AND coalesce(c.target,'')<>u.id) "
        "FROM units u JOIN objects o ON o.kind='unit' AND o.id=u.id "
        "JOIN objects s ON s.kind='source' AND s.id=u.source_id "
        "WHERE u.source_id=? ORDER BY o.path LIMIT 2",
        (source_id,),
    ).fetchall()
    if len(rows) != 1:
        return None
    path, source, start, end, revision, upload_seq, needs_context = rows[0]
    if (start != 0 or needs_context or not path.startswith("wiki/source-articles/")
            or _inside_bundle(bundle, path) is None or not source.startswith("sources/articles/")):
        return None
    original = _inside_bundle(bundle, source)
    if original is None or original.stat().st_size > _MAX_TOPIC_BYTES:
        return None
    data = original.read_bytes()
    if hashlib.sha256(data).hexdigest() != revision:
        return None
    excerpt = data.decode("utf-8")
    if not excerpt.strip() or end != len(excerpt):
        return None
    passage = {"path": path, "source_path": source, "excerpt": excerpt,
               "lines": [1, len(excerpt.splitlines())]}
    pages = _page_numbers(db, source_id, revision, start, end)
    if pages:
        passage["pages"] = pages
    if type(upload_seq) is int:
        passage["upload_seq"] = upload_seq
    covered = _attach_tables(bundle, db, passage, source_id, revision, excerpt, start, end, verified)
    expected_tables = {full_table_path(source_id, value) for value in matching[0].get("table_ids") or ()}
    covered = covered and expected_tables == {table["path"] for table in passage.get("native_tables", ())}
    return (passage, covered) if covered or passage.get("native_tables") else None


def _pending_context(bundle, db, path, *, original=None, bounds=None, headings=(), full_unit=False):
    for identity, kind, status, target, payload, source_id, revision, article, basis, refs in db.execute(
        "SELECT c.id,c.kind,c.status,t.path,c.payload,u.source_id,u.source_revision,u.article_key,c.basis,u.context_refs "
        "FROM objects o JOIN context_tasks c ON c.unit=o.id JOIN units u ON u.id=o.id "
        "LEFT JOIN objects t ON t.id=c.target WHERE o.kind='unit' AND o.path=? "
        "AND c.required=1 AND coalesce(c.target,'')<>c.unit ORDER BY c.id", (path,),
    ):
        item = {"source_unit": path, "kind": kind, "status": status}
        if kind == "explicit_reference":
            item["context_id"] = identity
        if kind == "explicit_reference" and status == "unresolved":
            ref = None
            if original is not None and basis == "explicit_reference_in_same_source":
                try:
                    stored = json.loads(payload)
                    if isinstance(stored, dict) and stored in json.loads(refs):
                        ref = stored
                except (TypeError, ValueError):
                    pass
            if ref is not None:
                offset, mention = ref.get("source_start"), ref.get("mention")
                if (type(offset) is int and isinstance(mention, str) and mention
                        and bounds[0] <= offset < offset + len(mention) <= bounds[1]
                        and original[offset:offset + len(mention)] == mention):
                    item["exact_origin"] = True
                classification, span = classify_compiled_reference(
                    original, origin_start=ref.get("source_start"), mention=ref.get("mention"),
                    source_start=bounds[0], source_end=bounds[1], headings=headings,
                )
                if classification == "declaration":
                    continue
                if classification == "external_source_unverified":
                    item["status"] = classification
                elif classification == "local_hereof" and full_unit and article:
                    if _nonoverlapping_unit(db, path, source_id, revision, span.target_start, span.target_end):
                        # A unique exact heading in this canonical article unit is already in the packet.
                        continue
        if target and _inside_bundle(bundle, target) is not None:
            item["target"] = target
        yield item


def prepare_authoring_evidence(bundle: Path, topics: list[str] | None, *, overflow=None,
                               full_subject=False) -> tuple[str, bool]:
    """Use verified original ranges, including surrounding text and native positions.

    A subject gets complete short sections that actually contain located records,
    or the entire bounded source when there are no such sections assigned.
    Full-subject packets may also carry a bounded, complete canonical unit.
    """
    catalog = bundle / "catalog.sqlite"
    if not topics or not catalog.is_file():
        return "", False
    if full_subject and any(not topic.rpartition(" — ")[2].startswith("articles/linked/") for topic in topics):
        return "", False
    topic_limit = None if full_subject else _MAX_TOPIC_BYTES
    source_text: dict[tuple[str, str], str] = {}
    source_headings = {}
    verified_tables: dict[str, str] = {}
    delivered: dict[str, bool] = {}
    delivered_material: dict[str, bool] = {}
    sections: list[dict] = []
    complete = 0
    remaining = _MAX_HANDOFF_BYTES - 2
    widening_remaining = _MAX_WIDENED_PACKET_BYTES
    try:
        registered = {}
        if full_subject and (manifest := _inside_bundle(bundle, "indexes/manifest.json")) is not None:
            files = json.loads(manifest.read_text()).get("files")
            if isinstance(files, dict):
                registered = files
        with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            for topic in topics:
                title, separator, seed = topic.rpartition(" — ")
                if not separator:
                    continue
                if not seed.startswith("articles/linked/"):
                    whole_source = _whole_source_passage(bundle, db, title, seed, verified_tables)
                    if whole_source:
                        source, covered = whole_source
                        article = {"subject": title, "seed": seed, "passages": [source]}
                        size = len(json.dumps(article, ensure_ascii=False).encode("utf-8")) + 2
                        if size <= min(_MAX_TOPIC_BYTES, remaining):
                            sections.append(article)
                            remaining -= size
                            complete += covered
                    continue
                seed_file = _inside_bundle(bundle, seed)
                if seed_file is None:
                    continue
                paths = sorted({
                    target for target in authored_link_targets(seed, seed_file.read_text())
                    if target.startswith("wiki/source-articles/")
                })
                passages = []
                pending_context = []
                included_paths: dict[str, bool] = {}
                included_material: dict[str, bool] = {}
                topic_remaining = topic_limit
                for path in paths:
                    if path in delivered:
                        passages.append({"path": path, "see_previous_passage": True})
                        included_paths[path] = delivered[path]
                        included_material[path] = delivered_material[path]
                        continue
                    rows = db.execute(
                        "SELECT s.path,u.source_id,u.start_char,u.end_char,u.source_revision, "
                        "json_extract(s.payload,'$.source_metadata.upload_seq'),l.start_char,l.end_char,"
                        "EXISTS(SELECT 1 FROM context_tasks c WHERE c.unit=u.id AND c.required=1 "
                        "AND coalesce(c.target,'')<>u.id) "
                        "FROM objects o JOIN units u ON u.id=o.id "
                        "JOIN objects s ON s.kind='source' AND s.id=u.source_id "
                        "JOIN record_units ru ON ru.unit=u.id "
                        "JOIN record_locations l ON l.record=ru.record AND l.span_no=ru.span_no "
                        "JOIN record_topics t ON t.record=l.record AND t.source_id=l.source_id "
                        "WHERE o.kind='unit' AND o.path=? AND l.status='located' "
                        "AND l.source_revision=u.source_revision AND t.article_key=u.article_key "
                        "ORDER BY l.start_char,l.end_char",
                        (path,),
                    ).fetchall()
                    if not rows:
                        continue
                    source, source_id, start, end, revision, order, _, _, needs_context = rows[0]
                    if not source:
                        continue
                    original = (source, revision)
                    if original not in source_text:
                        source_file = _inside_bundle(bundle, source)
                        if source_file is not None:
                            data = source_file.read_bytes()
                            if hashlib.sha256(data).hexdigest() == revision:
                                source_text[original] = data.decode("utf-8")
                    text = source_text.get(original, "")
                    if not 0 <= start < end <= len(text):
                        continue
                    unit_bytes = len(text[start:end].encode()) if full_subject else 0
                    if (_MAX_TOPIC_BYTES < unit_bytes <= min(_MAX_WIDENED_UNIT_BYTES, widening_remaining)
                            and path in registered and registered.get(source) == revision
                            and _nonoverlapping_unit(db, path, source_id, revision, start, end)):
                        ranges, whole_unit = [(start, end)], True
                        widening_remaining -= unit_bytes
                    else:
                        ranges, whole_unit = _paragraph_ranges(
                            text, start, end, ((row[6], row[7]) for row in rows), topic_limit,
                        )
                    if full_subject and needs_context:
                        if path in registered and registered.get(source) == revision:
                            if original not in source_headings:
                                source_headings[original] = _heading_scan(text)
                            contexts = list(_pending_context(
                                bundle, db, path, original=text, bounds=(start, end),
                                headings=source_headings[original], full_unit=whole_unit,
                            ))
                        else:
                            contexts = list(_pending_context(bundle, db, path))
                        pending_context.extend(contexts)
                        needs_context = bool(contexts)
                    for left, right in ranges:
                        excerpt = text[left:right]
                        passage = {"path": path, "source_path": source, "excerpt": excerpt,
                                   "lines": [text.count("\n", 0, left) + 1, text.count("\n", 0, right - 1) + 1]}
                        pages = _page_numbers(db, source_id, revision, left, right)
                        if pages:
                            passage["pages"] = pages
                        if type(order) is int:
                            passage["upload_seq"] = order
                        covered = _attach_tables(bundle, db, passage, source_id, revision,
                                                 text, left, right, verified_tables)
                        size = len(json.dumps(passage, ensure_ascii=False).encode("utf-8"))
                        if not full_subject and size > min(topic_remaining, remaining):
                            if overflow and covered and not passage.get("native_tables") and not passage.get("native_illustration"):
                                overflow(seed, passage)
                            continue
                        if not full_subject:
                            topic_remaining -= size
                        passages.append(passage)
                        included_paths[path] = whole_unit and not needs_context and covered
                        included_material[path] = whole_unit and covered and path in registered and registered.get(source) == revision
                if passages:
                    section = {"subject": title, "seed": seed, "passages": passages}
                    if pending_context:
                        section["pending_context"] = pending_context
                    if (full_subject and len(included_material) == len(paths)
                            and all(included_material.values())):
                        section["complete_original_material"] = True
                    size = len(json.dumps(section, ensure_ascii=False).encode("utf-8")) + 2
                    if full_subject or size <= remaining:
                        sections.append(section)
                        remaining -= size
                        delivered.update(included_paths)
                        delivered_material.update(included_material)
                        complete += len(included_paths) == len(paths) and all(included_paths.values())
    except (AttributeError, KeyError, OSError, ValueError, sqlite3.Error):
        return "", False
    return (json.dumps(sections, ensure_ascii=False), complete == len(topics)) if sections else ("", False)


def complete_scoped_authoring_packet(bundle, topics, prepared):
    """Gather the located paragraphs of an assigned article without clipping them."""
    if prepared[1] or not prepared[0] or not topics:
        return prepared
    full = prepare_authoring_evidence(bundle, topics, full_subject=True)
    if not full[0]:
        return prepared
    regular_subjects = json.loads(prepared[0])
    full_subjects = json.loads(full[0])
    if [subject["seed"] for subject in regular_subjects] != [subject["seed"] for subject in full_subjects]:
        return prepared

    def includes(container, original):
        return (container.get("path") == original.get("path")
                and container.get("source_path") == original.get("source_path")
                and container.get("upload_seq") == original.get("upload_seq")
                and bool(original.get("excerpt")) and original["excerpt"] in container.get("excerpt", "")
                and container["lines"][0] <= original["lines"][0]
                and original["lines"][-1] <= container["lines"][-1]
                and set(original.get("pages", ())) <= set(container.get("pages", ()))
                and all(table in container.get("native_tables", ()) for table in original.get("native_tables", ()))
                and ("native_illustration" not in original or
                     original["native_illustration"] == container.get("native_illustration")))

    for regular_subject, full_subject in zip(regular_subjects, full_subjects, strict=True):
        new_passages = full_subject["passages"]
        for old in regular_subject["passages"]:
            if old not in new_passages and not any(includes(new, old) for new in new_passages):
                return prepared
    return full


def recover_authoring_evidence(bundle, topics, prepared, delivered, *, notes=""):
    """Recover source ranges that were read and are missing from the handoff."""
    try:
        packet = json.loads(prepared)
        subjects = {subject["seed"]: subject["passages"] for subject in packet}
    except (TypeError, ValueError, KeyError):
        return prepared, ""
    remaining = _MAX_HANDOFF_BYTES - len(json.dumps(packet, ensure_ascii=False).encode("utf-8"))
    additions = {}

    def recover(seed, passage):
        nonlocal remaining
        passages = subjects.get(seed)
        if not passages or any(existing.get("source_path") == passage["source_path"]
                               and existing.get("lines") == passage["lines"] for existing in passages):
            return
        if passage["excerpt"] in notes:
            return
        size = len(json.dumps(passage, ensure_ascii=False).encode("utf-8")) + 2
        if size > remaining or not delivered(passage["source_path"], passage["excerpt"], *passage["lines"]):
            return
        passages.append(passage)
        additions.setdefault(seed, []).append(passage)
        remaining -= size

    if remaining > 0:
        prepare_authoring_evidence(bundle, topics, overflow=recover)
    if not additions:
        return prepared, ""
    return json.dumps(packet, ensure_ascii=False), json.dumps(
        [{"seed": seed, "passages": passages} for seed, passages in additions.items()], ensure_ascii=False,
    )


def prepared_table_handoff(evidence):
    """Carry program-verified tables across a reader's free-text handoff."""
    if not evidence:
        return ""
    tables = {}
    for subject in json.loads(evidence):
        for passage in subject["passages"]:
            for table in passage.get("native_tables", ()):
                tables[table["path"]] = {key: value for key, value in table.items() if key != "database"}
    return json.dumps(list(tables.values()), ensure_ascii=False) if tables else ""
