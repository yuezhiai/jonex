"""A publication overlay for edits to located source text.

Keep the public source, authored pages and editable index current at commit.
The small edit map contains lengths and offsets in ONE full base generation,
never replaced text. Compatibility projections are generated only on demand.
"""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import threading

from jonex_wiki.domain.engine.compile.effective_material import _SpanOffsets, _edited_text
from jonex_wiki.kernel.telemetry import count_work
from . import editor_layer
from .layer_manifest import FileMap

MARKER = "fact-overlay.json"
SCHEMA = "wiki.fact-overlay.v1"
# Below this size a standalone directory is cheaper than a second view.
MIN_SHARED = 256
_LOCKS = tuple(threading.Lock() for _ in range(32))


def _encode(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _source_path(sid):
    if not isinstance(sid, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,200}", sid) or sid in (".", ".."):
        raise ValueError("INVALID_FACT_SOURCE")
    return f"sources/articles/{sid}.md"


def _base(view):
    from .bundle_view import DirectoryBundleView
    ref = editor_layer.base_name(view._dir, view._manifest_raw["files"]) or view.manifest_hash
    base = view._dir.parent.parent / "versions" / ref
    if base.is_symlink() or base.parent.is_symlink():
        raise ValueError("INVALID_FACT_BASE")
    original = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id, revision_dir=base)
    if ((original.tenant_id, original.context_id, original.manifest_hash) !=
            (view.tenant_id, view.context_id, ref) or editor_layer.MARKER in original._manifest_raw["files"]):
        raise ValueError("INVALID_FACT_BASE")
    original.verify_manifest_identity()
    return original


def descriptor(view):
    files = view._manifest_raw["files"]
    if MARKER not in files:
        return {}
    data = json.loads(view.read_bytes(MARKER))
    if (data.get("schema") != SCHEMA or not isinstance(files, FileMap) or data["base"] != files.base
            or not isinstance(data["sources"], dict) or editor_layer.MARKER not in files):
        raise ValueError("INVALID_FACT_DESCRIPTOR")
    return data["sources"]


def _slices(sid, info, old, new):
    edits = []
    end = shift = 0
    for at, width, size in info["ranges"]:
        if (not all(type(n) is int for n in (at, width, size)) or at < end or min(width, size) <= 0
                or at + width > len(old) or at + shift + size > len(new)):
            raise ValueError("INVALID_FACT_RANGE")
        edits.append(dict(source_id=sid, source_path=_source_path(sid), kind="span", start=at,
                          document_id=info["document"], original=old[at:at+width],
                          value=new[at+shift:at+shift+size]))
        end = at + width
        shift += size - width
    if not edits or _edited_text(old, edits) != new:
        raise ValueError("INCONSISTENT_FACT_OVERLAY")
    return edits


def _compose(previous, updates, old, new):
    """Fold edits in current coordinates back into the original coordinates.

    An edit inside a previous replacement covers the whole original range.
    Keep the untouched prefix/suffix of its value by slicing the final text.
    Adjacent fields stay independent so later citations have exact endpoints.
    """
    forward, change = _SpanOffsets(previous), _SpanOffsets(updates)
    inverse = _SpanOffsets([dict(start=forward.move(e["start"]), original=e["value"], value=e["original"])
                            for e in previous])
    intervals = [(e["start"], e["start"] + len(e["original"])) for e in previous]
    intervals.extend((inverse.move(e["start"]), inverse.move(e["start"] + len(e["original"]), end=True))
                     for e in updates)
    merged = []
    for a, b in sorted(intervals):
        if merged and a < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    ranges = []
    for a, b in merged:
        left = change.move(forward.move(a))
        right = change.move(forward.move(b, end=True), end=True)
        if old[a:b] != new[left:right]:
            ranges.append([a, b-a, right-left])
    return ranges


def plan(view, records):
    """Check every changed source against the pinned parent before touching staging."""
    files = view._manifest_raw["files"]
    if (not isinstance(files, FileMap) or not files.projection or
            files.descriptor["count"] < MIN_SHARED or not records.get("pending")):
        return None
    changes = defaultdict(list)
    for edit in records["pending"]:
        if (edit.get("kind") != "span" or not edit.get("value") or not edit.get("original")
                or edit["source_path"] != _source_path(edit["source_id"])):
            return None
        changes[edit["source_id"]].append(edit)
    sources = descriptor(view)
    base = _base(view)
    bodies, offsets = {}, {}
    for sid, edits in changes.items():
        path = _source_path(sid)
        if path not in files:
            raise ValueError("UNREGISTERED_SOURCE")
        previous = sources.get(sid)
        edits.sort(key=lambda e:e["start"])
        doc = edits[0]["document_id"]
        if any(e["document_id"] != doc for e in edits) or previous and doc != previous["document"]:
            raise ValueError("FACT_SOURCE_MISMATCH")
        current = view.read_text(path)
        old = base.read_text(path) if previous else current
        prior = _slices(sid, previous, old, current) if previous else []
        new = _edited_text(current, edits)
        offsets[sid] = _SpanOffsets(edits)
        ranges = _compose(prior, edits, old, new)
        if ranges:
            info = sources[sid] = dict(document=doc, ranges=ranges)
            _slices(sid, info, old, new)
        elif old == new:
            sources.pop(sid, None)
        else:
            raise ValueError("INCONSISTENT_FACT_OVERLAY")
        bodies[path] = new.encode()
    return bodies, offsets, _encode(dict(schema=SCHEMA, base=files.base, sources=sources))


def apply(staging, records, checksums, overlays, planned):
    bodies, offsets, marker = planned
    for fact in (*records.get("facts", {}).values(), *records.get("source_effects", {}).values()):
        mapping = offsets.get(fact["source_id"])
        if mapping and fact["kind"] == "span":
            fact["start"] = mapping.move(fact["start"])
    records.pop("pending")
    overlays.update(bodies)
    overlays[MARKER] = marker
    protected = {row["document"] for row in json.loads(marker)["sources"].values()}
    for name in tuple(checksums):
        parts = name.split("/")
        if (name in {"state/compiler.json", "indexes/lexical.sqlite"} or
                len(parts) == 3 and parts[0] == "sources" and parts[1] in protected
                and parts[2].startswith(("original.", "delivered-original."))):
            (staging / name).unlink()
            del checksums[name]
    count_work("online_fact_sources", len(bodies))


def _inputs(view):
    base = _base(view)
    for sid, info in descriptor(view).items():
        path = _source_path(sid)
        old, new = base.read_text(path), view.read_text(path)
        yield sid, _slices(sid, info, old, new), old, new


def claim_lines(view):
    """Feed the existing query ranker a stream with effective propositions and coordinates."""
    from jonex_wiki.domain.engine.compile.effective_material import _claims
    originals, texts, offsets = {}, {}, {}
    for sid, edits, old, new in _inputs(view):
        originals[sid], texts[sid], offsets[sid] = old, new, _SpanOffsets(edits)
    path = Path(view._storage_path("claims/index.jsonl"))
    with path.open("rb") as stream:
        identity = view._file_identity(os.fstat(stream.fileno()))
        checksum = view._manifest_raw["files"]["claims/index.jsonl"]
        if not view.has_verified_file("claims/index.jsonl", checksum, os.fstat(stream.fileno())):
            raise ValueError("UNVERIFIED_FACT_INDEX")
        yield from _claims(stream, offsets, originals, texts)
        if view._file_identity(path.stat()) != identity:
            raise ValueError("FACT_INDEX_CHANGED")


def move_map(info):
    """Widths only, without retaining or allocating a copy of the document."""
    class Width:
        def __init__(self, n):
            if type(n) is not int or not 0 < n <= 4 * 1024 * 1024:
                raise ValueError("INVALID_FACT_WIDTH")
            self.n = n

        def __len__(self):
            return self.n
    return _SpanOffsets([dict(start=at, original=Width(old), value=Width(new))
                         for at, old, new in info["ranges"]])


def inverse_maps(sources):
    result = {}
    for sid, info in sources.items():
        shift, ranges = 0, []
        for at, old, new in info["ranges"]:
            ranges.append((at + shift, new, old))
            shift += new - old
        result[sid] = move_map({"ranges": ranges})
    return result


def attach_ranges(db, sources, schema="main", tables=("units", "record_locations", "source_page_spans")):
    """Projection for internal locator-only SQL. Do not use it to read record payload or FTS."""
    maps = {sid: move_map(info) for sid, info in sources.items()}
    if not maps:
        return
    def move(source, at, end):
        return maps[source].move(at, end=end) if source in maps else at
    db.create_function("wiki_offset", 3, move, deterministic=True)
    for table in tables:
        cols = [row[1] for row in db.execute(f"PRAGMA {schema}.table_info({table})")]
        if not {"source_id", "start_char", "end_char"} <= set(cols):
            continue
        fields = [f'wiki_offset(source_id,{col},{int(col=="end_char")}) AS {col}'
                  if col in ("start_char", "end_char") else '"' + col.replace('"', '""') + '"' for col in cols]
        db.execute(f"CREATE TEMP VIEW {table} AS SELECT {','.join(fields)} FROM {schema}.{table}")


def locator_db(view):
    """Return only to internal code which consumes positions, not source text."""
    files = getattr(view, "_manifest_raw", {}).get("files", {})
    if editor_layer.MARKER not in files and MARKER not in files:
        return view.open_sqlite("catalog.sqlite")
    path = Path(view._storage_path("catalog.sqlite"))
    db = sqlite3.connect(path.resolve().as_uri()+"?mode=ro&immutable=1", uri=True)
    try:
        if MARKER in files:
            attach_ranges(db, descriptor(view))
        db.execute("PRAGMA query_only=ON")
        return db
    except BaseException:
        db.close()
        raise

METADATA = ("query/resources.json", "query/media_catalog.json")


def metadata_bytes(view, path):
    """Refresh references to just the affected documents in a metadata response."""
    from jonex_wiki.domain.engine.compile.publication_projection import _contexts, _quoted_pairs, _substitute
    from jonex_wiki.domain.engine.compile.projection_aliases import Aliases
    data = json.loads(view._storage_bytes(path))
    sources = descriptor(view)
    for sid, edits, old, new in _inputs(view):
        document = sources[sid]["document"]
        updates = Aliases(_quoted_pairs(list(_contexts(old, edits))))
        positions = _SpanOffsets(edits)
        checksum = hashlib.sha256(new.encode()).hexdigest()
        for group in ("objects", "evidence", "assets"):
            rows = data.get(group, ())
            for n, row in enumerate(rows):
                if row.get("document_id") != document:
                    continue
                if updates and group != "evidence":
                    row = rows[n] = json.loads(_substitute(_encode(row).decode(), updates))
                loc = row.get("locator") or {}
                if loc.get("kind") == "article_span":
                    for key in ("start_char", "end_char"):
                        if type(loc.get(key)) is int:
                            loc[key] = positions.move(loc[key], end=key == "end_char")
                if group == "evidence" and row.get("path") == _source_path(sid):
                    row["body_sha256"] = checksum
                    row["start_char"] = positions.move(row["start_char"])
                    row["end_char"] = positions.move(row["end_char"], end=True)
    return _encode(data)


def derived(path):
    """These compiler-format projections must never be read from unchanged storage."""
    return path in {"catalog.sqlite", "claims.jsonl", "claims/index.jsonl", "source_contributions.json",
                    "state/compiler.json", "indexes/lexical.sqlite", "manifest.json"} or path.startswith(
        ("wiki/", "json-shards/", "articles/linked/", "articles/resources/", "sources/digests/",
         "articles/tables/", "indexes/links.", "query/"))


def _build(view, work):
    """Only portable/legacy consumers pay for expanding and rebuilding a directory.

    Copy-on-write for mutations. Never place a generated file in the publication.
    A standalone catalog includes both effective FTS and article dependencies.
    """
    from jonex_wiki.domain.engine.compile import effective_material, coherent_catalog
    from .artifact_store import _detach_catalog, _purge_postings
    from .bundle_view import bundle_sha_from_files
    from .layer_manifest import INDEX

    view.verify_integrity()
    pending = []
    original = {}
    for sid, edits, old, _ in _inputs(view):
        original[_source_path(sid)] = old.encode()
        pending.extend(edits)
    files = dict(view._manifest_raw["files"])
    for name in (editor_layer.MARKER, *editor_layer.article_indexes.members(files)):
        files.pop(name)
    files.pop(MARKER, None)  # A prose-only transaction has no fact changes.
    mkdirs = set()
    for name, digest in files.items():
        target = work / name
        if target.parent not in mkdirs:
            target.parent.mkdir(parents=True, exist_ok=True)
            mkdirs.add(target.parent)
        if name in original:
            target.write_bytes(original[name])
        elif name == editor_layer.CATALOG:
            editor_layer._copy_article_index(view._dir / name, target)
            if editor_layer._digest(target) != digest:
                raise ValueError("INVALID_CATALOG_COPY")
        else:
            from .immutable_packs import export_member
            if not export_member(view, name, target):
                os.link(view._dir / name, target)

    def write(name, content):
        if name not in files:
            raise ValueError("UNREGISTERED_EFFECTIVE_MATERIAL")
        path = work / name
        path.unlink()
        path.write_bytes(content)
        files[name] = hashlib.sha256(content).hexdigest()

    if MARKER in view._manifest_raw["files"]:
        effective_material.materialize(work, files, {"pending": pending}, write, _detach_catalog,
                                       digest_catalog=False, stream_claims=True)
        for name in METADATA:
            if name in files:
                write(name, metadata_bytes(view, name))
    catalog = work / editor_layer.CATALOG
    articles = {name:(work / name).read_bytes() for name in files
                if name.startswith("articles/authored/") and name.endswith(".md")}
    if not coherent_catalog.index_authored_articles(catalog, files, articles, rebuild=True):
        raise ValueError("MISSING_EFFECTIVE_ARTICLES")
    _purge_postings(catalog)
    files[editor_layer.CATALOG] = editor_layer._digest(catalog)
    digest = bundle_sha_from_files(files)
    header = dict(view._index)
    header.pop("file_layout", None)
    header.update(files=files, bundle_sha=digest, effective_parent=view.manifest_hash,
                  pages=sorted(p[5:-3] for p in files if p.startswith("wiki/") and p.endswith(".md")))
    (work / INDEX).write_bytes(_encode(header))
    return digest


def _open_read_tree(view, target):
    from .bundle_view import DirectoryBundleView
    if target.is_symlink():
        raise ValueError("INVALID_FACT_CACHE")
    key = target / "content"
    if key.is_symlink():
        raise ValueError("INVALID_FACT_CACHE")
    digest = key.read_text()
    if not re.fullmatch("[0-9a-f]{64}", digest) or (target / digest).is_symlink():
        raise ValueError("INVALID_FACT_CACHE")
    result = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id,
                                 revision_dir=target / digest)
    if ((result.tenant_id, result.context_id, result.manifest_hash, result.revision_id,
         result._index.get("effective_parent")) !=
            (view.tenant_id, view.context_id, digest, view.revision_id, view.manifest_hash)
            or MARKER in result._manifest_raw["files"]):
        raise ValueError("INVALID_FACT_CACHE")
    result.verify_manifest_identity()
    return result


def materialized(view):
    """Build at most one read cache per pinned revision. Failure is never a raw-base fallback."""
    if MARKER not in view._manifest_raw["files"]:
        from .article_transaction import SCHEMA as tx
        if (editor_layer.MARKER not in view._manifest_raw["files"] or
                json.loads(view.read_bytes(editor_layer.MARKER)).get("schema") != tx):
            return view
    if not re.fullmatch("[0-9a-f]{64}", view.manifest_hash):
        raise ValueError("INVALID_FACT_CACHE")
    view.verify_manifest_identity()
    root = view._dir.parent.parent / "fact-read"
    if root.is_symlink():
        raise ValueError("INVALID_FACT_CACHE")
    target = root / view.manifest_hash
    lock = _LOCKS[int(view.manifest_hash[:2],16) % len(_LOCKS)]
    with lock:
        if not target.exists():
            root.mkdir(exist_ok=True, mode=0o700)
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                cache = Path(tmp) / "cache"
                work = cache / "work"
                work.mkdir(parents=True)
                digest = _build(view, work)
                work.rename(cache / digest)
                (cache / "content").write_text(digest)
                _open_read_tree(view, cache).verify_integrity()
                try:
                    cache.rename(target)
                except OSError:
                    if not target.is_dir():
                        raise
            count_work("fact_compatibility_builds")
        return _open_read_tree(view, target)


def effective_root(root):
    """For existing directory consumers which cannot compose a delta themselves."""
    if not (root / MARKER).is_file():
        return root
    from .bundle_view import DirectoryBundleView
    view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=root)
    if MARKER not in view._manifest_raw["files"]:
        raise ValueError("UNREGISTERED_FACT_OVERLAY")
    return materialized(view)._dir
