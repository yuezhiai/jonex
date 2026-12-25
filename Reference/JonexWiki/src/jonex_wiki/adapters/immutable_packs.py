"""Read-only content-addressed extents for the many small compiler members.

A generation owns one link per sealed pack. References are flat: retiring any
parent removes no file from an active revision. Logical names and checksums
remain in the normal bundle manifest. An extent cannot introduce a name.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import tempfile
from dataclasses import dataclass
from collections import OrderedDict
from threading import Lock

from jonex_wiki.kernel.telemetry import count_work
from jonex_wiki.kernel.ports import RevisionFileReference

# Directory indexes and externally served attachments stay ordinary files.
# Keep the compiler state physically separate so it can be dropped wholesale
# on a publication containing effective facts.
DIR = ".immutable-v1"
FOLDERS = {"w": "wiki", "r": "json-shards", "s": "json-shards"}
PREFIXES = ("wiki/", "json-shards/query/source_relations/", "json-shards/state/compiler/")
MIN_MEMBERS = 2048
_LIMIT = 2 * 1024 * 1024
_ROWS = 512
_RECORD = struct.Struct(">32sI")
_MAGIC = b"JWP1"
_FOOTER = struct.Struct(">I4s")
_NAME = re.compile(r"([wrs])-([0-9a-f]{64})\.pack")


def kind(name):
    if not name.startswith(PREFIXES) or name.endswith("/index.md"):
        return None
    if "\\" in name or any(p in ("", ".", "..", DIR) for p in name.split("/")):
        raise ValueError("invalid immutable member")
    if name.startswith("wiki/"):
        return "w" if name.endswith(".md") else None
    if name.endswith(".json"):
        return "s" if name.startswith("json-shards/state/") else "r"
    return None


def _regular(path):
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode):
        raise ValueError("invalid immutable pack")
    return item


def _stamp(item):
    return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns


@dataclass(frozen=True)
class MemberReference(RevisionFileReference):
    # A pack must never be treated as a directly linkable single file.
    # Only readers that verify the member and each row may use this range.
    extent: tuple[str, int, int] | None = None


class Pack:
    """Payload concatenation, fixed-width digest/length table, then row count."""
    def __init__(self, path, *, defer_payload=False):
        self.path = path
        m = _NAME.fullmatch(path.name)
        if not m or path.parent.is_symlink():
            raise ValueError("invalid immutable shard name")
        self.kind, self.digest = m.groups()
        initial = _regular(path)
        if initial.st_size < _FOOTER.size or initial.st_size > _LIMIT + _ROWS * _RECORD.size + _FOOTER.size:
            raise ValueError("invalid immutable pack size")
        self.identity = _stamp(initial)
        with path.open("rb") as f:
            f.seek(-_FOOTER.size, os.SEEK_END)
            count, magic = _FOOTER.unpack(f.read(_FOOTER.size))
            if magic != _MAGIC or not 1 <= count <= _ROWS:
                raise ValueError("invalid immutable pack header")
            start = initial.st_size - _FOOTER.size - count * _RECORD.size
            if start < 0:
                raise ValueError("invalid immutable index length")
            f.seek(start)
            self.index = {}
            offset = 0
            for digest, size in _RECORD.iter_unpack(f.read(count * _RECORD.size)):
                self.index[digest.hex()] = (offset, size)
                offset += size
            if offset != start or len(self.index) != count or _stamp(os.fstat(f.fileno())) != self.identity:
                raise ValueError("invalid immutable pack index")
        self._deferred = defer_payload
        if not defer_payload:
            self.verify()

    def verify(self):
        from .bundle_view import _has_file_proof, remember_verified_file
        if self.path.parent.is_symlink():
            raise ValueError("invalid immutable pack directory")
        before = _stamp(_regular(self.path))
        if before[:-1] != self.identity[:-1]:
            raise ValueError("immutable pack changed during verification")
        if not _has_file_proof(before, self.digest):
            # The physical name is not authority for its own digest table.
            # Verify every extent against the table on the first read of a
            # new physical identity. Later revisions share that single proof.
            h = hashlib.sha256()
            with self.path.open("rb") as f:
                for key, (_, length) in self.index.items():
                    data = f.read(length)
                    if len(data) != length or hashlib.sha256(data).hexdigest() != key:
                        raise ValueError("immutable member checksum mismatch")
                    h.update(data)
                h.update(f.read())
                if (h.hexdigest() != self.digest
                        or _stamp(os.fstat(f.fileno())) != before or _stamp(_regular(self.path)) != before):
                    raise ValueError("immutable pack checksum mismatch")
            remember_verified_file(before, self.digest)
            count_work("pack_bytes_checked", before[2])
        else:
            count_work("pack_proofs_reused")
        self.identity = before
        self._deferred = False

    def read(self, digest):
        # Directory tags are routing hints only. Prove the selected pack
        # before trusting any offset, even when the member has a valid hash.
        if self._deferred:
            self.verify()
        offset, size = self.index[digest]
        if self.path.parent.is_symlink():
            raise ValueError("invalid immutable pack path")
        _regular(self.path)
        with self.path.open("rb") as stream:
            stream.seek(offset)
            raw = stream.read(size)
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("immutable member checksum mismatch")
        return raw

    def link(self, root):
        from .bundle_view import remember_verified_file
        self.verify()
        dest = root / FOLDERS[self.kind] / DIR / self.path.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(self.path, dest, follow_symlinks=False)
        except FileExistsError:
            raise ValueError("immutable pack collision") from None
        except OSError:
            with self.path.open("rb") as source, dest.open("xb") as out:
                shutil.copyfileobj(source, out)
            Pack(dest)
            count_work("pack_link_fallback_copies")
        else:
            after = _stamp(_regular(dest))
            if after[:-1] != self.identity[:-1]:
                raise ValueError("immutable pack changed while linking")
            remember_verified_file(after, self.digest)
            count_work("pack_links_installed")


class Packs:
    def __init__(self, root, shared=None, *, defer_payload=False):
        self.lookup = {}
        self.packs = []
        for folder in ("wiki", "json-shards"):
            base = (shared or {}).get(folder, root / folder)
            if base.is_symlink():
                raise ValueError("invalid immutable root")
            directory = base / DIR
            if directory.is_symlink():
                raise ValueError("invalid immutable directory")
            if not directory.exists():
                continue
            for path in sorted(directory.iterdir()):
                block = Pack(path, defer_payload=defer_payload)
                if FOLDERS[block.kind] != folder:
                    raise ValueError("invalid immutable namespace")
                self.packs.append(block)
                for digest in block.index:
                    self.lookup[block.kind, digest] = block

    def get(self, name, checksum):
        return self.lookup.get((kind(name), checksum)) if checksum and name.startswith(PREFIXES) else None

    def read(self, root, name, files):
        checksum = files[name]
        block = self.get(name, checksum)
        if block:
            return block.read(checksum)
        return (root / name).read_bytes()

    def verify(self, root, listed, seen):
        # The manifest binds the path to its content, even if a given
        # digest appears in multiple packs. No per-leaf stats or body reads.
        if not self.packs:
            return
        for pack in self.packs:
            pack.verify()
        shared = 0
        referenced = set()
        for name in listed:
            if name in seen:
                continue
            block = self.get(name, listed[name])
            if block is not None:
                referenced.add(block)
                seen.add(name)
                shared += 1
        # A partially live block can contain stale extents. Never accept
        # unrelated physical files in this reserved directory.
        if len(referenced) != len(self.packs):
            for block in self.packs:
                if block not in referenced and not any(
                        self.lookup.get((block.kind, key)) in referenced for key in block.index):
                    raise ValueError("unreferenced immutable pack")
        count_work("pack_members_verified_by_reference", shared)


_COVERAGE = OrderedDict()
_COVERAGE_LOCK = Lock()


def _remember(scope, proof):
    with _COVERAGE_LOCK:
        _COVERAGE[scope] = proof
        _COVERAGE.move_to_end(scope)
        while len(_COVERAGE) > 16:
            _COVERAGE.popitem(last=False)


def remember_coverage(view, loose, listed):
    """An exact partition of an already verified manifest. Never retain bodies."""
    blocks = view._packs.packs
    if not blocks or len(loose) > 16384:
        return
    names = frozenset((FOLDERS[p.kind], p.path.name) for p in blocks)
    proof = (names, loose, len(listed) - len(loose))
    _remember((view.tenant_id, view.context_id, view.manifest_hash), proof)


def carry_coverage(view, sha, added):
    """Only a verified source with exclusively loose overlays can transfer its proof."""
    with _COVERAGE_LOCK:
        proof = _COVERAGE.get((view.tenant_id, view.context_id, view.manifest_hash))
    if proof and not any(p.startswith(PREFIXES) for p in added):
        names, loose, count = proof
        if len(loose) + len(added) <= 16384:
            _remember((view.tenant_id, view.context_id, sha), (names, loose.union(added), count))


def verify_coverage(view, seen, listed):
    """The caller already verified the manifest and every loose path.

    Each pack name binds its entire table and payload. Re-prove any changed
    physical identity, even if its filename and length are unchanged.
    """
    from .bundle_view import _has_file_proof
    with _COVERAGE_LOCK:
        proof = _COVERAGE.get((view.tenant_id, view.context_id, view.manifest_hash))
    if not proof:
        return False
    expected, loose, count = proof
    if len(seen) + count != len(listed) or seen != loose:
        return False
    found = 0
    for folder in ("wiki", "json-shards"):
        root = view._shared.get(folder, view._dir / folder)
        directory = root / DIR
        if root.is_symlink() or directory.is_symlink():
            raise ValueError("invalid immutable root")
        if not directory.exists():
            continue
        for path in directory.iterdir():
            if (folder, path.name) not in expected:
                return False
            if not _has_file_proof(_stamp(_regular(path)), _NAME.fullmatch(path.name)[2]):
                Pack(path)
            found += 1
    if found != len(expected):
        return False
    count_work("pack_members_verified_by_seal", count)
    return True


def _seal(root, group, members):
    from .bundle_view import remember_verified_file
    folder = root / FOLDERS[group] / DIR
    folder.mkdir(parents=True, exist_ok=True)
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("invalid immutable write path")
    meta = b"".join(_RECORD.pack(bytes.fromhex(key), len(body)) for key, body in members.items())
    tail = meta + _FOOTER.pack(len(members), _MAGIC)
    hasher = hashlib.sha256()
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
        for body in members.values():
            out.write(body)
            hasher.update(body)
        out.write(tail)
        hasher.update(tail)
    checksum = hasher.hexdigest()
    path = folder / (group + "-" + checksum + ".pack")
    os.replace(out.name, path)
    identity = _stamp(_regular(path))
    remember_verified_file(identity, checksum)
    count_work("pack_new_members", len(members))
    count_work("pack_new_bytes", identity[2])
    count_work("bundle_bytes_written", identity[2])


class Builder:
    """Write changed bytes once. Keep no previous version chain or loose shadow files."""
    def __init__(self, root, parent=None, *, compiler=None):
        self.root = root
        self.parent = parent
        # Private automatic inputs can retain state that was redacted from
        # the public projection. They never supply published Wiki text.
        self.compiler = compiler
        self.buffers = {g: {} for g in FOLDERS}
        self.sizes = dict.fromkeys(FOLDERS, 0)
        self.new = set()
        self.used = {}
        self.pending = []
        self.budget = 0
        self.active = bool(parent and (len(parent._manifest_raw["files"]) >= MIN_MEMBERS or parent._packs.packs))

    def add(self, name, value, files):
        group = kind(name)
        if not group:
            return False
        source = self.compiler if group == "s" and self.compiler is not None else self.parent
        if isinstance(value, RevisionFileReference):
            if not source or (not self.active and source is not self.compiler):
                return False
            checksum = value.sha256
            if value.path != name or source._manifest_raw["files"].get(name) != checksum:
                raise ValueError("invalid immutable reference")
        elif isinstance(value, bytes) and len(value) <= _LIMIT:
            checksum = hashlib.sha256(value).hexdigest()
        else:
            return False
        existing = source._packs.get(name, checksum) if source else None
        if existing:
            self.used.setdefault(existing, set()).add(checksum)
            files[name] = checksum
            count_work("pack_members_reused")
            if source is self.compiler:
                count_work("pack_compiler_input_members_reused")
            count_work("bundle_bytes_reused", existing.index[checksum][1])
            return True
        if isinstance(value, RevisionFileReference) and source is self.compiler:
            # Automatic state can be absent from the public projection. A
            # loose compiler shard (notably one larger than _LIMIT) belongs
            # to the verified private input, never to the public directory.
            self._link_compiler_member(name, checksum)
            files[name] = checksum
            return True
        if isinstance(value, RevisionFileReference):
            value = value.read_bytes()
            if hashlib.sha256(value).hexdigest() != checksum:
                raise ValueError("invalid immutable parent data")
            if len(value) > _LIMIT:
                return False
        files[name] = checksum
        if not self.active:
            self.pending.append((name, group, checksum, value))
            self.budget += len(value)
            if len(self.pending) < MIN_MEMBERS and self.budget < 4 * _LIMIT:
                return True
            self.active = True
            for _, g, key, body in self.pending:
                self._add(g, key, body)
            self.pending.clear()
        else:
            self._add(group, checksum, value)
        return True

    def _link_compiler_member(self, name, checksum):
        from .bundle_view import remember_verified_file
        src = self.compiler._dir / name
        before = _stamp(_regular(src))
        if (not src.resolve().is_relative_to(self.compiler._dir.resolve())
                or Path(self.compiler.verified_file_path(name)) != src
                or _stamp(_regular(src)) != before):
            raise ValueError("invalid immutable compiler state")
        dest = self.root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src, dest, follow_symlinks=False)
        except FileExistsError:
            raise ValueError("duplicate immutable compiler member") from None
        except OSError:
            with src.open("rb") as inp, dest.open("xb") as out:
                shutil.copyfileobj(inp, out)
            after = _stamp(_regular(dest))
            with dest.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksum or _stamp(_regular(dest)) != after:
                    raise ValueError("copied compiler member checksum mismatch")
            count_work("bundle_files_written")
            count_work("bundle_bytes_written", after[2])
        else:
            after = _stamp(_regular(dest))
            if after[:-1] != before[:-1]:
                raise ValueError("immutable compiler member changed while linking")
            count_work("bundle_files_reused")
            count_work("bundle_bytes_reused", after[2])
            count_work("compiler_loose_members_reused")
        remember_verified_file(after, checksum)

    def _add(self, group, checksum, value):
        if (group, checksum) in self.new:
            return
        self.new.add((group, checksum))
        if self.sizes[group] + len(value) > _LIMIT or len(self.buffers[group]) >= _ROWS:
            self._flush(group)
        self.buffers[group][checksum] = value
        self.sizes[group] += len(value)

    def _flush(self, group):
        if self.buffers[group]:
            _seal(self.root, group, self.buffers[group])
            self.buffers[group].clear()
            self.sizes[group] = 0

    def finish(self):
        from .bundle_view import remember_verified_file
        for name, _, checksum, value in self.pending:
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
            remember_verified_file(_stamp(_regular(path)), checksum)
            count_work("bundle_bytes_written", len(value))
            count_work("bundle_files_written")
        self.pending.clear()
        for block, keep in self.used.items():
            # Very sparse packs can otherwise pin an entire removed document.
            if len(keep)*2 < len(block.index):
                for key in sorted(keep):
                    self._add(block.kind, key, block.read(key))
                count_work("packs_compacted")
            else:
                block.link(self.root)
        for group in self.buffers:
            self._flush(group)


def project_path(view, path, checksum, pack):
    """Legacy path-only consumers get one digest-checked, disposable member."""
    base = view._dir.parent.parent / "pack-reads"
    if base.is_symlink() or not re.fullmatch("[a-f0-9]{64}", view.manifest_hash):
        raise ValueError("invalid immutable cache root")
    root = base / view.manifest_hash
    if root.is_symlink():
        raise ValueError("invalid immutable cache")
    root.mkdir(parents=True, exist_ok=True)
    dest = root / checksum
    if dest.is_symlink():
        raise ValueError("invalid immutable cache entry")
    if not dest.exists() or hashlib.sha256(dest.read_bytes()).hexdigest() != checksum:
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as stream:
            stream.write(pack.read(checksum))
        os.replace(stream.name, dest)
    return str(dest)



def link_member(source, dest):
    """Carry a checked pack proof across our own ctime-changing hard link."""
    src = Path(source)
    if src.parent.name != DIR:
        return os.link(source, dest)
    from .bundle_view import remember_verified_file, _has_file_proof
    before = _stamp(_regular(src))
    match = _NAME.fullmatch(src.name)
    if not match:
        raise ValueError("invalid pack link")
    digest = match[2]
    valid = _has_file_proof(before, digest)
    os.link(src, dest, follow_symlinks=False)
    after = _stamp(_regular(Path(dest)))
    if after[:-1] != before[:-1]:
        raise ValueError("pack identity changed")
    if valid:
        remember_verified_file(after, digest)


def export_member(view, name, target):
    """Write an ordinary file only for a consumer asking for a flat tree."""
    if pack := view._pack(name):
        target.write_bytes(pack.read(view._manifest_raw["files"][name]))
        return True
    return False


def drop_stale(packs, files):
    """Do not carry pre-correction content or private compiler state into public bundles."""
    if not packs.packs:
        return
    current = {(kind(path), digest) for path, digest in files.items() if path.startswith(PREFIXES)}
    for pack in packs.packs:
        if pack.path.parent.parent.is_symlink():
            raise ValueError("invalid pack mutation target")
        keep = [d for d in pack.index if (pack.kind, d) in current]
        if len(keep) == len(pack.index):
            continue
        if keep:
            _seal(pack.path.parent.parent.parent, pack.kind, {k:pack.read(k) for k in keep})
            count_work("packs_redacted")
        pack.path.unlink()
