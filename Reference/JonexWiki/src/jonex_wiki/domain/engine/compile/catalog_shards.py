"""Immutable page packs for the private, pre-publication SQLite checkpoint.

The public catalog remains a portable SQLite file. Its owner never writes to
a shared inode. Readers of the private checkpoint apply immutable runs only
when the next compiler actually needs a writable SQL view. A single head
describes the logical image and is the only commit point.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from jonex_wiki.kernel.telemetry import count_work

BASE = "source-segments.sqlite"
HEAD = "source-segments.json"
# Track SQLite's default physical page size. A 16 KiB block would charge
# three untouched neighbours whenever an interior B-tree node is updated.
BLOCK = 4096
_OLD_BLOCK = 16 * 1024
MAX_PACKS = 6
_PACK = re.compile(r"changes-[0-9a-f]{64}\.pages")
_BUFFER = 1024 * 1024


def _checksum(meta):
    return hashlib.sha256(json.dumps(meta, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def _regular(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("UNTRUSTED_CATALOG_SHARD")
    return path.stat()


def _head(root):
    path = root / HEAD
    _regular(path)
    meta = json.loads(path.read_bytes())
    if meta.pop("checksum") != _checksum(meta):
        raise ValueError("BAD_CATALOG_HEAD")
    return meta


def _blocks(data):
    view = memoryview(data)
    return [hashlib.sha256(view[i:i + BLOCK]).hexdigest() for i in range(0, len(view), BLOCK)]


class Fingerprints:
    """Collect page identities during the compulsory artifact digest pass."""

    def __init__(self):
        self.blocks = []
        self.size = 0
        self.tail = b""

    def update(self, data):
        self.size += len(data)
        if self.tail:
            data = self.tail + data
        end = len(data) // BLOCK * BLOCK
        self.blocks.extend(_blocks(memoryview(data)[:end]))
        self.tail = data[end:]

    def finish(self):
        if self.tail:
            self.blocks.extend(_blocks(self.tail))
            self.tail = b""
        return self.blocks


def _copy_runs(src, out, runs, *, restore, block=BLOCK):
    """A pack contains only the concatenation of the specified block runs."""
    for first, length in runs:
        if type(first) is not int or type(length) is not int or first < 0 or length < 1:
            raise ValueError("INVALID_CATALOG_RUN")
        (out if restore else src).seek(first * block)
        while length:
            data = src.read(min(length, _BUFFER))
            if not data:
                raise ValueError("SHORT_CATALOG_SHARD")
            out.write(data)
            length -= len(data)


def _apply(root, out, pack, size, block):
    name = pack["name"]
    if not _PACK.fullmatch(name):
        raise ValueError("INVALID_CATALOG_SHARD")
    path = root / name
    stat = _regular(path)
    end, total = 0, 0
    for first, length in pack["runs"]:
        if type(first) is not int or type(length) is not int or length <= 0 or first * block < end:
            raise ValueError("INVALID_CATALOG_RANGE")
        end = first * block + length
        total += length
    if end > size or total != stat.st_size or not total:
        raise ValueError("INVALID_CATALOG_SIZE")
    with path.open("rb") as changes:
        _copy_runs(changes, out, pack["runs"], restore=True, block=block)
    count_work("catalog_shard_bytes_applied", total)


def _private_copy(source, destination):
    """Use Linux's copy-on-write clone when the storage supports it.

    Never link the mutable SQLite view to a checkpoint inode. An ordinary
    bounded-memory file copy is the portable fallback, including across mounts.
    """
    import sys
    if sys.platform.startswith("linux"):
        import fcntl
        try:
            with source.open("rb") as reader, destination.open("wb") as writer:
                # linux/fs.h FICLONE: clone the complete source into a new inode.
                fcntl.ioctl(writer, 0x40049409, reader.fileno())
            return True
        except OSError:
            pass
    shutil.copyfile(source, destination)
    return False


def _restore(root, file, version):
    meta = _head(root)
    if meta["version"] != version:
        return {}
    layout = meta["layout"]
    size = layout["size"]
    packs = layout["packs"]
    block = layout["block"]
    if (type(block) is not int or block not in (BLOCK, _OLD_BLOCK) or type(size) is not int or size < 1
            or len(layout["blocks"]) != (size + block - 1) // block or len(packs) > MAX_PACKS):
        return {}
    base = root / BASE
    if _regular(base).st_size != layout["base_size"] or layout["base_size"] > size:
        return {}
    # Clone where available. Platforms without a filesystem clone still
    # perform exactly one bounded-memory materialization on the read path.
    cloned = _private_copy(base, file)
    with file.open("r+b") as out:
        for pack in packs:
            _apply(root, out, pack, size, block)
    # Verify the assembled file, including all offsets, before opening SQLite.
    # A concurrent compaction or a torn/corrupt page fails closed.
    with file.open("rb") as data:
        if block != BLOCK:
            fingerprints = Fingerprints()
            digest = hashlib.sha256()
            while chunk := data.read(_BUFFER):
                digest.update(chunk)
                fingerprints.update(chunk)
            for pack in packs:
                for run in pack["runs"]:
                    run[0] *= block // BLOCK
            layout.update(block=BLOCK, blocks=fingerprints.finish())
        else:
            digest = hashlib.file_digest(data, "sha256")
        if file.stat().st_size != size or digest.hexdigest() != meta["sha256"]:
            raise ValueError("CATALOG_SHARD_MISMATCH")
    count_work("catalog_shards_applied", len(packs))
    count_work("catalog_base_bytes_materialized", layout["base_size"])
    count_work("catalog_base_bytes_cloned" if cloned else "catalog_base_bytes_copied", layout["base_size"])
    return meta


def restore(root, file, version):
    try:
        return _restore(root, file, version)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        file.unlink(missing_ok=True)
        return {}


def _changed(old, blocks, size):
    runs = []
    for i, digest in enumerate(blocks):
        if i < len(old) and digest == old[i]:
            continue
        length = min(BLOCK, size - i * BLOCK)
        if runs and runs[-1][0] * BLOCK + runs[-1][1] == i * BLOCK:
            runs[-1][1] += length
        else:
            runs.append([i, length])
    return runs


@contextmanager
def _writer(root):
    # A reader pins no writable file. A late writer can abandon an obsolete
    # save without disturbing an in-progress or already published revision.
    import fcntl
    fd = os.open(root / "catalog-writer.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _write(root, file, old, meta, fingerprints, digest, withdraw):
    size = fingerprints.size
    blocks = fingerprints.finish()
    if not size or size != _regular(file).st_size:
        raise ValueError("INVALID_CATALOG_FINGERPRINTS")
    prior = old.get("layout")
    if prior and _head(root).get("sha256") != old["sha256"]:
        count_work("catalog_shard_superseded")
        return
    packs = list(prior["packs"]) if prior else []
    runs = _changed(prior["blocks"], blocks, size) if prior else []
    delta = sum(n for _, n in runs)
    if prior:
        count_work("catalog_shard_changed_bytes", delta)
    previous = sum(n for pack in packs for _, n in pack["runs"])
    # Compaction also ensures obsolete material isn't kept in the active
    # private checkpoint after a source is withdrawn or replaced.
    compact = (not prior or withdraw or size < prior["size"] or len(packs) >= MAX_PACKS
               or (previous + delta) * 4 > size * 3)
    with tempfile.TemporaryDirectory(dir=root, prefix=".catalog-") as work:
        temp = Path(work) / "snapshot"
        if compact:
            cloned = _private_copy(file, temp)
            os.replace(temp, root / BASE)
            count_work("catalog_shard_base_bytes_cloned" if cloned else "catalog_shard_base_bytes_copied", size)
            packs = []
            count_work("catalog_shard_base_written", size)
            if prior:
                count_work("catalog_shard_compactions")
        elif runs:
            with file.open("rb") as src, temp.open("wb") as out:
                _copy_runs(src, out, runs, restore=False)
            with temp.open("rb") as src:
                name = "changes-" + hashlib.file_digest(src, "sha256").hexdigest() + ".pages"
            # Identical payloads can be used for different target offsets.
            # Keep existing immutable packs pinned, even across revisions.
            target = root / name
            if target.exists():
                _regular(target)
                with target.open("rb") as existing:
                    if hashlib.file_digest(existing, "sha256").hexdigest() != name[8:-6]:
                        raise ValueError("CORRUPT_CATALOG_PACK")
                temp.unlink()
            else:
                os.replace(temp, target)
            packs.append(dict(name=name, runs=runs))
            count_work("catalog_shard_delta_written", delta)
        layout = dict(size=size, base_size=size if compact else prior["base_size"],
                      block=BLOCK, blocks=blocks, packs=packs)
        head = dict(meta, sha256=digest, layout=layout)
        temp.write_text(json.dumps(dict(head, checksum=_checksum(head)), ensure_ascii=False,
                                   separators=(",", ":")), encoding="utf-8")
        os.replace(temp, root / HEAD)
    count_work("catalog_shards_live", len(packs) + 1)
    if not compact:
        count_work("catalog_shard_bytes_reused", size - delta)
    keep = {p["name"] for p in packs}
    for name in {p["name"] for p in prior["packs"]} - keep if prior else ():
        path = root / name
        if _PACK.fullmatch(name) and not path.is_symlink():
            path.unlink(missing_ok=True)


def save(root, file, old, meta, *, fingerprints=None, digest=None, withdraw=False):
    try:
        if fingerprints is None:
            fingerprints = Fingerprints()
            whole = hashlib.sha256()
            with file.open("rb") as data:
                while chunk := data.read(_BUFFER):
                    whole.update(chunk)
                    fingerprints.update(chunk)
            digest = whole.hexdigest()
        with _writer(root):
            _write(root, file, old, meta, fingerprints, digest, withdraw)
    except (ImportError, OSError, ValueError, TypeError, LookupError, AttributeError, OverflowError):
        count_work("catalog_checkpoint_write_failed")
