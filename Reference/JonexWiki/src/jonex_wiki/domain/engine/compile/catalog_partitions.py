"""Source-local directory and full text partitions, with one portable read model.

Only the pristine pre-enrichment index is checkpointed. The output is a
private copy. FTS5 commits immutable segments for each changed group in the
same vocabulary, so MATCH, global BM25, ACL joins and cursors still work on
the ordinary single-file catalog. The checkpoint is never a published view.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
from importlib import metadata
import json
from pathlib import Path
import sqlite3
import tempfile
import unicodedata
import zlib

from jonex_wiki.kernel.telemetry import count_work
from . import catalog_snapshot, material_aggregation as aggregation
from .material_aggregation import encoded, fts_text

VERSION = "source-segments-3"
CHECKPOINT = catalog_snapshot.BASE
MANIFEST = catalog_snapshot.HEAD


def _hash(value):
    return sha256(encoded(value).encode()).hexdigest()


def _version(scope, rules):
    try:
        tokenizer = metadata.version("jieba")
    except metadata.PackageNotFoundError:
        tokenizer = "bigrams"
    return [VERSION, *rules, aggregation.RULE, tokenizer, unicodedata.unidata_version,
            sqlite3.sqlite_version, scope["tenant"], scope["kb"]]


def value(row):
    return row.model_dump() if hasattr(row, "model_dump") else row


def _index_row(row):
    """Use the same label order on first build and after a JSON round trip."""
    body = value(row)
    names = body.get("original_names")
    if isinstance(names, dict) and len(names) > 1:
        return {**body, "original_names": dict(sorted(names.items()))}
    return body


def _field(row, key):
    return row.get(key) if isinstance(row, dict) else getattr(row, key, None)


def _parts(records, sources, record_fingerprints=None):
    # A record spanning several sources belongs to one partition keyed by the
    # exact set of dependencies. A changed locator invalidates it even if the
    # record's wording did not change.
    groups = defaultdict(list)
    owners = {}
    for row in records:
        rid = _field(row, "record_id")
        key = tuple(sorted({_field(s, "source_id") for s in _field(row, "source_spans") or ()}))
        if rid in owners and owners[rid] != key:
            raise ValueError("CONTRIBUTION_ID_COLLISION")
        owners[rid] = key
        groups[key].append(row)
    info, rows = {}, {}
    for ids, group in sorted(groups.items()):
        key = _hash(ids)
        group.sort(key=lambda r: _field(r, "record_id"))
        rows[key] = group
        dependency = _hash([sources.get(sid) for sid in ids])
        fingerprints = {}
        for row in group:
            # Persisted JSON sorts object keys at every nesting level. Ignore
            # mapping insertion order, never list order or a field value.
            rid = _field(row, "record_id")
            fingerprint = (record_fingerprints or {}).get(id(row))
            if fingerprint is None:
                fingerprint = _hash(value(row))
            else:
                count_work("catalog_record_fingerprints_shared")
            if fingerprints.setdefault(rid, fingerprint) != fingerprint:
                raise ValueError("CONTRIBUTION_ID_COLLISION")
        info[key] = {"signature": _hash([dependency, fingerprints]),
                     "dependency": dependency, "ids": fingerprints}
    return info, rows


def _forget_records(db, ids):
    # Contentless FTS5 deletion needs the exact token stream, including the
    # original label ordering. Read only the affected rows.
    removed = Counter()
    for rid in ids:
        row, raw = db.execute("SELECT ordinal,payload FROM records WHERE id=?", (rid,)).fetchone()
        names = [r[0] for r in db.execute(
            "SELECT raw FROM occurrences WHERE record=? ORDER BY rowid", (row,))]
        record = json.loads(zlib.decompress(raw))
        aggregation.count_record(removed, record, len(names))
        db.execute("INSERT INTO search(search,rowid,names,body) VALUES('delete',?,?,?)",
                   (row, fts_text(" ".join(names)), fts_text(record.get("proposition", ""))))
        for table in ("support_sources", "support_groups", "record_sources", "occurrences"):
            db.execute(f"DELETE FROM {table} WHERE record=?", (row,))
        for table in ("context_members", "context_tasks", "record_topics", "record_units", "record_locations"):
            db.execute(f"DELETE FROM {table} WHERE record=?", (rid,))
        db.execute("DELETE FROM legacy_claims WHERE record_id=?", (rid,))
        db.execute("DELETE FROM records WHERE ordinal=?", (row,))
    return removed


def _forget_object(db, kind, oid, source=None, table_bodies=None):
    row, title, raw = db.execute("SELECT ordinal,title,payload FROM objects WHERE kind=? AND id=?",
                                 (kind, oid)).fetchone()
    body = ""
    if kind == "entity":
        body = title
    if kind == "relation":
        body = json.loads(raw)["evidence"]["excerpt"]
    if kind == "table":
        text = table_bodies.get(oid, "")
        body = str(json.loads(raw).get("title") or oid) + "\n" + text
        db.execute("DELETE FROM resource_links WHERE resource=?", (oid,))
    if kind == "unit":
        payload = json.loads(raw)
        body = source[payload["start_char"]:payload["end_char"]]
        db.execute("DELETE FROM units WHERE id=?", (oid,))
        db.execute("DELETE FROM resource_links WHERE unit=?", (oid,))
    if kind == "article":
        db.execute("DELETE FROM collection_predicates WHERE article=?", (oid,))
        db.execute("DELETE FROM placements WHERE article=?", (oid,))
    db.execute("DELETE FROM dependencies WHERE consumer_kind=? AND consumer=?", (kind, oid))
    search_id, = db.execute("SELECT id FROM catalog_search_objects WHERE object=?", (row,)).fetchone()
    db.execute("INSERT INTO catalog_search(catalog_search,rowid,title,body) VALUES('delete',?,?,?)",
               (search_id, fts_text(title), fts_text(body)))
    db.execute("DELETE FROM catalog_search_objects WHERE id=?", (search_id,))
    for table in ("object_sources", "object_support_groups", "object_support_sources"):
        db.execute(f"DELETE FROM {table} WHERE object=?", (row,))
    db.execute("DELETE FROM objects WHERE ordinal=?", (row,))


def _changed(old, new):
    return {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}


def _graph(relations, sources):
    graph = {}
    for kind, field in (("entity", "entities"), ("entity", "article_entities"), ("relation", "relations")):
        for item in relations.get(field, ()):
            key = kind + ":" + item[kind + "_id"]
            if key in graph:
                raise ValueError("CATALOG_DUPLICATE_GRAPH_OBJECT")
            graph[key] = _hash([item, sources.get(item["source_id"])])
    return graph


class Segments:
    def __init__(self, root, file, scope, rules, snapshots, paths, pages, attachments, archive,
                 records, relations, previous_source, record_fingerprints=None):
        self.root = Path(root)
        self.scope = scope
        self.file = file
        self.version = _version(scope, rules)
        self.previous_source = previous_source
        self.snapshots = snapshots
        from .coherent_catalog import portable
        owners = {path: sid for sid, group in pages.items() for path, _ in group}
        passages = defaultdict(list)
        for pid, passage in archive.items():
            sid = _field(passage, "source_id")
            locators = _field(passage, "source_metadata") or {}
            passages[sid].append((pid, _hash([_field(passage, "text"),
                {k:locators[k] for k in ("snapshot_text", "char_start", "char_end") if k in locators}])))
        sources = {}
        for sid, snap in snapshots.items():
            layout = [(path, entry.title, entry.scope,
                       [owners.get(ref.get("target")) for ref in (entry.scope or {}).get("reference_targets") or ()])
                      for path, entry in pages.get(sid, ())]
            sources[sid] = _hash([portable(snap), paths[sid], layout, attachments.get(sid, {}),
                                  sorted(passages[sid])])
        parts, self.rows = _parts(records, sources, record_fingerprints)
        self.meta = {"version": self.version, "sources": sources, "parts": parts,
                     "printed": {sid: {table["table_id"]:_hash(table["printed_text"])
                                  for table in a.get("tables_inventory", []) if table.get("printed_text")}
                                 for sid, a in attachments.items()},
                     "graph": _graph(relations, sources),
                     "bindings": _hash([relations.get("identity_bindings", []),
                        [(n["entity_id"], n["source_id"]) for n in relations.get("entities", [])]])}
        self.attachments = attachments
        self.retained = {}
        self.generation, self.old = catalog_snapshot.restore(self.root, file, self.version)
        if not self.old:
            count_work("catalog_checkpoint_cold")
        if self.old:
            try:
                self._reset_changed()
            except (sqlite3.Error, OSError, LookupError, TypeError, ValueError, RuntimeError):
                # Missing previous text, tables without recoverable postings,
                # stale schema or an interrupted build: discard only our copy.
                count_work("catalog_checkpoint_fallback")
                file.unlink(missing_ok=True)
                self.old = {}
                self.retained.clear()
        self.sources = _changed(self.old.get("sources", {}), sources)
        self.graph = _changed(self.old.get("graph", {}), self.meta["graph"])
        self.bindings = self.old.get("bindings") != self.meta["bindings"]
        self.parts = []
        for key, part in parts.items():
            last = self.old.get("parts", {}).get(key)
            if last and last["signature"] == part["signature"]:
                part["counts"] = last["counts"]
            else:
                if last and last["dependency"] == part["dependency"]:
                    self.rows[key] = [r for r in self.rows[key] if
                        last["ids"].get(_field(r, "record_id")) != part["ids"][_field(r, "record_id")]]
                self.parts.append(key)
        count_work("catalog_source_reused", len(sources.keys() - self.sources))
        count_work("catalog_source_indexed", len(sources.keys() & self.sources))
        count_work("catalog_records_indexed", sum(len(self.rows[k]) for k in self.parts))
        count_work("catalog_records_reused", len(records) - sum(len(self.rows[k]) for k in self.parts))

    def _table_bodies(self, db, sid):
        required = self.old["printed"].get(sid, {})
        if not required:
            return {}
        current = self.attachments.get(sid, {})
        tables = current.get("tables_inventory", [])
        if any(self.meta["printed"].get(sid, {}).get(tid) != sha for tid, sha in required.items()):
            # Older contentless tables cannot retrieve the original text
            # themselves. Recover just this source's verified native inventory.
            raw, = db.execute("SELECT payload FROM objects WHERE kind='table' AND parent=? LIMIT 1", (sid,)).fetchone()
            meta = json.loads(raw)
            path = meta["tables_path"]
            if not self.previous_source or not path.startswith("sources/") or ".." in Path(path).parts:
                raise ValueError("PREVIOUS_GRID_UNAVAILABLE")
            grid = self.previous_source(path)
            if sha256(grid).hexdigest() != meta.get("tables_sha256"):
                raise ValueError("PREVIOUS_GRID_CHANGED")
            from .table_navigation import read_inventory
            with tempfile.TemporaryDirectory() as temporary:
                file = Path(temporary) / "grid.sqlite"
                file.write_bytes(grid)
                with closing(sqlite3.connect(file.as_uri()+"?mode=ro&immutable=1", uri=True)) as previous:
                    tables = read_inventory(previous)
        texts = {t["table_id"]: t["printed_text"] for t in tables if t["table_id"] in required}
        if {k:_hash(v) for k,v in texts.items()} != required:
            raise ValueError("PREVIOUS_TABLE_TEXT_CHANGED")
        return texts

    def _reset_changed(self):
        old, new = self.old, self.meta
        dirty = _changed(old["sources"], new["sources"])
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            dropped = False
            for key, part in old["parts"].items():
                current = new["parts"].get(key, {})
                if current.get("signature") == part["signature"]:
                    continue
                live = current["ids"] if current.get("dependency") == part["dependency"] else {}
                stale = [rid for rid, digest in part["ids"].items() if live.get(rid) != digest]
                retained = Counter(part["counts"])
                retained.subtract(_forget_records(db, stale))
                self.retained[key] = retained
                count_work("catalog_records_removed", len(stale))
                dropped |= bool(stale)
            if dropped:
                db.execute("DELETE FROM context_tasks WHERE NOT EXISTS "
                           "(SELECT 1 FROM context_members WHERE task=context_tasks.id)")
            for sid in sorted(dirty & old["sources"].keys()):
                path, rev = db.execute("SELECT path,revision FROM objects WHERE kind='source' AND id=?", (sid,)).fetchone()
                text = self.snapshots.get(sid, {}).get("text", "")
                if sha256(text.encode()).hexdigest() != rev:
                    if not self.previous_source or not path.startswith("sources/articles/") or ".." in Path(path).parts:
                        raise ValueError("PREVIOUS_SOURCE_UNAVAILABLE")
                    data = self.previous_source(path)
                    if sha256(data).hexdigest() != rev:
                        raise ValueError("PREVIOUS_SOURCE_CHANGED")
                    text = data.decode()
                table_bodies = self._table_bodies(db, sid)
                rows = db.execute("SELECT kind,id FROM objects JOIN object_sources ON ordinal=object "
                                  "WHERE source_id=? AND kind IN ('source','unit','article','table')", (sid,)).fetchall()
                for kind, oid in rows:
                    _forget_object(db, kind, oid, text, table_bodies)
                db.execute("DELETE FROM source_page_spans WHERE source_id=?", (sid,))
                dropped = True
            for key in sorted(_changed(old["graph"], new["graph"]) & old["graph"].keys()):
                _forget_object(db, *key.split(":", 1))
                dropped = True
            if old["bindings"] != new["bindings"]:
                for table in ("identity_bindings", "identity_binding_groups", "identity_binding_sources"):
                    db.execute(f"DELETE FROM {table}")
            if dropped:
                count_work("catalog_fts_purge")
                # Remove superseded tokens physically before publishing. An
                # ordinary append never pays for a global FTS merge.
                for table in ("search", "catalog_search"):
                    db.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
            db.execute("DELETE FROM meta WHERE key IN ('catalog_rule','context_rule','producer','catalog_coverage','native_cells_index')")

    def write_records(self, db):
        parts = self.meta["parts"]
        for key in self.parts:
            counts = self.retained.get(key, Counter())
            counts.update(aggregation.append_records(db, map(_index_row, self.rows[key])))
            parts[key]["counts"] = dict(counts)
            db.commit()
        counts = Counter()
        for part in parts.values():
            counts.update(part["counts"])
        identity = _hash([aggregation.RULE, self.scope, {k:p["signature"] for k,p in parts.items()}])
        db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", [
            ("scope", encoded(self.scope)), ("coverage", encoded(dict(counts))), ("identity", identity)])

    def records(self):
        for key in self.parts:
            yield from map(value, self.rows[key])

    def save(self, file):
        catalog_snapshot.save(self.root, file, self.generation, self.meta)
