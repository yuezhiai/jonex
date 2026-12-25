"""Disposable, KB-local build snapshot. Published databases are never checked out."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile

from jonex_wiki.kernel.telemetry import count_work


BASE = "catalog-snapshot.sqlite"
HEAD = "catalog-snapshot.json"


def _identity(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("INVALID_PRIVATE_CATALOG_FILE")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _generation(root):
    try:
        return _identity(root / HEAD)
    except FileNotFoundError:
        return None


@contextmanager
def _writer(root):
    import fcntl

    fd = os.open(root / "catalog-snapshot.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _clone(source, target):
    """The target is a new path inside the compiler's private directory."""
    if sys.platform == "darwin":
        clone = getattr(ctypes.CDLL(None), "clonefile", None)
        if clone and clone(os.fsencode(source), os.fsencode(target), 0) == 0:
            return True
    elif sys.platform.startswith("linux"):
        import fcntl

        try:
            with source.open("rb") as reader, target.open("xb") as writer:
                fcntl.ioctl(writer, 0x40049409, reader.fileno())  # Linux FICLONE
            return True
        except OSError:
            pass
    target.unlink(missing_ok=True)
    return False


def _encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def restore(root, target, version):
    generation = False
    try:
        with _writer(root):
            generation = _generation(root)
            if generation is None:
                return generation, {}
            head = json.loads((root / HEAD).read_bytes())
            checksum = head.pop("checksum")
            if hashlib.sha256(_encode(head)).hexdigest() != checksum or head["version"] != version:
                return generation, {}
            base = root / BASE
            if _identity(base) != head.pop("file_identity"):
                return generation, {}
            if _clone(base, target):
                count_work("catalog_base_bytes_cloned", target.stat().st_size)
            else:
                # The snapshot is a cache. A crash or another compile during
                # checkout is a cache miss, never a partially published view.
                os.replace(base, target)
                count_work("catalog_snapshot_checkouts")
            return generation, head
    except (ImportError, OSError, ValueError, TypeError, KeyError, AttributeError):
        target.unlink(missing_ok=True)
        return generation, {}


def save(root, source, generation, meta):
    try:
        if generation is False:
            return
        if _generation(root) != generation:
            count_work("catalog_shard_superseded")
            return
        with tempfile.TemporaryDirectory(dir=root, prefix=".catalog-snapshot-") as work:
            snapshot = Path(work) / BASE
            if _clone(source, snapshot):
                count_work("catalog_snapshot_bytes_cloned", snapshot.stat().st_size)
            else:
                shutil.copyfile(source, snapshot)
                count_work("catalog_checkpoint_bytes", snapshot.stat().st_size)
            with _writer(root):
                if _generation(root) != generation:
                    count_work("catalog_shard_superseded")
                    return
                # If interrupted between the two renames, the existing head's
                # saved inode identity cannot match. The next build starts cold.
                base = root / BASE
                os.replace(snapshot, base)
                head = dict(meta, file_identity=_identity(base))
                checksum = hashlib.sha256(_encode(head)).hexdigest()
                descriptor = Path(work) / HEAD
                descriptor.write_bytes(_encode(dict(head, checksum=checksum)))
                os.replace(descriptor, root / HEAD)
    except (ImportError, OSError, ValueError, TypeError):
        count_work("catalog_checkpoint_write_failed")
