"""Optional ranked discovery in the pinned publication, using its existing catalog.

The Agent runs this file as an ordinary local command inside its read-only sandbox.
Paths and previews are navigation. The original files remain the reading surface.
"""

from __future__ import annotations

import argparse
import codecs
from contextlib import closing
from itertools import chain, islice, zip_longest
import json
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import sys
import unicodedata
import zlib


if __package__:
    from . import article_indexes
    from .authored_facts import correction_data, project_corrected_hits
else:
    import article_indexes
    from authored_facts import correction_data, project_corrected_hits


CATALOG_KINDS = {"text": "unit", "relation": "relation", "table": "table"}
MAX_PASSAGE_CHARS = 2400
MAX_CLAIM_RECORDS = 8
MAX_CLAIM_PAGE_BYTES = 48 * 1024
# A continuation should fit below the writer's ordinary shell output ceiling.
MAX_CLAIM_PART_BYTES = 12 * 1024
_CLAIM_RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_CATALOG_PROOF_FILE = "wiki-find-catalog-proof.json"
_TABLE_SOURCE_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".csv", ".ods"}


def install_command(package, bundle):
    """Stage the standalone query command in the Agent's read-only package."""
    from jonex_wiki.adapters.agent_table_read import install_support
    from jonex_wiki.adapters.bundle_view import DirectoryBundleView

    root = Path(bundle).resolve()
    if (root / "fact-overlay.json").is_file():
        raise ValueError("Finder requires an independent effective publication.")
    manifest_path = root / "indexes/manifest.json"
    manifest_identity = _claim_file_identity(manifest_path) if manifest_path.is_file() else None
    catalog, _ = _claim_catalog(root)
    if catalog is not None:
        identity = _claim_file_identity(catalog)
        # Reuse ArtifactStore's hash proof for this immutable file when available.
        view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=root)
        view.verified_file_path("catalog.sqlite")
        if _claim_file_identity(catalog) != identity or _claim_file_identity(manifest_path) != manifest_identity:
            raise ValueError("Claim catalog changed while installing the finder.")
        (package / _CATALOG_PROOF_FILE).write_text(json.dumps({
            "root": str(root), "catalog_path": str(catalog),
            "catalog_identity": identity, "manifest_identity": manifest_identity,
        }), encoding="utf-8")

    script = package / "agent_find.py"
    shutil.copyfile(__file__, script)
    shutil.copyfile(Path(__file__).with_name("article_indexes.py"), package / "article_indexes.py")
    shutil.copyfile(Path(__file__).with_name("agent_pdf_read.py"), package / "agent_pdf_read.py")
    install_support(package)
    shutil.copyfile(Path(__file__).with_name("authored_facts.py"), package / "authored_facts.py")
    command = package / "wiki-find"
    arguments = shlex.join([sys.executable, "-E", "-s", "-B", str(script), str(bundle)])
    command.write_text('#!/bin/sh\nexec ' + arguments + ' "$@"\n', encoding="utf-8")
    command.chmod(0o500)
    return command


def _phrase(text):
    return '"' + text.replace('"', '""') + '"'


def _expressions(terms, match_any):
    expressions = []
    relaxed = []
    for term in terms:
        term = unicodedata.normalize("NFKC", term).strip()
        if not any(char.isalnum() for char in term):
            continue
        expression = _phrase(term)
        fallback = expression
        if re.search(r"[\u3400-\u9fff]", term):
            try:
                import jieba
            except ImportError:
                pass
            else:
                jieba.setLogLevel(40)
                words = [word for word in jieba.cut(term.casefold()) if word.isalnum()]
                if len(words) > 1:
                    exact = " AND ".join(map(_phrase, words))
                    expression = f"({expression} OR ({exact}))"
                    fallback = expression
                    # A query can end inside a word that the index saw in a
                    # longer string. Retry only the final Chinese segment as a
                    # prefix so the rest of the phrase still constrains recall.
                    if re.fullmatch(r"[\u3400-\u9fff]+", words[-1]):
                        fallback = f"({expression} OR ({exact}*))"
        expressions.append(expression)
        relaxed.append(fallback)
    operator = " OR " if match_any else " AND "
    return operator.join(expressions), operator.join(relaxed)


def _registered_path(root, entries, name):
    if not isinstance(name, str) or name not in entries:
        return None
    path = (root / name).resolve()
    if __package__ and ((not path.is_relative_to(root) and "editor-layer.json" in entries)
                        or (name.startswith(("wiki/", "json-shards/")) and not path.is_file())):
        from .editor_layer import member
        try:
            path = member(root, name)
        except (OSError, ValueError, KeyError):
            return None
        return path if path.is_file() else None
    return path if path.is_relative_to(root) and path.is_file() else None


def _pdf_source(root, entries, name):
    if __package__:
        from .agent_pdf_read import PdfTextSource
    else:
        from agent_pdf_read import PdfTextSource
    return PdfTextSource(root, entries, name)


def _registered_entries(root):
    if __package__:
        from .layer_manifest import registered
        return registered(root)
    # The standalone command is given an independent materialized copy.
    index = json.loads((root / "indexes/manifest.json").read_text(encoding="utf-8"))
    return {**index.get("inherited_files", {}), **index["files"]}


def read_passages(root, selections):
    """Read selected complete lines, allowing a small surrounding passage."""
    root = Path(root).resolve()
    if (root / "fact-overlay.json").is_file():
        if not __package__:
            raise ValueError("Finder requires an independent effective publication.")
        from .fact_overlay import derived, effective_root
        if any(derived(name) for name, _ in selections):
            root = effective_root(root)
    entries = _registered_entries(root)
    if not 1 <= len(selections) <= 3:
        raise ValueError("Select one to three passages.")
    hits = []
    pdf_sources = {}
    for name, locator in selections:
        if name.endswith("/pdf-text-layer.json"):
            if name not in pdf_sources:
                pdf_sources[name] = _pdf_source(root, entries, name)
            hits.append(pdf_sources[name].selected(locator))
            continue
        if (not name.startswith(("articles/", "wiki/source-articles/", "sources/articles/"))
                or not name.endswith((".md", ".txt"))):
            raise ValueError("Use a registered prose path.")
        path = _registered_path(root, entries, name)
        if path is None:
            raise ValueError("Use a registered prose path.")
        match = re.fullmatch(r"([1-9][0-9]{0,6})(?::([1-9][0-9]{0,6}))?", locator)
        if match is None:
            raise ValueError("Use a line or inclusive FIRST:LAST range.")
        first = int(match[1])
        last = int(match[2] or match[1])
        if not first <= last < first + 24:
            raise ValueError("Select up to 24 lines.")
        low = first if match[2] else max(1, first - 4)
        high = last if match[2] else last + 4
        if path.stat().st_size > 4 * 1024 * 1024:
            hits.append({"path": name, "reason": "use_shell_for_large_file"})
            continue
        with path.open(encoding="utf-8") as stream:
            lines = [line.removesuffix("\n") for line in islice(stream, low - 1, high)]
        selected_start = first - low
        selected_end = last - low + 1
        if selected_end > len(lines):
            hits.append({"path": name, "reason": "line_outside_file"})
            continue
        if not match[2]:
            # A new heading delimits the passage. Keep the heading above
            # the match when it is close enough to qualify the selected text.
            for index in range(selected_start - 1, -1, -1):
                if lines[index].startswith("#"):
                    low += index
                    lines = lines[index:]
                    selected_start -= index
                    selected_end -= index
                    break
            for index in range(selected_end, len(lines)):
                if lines[index].startswith("#"):
                    lines = lines[:index]
                    break
        size = sum(len(line) + 1 for line in lines)
        if size > MAX_PASSAGE_CHARS and not match[2]:
            lines = lines[selected_start:selected_end]
            low = first
            size = sum(len(line) + 1 for line in lines)
        if size > MAX_PASSAGE_CHARS:
            hits.append({"path": name, "reason": "use_shell_or_narrower_range"})
            continue
        hits.append({"path": name, "lines": list(enumerate(lines, low))})
    return {"kind": "selected_passages", "hits": hits}


def _claim_payload_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _claim_catalog(root):
    root = Path(root).resolve()
    manifest_path = root / "indexes/manifest.json"
    if not manifest_path.is_file():
        return None, None
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (root / "fact-overlay.json").is_file():
        if not __package__:
            raise ValueError("Finder requires an independent effective publication.")
        from .fact_overlay import effective_root
        root = effective_root(root)
    catalog = _registered_path(root, _registered_entries(root), "catalog.sqlite")
    return catalog, manifest.get("bundle_sha") or manifest.get("revision_id") or root.name


def _claim_file_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _check_installed_catalog(root):
    proof = Path(__file__).with_name(_CATALOG_PROOF_FILE)
    if not proof.is_file():
        return
    expected = json.loads(proof.read_text(encoding="utf-8"))
    root = Path(root).resolve()
    catalog = (root / "catalog.sqlite").resolve()
    if (str(root) != expected["root"] or str(catalog) != expected["catalog_path"]
            or _claim_file_identity(catalog) != expected["catalog_identity"]
            or _claim_file_identity(root / "indexes/manifest.json") != expected["manifest_identity"]):
        raise ValueError("Claim catalog changed after installing the finder.")


def _claim_record(db, record_id, byte_limit):
    # SQLite reports BLOB length without copying the stored value into Python.
    # Limit the decompressed payload separately because compression ratios vary.
    row = db.execute(
        "SELECT CASE WHEN length(payload) <= ? THEN payload END FROM records WHERE id=?",
        (MAX_CLAIM_PAGE_BYTES + 128, record_id),
    ).fetchone()
    if row is None:
        return "missing_record_ids", record_id
    if row[0] is None:
        return "oversized_record_ids", record_id
    decoder = zlib.decompressobj()
    data = decoder.decompress(row[0], byte_limit + 1)
    if len(data) > byte_limit:
        return "oversized_record_ids", record_id
    if not decoder.eof or decoder.unused_data:
        raise ValueError("Claim record has an invalid compressed payload.")
    record = json.loads(data)
    if not isinstance(record, dict) or record.get("record_id") != record_id:
        raise ValueError("Claim record does not match its registered ID.")
    return "records", record


def read_claim_records(root, record_ids):
    """Read exact source records from one pinned catalog without opening any shard."""
    if (not 1 <= len(record_ids) <= MAX_CLAIM_RECORDS or
            any(not isinstance(item, str) or not _CLAIM_RECORD_ID.fullmatch(item) for item in record_ids)):
        raise ValueError(f"Select one to {MAX_CLAIM_RECORDS} valid record IDs.")
    record_ids = list(dict.fromkeys(record_ids))
    response = {"kind": "selected_claim_records", "available": False, "records": [],
                "missing_record_ids": [], "oversized_record_ids": [], "remaining_record_ids": []}
    catalog, bundle = _claim_catalog(root)
    if catalog is None:
        return response
    response["bundle"] = bundle
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
            return response
        response["available"] = True
        # Reserve enough metadata space to return every ID as missing, oversized
        # or pending. Never split a record or skip a pending record to fit later ones.
        room = MAX_CLAIM_PAGE_BYTES - _claim_payload_size({**response, "remaining_record_ids": record_ids})
        remaining = room
        for index, record_id in enumerate(record_ids):
            field, value = _claim_record(db, record_id, room)
            if field == "records":
                size = _claim_payload_size(value) + 1
                if size > room:
                    field, value = "oversized_record_ids", record_id
                elif size > remaining:
                    response["remaining_record_ids"] = record_ids[index:]
                    break
                else:
                    remaining -= size
            response[field].append(value)
    return response


def _claim_record_blocks(blob):
    decoder = zlib.decompressobj()
    pending = b""
    while not decoder.eof:
        pending = pending or blob.read(8192)
        if not pending:
            break
        yield decoder.decompress(pending, MAX_CLAIM_PART_BYTES)
        pending = decoder.unconsumed_tail
    if not decoder.eof or decoder.unused_data or blob.tell() != len(blob):
        raise ValueError("Claim record has an invalid compressed payload.")


def _check_claim_record_identity(blocks, record_id):
    """Find the top-level ID in writer JSON without storing the record or its strings."""
    depth = 0
    in_string = escaped = next_key = next_id = found = False
    role = None
    captured = []
    for char in chain.from_iterable(codecs.iterdecode(blocks, "utf-8")):
        if in_string:
            if char == '"' and not escaped:
                in_string = False
                if role == "key":
                    next_id = "".join(captured) == "record_id"
                elif role == "id":
                    if found or "".join(captured) != record_id:
                        raise ValueError("Claim record does not match its registered ID.")
                    found = True
                continue
            if role is not None and len(captured) <= len(record_id) + len("record_id"):
                captured.append(char)
            escaped = char == "\\" and not escaped
        elif char == '"':
            in_string = True
            role = "key" if depth == 1 and next_key else "id" if depth == 1 and next_id else None
            captured.clear()
            if depth == 1:
                next_key = next_id = False
        elif char in "{[":
            depth += 1
            if depth == 1:
                next_key = char == "{"
        elif char in "}]":
            depth -= 1
        elif char == "," and depth == 1:
            next_key = True
            next_id = False
    if not found or depth != 0 or in_string:
        raise ValueError("Claim record does not match its registered ID.")


def _claim_record_window(db, rowid, record_id, offset):
    """Keep only the selected bytes after checking the complete stream and its ID."""
    window = bytearray()
    end = offset + MAX_CLAIM_PART_BYTES
    length = 0

    def select(blocks):
        nonlocal length
        for block in blocks:
            if length + len(block) > offset and length < end:
                window.extend(block[max(0, offset - length):end - length])
            length += len(block)
            yield block

    with db.blobopen("records", "payload", rowid, readonly=True) as blob:
        _check_claim_record_identity(select(_claim_record_blocks(blob)), record_id)
    if not window:
        raise ValueError("Claim record offset is outside the record.")
    at_end = length <= end
    text = codecs.getincrementaldecoder("utf-8")().decode(window, final=at_end)
    return text, at_end


def read_claim_record_part(root, record_id, offset):
    """Return a bounded UTF-8 fragment of one SQLite record in the pinned publication."""
    if (not isinstance(record_id, str) or not _CLAIM_RECORD_ID.fullmatch(record_id)
            or type(offset) is not int or offset < 0):
        raise ValueError("Select a valid record ID and a nonnegative byte offset.")
    response = {"kind": "selected_claim_record_part", "available": False, "found": False,
                "record_id": record_id, "offset": offset, "next_offset": None, "record_json": ""}
    catalog, bundle = _claim_catalog(root)
    if catalog is None:
        return response
    response["bundle"] = bundle
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='records'").fetchone():
            return response
        response["available"] = True
        row = db.execute("SELECT rowid FROM records WHERE id=?", (record_id,)).fetchone()
        if row is None:
            return response
        text, at_end = _claim_record_window(db, row[0], record_id, offset)
    response["found"] = True

    # Framing and re-escaping the stored JSON also count against the response limit.
    full_response = {**response, "record_json": text,
                     "next_offset": None if at_end else offset + len(text.encode("utf-8"))}
    if _claim_payload_size(full_response) < MAX_CLAIM_PART_BYTES:
        return full_response
    low, high = 1, len(text) - 1
    while low <= high:
        length = (low + high) // 2
        fragment = text[:length]
        page = {**response, "record_json": fragment,
                "next_offset": offset + len(fragment.encode("utf-8"))}
        if _claim_payload_size(page) < MAX_CLAIM_PART_BYTES:
            response = page
            low = length + 1
        else:
            high = length - 1
    if not response["record_json"]:
        raise ValueError("Claim record response metadata exceeds the response limit.")
    return response


def _claims(db, root, entries, expression, source, limit):
    rows = db.execute(
        """SELECT r.id,r.payload,l.span_no,l.start_char,l.end_char,s.title,s.path,o.path AS context
           FROM search
           JOIN records r ON r.ordinal=search.rowid
           JOIN record_locations l ON l.record=r.id AND l.status='located'
           JOIN objects s ON s.kind='source' AND s.id=l.source_id
           LEFT JOIN record_units u ON u.record=l.record AND u.span_no=l.span_no
           LEFT JOIN objects o ON o.kind='unit' AND o.id=u.unit
           WHERE search MATCH ? AND (? IS NULL OR s.id=? OR instr(lower(s.title),lower(?))>0)
           ORDER BY bm25(search,3,1),r.id,l.span_no,o.ordinal""",
        (expression, source, source, source),
    )
    hits, seen = [], set()
    for row in rows:
        identity = (row["id"], row["span_no"])
        if identity in seen or _registered_path(root, entries, row["path"]) is None:
            continue
        if len(hits) == limit:
            return {"available": True, "hits": hits, "more": True}
        record = json.loads(zlib.decompress(row["payload"]))
        span = record["source_spans"][row["span_no"]]
        lead = (span.get("text") or span.get("source_excerpt") or "")[:400]
        proposals = [
            [proposal[key][:160] for key in ("subject_mention", "relation", "target_mention")]
            for proposal in record.get("link_proposals", [])
            if all(isinstance(proposal.get(key), str) and proposal[key].strip()
                   for key in ("subject_mention", "relation", "target_mention"))
            and any(ref.get("source_id") == span.get("source_id")
                    and ref.get("passage_id") == span.get("passage_id")
                    and ref.get("excerpt") == (span.get("text") or span.get("source_excerpt"))
                    for ref in proposal.get("evidence_refs", []))
        ]
        context = row["context"] if _registered_path(root, entries, row["context"]) else None
        hits.append({"record_id": row["id"], "path": row["path"], "source": row["title"],
                     "title": str(record.get("topic_hint") or "")[:160],
                     "origin_span": [row["start_char"], row["end_char"]], "lead": lead,
                     "context_path": context, "unverified_relation_leads": proposals[:6]})
        seen.add(identity)
    return {"available": True, "hits": hits, "more": False}


def _phrase_words(text):
    folded = unicodedata.normalize("NFKD", text.casefold())
    folded = "".join(char for char in folded if not unicodedata.combining(char))
    folded = re.sub(r"([\u3400-\u9fff])", r" \1 ", folded)
    return " " + " ".join(re.findall(r"[^\W_]+", folded)) + " "


def _matches_relation(fields, phrases, match_any):
    parts = tuple(_phrase_words(part) for part in fields if part)
    satisfied = any if match_any else all
    return bool(phrases) and satisfied(any(phrase in part for part in parts) for phrase in phrases)


def _contextual_claims(hits, phrases, match_any, limit):
    """Match a single scoped proposal before offering its original context."""
    qualified = []
    for hit in hits:
        matched = [proposal for proposal in hit["unverified_relation_leads"]
                   if _matches_relation(proposal, phrases, match_any)]
        if matched:
            qualified.append({**hit, "unverified_relation_leads": matched})
            if len(qualified) == limit:
                break
    return qualified


def _preview(path, patterns):
    """Return a small window on an actual line of the file, not an FTS token stream."""
    best = None
    frontmatter = False
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            line = line.strip()
            if number == 1 and line == "---":
                frontmatter = True
                continue
            if frontmatter:
                frontmatter = line != "---"
                continue
            if not line or line.startswith(("#", "> 来源：")):
                continue
            matches = [match for pattern in patterns if (match := pattern.search(line))]
            score = len(matches)
            if best is None or score > best[0]:
                start = max(0, min((match.start() for match in matches), default=0) - 80)
                excerpt = line[start : start + 400]
                best = (score, {"line": number, "preview": excerpt,
                                "preview_truncated": start > 0 or start + len(excerpt) < len(line)})
            if score == len(patterns):
                break
    return best[1] if best else {}


def _catalog_rows(db, expression, kind, source, preferred_title=None, *, exact_source=False, limit=-1):
    return db.execute(
        """SELECT o.title,o.path,o.payload,s.title AS source_title
               FROM catalog_search
               JOIN catalog_search_objects i ON i.id=catalog_search.rowid
               JOIN objects o ON o.ordinal=i.object
               LEFT JOIN objects s ON s.kind='source' AND s.id=COALESCE(
                   json_extract(o.payload,'$.source_id'),json_extract(o.source_ids,'$[0]'))
               WHERE catalog_search MATCH ? AND o.kind=?
                 AND (? IS NULL OR s.id=? OR (NOT ? AND instr(lower(s.title),lower(?))>0))
               ORDER BY CASE WHEN o.title COLLATE NOCASE = ? THEN 0 ELSE 1 END,
                        bm25(catalog_search,3,1),o.ordinal,i.id LIMIT ?""",
        (expression, CATALOG_KINDS[kind], source, source, exact_source, source,
         preferred_title, limit),
    )


def _table_rows(db, expressions, source):
    """Intersect phrase matches on the logical table, across its stored FTS parts."""
    values = ",".join("(?,?)" for _ in expressions)
    parameters = [value for no, expression in enumerate(expressions) for value in (no, expression)]
    return db.execute(
        f"""WITH queries(phrase_no, expression) AS (VALUES {values})
            SELECT o.title,o.path,o.payload,s.title AS source_title
              FROM queries q
              CROSS JOIN catalog_search
              JOIN catalog_search_objects i ON i.id=catalog_search.rowid
              JOIN objects o ON o.ordinal=i.object AND o.kind='table'
              LEFT JOIN objects s ON s.kind='source' AND s.id=COALESCE(
                   json_extract(o.payload,'$.source_id'),json_extract(o.source_ids,'$[0]'))
             WHERE catalog_search MATCH q.expression
               AND (? IS NULL OR s.id=? OR instr(lower(s.title),lower(?))>0)
             GROUP BY o.ordinal
            HAVING count(DISTINCT q.phrase_no)=?
             ORDER BY o.ordinal""",
        (*parameters, source, source, source, len(expressions)),
    )


def _relation_hits(db, root, entries, expression, source, limit, phrases, match_any):
    """Keep the predicate and its literal endpoints distinct from the supporting quote."""
    # Bound quote matches before looking up the registered endpoints. This also
    # works with catalogs built before relationship labels were indexed together.
    scan_limit = 4 * limit + 1
    rows = list(_catalog_rows(db, expression, "relation", source, limit=scan_limit))
    relations = [json.loads(row["payload"]) for row in rows]
    ids = sorted({rel[key] for rel in relations for key in ("source", "target") if rel.get(key)})
    labels = dict(db.execute(
        "SELECT id,title FROM objects WHERE kind='entity' AND id IN (" +
        ",".join("?" for _ in ids) + ")", ids)) if ids else {}
    direct, context, seen, registered = [], [], {}, {}
    for row, relation in zip(rows, relations):
        evidence = relation.get("evidence") or {}
        name = evidence.get("path")
        location = (evidence.get("start_char"), evidence.get("end_char"))
        if name not in registered:
            registered[name] = _registered_path(root, entries, name) is not None
        if not registered[name]:
            continue
        raw_qualifiers = relation.get("qualifiers") or {}
        conditions = {key: value for key, value in raw_qualifiers.items()
                      if key not in {"source_statement", "meaning", "identity_scope"} and value}
        predicate = " ".join(row["title"].replace("_", " ").casefold().split())
        key = (name, location, predicate, relation.get("source"), relation.get("target"),
               relation.get("support_status"), json.dumps(conditions, sort_keys=True))
        extraction = {field: relation[field] for field in ("origin_kind", "record_id")
                      if relation.get(field)}
        if key in seen:
            if extraction and extraction not in seen[key]["extractions"]:
                seen[key]["extractions"].append(extraction)
            continue
        subject = labels.get(relation.get("source"))
        target = labels.get(relation.get("target"))
        matches = _matches_relation((subject, row["title"], target), phrases, match_any)
        excerpt = evidence.get("excerpt") or ""
        hit = {"kind": "relation", "path": name, "title": row["title"], "source": row["source_title"],
               "origin_span": location, "lead": excerpt[:400], "lead_truncated": len(excerpt) > 400,
               "support_status": relation.get("support_status", "unknown"),
               "extractions": [extraction] if extraction else [],
               "subject": subject, "target": target, "matched_in": "relation" if matches else "source_excerpt"}
        if all(type(offset) is int for offset in location):
            hit["locator"] = f"chars {location[0]}:{location[1]}"
        qualifiers = [
            {"kind": note["kind"], "value": note["value"][:240]}
            for note in (raw_qualifiers.get("record_qualifiers") or [])
            if isinstance(note, dict) and isinstance(note.get("kind"), str)
            and isinstance(note.get("value"), str) and note["value"]
        ]
        if qualifiers:
            hit["qualifiers"] = qualifiers[:8]
        seen[key] = hit
        (direct if matches else context).append((hit, relation.get("source_id")))
    ranked = direct + context
    hits = []
    quote_positions = {}
    for hit, source_id in ranked[:limit]:
        chapter = db.execute(
            """SELECT o.path FROM units u JOIN objects o ON o.kind='unit' AND o.id=u.id
               WHERE u.source_id=? AND u.start_char<=? AND u.end_char>=?
               ORDER BY u.start_char DESC,u.end_char,u.id LIMIT 1""",
            (source_id, *hit["origin_span"]),
        ).fetchone()
        if chapter and _registered_path(root, entries, chapter["path"]):
            hit["context_path"] = chapter["path"]
        quote_key = (hit["path"], hit["origin_span"], hit["lead"], hit["lead_truncated"])
        if quote_key in quote_positions:
            hit.pop("lead")
            hit["same_quote_as_hit"] = quote_positions[quote_key]
        else:
            quote_positions[quote_key] = len(hits) + 1
        hits.append(hit)
    return {"available": True, "hits": hits, "more": len(ranked) > limit or len(rows) == scan_limit}


def _catalog_hits(db, root, entries, expression, kind, source, limit, patterns, preferred_title,
                  *, exact_source=False, table_parts=()):
    if table_parts:
        rows = _table_rows(db, table_parts, source)
    else:
        rows = _catalog_rows(db, expression, kind, source, preferred_title if kind == "text" else None,
                             exact_source=exact_source)
    hits, seen = [], set()
    for row in rows:
        if kind == "table":
            payload = json.loads(row["payload"])
            name = payload.get("page_path")
            details = {"page": payload.get("page_number"), "sheet": payload.get("sheet_name"),
                       "table_id": payload.get("table_id")}
            if table_parts:
                details["match"] = "same_table"
            key = name
        else:
            name = row["path"]
            details = {}
            key = name
        path = _registered_path(root, entries, name)
        if path is None or key in seen:
            continue
        if len(hits) == limit:
            return {"available": True, "hits": hits, "more": True}
        if kind == "text":
            details = _preview(path, patterns)
        seen.add(key)
        hits.append({"kind": kind, "path": name, "title": row["title"], "source": row["source_title"], **details})
    return {"available": True, "hits": hits, "more": False}


def _article_hits(db, root, entries, expression, source, limit, patterns, preferred_title, schemas):
    # FTS5 auxiliary functions must run against a concrete virtual table.
    # Schema names are generated by attach(), never read from the bundle.
    branches = [
        f"""SELECT a.path,a.title,CASE WHEN a.title COLLATE NOCASE=? THEN 0 ELSE 1 END AS preferred,
                   bm25(authored_search,3,1) AS score,a.ordinal AS ordinal
           FROM {schema}.authored_search JOIN {schema}.authored_articles a ON a.ordinal=authored_search.rowid
           WHERE authored_search MATCH ? AND (? IS NULL OR EXISTS (
               SELECT 1 FROM json_each(a.source_ids) owner
               JOIN objects s ON s.kind='source' AND s.id=owner.value
               WHERE s.id=? OR instr(lower(s.title),lower(?))>0
           ))""" + article_indexes.base_filter(schema, "a.ordinal") for schema in schemas]
    rows = db.execute(" UNION ALL ".join(branches) + " ORDER BY preferred,score,ordinal",
                      (preferred_title, expression, source, source, source) * len(schemas))
    hits = []
    for row in rows:
        path = _registered_path(root, entries, row["path"])
        if path is None:
            continue
        if len(hits) == limit:
            return {"available": True, "hits": hits, "more": True}
        hits.append({"kind": "article", "path": row["path"], "title": row["title"],
                     **_preview(path, patterns)})
    return {"available": True, "hits": hits, "more": False}


def _independent_sources(db, root, entries, terms, source, limit, seen):
    """Preserve exact original-title leads that need not contain the other phrases."""
    candidates = []
    for term in terms:
        rows = db.execute(
            """SELECT json_extract(a.value,'$.page_path') AS path,s.title AS source_title
               FROM objects e
               JOIN json_each(COALESCE(json_extract(e.payload,'$.evidence_alternatives'),
                                       json_array(json(e.payload)))) a
               JOIN objects s ON s.kind='source' AND s.id=json_extract(a.value,'$.evidence.source_id')
               WHERE e.kind='entity' AND json_extract(e.payload,'$.identity_status')='original_article_identity'
                 AND e.title=? COLLATE NOCASE
                 AND (? IS NULL OR s.id=? OR instr(lower(s.title),lower(?))>0)
               ORDER BY e.ordinal,a.key
               LIMIT 3""",
            (term, source, source, source),
        )
        candidates.append((term, list(rows)))
    hits = []
    for group in zip_longest(*(rows for _, rows in candidates)):
        for (term, _), row in zip(candidates, group):
            if row is None or not isinstance(row["path"], str):
                continue
            name = row["path"]
            if name.startswith("source-articles/"):
                name = "wiki/" + name
            path = _registered_path(root, entries, name)
            if path is None or name in seen:
                continue
            hits.append({"phrase": term, "path": name, "source": row["source_title"],
                         **_preview(path, [re.compile(re.escape(term), re.IGNORECASE)])})
            seen.add(name)
            if len(hits) == limit:
                return hits
    return hits


def _source_sections(db, root, entries, terms, hits, limit):
    """Independently identify one named source, then find headings within it."""
    prefixes = {}
    for term in terms:
        if sum(char.isalpha() for char in term) < 3:
            continue
        words = re.findall(r"[^\W_]+", term.casefold())
        # Report titles often join words or insert file-name separators.
        prefixes[term] = re.compile(r"^" + r"[\W_]*".join(map(re.escape, words)) + r"(?:[\W_]|$)")
    if not prefixes:
        return []
    source_id, used_terms = None, ()
    for row in db.execute("SELECT id,title FROM objects WHERE kind='source'"):
        name = unicodedata.normalize("NFKC", row["title"] or "").casefold()
        matched = tuple(term for term, prefix in prefixes.items() if prefix.match(name))
        if not matched:
            continue
        if source_id is not None:
            return []
        source_id, used_terms = row["id"], matched
    if source_id is None:
        return []
    remaining = [term for term in terms if term not in used_terms]
    # A year may occur only in the source name or inside the chapter. The
    # heading is a reading lead. The primary search still uses every phrase.
    headings = [term for term in remaining if any(char.isalpha() for char in term)]
    if not headings:
        return []
    expression, relaxed = _expressions(headings, False)
    patterns = [re.compile(re.escape(term), re.IGNORECASE) for term in headings]
    search = _catalog_hits(db, root, entries, f"title:({expression})", "text", source_id,
                           limit, patterns, None, exact_source=True)
    if not search["hits"] and relaxed != expression:
        search = _catalog_hits(db, root, entries, f"title:({relaxed})", "text", source_id,
                               limit, patterns, None, exact_source=True)
        for hit in search["hits"]:
            hit["match"] = "prefix_fallback"
    seen = {hit["path"] for hit in hits}
    return [hit for hit in search["hits"] if hit["path"] not in seen]


def _named_table_query(db, terms, source):
    """Relax a missed measure phrase only inside one explicitly named file."""
    terms = [unicodedata.normalize("NFKC", term).strip().casefold() for term in terms]
    if source is None and not any(re.search(r"[_.-]", term) for term in terms):
        return None
    requested = {unicodedata.normalize("NFKC", source).strip().casefold()} if source is not None else set(terms)
    matches = []
    for row in db.execute("SELECT id,title FROM objects WHERE kind='source'"):
        name = unicodedata.normalize("NFKC", row["title"] or "").strip().casefold()
        filename = Path(name)
        if filename.suffix not in _TABLE_SOURCE_EXTENSIONS:
            continue
        aliases = {name, filename.stem}
        if source is not None:
            aliases.add(row["id"].casefold())
        if requested & aliases:
            matches.append((row["id"], aliases))
            if len(matches) > 1:
                return None
    if not matches:
        return None
    source_id, aliases = matches[0]
    keywords = tuple(dict.fromkeys(
        word for term in terms if term not in aliases
        for word in re.findall(r"[^\W_]+", term) if len(word) >= 3 and any(c.isalpha() for c in word)
    ))
    if not 2 <= len(keywords) <= 12:
        return None
    return source_id, " OR ".join(map(_phrase, keywords))


def find(root, terms, *, kind="auto", source=None, limit=6, match_any=False):
    root = Path(root).resolve()
    manifest = root / "indexes/manifest.json"
    if not manifest.is_file():
        return {"available": False, "hits": []}
    if (root / "fact-overlay.json").is_file():
        if not __package__:
            raise ValueError("Finder requires an independent effective publication.")
        from .fact_overlay import effective_root
        root = effective_root(root)
    entries = _registered_entries(root)
    edits = correction_data(root, entries)
    catalog = _registered_path(root, entries, "catalog.sqlite")
    if catalog is None:
        return {"available": False, "hits": []}
    if not 1 <= limit <= 20 or len(terms) > 12 or any(len(term) > 256 for term in terms):
        raise ValueError("Use at most 12 phrases of 256 characters and request 1–20 hits.")
    expression, relaxed = _expressions(terms, match_any)
    if not expression:
        return {"available": True, "hits": [], "more": False}
    phrases = tuple(phrase for term in terms if (phrase := _phrase_words(term)).strip()) if kind == "relation" else ()
    patterns = [re.compile(re.escape(term.strip()), re.IGNORECASE) for term in terms if term.strip()]
    preferred_title = unicodedata.normalize("NFKC", terms[0]).strip() if len(terms) == 1 else None
    modes = ("text", "table") if kind == "auto" else (kind,)
    with closing(sqlite3.connect(catalog.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        layered = "editor-layer.json" in entries
        schemas = ["main"]
        if layered and kind in {"auto", "article"}:
            import hashlib
            parts = []
            for name in article_indexes.members(entries):
                path = _registered_path(root, entries, name)
                if not path:
                    raise ValueError("MISSING_ARTICLE_INDEX")
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != entries[name]:
                        raise ValueError("ARTICLE_INDEX_CHANGED")
                parts.append(path)
            schemas = article_indexes.attach(db, parts, relations=False)
        db.execute("PRAGMA query_only=ON")
        db.row_factory = sqlite3.Row
        articles_available = (
            kind in {"auto", "article"}
            and "articles/authored/index.md" in entries
            and (layered or db.execute("SELECT 1 FROM sqlite_master WHERE name='authored_search'").fetchone())
        )
        title_match = ""
        if articles_available and not match_any:
            normalized = unicodedata.normalize("NFKC", " ".join(terms)).casefold()
            words = tuple(dict.fromkeys(re.findall(r"[^\W_]+", normalized)))
            # A combined heading can contain every name while changing the
            # phrase order. Keep this relaxed match limited to the title.
            if 1 < len(words) <= 32:
                title_match = "title:(" + " AND ".join(map(_phrase, words)) + ")"

        def lookup(query, mode, count):
            if mode == "claim":
                return _claims(db, root, entries, query, source, count)
            if mode == "relation":
                return _relation_hits(db, root, entries, query, source, count, phrases, match_any)
            if mode == "article":
                if title_match:
                    query = f"({query}) OR {title_match}"
                return _article_hits(db, root, entries, query, source, count, patterns, preferred_title, schemas)
            return _catalog_hits(db, root, entries, query, mode, source, count, patterns, preferred_title)

        def search(mode, count):
            result = lookup(expression, mode, count)
            if not result["hits"] and relaxed != expression:
                result = lookup(relaxed, mode, count)
                for hit in result["hits"]:
                    hit["match"] = "prefix_fallback"
            if mode == "table" and not match_any and len(terms) > 1 and not result["hits"]:
                parts = tuple(dict.fromkeys(part for term in terms
                                            if (part := _expressions([term], False)[0])))
                if len(parts) > 1:
                    result = _catalog_hits(db, root, entries, expression, mode, source, count,
                                           patterns, preferred_title, table_parts=parts)
            return result

        if kind == "article":
            return search("article", limit) if articles_available else {"available": False, "hits": []}
        batches = [search(mode, limit) for mode in modes]
        hits = [hit for pair in zip_longest(*(r["hits"] for r in batches)) for hit in pair if hit]
        result = {"available": True, "hits": hits[:limit],
                  "more": len(hits) > limit or any(r["more"] for r in batches)}
        if articles_available:
            authored = search("article", min(limit, 3))
            if authored["hits"]:
                result["authored_articles"] = authored["hits"]
        if (kind in {"auto", "table"} and not match_any and not hits and not result.get("authored_articles")
                and (named := _named_table_query(db, terms, source))):
            source_id, keywords = named
            leads = _catalog_hits(db, root, entries, keywords, "table", source_id, min(limit, 3), (), None,
                                  exact_source=True)
            if leads["hits"]:
                for hit in leads["hits"]:
                    hit["match"] = "named_source_keywords"
                return leads
        titles = tuple(dict.fromkeys(unicodedata.normalize("NFKC", term).strip() for term in terms
                                     if any(char.isalnum() for char in term)))
        if kind == "relation" and not any(hit["matched_in"] == "relation" for hit in result["hits"]):
            # Pronouns and names outside a literal excerpt can be recorded as
            # proposals without being promoted to located relationship edges.
            candidates = search("claim", 20)["hits"]
            context = _contextual_claims(candidates, phrases, match_any, min(limit, 3))
            if context:
                result["contextual_claims"] = context
        if kind in {"auto", "text"} and not match_any and len(titles) > 1:
            leads = _independent_sources(db, root, entries, titles, source, min(limit, 6),
                                         {hit["path"] for hit in result["hits"]})
            if leads:
                result["independent_sources"] = leads
            if source is None:
                sections = _source_sections(db, root, entries, titles, result["hits"], min(limit, 3))
                if sections:
                    result["source_sections"] = sections
    if edits:
        for key in ("hits", "contextual_claims", "source_sections", "independent_sources"):
            if key in result:
                result[key] = project_corrected_hits(result[key], edits.get("changes", ()), edits.get("native", ()))[:limit]
    return result


def main():
    parser = argparse.ArgumentParser(prog="wiki-find", description=__doc__.splitlines()[0])
    parser.add_argument("publication", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--kind", choices=("auto", *CATALOG_KINDS, "claim", "article"), default="auto")
    parser.add_argument("--source", help="Published source ID or distinctive part of its title")
    parser.add_argument("--limit", type=int, default=6)
    parser.add_argument("--any", action="store_true", help="Match any supplied phrase instead of all")
    parser.add_argument("--read", nargs=2, action="append", metavar=("PATH", "LINE"),
                        help="Read a chosen prose hit at LINE or an inclusive FIRST:LAST range.")
    parser.add_argument("--pdf-text", metavar="PATH", help="Find a literal in one registered native PDF text layer.")
    parser.add_argument("--record-id", action="append", default=[], metavar="ID",
                        help="Read one chosen source record. Repeat for multiple record IDs.")
    parser.add_argument("--record-offset", type=int, metavar="BYTE",
                        help="Read one oversized record from BYTE (start at 0, then use next_offset).")
    parser.add_argument("--table-id", help="Read a chosen catalog table.")
    parser.add_argument("--table-range", action="append", default=[], metavar="RANGE",
                        help="Read a native A1 or R1C1 cell or range. May be repeated.")
    parser.add_argument("--table-sheet", action="store_true", help="Allow ranges across table regions on the same sheet.")
    parser.add_argument("--table-cursor", help="Continue a previously returned table result.")
    parser.add_argument("--table-field", action="append", default=[], metavar="FIELD",
                        help="Read a column by its exact qualified header or saved field ID.")
    parser.add_argument("--table-where", action="append", default=[], metavar="FIELD=VALUE",
                        help="Match the exact value in a named row field. May be repeated.")
    parser.add_argument("--table-extreme", choices=("min", "max"),
                        help="Scan the complete confirmed numeric scope of one selected field.")
    parser.add_argument("phrases", nargs="*")
    # The installed command supplies publication before the caller's filters and phrases.
    args = parser.parse_intermixed_args()
    if sum(map(bool, (args.phrases, args.read, args.table_id, args.record_id))) != 1:
        parser.error("Supply search phrases, --read PATH LINE selections, --record-id ID, or --table-id ID.")
    if args.record_id and (args.source or args.any or args.kind != "auto"):
        parser.error("Select exact --record-id values without search filters.")
    if args.record_offset is not None and (len(args.record_id) != 1 or args.record_offset < 0):
        parser.error("Supply --record-offset with one --record-id and a nonnegative byte offset.")
    if args.pdf_text and len(args.phrases) != 1:
        parser.error("Supply one literal phrase with --pdf-text PATH.")
    if not args.table_id and (args.table_range or args.table_sheet or args.table_cursor
                              or args.table_field or args.table_where or args.table_extreme):
        parser.error("Table read options require --table-id.")
    try:
        _check_installed_catalog(args.publication)
        if args.read:
            result = read_passages(args.publication, args.read)
        elif args.record_offset is not None:
            result = read_claim_record_part(args.publication, args.record_id[0], args.record_offset)
        elif args.record_id:
            result = read_claim_records(args.publication, args.record_id)
        elif args.table_id:
            if __package__:
                from .agent_table_read import read_table
            else:
                from agent_table_read import read_table
            result = read_table(args.publication, args.table_id, ranges=args.table_range,
                                sheet=args.table_sheet, cursor=args.table_cursor,
                                fields=args.table_field, where=args.table_where, extreme=args.table_extreme)
        elif args.pdf_text:
            root = args.publication.resolve()
            entries = _registered_entries(root)
            result = _pdf_source(root, entries, args.pdf_text).find(args.phrases[0], args.limit)
        else:
            result = find(args.publication, args.phrases, kind=args.kind, source=args.source,
                          limit=args.limit, match_any=args.any)
    except (OSError, ValueError, KeyError, IndexError, sqlite3.Error, zlib.error) as exc:
        result = {"available": False, "hits": [], "error": type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
