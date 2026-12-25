"""A publication contains only current overrides, never old postings for those paths.

The immutable source generation owns the unmodified rows. The mutable work is
done in the unpublished directory. All lookups use this KB's pinned generation.
"""
from __future__ import annotations

from collections import ChainMap
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

from jonex_wiki.kernel.telemetry import count_work
from . import article_indexes

SCHEMA = "wiki.editor-transaction.v3"
INDEX = "authored.sqlite"


def prepare(view, seed, targets):
    """One reverse index per automatic generation, shared by all edits."""
    from jonex_wiki.domain.engine.compile.coherent_catalog import _source_owners
    files = view._manifest_raw["files"]
    with closing(view.open_sqlite("catalog.sqlite")) as base:
        if not base.execute("SELECT 1 FROM sqlite_master WHERE name='authored_search'").fetchone():
            return False
        if set(row[0] for row in base.execute("SELECT path FROM authored_articles")) != targets.keys():
            return False
        if set(r[0] for r in base.execute("SELECT article FROM collection_predicates "
                                         "WHERE article LIKE 'articles/authored/%'")) != targets.keys():
            return False
        owners = _source_owners(base, files)
    inputs = (json.loads(view.read_bytes("compile_agent.json")).get("article_inputs", {})
              if "compile_agent.json" in files else {})
    with closing(sqlite3.connect(seed)) as db, db:
        db.execute("CREATE UNIQUE INDEX tx_article_path ON authored_articles(path)")
        db.execute("CREATE INDEX tx_block_article ON block_placements(article)")
        db.execute("CREATE INDEX tx_block ON prose_blocks(id)")
        db.execute("CREATE INDEX tx_consumer ON dependencies(consumer)")
        db.execute("CREATE INDEX tx_collection ON collection_predicates(article)")
        db.execute("CREATE TABLE tx_owners(path TEXT PRIMARY KEY, json TEXT) WITHOUT ROWID")
        db.executemany("INSERT INTO tx_owners VALUES(?,?)",
                       ((path, json.dumps(sorted(value))) for path, value in owners.items()))
        db.execute("CREATE TABLE tx_inputs(path TEXT PRIMARY KEY, json TEXT) WITHOUT ROWID")
        db.executemany("INSERT INTO tx_inputs VALUES(?,?)",
                       ((path, json.dumps(inputs[path])) for path in targets if path in inputs))
        db.execute("CREATE TABLE tx_links(target TEXT,article TEXT,PRIMARY KEY(target,article)) WITHOUT ROWID")
        db.executemany("INSERT INTO tx_links VALUES(?,?)",
                       ((link,path) for path, values in targets.items() for link in values))
    return True


def impacted(db, overrides, changes):
    """A changed link list completely replaces the original list for that article."""
    result = article_indexes.affected(overrides, changes)
    for target in {c.get("table_path") or c.get("source_path") for c in changes} - {None}:
        result.update(row[0] for row in db.execute("SELECT article FROM tx_links WHERE target=?", (target,))
                      if row[0] not in overrides)
    return result


def dependents(view, changes):
    from . import editor_layer
    files = view._manifest_raw["files"]
    if editor_layer.MARKER in files:
        marker = json.loads(view.read_bytes(editor_layer.MARKER))
        if marker["schema"] != SCHEMA:
            return NotImplemented
        overrides = marker["overrides"]
    else:
        overrides = {}
    root = editor_layer.location(view)
    if not (root / "layer.json").is_file() or root.is_symlink() or root.parent.is_symlink():
        return None
    raw = (root / "layer.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != (root/"layer.sha256").read_text():
        return None
    seal = json.loads(raw)
    if not seal.get("transaction"):
        return NotImplemented
    from .editor_reserve import SCHEMA as reserve_schema
    if seal["identity"] != [reserve_schema,view.tenant_id,view.context_id,root.name]:
        return None
    seed = root/"seed.sqlite"
    if seed.is_symlink() or list(view._file_identity(seed.stat())) != seal["seed_identity"]:
        return None
    with editor_layer.SeedLookups(seed, tuple(seal["seed_identity"]), view._file_identity) as lookup:
        return impacted(lookup.connection(), overrides, changes)


def _new_index(db):
    for name in (*article_indexes.TABLES, "authored_articles"):
        sql, = db.execute("SELECT sql FROM source_base.sqlite_master WHERE name=?", (name,)).fetchone()
        db.execute(sql)
    db.execute("CREATE INDEX dependency_input ON dependencies(input_kind,input_id)")
    db.execute("CREATE INDEX placement_material ON block_placements(kind,material)")
    db.execute("CREATE VIRTUAL TABLE authored_search USING "
               "fts5(title,body,content='',tokenize='unicode61 remove_diacritics 2')")


def _withdraw(db, target, previous, tokenize):
    from jonex_wiki.domain.engine.compile.material_aggregation import fts_text
    ordinal,title = db.execute("SELECT ordinal,title FROM authored_articles WHERE path=?", (target,)).fetchone()
    db.execute("INSERT INTO authored_search(authored_search,rowid,title,body) VALUES('delete',?,?,?)",
               (ordinal, fts_text(title), tokenize(previous)))
    db.execute("DELETE FROM authored_articles WHERE path=?", (target,))
    db.execute("DELETE FROM prose_blocks WHERE id IN (SELECT block FROM block_placements WHERE article=?)", (target,))
    db.execute("DELETE FROM block_placements WHERE article=?", (target,))
    db.execute("DELETE FROM dependencies WHERE consumer_kind='authored' AND consumer=?", (target,))
    db.execute("DELETE FROM collection_predicates WHERE article=?", (target,))
    db.execute("DELETE FROM tx_shared WHERE article=?", (target,))


def _carry_bindings(db, target, previous, body, files):
    """Share fan-out edges only after proving a one-to-one map to the immutable base.

    A cited paragraph can have thousands of material and fact edges. Keep its
    local source link for reverse decisions, then read those edges by the
    original block ID. A changed fragment/section requires full rebinding.
    """
    from jonex_wiki.domain.engine.compile.coherent_catalog import _move_article_blocks
    db.execute("SAVEPOINT carry_blocks")
    for table, clause in (("block_placements","article=? AND kind!='fact'"),
                          ("collection_predicates","article=?"),
                          ("dependencies","consumer=? AND consumer_kind='authored' "
                           "AND input_kind IN ('source','table')"),
                          ("prose_blocks","id IN (SELECT block FROM main.block_placements WHERE article=?)")):
        db.execute(f"INSERT INTO main.{table} SELECT * FROM snapshot.{table} WHERE {clause}", (target,))
    carried = _move_article_blocks(db, target, previous, body, files)
    if not carried:
        db.execute("ROLLBACK TO carry_blocks")
    else:
        for name, revision in db.execute("SELECT input_id,input_revision FROM main.dependencies "
                                         "WHERE consumer=? AND input_kind IN ('source','table')", (target,)).fetchall():
            if files.get(name, "") != revision:
                db.execute("UPDATE main.dependencies SET input_revision=? WHERE consumer=? AND input_id=? "
                           "AND input_kind IN ('source','table')", (files.get(name, ""),target,name))
        db.execute("INSERT INTO tx_shared VALUES(?)", (target,))
        count_work("article_transaction_graph_reused")
    db.execute("RELEASE carry_blocks")
    return carried


def seal(parent, staging, checksums, complete, changed, spans, bindings):
    from . import editor_layer, fact_overlay
    from .artifact_store import _purge_postings
    from .bundle_view import remember_verified_file
    from jonex_wiki.domain.engine.compile.coherent_catalog import _index_bindings, link_effective_facts
    from jonex_wiki.domain.engine.compile.material_aggregation import fts_text
    from jonex_wiki.domain.reading.authored_edits import EDITS
    from jonex_wiki.domain.reading.authored_articles import iter_authored_articles

    registry = parent._manifest_raw["files"]
    marker = staging/editor_layer.MARKER
    data = json.loads(marker.read_bytes())
    overrides = data["overrides"]
    previous = json.loads(parent.read_bytes(EDITS)).get("bindings", {}) if EDITS in registry else {}
    moved = [item for k in bindings.keys() | previous.keys() if previous.get(k) != bindings.get(k)
             for item in (previous.get(k), bindings.get(k)) if item]
    path = staging/INDEX
    offsets = None
    if fact_overlay.MARKER in checksums:
        offsets = fact_overlay.inverse_maps(json.loads((staging/fact_overlay.MARKER).read_bytes())["sources"])
    files = ChainMap(checksums, registry)
    with spans:
        seed = spans.connection()
        touched = changed | impacted(seed, overrides, moved) | {
            c["path"] for c in moved if c.get("path", "").startswith("articles/authored/")}
        current = dict(complete)
        for target in touched - current.keys():
            current[target] = parent.read_bytes(target)
        titles = {target:title for target,title,_ in iter_authored_articles(current, lambda p: current[p].decode())}
        if not touched <= titles.keys():
            raise ValueError("MISSING_EDITED_ARTICLE")
        # Replacing the entire delta (including consecutive edits to one article)
        # never reopens its old postings. A wider delta is cloned privately.
        prior = set(overrides)
        retain = prior - touched
        if retain:
            from jonex_wiki.domain.engine.compile.catalog_snapshot import _clone
            src = Path(parent.verified_file_path(INDEX))
            if not _clone(src, path):
                shutil.copyfile(src, path)
            if editor_layer._digest(path) != registry[INDEX]:
                raise ValueError("ARTICLE_DELTA_CHANGED")
        tokenize = editor_layer.line_tokenizer(spans.lines)
        base = fact_overlay._base(parent) if editor_layer.MARKER in registry else parent
        with closing(sqlite3.connect(path, uri=True)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("ATTACH DATABASE ? AS source_base",
                       ((staging/editor_layer.CATALOG).resolve().as_uri()+"?mode=ro&immutable=1",))
            db.execute("ATTACH DATABASE ? AS snapshot",
                       (spans.path.resolve().as_uri()+"?mode=ro&immutable=1",))
            db.execute("BEGIN")
            if not retain:
                _new_index(db)
            db.execute("CREATE TABLE IF NOT EXISTS tx_shared(article TEXT PRIMARY KEY) WITHOUT ROWID")
            for target in sorted(touched):
                if retain and target in prior:
                    _withdraw(db, target, parent.read_text(target), tokenize)
                ordinal, = seed.execute("SELECT ordinal FROM authored_articles WHERE path=?", (target,)).fetchone()
                body = current[target].decode()
                links = article_indexes.targets(target, body)
                overrides[target] = links
                owners = {}
                for link in links:
                    row = seed.execute("SELECT json FROM tx_owners WHERE path=?", (link,)).fetchone()
                    if row:
                        owners[link] = json.loads(row[0])
                sources = sorted({sid for value in owners.values() for sid in value})
                if not _carry_bindings(db, target, base.read_text(target), body, files):
                    inputs = seed.execute("SELECT json FROM tx_inputs WHERE path=?", (target,)).fetchone()
                    _index_bindings(db,target,body,sources,owners,files,json.loads(inputs[0]) if inputs else (),
                                    cached_spans=spans,base_offsets=offsets)
                db.execute("INSERT INTO authored_articles VALUES(?,?,?,?)",
                           (ordinal, target, titles[target], json.dumps(sources,separators=(",",":"))))
                db.execute("INSERT INTO authored_search(rowid,title,body) VALUES(?,?,?)",
                           (ordinal, fts_text(titles[target]), tokenize(body)))
            link_effective_facts(db, staging, article_only=True)
        if retain and prior.intersection(touched):
            _purge_postings(path, authored_only=True)
    checksums[INDEX] = editor_layer._digest(path)
    remember_verified_file(parent._file_identity(path.stat()), checksums[INDEX])
    payload = json.dumps(data, separators=(",",":"),sort_keys=True).encode()
    marker.write_bytes(payload)
    checksums[editor_layer.MARKER] = hashlib.sha256(payload).hexdigest()
    count_work("article_transaction_rows", len(touched))
    count_work("article_transaction_index_bytes", path.stat().st_size)
    count_work("article_transaction_carried", len(retain))



def base_index(root, *, view=None):
    from . import editor_layer
    marker = root/editor_layer.MARKER
    if not marker.is_file() or json.loads(marker.read_bytes()).get("schema") != SCHEMA:
        return None
    from .bundle_view import DirectoryBundleView
    from .fact_overlay import _base
    if view is None:
        view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=root)
    elif view._dir != root:
        raise ValueError("INVALID_TRANSACTION_SCOPE")
    view.verify_manifest_identity()
    base = _base(view)
    path = Path(base.verified_file_path("catalog.sqlite"))
    if path.is_symlink() or path.resolve() != base._dir.resolve()/"catalog.sqlite":
        raise ValueError("INVALID_TRANSACTION_BASE")
    return path
