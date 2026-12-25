"""An immutable source base with a version-local index of edited articles.

A layer always addresses one complete version, never another layer. Only
the two immutable bulk directories are shared by reference. All writable
locations are local to the version and are replaced atomically.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from contextlib import closing
from . import article_indexes, article_transaction

MARKER = "editor-layer.json"
ARTICLES = "authored.sqlite"
CATALOG = "catalog.sqlite"
_BASE_PROOF = "base:catalog.sqlite"
BULK = ("wiki", "json-shards")
PREFIXES = tuple(d + "/" for d in BULK)
SCHEMA = "wiki.editor-layer.v1"
PARTITIONED = "wiki.editor-layer.v2"
PROOFS = "base-proofs.json"
RECHECK = "retired-base-proofs.json"
MIN_FILES = 2048
_REVISION_JSON = ("manifest.json", "query/corpus.json", "query/navigation.json",
                  "sources/registry.json", "provenance.json")


def _revision_template(data):
    """Record the exact top-level field slice in the canonical JSON encoding."""
    from jonex_wiki.domain.reading.authored_edits import encoded
    value = json.loads(data)
    if not isinstance(value, dict) or not isinstance(value.get("revision_id"), str):
        return None
    before = {k: v for k, v in value.items() if k < "revision_id"}
    after = {k: v for k, v in value.items() if k > "revision_id"}
    prefix = b"{" + (encoded(before)[1:-1] + b"," if before else b"") + b'"revision_id":'
    suffix = (b"," + encoded(after)[1:-1] if after else b"") + b"}"
    digest = hashlib.sha256(prefix)
    digest.update(suffix)
    return [len(prefix), len(suffix), digest.hexdigest()]


def rewrite_revision_json(data, old, new, template=None):
    """Only replace a field proven to have the original canonical surroundings.

    A changed projection or legacy file takes the original full JSON path.
    The template alone never certifies the bytes being read from a parent.
    """
    from jonex_wiki.domain.reading.authored_edits import encoded
    if template is not None:
        start, suffix_length, expected = template
        end = len(data) - suffix_length
        if 0 < start <= end < len(data) and data[start:end] == encoded(old):
            digest = hashlib.sha256(memoryview(data)[:start])
            digest.update(memoryview(data)[end:])
            if digest.hexdigest() == expected:
                return data[:start] + encoded(new) + data[end:]
    value = json.loads(data)
    value["revision_id"] = new
    return encoded(value)


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def base_name(root, files=None):
    """Fail closed on a missing/corrupt reference, also during retention."""
    marker = root / MARKER
    if marker.is_symlink():
        raise ValueError("INVALID_LAYER_MARKER")
    if files is None:
        if not marker.exists():
            if (root / ARTICLES).exists() or any((root / d).is_symlink() for d in BULK):
                raise ValueError("MISSING_LAYER_MARKER")
            return None
        files = json.loads((root / "indexes/manifest.json").read_bytes())["files"]
    overlay = root / "fact-overlay.json"
    if (overlay.is_symlink() or overlay.exists() != ("fact-overlay.json" in files) or
            overlay.exists() and (MARKER not in files or _digest(overlay) != files["fact-overlay.json"])):
        raise ValueError("INVALID_FACT_OVERLAY")
    if MARKER not in files:
        if ARTICLES in files or marker.exists() or any((root / d).is_symlink() for d in BULK):
            raise ValueError("UNREGISTERED_LAYER")
        return None
    raw = marker.read_bytes()
    data = json.loads(raw)
    name = data["base"]
    count = len(article_indexes.members(files))
    if (hashlib.sha256(raw).hexdigest() != files[MARKER]
            or (data["schema"] != (PARTITIONED if count > 1 else SCHEMA)
                and not (data["schema"] == article_transaction.SCHEMA and count == 1
                         and isinstance(data.get("overrides"), dict)))
            or data.get("article_parts", 1) != count
            or not re.fullmatch("[a-f0-9]{64}", name) or name == root.name
            or ARTICLES not in files or CATALOG not in files):
        raise ValueError("INVALID_LAYER_IDENTITY")
    if root.parent.name in ("versions", "staging"):
        for d in BULK:
            if (root / d).is_symlink():
                _shared(root, d, name)
    return name


def _shared(root, directory, base):
    # Both staging and versions are exactly one level below compile/.
    expected = "../../versions/" + base + "/" + directory
    link = root / directory
    target = root.parent.parent / "versions" / base / directory
    if (root.parent.name not in ("versions", "staging", "authored-input")
            or not link.is_symlink() or os.readlink(link) != expected
            or target.parent.parent.is_symlink() or target.parent.is_symlink()
            or target.is_symlink() or not target.is_dir() or (target.parent / MARKER).exists()):
        raise ValueError("INVALID_LAYER_DIRECTORY")
    return target


def shared_directories(root, files):
    base = base_name(root, files)
    if not base:
        return {}
    # A private compiler or standalone CLI projection has regular copies,
    # and must pass the normal no-symlinks integrity walk.
    if root.parent.name not in ("versions", "staging") and not any((root / d).is_symlink() for d in BULK):
        return {}
    if hasattr(files, "descriptor"):
        directories = files.descriptor["directories"]
    else:
        directories = [d for d in BULK if any(p.startswith(d + "/") for p in files)]
    return {d: _shared(root, d, base) for d in directories}


def member(root, name):
    """Keep the same path boundary as a full bundle for path-based readers."""
    root = root.resolve()
    from .immutable_packs import DIR, kind
    if DIR in Path(name).parts:
        raise ValueError("PATH_OUTSIDE_BUNDLE")
    target = (root / name).resolve()
    if name.startswith(PREFIXES) and ".." not in Path(name).parts and kind(name) and not target.is_file():
        from .bundle_view import DirectoryBundleView
        view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=root)
        if view._pack(name):
            view.verify_manifest_identity()
            return Path(view.verified_file_path(name))
    if target.is_relative_to(root):
        return target
    if name.startswith(PREFIXES) and ".." not in Path(name).parts:
        from .layer_manifest import registered
        files = registered(root)
        base = base_name(root, files)
        if base and name in files:
            directory, rest = name.split("/", 1)
            expected = _shared(root, directory, base) / rest
            if target == expected:
                return target
    raise ValueError("PATH_OUTSIDE_BUNDLE")


def line_tokenizer(cache):
    """Reuse only exact lines in one sealed base. Newlines delimit jieba runs."""
    from jonex_wiki.domain.engine.compile.material_aggregation import fts_text
    import unicodedata
    try:
        import jieba
    except ImportError:
        return fts_text

    def tokenize(body):
        if not re.search(r'[\u3400-\u9fff]', body):
            return body
        pieces = []
        for line in body.split("\n"):
            words = cache.get(line)
            if words is None:
                text = unicodedata.normalize("NFKC", line).casefold()
                words = " ".join(t for t in jieba.cut_for_search(text) if t.isalnum())
                if len(cache) < 65536:
                    cache[line] = words
            if words:
                pieces.append(words)
        return body + "\n" + " ".join(pieces)
    return tokenize


def _seed_lines(view, seed):
    # This cache is local to a single source generation. It never ships in
    # the public index. An older seed without the table remains readable.
    cache = {}
    tokenize = line_tokenizer(cache)
    remaining = 8 * 1024 * 1024
    with closing(sqlite3.connect(seed)) as db, db:
        db.execute("CREATE TABLE line_terms(line TEXT PRIMARY KEY, terms TEXT) WITHOUT ROWID")
        db.execute("CREATE INDEX span_lookup ON spans(source,start,end)")
        for path, posting in db.execute("SELECT path,body FROM tokens ORDER BY path"):
            if len(posting) > remaining:
                continue
            remaining -= len(posting)
            if tokenize(view.read_text(path)) != posting:
                return
        db.executemany("INSERT INTO line_terms VALUES (?,?)", cache.items())


def prepare(view, work, *, legacy_parts=False):
    """Build a single reusable source index. Never clone the page tree."""
    from . import editor_reserve as reserve
    from jonex_wiki.domain.reading.authored_edits import EDITS

    files = view._manifest_raw["files"]
    view.verify_integrity()
    for name in (CATALOG, EDITS, "compile_agent.json"):
        if name in files:
            (work / name).parent.mkdir(exist_ok=True, parents=True)
            from jonex_wiki.domain.engine.compile.catalog_snapshot import _clone
            if name != CATALOG or not _clone(view._dir / name, work / name):
                shutil.copyfile(view._dir / name, work / name)
            if _digest(work / name) != files[name]:
                raise ValueError("EDITOR_BASE_CHANGED")
    compact = work / CATALOG
    seed = work / "seed.sqlite"
    from .layer_manifest import project
    projection = project(view, work)
    reserve._strip(view, seed, catalog=compact, sparse=bool(projection and not legacy_parts))
    _seed_lines(view, seed)
    with closing(sqlite3.connect(seed)) as db:
        targets = article_indexes.projection(view, (row[0] for row in db.execute("SELECT path FROM authored_articles")))
    transaction = bool(projection and not legacy_parts and article_transaction.prepare(view, seed, targets))
    parts, groups = {}, {}
    if not transaction:
        groups = article_indexes.build(compact, seed, work)
        parts = {name: [_digest(work / name), view._file_identity((work / name).stat())]
                 for name in article_indexes.NAMES[:1+max(groups.values())]}
    for name in (EDITS, "compile_agent.json"):
        (work / name).unlink(missing_ok=True)
    compact_id = view._file_identity(compact.stat())
    seed_id = view._file_identity(seed.stat())
    templates = {name: _revision_template(view.read_bytes(name)) for name in _REVISION_JSON if name in files}
    stamp = dict(schema=SCHEMA, identity=reserve._identity(view), seed=_digest(seed), seed_identity=seed_id,
                 catalog=_digest(compact), catalog_identity=compact_id, articles=parts.get(ARTICLES,[None])[0],
                 article_parts=parts, article_groups=groups,
                 article_targets={} if transaction else targets, transaction=transaction,
                 revision_templates=templates,
                 projection=projection, proofs={} if projection else
                 {name: stat for name, stat in view._verified_files.items() if name.startswith(PREFIXES)})
    if view._file_identity(compact.stat()) != compact_id or view._file_identity(seed.stat()) != seed_id:
        raise ValueError("EDITOR_BASE_CHANGED")
    data = json.dumps(stamp, separators=(",", ":")).encode()
    (work / "layer.json").write_bytes(data)
    (work / "layer.sha256").write_text(hashlib.sha256(data).hexdigest())
    return work


def propagation_paths(view, changes):
    """None means a legacy version without complete article link coverage."""
    if not changes:
        return set()
    result = article_transaction.dependents(view, changes)
    if result is not NotImplemented:
        return result
    links = article_indexes.projection_for(view)
    return article_indexes.affected(links, changes) if links is not None else None


def location(view):
    base = base_name(view._dir, view._manifest_raw["files"]) or view.manifest_hash
    return view._dir.parent.parent / "editor-reserve" / base


def ready(view):
    if MARKER not in view._manifest_raw["files"] and len(view._manifest_raw["files"]) < MIN_FILES:
        return False
    return (location(view) / "layer.json").is_file()


def has_bulk(root):
    return any(not (root / name).is_symlink() and (root / name).is_dir() for name in BULK)


def mark_for_refresh(active):
    """An interrupted full-version GC must remain distinguishable at startup."""
    root = active.parent.parent / "editor-reserve" / (base_name(active) or active.name)
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("INVALID_LAYER_STORAGE")
    if (root / PROOFS).is_file():
        os.replace(root / PROOFS, root / RECHECK)


def finalize_proofs(store, sha, *, compact_only=False):
    """Seal the *post-cleanup* identities, off the human publication path.

    Discarding the private compiler checkpoint unlinks thousands of sibling
    hard links. Even if only ctime changed, hash the files again before
    carrying that proof across process boundaries. Never patch an old ctime.
    """
    from .editor_reserve import _identity
    view = store.open_revision(sha)
    if not ready(view):
        return
    root = location(view)
    if root.is_symlink() or root.parent.is_symlink():
        raise ValueError("INVALID_LAYER_STORAGE")
    from .layer_manifest import FileMap
    files = view._manifest_raw["files"]
    if isinstance(files, FileMap) and files.projection is not None:
        # The compiler may have just removed checkpoint links. Refresh
        # only the local payloads whose identity is no longer known. The
        # original catalog is read by the transaction reader even though
        # the editor forks a stripped copy. Seal each inode independently.
        from .bundle_view import _verify_batch, remember_verified_file
        files.check_root()
        expected = [*_identity(view)[:3], files.base]
        prior = _bulk_proofs(root, {"identity": expected, "proofs": {}})
        targets = [(name, view._dir / name, checksum) for name, checksum in files.local.items()]
        for name, path, checksum in targets:
            stat = path.lstat()
            if path.is_symlink() or not path.is_file():
                raise ValueError("INVALID_LAYER_FILE")
            if (prior.get(name) == [checksum, list(view._file_identity(stat))]
                    or view.has_verified_file(name, checksum, stat)):
                stamp = view._file_identity(stat)
            else:
                checked, _ = _verify_batch([(name, path, stat, checksum)])
                stamp = checked[0][1]
                remember_verified_file(stamp, checksum)
            view._verified_files[name] = stamp
        save_local_proofs(view)
        return
    if compact_only:
        return
    base = view if root.name == view.manifest_hash else store.open_revision(root.name)
    if (base.manifest_hash != root.name or base._dir.is_symlink()
            or not base.is_published_revision or MARKER in base._manifest_raw["files"]):
        raise ValueError("INVALID_LAYER_BASE")
    # Verify the active layer, including its source catalog. Only bulk files
    # with the same name and digest in the immutable base can inherit a proof.
    base.verify_manifest_identity()
    files = base._manifest_raw["files"]
    shared = {p: digest for p, digest in view._manifest_raw["files"].items() if p.startswith(PREFIXES)}
    if base is not view and shared != {p: digest for p, digest in files.items() if p.startswith(PREFIXES)}:
        raise ValueError("LAYER_SOURCE_CHANGED")
    identity = _identity(base)
    prior = _bulk_proofs(root, {"identity": identity, "proofs": {}})
    view._verified_files.update({p: tuple(stamp) for p, stamp in prior.items()
                                 if p in shared and isinstance(stamp, list) and len(stamp) == 5})
    view.verify_integrity()
    proof = {path: view._verified_files[path] for path in shared if path in view._verified_files}
    _write_proofs(root, identity, proof)


def save_local_proofs(view):
    """Persist only proven local inode/digest pairs. Never infer a stamp from a fresh stat."""
    from .editor_reserve import SCHEMA as reserve_schema
    files = view._manifest_raw["files"]
    if files.projection is None:
        return
    root = location(view)
    if root.is_symlink() or root.parent.is_symlink() or not root.is_dir():
        return
    identity = [reserve_schema, view.tenant_id, view.context_id, files.base]
    proof = {name: [files.local[name], stamp] for name, stamp in view._verified_files.items()
             if name in files.local}
    if view.manifest_hash == files.base and CATALOG in proof:
        proof[_BASE_PROOF] = proof[CATALOG]
    else:
        prior = _bulk_proofs(root, {"identity": identity, "proofs": {}})
        if _BASE_PROOF in prior:
            proof[_BASE_PROOF] = prior[_BASE_PROOF]
    _write_proofs(root, identity, proof)


def verified_catalog(view, checksum, stat):
    """Cold SQL reads may reuse a seal only for the same file in the same generation."""
    from .editor_reserve import SCHEMA as reserve_schema
    from .layer_manifest import FileMap
    files = view._manifest_raw.get("files")
    if not isinstance(files, FileMap) or files.projection is None:
        return False
    root = location(view)
    if root.is_symlink() or root.parent.is_symlink() or (view._dir / CATALOG).is_symlink():
        return False
    identity = [reserve_schema, view.tenant_id, view.context_id, files.base]
    prior = _bulk_proofs(root, {"identity": identity, "proofs": {}})
    key = _BASE_PROOF if view.manifest_hash == files.base else CATALOG
    return prior.get(key) == [checksum, list(view._file_identity(stat))]


def _write_proofs(root, identity, proof):
    from tempfile import NamedTemporaryFile

    payload = json.dumps([identity, proof], separators=(",", ":")).encode()
    # One atomic object. A concurrent reader can always use the initial seal.
    with NamedTemporaryFile(dir=root, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(hashlib.sha256(payload).hexdigest().encode() + b"\n" + payload)
            f.flush()
            os.replace(temp, root / PROOFS)
            (root / RECHECK).unlink(missing_ok=True)
        finally:
            temp.unlink(missing_ok=True)


def _bulk_proofs(root, seal):
    path = root / PROOFS
    if not path.is_file():
        # Reuse only individually unchanged files, just as with a fresh seal.
        path = root / RECHECK
    if not path.is_symlink() and path.is_file():
        try:
            expected, data = path.read_bytes().split(b"\n", 1)
            if hashlib.sha256(data).hexdigest().encode() == expected:
                scope, proof = json.loads(data)
                if scope == seal["identity"] and isinstance(proof, dict):
                    return proof
        except (OSError, ValueError, TypeError):
            pass
    return seal["proofs"]


def _link(src, dst, checksum, view, *, verified=()):
    from .bundle_view import remember_verified_file
    stat = src.lstat()
    if not src.is_file() or src.is_symlink():
        raise ValueError("INVALID_LAYER_FILE")
    prior = view._file_identity(stat)
    os.link(src, dst)
    after = view._file_identity(dst.lstat())
    # Link creation updates ctime. Only carry a positive proof through
    # that exact link, never a different inode or a different length/mtime.
    if prior[:-1] == after[:-1] and (prior == verified or view.has_verified_file(dst.name, checksum, stat)):
        remember_verified_file(after, checksum)
        return after


def _retire_links(directory, scope, *, draft=False):
    """Witness the inverse of _link on a layer already detached by retention.

    Never upgrade a stale ctime. Observe the exact verified inode through
    the same open handle, immediately either side of our own unlink.
    """
    from .bundle_view import DirectoryBundleView, remember_verified_file, _has_file_proof
    from .editor_reserve import SCHEMA as reserve_schema
    from .layer_manifest import TABLE
    from stat import S_ISREG

    owned = (re.fullmatch(r"authored-[0-9a-f]{32}", directory.name)
             if draft else directory.name.startswith("retired-"))
    if (directory.parent.name != "staging" or not owned
            or directory.is_symlink() or not (directory / MARKER).is_file()):
        return
    base = base_name(directory)
    root = directory.parent.parent / "editor-reserve" / base
    if root.is_symlink() or root.parent.is_symlink() or not (root / TABLE).is_file():
        return
    identity = [reserve_schema, *scope, base]
    prior = _bulk_proofs(root, {"identity": identity, "proofs": {}})
    if not prior:
        return
    changed = False
    stamp = DirectoryBundleView._file_identity
    # Only names found under the retired directory are ever removed. Never
    # follow shared links or use an untrusted cache key as a path.
    for path, dirs, names, parent in os.fwalk(directory, follow_symlinks=False):
        if Path(path) == directory:
            dirs[:] = [d for d in dirs if d not in BULK]
        for name in names:
            key = (Path(path) / name).relative_to(directory).as_posix()
            pair = prior.get(key)
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
                continue
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (not S_ISREG(current.st_mode) or current.st_nlink <= 1
                    or current.st_size < 1024 * 1024 and key != CATALOG
                    or (list(stamp(current)) != pair[1] and not (
                        draft and _has_file_proof(stamp(current), pair[0])))):
                continue
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                before = os.fstat(fd)
                if stamp(current) != stamp(before):
                    continue
                os.unlink(name, dir_fd=parent)
                after = os.fstat(fd)
            finally:
                os.close(fd)
            if stamp(before)[:-1] == stamp(after)[:-1] and before.st_nlink == after.st_nlink + 1:
                pair[1] = list(stamp(after))
                remember_verified_file(stamp(after), pair[0])
                changed = True
    if changed:
        _write_proofs(root, identity, prior)


def remove_retired(directory, scope, *, strict=False, draft=False):
    try:
        _retire_links(directory, scope, draft=draft)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        # A missed proof is always safe: the next reader will hash again.
        pass
    shutil.rmtree(directory, ignore_errors=not strict)


class _LineTerms(dict):
    def __init__(self, seed):
        self.seed = seed

    def get(self, line, default=None):
        if line in self:
            return self[line]
        row = self.seed.connection().execute("SELECT terms FROM line_terms WHERE line=?", (line,)).fetchone()
        if row and len(self) < 65536:
            self[line] = row[0]
        return row[0] if row else default


class SeedLookups:
    """Open the sealed private index only if a changed paragraph needs it."""
    def __init__(self, path, identity, stat_key, templates=None):
        self.path, self.identity, self.stat_key = path, identity, stat_key
        self.db = None
        self.lines = _LineTerms(self)
        self.templates = templates or {}

    def _check(self):
        if self.path.is_symlink() or self.stat_key(self.path.stat()) != self.identity:
            raise ValueError("INVALID_LAYER_BASE")

    def connection(self):
        if self.db is None:
            self._check()
            self.db = sqlite3.connect(self.path.absolute().as_uri()+"?mode=ro&immutable=1", uri=True)
        return self.db

    def get(self, key):
        return self.connection().execute(
            "SELECT record,fact FROM spans WHERE source=? AND start=? AND end=?", key).fetchall() or None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        if self.db is not None:
            self.db.close()
            self._check()


def _copy_article_index(source, dest):
    """An independent inode even on filesystems without reflinks.

    copy_file_range can share data extents on local Linux filesystems. A
    short copy or an unavailable syscall must never leave a partial index.
    fork verifies the full destination digest before it is writable by SQLite.
    """
    if not hasattr(os, "copy_file_range"):
        return shutil.copyfile(source, dest)
    with source.open("rb") as src, dest.open("xb") as out:
        remaining = os.fstat(src.fileno()).st_size
        try:
            while remaining:
                copied = os.copy_file_range(src.fileno(), out.fileno(), min(remaining, 64 << 20))
                if not copied:
                    break
                remaining -= copied
        except OSError:
            pass
        if remaining:
            src.seek(0)
            out.seek(0)
            out.truncate()
            shutil.copyfileobj(src, out, 1024 * 1024)


def fork(view, staging):
    """Return independent writable index, read-only source and verified spans."""
    from . import editor_reserve as reserve
    from .bundle_view import remember_verified_file

    view.verify_manifest_identity()
    files = view._manifest_raw["files"]
    root = location(view)
    if root.is_symlink() or root.parent.is_symlink() or any((root / n).is_symlink() for n in
            (CATALOG, ARTICLES, "layer.json", "layer.sha256", "seed.sqlite")):
        raise ValueError("INVALID_LAYER_STORAGE")
    data = (root / "layer.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != (root / "layer.sha256").read_text():
        raise ValueError("INVALID_LAYER_SEAL")
    seal = json.loads(data)
    seed_path = root / "seed.sqlite"
    seed_id = view._file_identity(seed_path.stat())
    if (seal["schema"] != SCHEMA or seal["identity"] != [reserve.SCHEMA, view.tenant_id,
            view.context_id, root.name] or (tuple(seal.get("seed_identity", ())) != seed_id
            and _digest(seed_path) != seal["seed"]) or view._file_identity(seed_path.stat()) != seed_id):
        raise ValueError("INVALID_LAYER_BASE")
    previous = MARKER in files
    if previous:
        shared_directories(view._dir, files)
        if files[CATALOG] != seal["catalog"]:
            raise ValueError("LAYER_SOURCE_CHANGED")
    from .layer_manifest import FileMap
    compact = isinstance(files, FileMap)
    if compact and files.projection is None:
        # A v2 child stores only local digests. Without its prepared base
        # index the safe fallback is expand(), never the flat v1 fork.
        raise ValueError("MISSING_LAYER_INDEX")
    if compact:
        if files.descriptor != seal["projection"]["descriptor"] or files.base != root.name:
            raise ValueError("INVALID_SHARED_INDEX")
        files.check_root()
        directories = files.descriptor["directories"]
    else:
        directories = [d for d in BULK if any(p.startswith(d + "/") for p in files)]
    staging.mkdir(parents=True)
    for d in directories:
        os.symlink("../../versions/" + root.name + "/" + d, staging / d, target_is_directory=True)
        _shared(staging, d, root.name)
    if compact:
        files = files.local
    prior = _bulk_proofs(root, seal) if compact else {}

    def verified(name, checksum, default=()):
        pair = prior.get(name)
        if (isinstance(pair, list) and len(pair) == 2 and pair[0] == checksum
                and isinstance(pair[1], list) and len(pair[1]) == 5):
            return tuple(pair[1])
        return tuple(default)

    for name, checksum in files.items():
        if name.startswith(PREFIXES) or name in (MARKER, CATALOG, *article_indexes.NAMES):
            continue
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("INVALID_LAYER_PATH")
        dest = staging / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        _link(view._dir / name, dest, checksum, view, verified=verified(name, checksum))
    catalog = staging / CATALOG
    trusted = _link(root / CATALOG, catalog, seal["catalog"], view,
                    verified=verified(CATALOG, seal["catalog"], seal.get("catalog_identity", ())))
    if not trusted:
        from .bundle_view import _verify_batch
        checked, _ = _verify_batch([(CATALOG, catalog, catalog.lstat(), seal["catalog"])])
        remember_verified_file(checked[0][1], seal["catalog"])
    source = view._dir if previous else root
    parts = seal.get("article_parts")
    result = {CATALOG: seal["catalog"]}
    groups = seal.get("article_groups")
    content = dict(schema=SCHEMA, base=root.name)
    previous_marker = json.loads(view.read_bytes(MARKER)) if previous else {}
    transaction = bool(seal.get("transaction") and compact and not previous)
    if previous_marker.get("schema") == article_transaction.SCHEMA:
        if not compact or not seal.get("transaction"):
            raise ValueError("MISSING_TRANSACTION_BASE")
        transaction = True
    elif previous or not compact or not seal.get("transaction"):
        transaction = False
    if transaction:
        content.update(schema=article_transaction.SCHEMA,
                       overrides=previous_marker.get("overrides", {}))
    elif parts and groups:
        names = article_indexes.members(parts)
        links = (json.loads(view.read_bytes(MARKER)).get("article_targets") if previous
                 else seal["article_targets"])
        if (not links or set(links) != groups.keys() or set(groups.values()) != set(range(len(names)))
                or previous and article_indexes.members(files) != names):
            raise ValueError("INVALID_ARTICLE_PARTITIONS")
        for name in names:
            checksum = files[name] if previous else parts[name][0]
            _link(source / name, staging / name, checksum, view,
                  verified=verified(name, checksum, parts[name][1] if not previous else ()))
            result[name] = checksum
        content.update(article_targets=links, article_parts=len(names),
                       schema=PARTITIONED if len(names) > 1 else SCHEMA)
    else:
        if previous and len(article_indexes.members(files)) > 1:
            raise ValueError("MISSING_ARTICLE_PARTITIONS")
        _copy_article_index(source / ARTICLES, staging / ARTICLES)
        if _digest(staging / ARTICLES) != (files[ARTICLES] if previous else seal["articles"]):
            raise ValueError("INVALID_ARTICLE_INDEX")
    if compact:
        content["shared"] = seal["projection"]["descriptor"]
    marker = json.dumps(content, separators=(",", ":")).encode()
    (staging / MARKER).write_bytes(marker)
    if "seed_identity" in seal:
        spans = SeedLookups(seed_path, seed_id, view._file_identity, seal.get("revision_templates"))
        spans.groups = groups
        spans.transaction = transaction
        lines = spans.lines
    else:
        with closing(sqlite3.connect(seed_path.absolute().as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            spans = {}
            for source, start, end, record, fact in db.execute("SELECT * FROM spans"):
                spans.setdefault((source, start, end), []).append((record, fact))
            lines = {}
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='line_terms' AND type='table'").fetchone():
                lines = dict(db.execute("SELECT line,terms FROM line_terms"))
    stamps = {} if compact else {name:tuple(stamp) for name, stamp in _bulk_proofs(root, seal).items()
              if name.startswith(PREFIXES)}
    result[MARKER] = hashlib.sha256(marker).hexdigest()
    return stamps, spans, result, lines


def attach_articles(db, index):
    """Legacy single-file callers and partition-aware catalogue readers."""
    article_indexes.attach(db, [index] if isinstance(index, Path) else index)


def expand(view, staging):
    """Fork the effective source files for mutation and defer the article index.

    The final publisher reconstructs the authored index against the revised
    source catalog. Rebuilding that index against the old source first would
    repeat expensive article/span work and insert obsolete bindings.
    """
    view.verify_integrity()
    staging.mkdir(parents=True)
    files = dict(view._manifest_raw["files"])
    for name in article_indexes.members(files):
        del files[name]
    del files[MARKER]
    directories = {staging}
    for name, checksum in files.items():
        target = staging / name
        if target.parent not in directories:
            target.parent.mkdir(parents=True, exist_ok=True)
            directories.add(target.parent)
        from .immutable_packs import export_member
        if not export_member(view, name, target):
            _link(view._dir / name, target, checksum, view, verified=view._verified_files.get(name, ()))
    return files
