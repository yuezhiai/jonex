"""A small edit manifest anchored to one full immutable publication.

The immutable file table is a derived cache. Its independently hashed buckets
allow membership checks without a full list. Losing it only costs a cold read
of the original index. Neither the cache nor a chain of edits is required to
open an archived layer.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from pathlib import Path

from .editor_layer import BULK, PREFIXES, MARKER, base_name

INDEX = "indexes/manifest.json"
TABLE = "members.bin"
COMPACT = "wiki.edit-manifest.v2"


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _encode(data):
    return json.dumps(data, separators=(",", ":"), sort_keys=True).encode()


def _identity(path):
    stat = path.lstat()
    if path.is_symlink() or not path.is_file():
        raise ValueError("INVALID_BASE_MANIFEST")
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _bucket(name):
    return hashlib.sha256(name.encode()).digest()[0]


def _partition(shared, output=None):
    groups = [{} for _ in range(256)]
    for name, checksum in shared.items():
        groups[_bucket(name)][name] = checksum
    locations, offset = [], 0
    for group in groups:
        data = _encode(group)
        locations.append([offset, len(data), _digest(data)])
        if output is not None:
            output.write(data)
        offset += len(data)
    return locations


def project(view, work):
    """Called only after the compiler has verified the entire base."""
    path = view._dir / INDEX
    stamp = _identity(path)
    raw = path.read_bytes()
    header = json.loads(raw)
    files = header.pop("files")
    if (stamp != _identity(path) or header["bundle_sha"] != view.manifest_hash
            or files != view._manifest_raw["files"] or MARKER in files):
        raise ValueError("EDITOR_BASE_CHANGED")
    header.pop("pages", None)
    shared = {k: v for k, v in files.items() if k.startswith(PREFIXES)}
    header["files"] = {k: v for k, v in files.items() if not k.startswith(PREFIXES)}
    with (work / TABLE).open("xb") as stream:
        table = _partition(shared, stream)
    descriptor = dict(count=len(shared), manifest=_digest(raw), buckets=_digest(_encode(table)),
                      directories=[d for d in BULK if any(k.startswith(d + "/") for k in shared)])
    return dict(header=header, stamp=stamp, descriptor=descriptor, table=table)


def _prepared(root, base):
    """Read the small, checksummed compiler seal in this KB only."""
    cache = root.parent.parent / "editor-reserve" / base
    path = cache / "layer.json"
    if (cache.is_symlink() or cache.parent.is_symlink() or path.is_symlink()
            or (cache / "layer.sha256").is_symlink() or not (cache / TABLE).is_file()):
        return None
    try:
        data = path.read_bytes()
        if _digest(data) != (cache / "layer.sha256").read_text():
            return None
        seal = json.loads(data)
        projection = seal["projection"]
        if (seal["identity"][-1] == base and projection["header"]["bundle_sha"] == base
                and not (cache / TABLE).is_symlink()):
            return projection
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    return None


class FileMap(Mapping):
    """Expose the logical manifest to readers, the local entries to editors."""

    def __init__(self, local, root, base, descriptor, projection):
        self.local = local
        self.root = root
        self.base = base
        self.descriptor = descriptor
        self.projection = projection
        self._parts = {}
        self._all = None
        if (not isinstance(descriptor["count"], int) or descriptor["count"] < 0
                or any(d not in BULK for d in descriptor["directories"])
                or any(k.startswith(PREFIXES) for k in local)):
            raise ValueError("INVALID_SHARED_INDEX")
        if projection is not None and (projection["descriptor"] != descriptor
                or _digest(_encode(projection["table"])) != descriptor["buckets"]):
            raise ValueError("INVALID_SHARED_INDEX")

    @property
    def source(self):
        return self.root.parent.parent / "versions" / self.base / INDEX

    def check_root(self):
        path = self.source
        if path.parent.is_symlink() or path.parent.parent.is_symlink() or path.parent.parent.parent.is_symlink():
            raise ValueError("INVALID_BASE_MANIFEST")
        current = _identity(path)
        if self.projection is None or current != self.projection["stamp"]:
            data = path.read_bytes()
            if _digest(data) != self.descriptor["manifest"] or current != _identity(path):
                raise ValueError("BASE_MANIFEST_CHANGED")

    def all_shared(self):
        if self._all is None:
            from .bundle_view import bundle_sha_from_files
            from jonex_wiki.kernel.telemetry import count_work
            count_work("editor_full_base_manifest_reads")
            raw = self.source.read_bytes()
            if _digest(raw) != self.descriptor["manifest"]:
                raise ValueError("BASE_MANIFEST_CHANGED")
            data = json.loads(raw)
            files = data["files"]
            if (data["bundle_sha"] != self.base or MARKER in files
                    or bundle_sha_from_files(files) != self.base):
                raise ValueError("INVALID_LAYER_BASE")
            if MARKER not in self.local and self.local != {
                    k: v for k, v in files.items() if not k.startswith(PREFIXES)}:
                raise ValueError("INVALID_BASE_PROJECTION")
            shared = {k: v for k, v in files.items() if k.startswith(PREFIXES)}
            self.validate(shared)
            self._all = shared
        return self._all

    def validate(self, shared):
        if len(shared) != self.descriptor["count"] or _digest(_encode(_partition(shared))) != self.descriptor["buckets"]:
            raise ValueError("INVALID_SHARED_INDEX")

    def __iter__(self):
        yield from self.local
        yield from self.all_shared()

    def __len__(self):
        return len(self.local) + self.descriptor["count"]

    def __getitem__(self, name):
        if not isinstance(name, str) or not name.startswith(PREFIXES):
            return self.local[name]
        if self._all is not None or self.projection is None:
            return self.all_shared()[name]
        key = _bucket(name)
        if key not in self._parts:
            offset, length, expected = self.projection["table"][key]
            table = self.root.parent.parent / "editor-reserve" / self.base / TABLE
            try:
                if table.is_symlink() or table.parent.is_symlink() or table.parent.parent.is_symlink():
                    return self.all_shared()[name]
                with table.open("rb") as stream:
                    stream.seek(offset)
                    raw = stream.read(length)
            except OSError:
                return self.all_shared()[name]
            if _digest(raw) != expected:
                return self.all_shared()[name]
            self._parts[key] = json.loads(raw)
        return self._parts[key][name]


def read_index(root):
    """Flat v1, prepared full base, and v2 edit all share one reader."""
    if root.parent.name == "versions" and not (root / MARKER).exists():
        projection = _prepared(root, root.name)
        if projection and projection["stamp"] == _identity(root / INDEX):
            header = projection["header"].copy()
            header["files"] = FileMap(header["files"].copy(), root, root.name, projection["descriptor"], projection)
            return header
    header = json.loads((root / INDEX).read_bytes())
    if header.get("file_layout") != COMPACT:
        return header
    local = header["files"]
    base = base_name(root, local)
    if not base:
        raise ValueError("MISSING_LAYER_MARKER")
    marker = json.loads((root / MARKER).read_bytes())
    projection = _prepared(root, base) if root.parent.name in ("versions", "staging") else None
    files = FileMap(local, root, base, marker["shared"], projection)
    if root.parent.name not in ("versions", "staging") and "inherited_files" in header:
        shared = header.pop("inherited_files")
        files.validate(shared)
        files._all = shared
    else:
        files.check_root()
    header["files"] = files
    return header


def materialized_index(view):
    """Only for independent, non-symlink copies and command-line projections."""
    header = json.loads((view._dir / INDEX).read_bytes())
    files = view._manifest_raw["files"]
    if header.get("file_layout") == COMPACT:
        header["inherited_files"] = files.all_shared()
        header["pages"] = sorted(k[5:-3] for k in files.all_shared() if k.startswith("wiki/") and k.endswith(".md"))
    return _encode(header)


def registered(root):
    return read_index(Path(root))["files"]
