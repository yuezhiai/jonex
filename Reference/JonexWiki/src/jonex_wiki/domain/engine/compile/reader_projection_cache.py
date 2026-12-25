"""Bounded per-KB negative results for effective-material reader projections."""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile

from jonex_wiki.kernel.telemetry import count_work

from .projection_aliases import FILTER_BYTES, token_filter


# Bump this when matching, scope rendering, or the meaning of a patch changes.
_FILE = "reader-projection-dependencies-v2"
_MAX_FILTERS = 32768
_LIMIT = 65536
_WIDTH = hashlib.sha256().digest_size
_SHA = re.compile(r"[0-9a-f]{64}\Z")


def windows(directory, files):
    """Bound resident proof memory independently of the number of reader pages.

    Route by stable path, so adding an unrelated document never shifts page
    boundaries. One complete window is released before the next is decoded.
    """
    from zlib import crc32
    partitions = {}
    for path in files:
        if not path.startswith(("wiki/", "articles/linked/", "articles/resources/", "sources/digests/",
                                "json-shards/query/", "query/", "indexes/", "articles/tables/")):
            continue
        if not path.endswith((".md", ".json", ".jsonl")) or path.startswith("indexes/authored"):
            continue
        bucket = crc32(path.encode()) % 128 if directory is not None else 0
        partitions.setdefault(bucket, []).append(path)
    for bucket, paths in partitions.items():
        cache = UnchangedReaderFiles(directory, bucket)
        for path in paths:
            yield path, cache
        cache.finish()


class UnchangedReaderFiles:
    """Each entry certifies one exact input, path and ordered transformation.

    Keep a single snapshot of the most recent successful reader pass. Concurrent
    publications may replace each other's hint sets; a miss always does the work.
    The snapshot contains only digests and lives outside the candidate bundle.
    """

    def __init__(self, directory: Path | None, bucket: int = 0):
        self.directory = directory
        self.name = f"{_FILE}-{bucket:02x}"
        self.previous = set()
        self.current = set()
        self.filters = {}
        self.current_filters = {}
        if directory is None:
            return
        try:
            with (directory / self.name).open("rb") as stream:
                header = stream.read(_WIDTH)
                row_size = _WIDTH + FILTER_BYTES
                limit = 4 + _LIMIT * _WIDTH + _MAX_FILTERS * row_size
                data = stream.read(limit + 1)
            if len(data) < 4 or len(data) > limit or hashlib.sha256(data).digest() != header:
                return
            count = int.from_bytes(data[:4], "big")
            end = 4 + count * _WIDTH
            remaining = len(data) - end
            if count > _LIMIT or not 0 <= remaining <= _MAX_FILTERS * row_size or remaining % row_size:
                return
            self.previous = {data[i:i + _WIDTH] for i in range(4, end, _WIDTH)}
            self.filters = {data[i:i + _WIDTH].hex(): int.from_bytes(data[i + _WIDTH:i + row_size], "big")
                            for i in range(end, len(data), row_size)}
        except OSError:
            pass

    def key(self, path, checksum, operation):
        if self.directory is None or not isinstance(checksum, str) or not _SHA.fullmatch(checksum):
            return None
        # The path determines native table selection and scope rendering.
        digest = hashlib.sha256(path.encode() + b"\0" + checksum.encode())
        digest.update(operation)
        return digest.digest()

    def vocabulary(self, checksum, text=None):
        if self.directory is None or not isinstance(checksum, str) or not _SHA.fullmatch(checksum):
            return None
        bits = self.filters.get(checksum)
        if bits is None and text is not None and len(text) <= 16_384:
            bits = token_filter(text)
        if bits is not None and len(self.current_filters) < _MAX_FILTERS:
            self.current_filters[checksum] = bits
        return bits

    def retain(self, key):
        if key is not None and len(self.current) < _LIMIT:
            self.current.add(key)

    def finish(self):
        if self.directory is None or (self.previous == self.current and self.current_filters == self.filters):
            return
        temp = None
        try:
            self.directory.mkdir(mode=0o700, exist_ok=True, parents=True)
            rows = bytearray(len(self.current).to_bytes(4, "big"))
            rows.extend(b"".join(sorted(self.current)))
            for checksum, bits in self.current_filters.items():
                rows.extend(bytes.fromhex(checksum))
                rows.extend(bits.to_bytes(FILTER_BYTES, "big"))
            with NamedTemporaryFile(dir=self.directory, delete=False) as output:
                temp = Path(output.name)
                output.write(hashlib.sha256(rows).digest())
                output.write(rows)
            os.replace(temp, self.directory / self.name)
        except OSError:
            count_work("projection_reader_cache_write_errors")
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass
