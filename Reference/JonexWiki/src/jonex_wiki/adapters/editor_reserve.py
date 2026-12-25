"""A disposable, durable edit base prepared for any article before the editor opens.

No symlinks or overlays are exposed to readers. A consumed reserve always
becomes a normal, self-contained publication, with a final integrity walk.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import asynccontextmanager, closing
from functools import lru_cache
from pathlib import Path

from jonex_wiki.adapters.bundle_view import DirectoryBundleView

log = logging.getLogger(__name__)
SCHEMA = "editor-reserve-v1"
CATALOG = "catalog.sqlite"
MIN_FILES = 2048
MAX_BYTES = 2048 * 1024 * 1024
_TABLES = {
    "prose_blocks": ("id IN (SELECT block FROM block_placements WHERE article LIKE 'articles/authored/%')",
                     "id IN (SELECT block FROM seed.block_placements WHERE article != ?)"),
    "block_placements": ("article LIKE 'articles/authored/%'", "article != ?"),
    "collection_predicates": ("article LIKE 'articles/authored/%'", "article != ?"),
    "dependencies": ("consumer_kind='authored'", "consumer != ?"),
    "authored_articles": ("1", "path != ?"),
}


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _root(view):
    return view._dir.parent.parent / "editor-reserve" / view.manifest_hash


def available(view):
    from .editor_layer import ready
    if ready(view):
        return True
    root = _root(view)
    return (len(view._manifest_raw["files"]) >= MIN_FILES and not root.parent.is_symlink()
            and not root.is_symlink() and (root / "seal.json").is_file())


def _identity(view):
    return [SCHEMA, view.tenant_id, view.context_id, view.manifest_hash]


def same_source_state(parent, edits, sealed):
    """Existing decisions are part of the base. Only deltas invalidate it."""
    from jonex_wiki.domain.reading.authored_edits import EDITS, metadata

    try:
        previous = json.loads(parent.read_bytes(EDITS)) if EDITS in parent._manifest_raw["files"] else {}
        if (previous.get("bindings") or {}) != (sealed.get("bindings") or {}):
            return False
        old = metadata(parent)
        return all((old.get(key) or {}) == (edits.get(key) or {}) for key in ("facts", "source_effects"))
    except (OSError, KeyError, ValueError, TypeError):
        return False


@lru_cache(maxsize=1)
def _warm_segmentation():
    """Load the shared dictionary once, with no tenant data or user text."""
    try:
        import jieba
        jieba.setLogLevel(logging.ERROR)
        jieba.initialize()
    except ImportError:
        return  # Same optional dependency as fts_text.
    except Exception as exc:
        log.info("Segmenter warmup skipped type=%s", type(exc).__name__)


def recover(layout, tenant, kb):
    """Called by the single-instance startup owner before accepting edits."""
    scope = tenant, kb
    root = layout.kb_dir(*scope) / "compile" / "editor-reserve"
    try:
        if root.is_symlink() or layout.compilation_paused(*scope):
            return None
        current = layout.resolve_published(*scope)
        if root.is_dir():
            for work in root.iterdir():
                if work.name.startswith((".making-", ".claimed-", ".carry-", ".backup-")) and not work.is_symlink():
                    shutil.rmtree(work, ignore_errors=True)
        if (current is None or current != layout.versions_dir(*scope, current.name)
                or (root / current.name / "seal.json").is_file()):
            return None
        from .editor_layer import base_name, PROOFS
        base = base_name(current)
        cache = root / (base or current.name)
        from .layer_manifest import TABLE
        if (cache / TABLE).is_file() and (cache / "layer.json").is_file():
            _warm_segmentation()
            # Startup may just have unlinked an orphaned speculative version.
            # Resolve stale local proofs without walking shared pages.
            if base:
                from .editor_layer import finalize_proofs
                from .artifact_store import ArtifactStoreAdapter
                store = ArtifactStoreAdapter(layout, tenant_id=tenant, kb_id=kb)
                finalize_proofs(store, current.name, compact_only=True)
            return None
        # A previous full version can be retired after the compiler wrote
        # the first seal. A restart may have interrupted the async refresh.
        if (cache / PROOFS).is_file() or (base and not (cache / "layer.json").is_file()):
            return None
        info = (current / "indexes" / "manifest.json").stat()
        if info.st_size >= 64 * MIN_FILES:
            return info.st_mtime_ns, scope, current.name
    except (OSError, ValueError, TypeError, KeyError) as exc:
        log.info("Skipping edit reserve recovery type=%s", type(exc).__name__)
    return None


def _strip(view, seed, carried=None, *, catalog=None, sparse=False):
    """Keep the expensive, compacted source DB free of *all* prior article rows."""
    from jonex_wiki.domain.engine.compile.coherent_catalog import cache_article_spans, index_authored_articles, fts_text
    from jonex_wiki.domain.reading.authored_articles import iter_authored_articles

    path = catalog or (view._dir / CATALOG)
    files = view._manifest_raw["files"]
    data = {k: view.read_bytes(k) for k in files if k.startswith("articles/authored/") and k.endswith(".md")}
    articles = list(iter_authored_articles(data, lambda k: data[k].decode()))
    if not articles:
        raise ValueError("NO_EDITABLE_ARTICLES")
    with closing(sqlite3.connect(path)) as db:
        bound = {r[0] for r in db.execute(
            "SELECT article FROM collection_predicates WHERE article LIKE 'articles/authored/%'")}
    if bound != {path for path, _, _ in articles}:
        if not index_authored_articles(path, files, data, rebuild=True):
            raise ValueError("MISSING_ARTICLE_BINDINGS")
    with closing(sqlite3.connect(path)) as db, db:
        if sparse:
            db.execute("PRAGMA secure_delete=ON")
        if dict(db.execute("SELECT path,title FROM authored_articles")) != {p:t for p,t,_ in articles}:
            raise ValueError("ARTICLE_DIRECTORY_MISMATCH")
        db.execute("ATTACH DATABASE ? AS seed", (str(seed),))
        if carried:
            db.execute("CREATE TABLE seed.spans(source TEXT,start INTEGER,end INTEGER,record TEXT,fact TEXT)")
            db.executemany("INSERT INTO seed.spans VALUES(?,?,?,?,?)",
                           ((*key, record, fact) for key, rows in carried["spans"].items()
                            for record, fact in rows))
        else:
            cache_article_spans(db, articles, files)
        db.execute("CREATE TABLE seed.tokens(path TEXT PRIMARY KEY, title TEXT, body TEXT)")
        db.executemany("INSERT INTO seed.tokens VALUES(?,?,?)",
                       ((p, fts_text(t), fts_text(b)) for p,t,b in articles))
        if not carried:
            db.execute("DROP TABLE authored_search")
        for table, (where, _) in _TABLES.items():
            db.execute(f"CREATE TABLE seed.{table} AS SELECT * FROM main.{table} WHERE {where}")
            if not carried:
                db.execute(f"DELETE FROM main.{table} WHERE {where}")
        db.commit()
        if sparse:
            # Keep unchanged source and record pages shared. VACUUM would
            # rewrite the entire automatic DB just to remove article postings.
            return
        if carried:
            compact = Path(carried["temp"].name) / CATALOG
        else:
            compact = seed.parent / "source-only.sqlite"
            db.execute("VACUUM main INTO ?", (str(compact),))
    os.replace(compact, path)


def _fill(path, seed, vacant):
    """Only unchanged rows cross from the private cache to the new catalogue."""
    with closing(sqlite3.connect(path, uri=True)) as db, db:
        db.execute("PRAGMA secure_delete=ON")
        db.execute("ATTACH DATABASE ? AS seed", (seed.absolute().as_uri()+"?mode=ro&immutable=1",))
        db.execute("BEGIN")
        for table, (_, where) in _TABLES.items():
            if vacant is None:
                db.execute(f"INSERT INTO main.{table} SELECT * FROM seed.{table}")
            else:
                db.execute(f"INSERT INTO main.{table} SELECT * FROM seed.{table} WHERE {where}", (vacant,))
        if vacant is not None:
            if db.execute("INSERT INTO main.authored_articles SELECT ordinal,path,'','[]' "
                          "FROM seed.authored_articles WHERE path=?", (vacant,)).rowcount != 1:
                raise ValueError("UNKNOWN_RESERVE_ARTICLE")
            db.execute("INSERT INTO main.collection_predicates VALUES(?,'{}','')", (vacant,))
        db.execute("CREATE VIRTUAL TABLE main.authored_search USING "
                   "fts5(title,body,content='',tokenize='unicode61 remove_diacritics 2')")
        db.execute("INSERT INTO main.authored_search(rowid,title,body) "
                   "SELECT a.ordinal,coalesce(t.title,''),coalesce(t.body,'') FROM main.authored_articles a "
                   "LEFT JOIN seed.tokens t ON t.path=a.path AND a.path!=? ORDER BY a.ordinal", (vacant or "",))
        spans = {}
        # Existing v1 reserves are still usable, with ordinary DB lookup.
        if db.execute("SELECT 1 FROM seed.sqlite_master WHERE type='table' AND name='spans'").fetchone():
            for source, start, end, record, fact in db.execute("SELECT * FROM seed.spans"):
                spans.setdefault((source, start, end), []).append((record, fact))
        return spans


def backup(root):
    """A second independent tree lets closely spaced publications overlap."""
    from jonex_wiki.adapters.artifact_store import _fork_editor_tree
    tree = root / "tree"
    if not tree.is_dir() or (root / "spare").exists():
        return
    temp = Path(tempfile.mkdtemp(prefix=".backup-", dir=root.parent))
    try:
        _fork_editor_tree(tree, temp / "spare", independent=True)
        (temp / "spare").rename(root / "spare")
    except OSError:
        # Consumption can win this race. A backup is optional.
        pass
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def _restore_tree(view, tree, carried):
    """Overlay the sealed differences, never write through a borrowed path."""
    donor = Path(carried["temp"].name)
    (donor / "spare").rename(tree)
    if tree.is_symlink() or (tree / CATALOG).is_symlink():
        raise ValueError("INVALID_SPARE_TREE")
    (tree / CATALOG).rename(donor / CATALOG)
    previous = carried["files"]
    files = view._manifest_raw["files"]
    updates = [name for name, checksum in files.items()
               if checksum != previous.get(name) or name == CATALOG]
    if previous.keys() - files.keys():
        raise ValueError("REMOVED_RESERVE_FILE")
    for name in [*updates, "indexes/manifest.json"]:
        dest = tree / name
        if dest.is_symlink() or not dest.resolve().is_relative_to(tree.resolve()):
            raise ValueError("INVALID_RESERVE_PATH")
        dest.parent.mkdir(exist_ok=True, parents=True)
        temp = donor / "overlay"
        shutil.copyfile(view._dir / name, temp)
        os.replace(temp, dest)


def build(view, carried=None):
    """Prepare outside the version lock. Caller pins the immutable input."""
    from jonex_wiki.adapters.artifact_store import _fork_editor_tree
    from . import editor_layer
    files = view._manifest_raw["files"]
    if (len(files) < MIN_FILES or CATALOG not in files or available(view)
            or not any(p.startswith("articles/authored/") for p in files)):
        return None
    view.verify_manifest_identity()
    root = _root(view)
    if root.parent.is_symlink():
        return None
    root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    free = shutil.disk_usage(root.parent).free
    if len(files) >= editor_layer.MIN_FILES and editor_layer.MARKER not in files:
        if free < 3 * (view._dir / CATALOG).stat().st_size + 512 * 1024 * 1024:
            return None
        work = Path(tempfile.mkdtemp(prefix=".making-", dir=root.parent))
        try:
            return editor_layer.prepare(view, work)
        except BaseException:
            shutil.rmtree(work, ignore_errors=True)
            raise
    if editor_layer.MARKER in files:
        return None
    if view._packs.packs:
        return None
    size = sum((view._dir / name).stat().st_size for name in files)
    if size > MAX_BYTES or free < 3 * size + 512 * 1024 * 1024:
        return None
    work = Path(tempfile.mkdtemp(prefix=".making-", dir=root.parent))
    try:
        tree = work / "tree"
        # Independent inodes keep proofs stable when a retained version
        # is unlinked. Never update a shared catalogue, even on fallback.
        if carried and carried["identity"] == _identity(view):
            _restore_tree(view, tree, carried)
        else:
            carried = None
            _fork_editor_tree(view._dir, tree, independent=True)
        clone = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id, revision_dir=tree)
        clone.is_published_revision = False
        if _identity(clone) != _identity(view) or clone._manifest_raw["files"] != files:
            raise ValueError("RESERVE_BASE_CHANGED")
        clone.verify_integrity()
        seed = work / "seed.sqlite"
        # When decisions changed, use the copied *new* DB and recompute
        # the seed. The old compact DB must never cross that boundary.
        reuse = carried if carried and carried.get("compact") else None
        _strip(clone, seed, reuse)
        catalog_digest = _digest(tree / CATALOG)
        if reuse and catalog_digest != reuse["digest"]:
            raise ValueError("CHANGED_SOURCE_INDEX")
        # Bound the second slot. Refill that slot later when this is itself
        # a rapid hand-off, so a second publisher can use the tree now.
        if size <= 640 * 1024 * 1024 and free >= 4 * size + 512 * 1024 * 1024:
            if not carried:
                backup(work)
            else:
                (work / "backup-pending").touch()
        identities = [clone._verified_files.get(name) for name in sorted(files)]
        stamp = DirectoryBundleView._file_identity((tree / CATALOG).stat())
        seal = json.dumps(dict(identity=_identity(view), files=identities, catalog=catalog_digest,
                               catalog_stamp=stamp,
                               seed=_digest(seed)), separators=(",", ":")).encode()
        (work / "seal.json").write_bytes(seal)
        (work / "seal.sha256").write_text(hashlib.sha256(seal).hexdigest())
        return work
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise


@asynccontextmanager
async def provision(store, key):
    """Build outside the lock. Install only if the matching version wins."""
    work = None

    def prepare():
        view = store.open_staged_revision(key)
        return view, build(view)

    if key:
        task = asyncio.create_task(asyncio.to_thread(prepare))
        try:
            view, work = await asyncio.shield(task)
        except asyncio.CancelledError:
            result, = await asyncio.gather(task, return_exceptions=True)
            if isinstance(result, tuple) and result[1]:
                await asyncio.to_thread(shutil.rmtree, result[1], True)
            raise
        except Exception as exc:
            log.info("Edit reserve unavailable type=%s", type(exc).__name__)

    def install(sha):
        if work and sha == view.manifest_hash:
            try:
                work.rename(_root(view))
            except OSError as exc:
                log.info("Edit reserve install failed type=%s", type(exc).__name__)

    try:
        yield install
    finally:
        if work and work.exists():
            await asyncio.to_thread(shutil.rmtree, work, True)


def acquire(parent, staging, path):
    """Claim once. Validate the private seed before any of it can be used."""
    root = _root(parent)
    claimed = root.parent / (".claimed-" + uuid.uuid4().hex)
    if not available(parent) or not (root / "seal.json").is_file():
        return None
    try:
        root.rename(claimed)
    except OSError:
        return None
    try:
        if any((claimed / entry).is_symlink() for entry in ("seal.json", "seal.sha256")):
            return None
        data = (claimed / "seal.json").read_bytes()
        if hashlib.sha256(data).hexdigest() != (claimed / "seal.sha256").read_text():
            return None
        seal = json.loads(data)
        files = parent._manifest_raw["files"]
        tree, seed = claimed / "tree", claimed / "seed.sqlite"
        catalog = tree / CATALOG
        if (seal["identity"] != _identity(parent) or len(seal["files"]) != len(files)
                or any(p.is_symlink() for p in (claimed, tree, seed, catalog))
                or catalog.stat().st_nlink != 1 or _digest(seed) != seal["seed"]
                or any((tree / (CATALOG + suffix)).exists() for suffix in ("-journal", "-wal", "-shm"))
                or (DirectoryBundleView._file_identity(catalog.stat()) != tuple(seal.get("catalog_stamp", ()))
                    and _digest(catalog) != seal["catalog"])):
            return None
        # No writes through a substituted directory, even for an overlay
        # which will be replaced before the final integrity walk.
        directories = {"indexes"}
        for name in files:
            directory = name.rpartition("/")[0]
            while directory and directory not in directories:
                directories.add(directory)
                directory = directory.rpartition("/")[0]
        if any((tree / name).is_symlink() for name in directories):
            return None
        proofs = {name:tuple(stamp) for name,stamp in zip(sorted(files), seal["files"])
                  if name != CATALOG and stamp}
        spans = _fill(catalog, seed, path)
        staging.parent.mkdir(parents=True, exist_ok=True)
        carry = None
        spare = claimed / "spare"
        if spare.is_dir() and not spare.is_symlink():
            temp = tempfile.TemporaryDirectory(prefix=".carry-", dir=root.parent, ignore_cleanup_errors=True)
            spare.rename(Path(temp.name) / "spare")
            carry = dict(temp=temp, digest=seal["catalog"], spans=spans, files=files)
        tree.rename(staging)
        return proofs, spans, carry
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        log.info("Edit reserve discarded type=%s", type(exc).__name__)
        return None
    finally:
        shutil.rmtree(claimed, ignore_errors=True)
