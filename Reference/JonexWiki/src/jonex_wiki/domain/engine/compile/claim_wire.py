"""Carry exact ranges of the validated claim stream through one publication.

The canonical JSON identity already visits every claim. Fingerprint consecutive
batches there, including every coordinate and support field. A page move or
edit therefore cannot reuse the previous wire just because its ID survived.
"""
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import tempfile

from jonex_wiki.kernel.ports import RevisionFileArtifact
from jonex_wiki.kernel.telemetry import count_work
from . import catalog_snapshot
from .projection_cache import ProjectionCache
from .build_identity import implementation_checksum

PATH = "claims.jsonl"
_cache = ProjectionCache("claim_wire_cache")


def seal(path, target, *, verify_prefix=None):
    """Keep the artifact alive after the staging iterator is exhausted."""
    fd, name = tempfile.mkstemp(dir=target.parent.parent, prefix="wiki-claims-")
    os.close(fd)
    try:
        os.replace(target, name)
        if verify_prefix is None:
            return RevisionFileArtifact.from_file(path, name)
        remaining, expected = verify_prefix
        prefix = hashlib.sha256()

        def observe(data):
            nonlocal remaining
            if remaining:
                size = min(len(data), remaining)
                prefix.update(memoryview(data)[:size])
                remaining -= size

        artifact = RevisionFileArtifact.from_file(path, name, observe_chunk=observe)
        if remaining or prefix.hexdigest() != expected:
            raise ValueError("CHANGED_FACT_PROJECTION_PREFIX")
        return artifact
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _owner(claim):
    return claim.source_spans[0].source_id if claim.source_spans else claim.page_path


class ClaimRanges:
    def __init__(self, directory, tenant, kb):
        self.directory = Path(directory)
        self.file = self.directory / "claim-ranges.json.z"
        self.scope = [implementation_checksum(compilation=True), tenant, kb]
        self.batches = []

    def update(self, publication, claims, encode):
        publication.update(b"[")
        start = 0
        while start < len(claims):
            owner = _owner(claims[start])
            end = start + 1
            while end < min(len(claims), start + 32) and _owner(claims[end]) == owner:
                end += 1
            content = encode(claims[start:end])[1:-1].encode()
            self.batches.append((start, end, hashlib.sha256(content).hexdigest()))
            if start:
                publication.update(b",")
            publication.update(content)
            start = end
        publication.update(b"]")

    def _key(self, checksum):
        return hashlib.sha256(json.dumps([*self.scope, checksum]).encode()).hexdigest()

    def write(self, claims, references):
        ref = references.get(PATH) if references else None
        old = {}
        if ref and ref.verify_file and ref.path == PATH:
            old = _cache.read(self.file, self._key(ref.sha256)) or {}
        use_old = any(key in old for _, _, key in self.batches)
        source = Path(ref.verify_file()) if use_old else None
        with tempfile.TemporaryDirectory(dir=self.directory) as work:
            target = Path(work) / PATH
            ranges = {}
            cloned = False
            if source:
                prior = source.stat()
                # Clone only when the first complete range survives in place.
                # A reordered batch can still reuse checked bytes by offset.
                if old.get(self.batches[0][2], [None])[0] == 0 and catalog_snapshot._clone(source, target):
                    cloned = True
                    count_work("claim_wire_cloned_bytes", prior.st_size)
            with (target.open("r+b" if cloned else "wb") as stream,
                  source.open("rb") if source else nullcontext() as parent):
                for start, end, key in self.batches:
                    position = stream.tell()
                    if key in old:
                        offset, size = old[key]
                        if cloned and position == offset and prior.st_size >= position + size:
                            stream.seek(position + size)
                            count_work("claim_wire_in_place_bytes", size)
                        else:
                            parent.seek(offset)
                            remaining = size
                            while remaining:
                                data = parent.read(min(remaining, 1 << 20))
                                if not data:
                                    raise ValueError("TRUNCATED_CLAIM_RANGE")
                                stream.write(data)
                                remaining -= len(data)
                            count_work("claim_wire_copied_bytes", size)
                        count_work("claim_wire_retained", end - start)
                    else:
                        for claim in claims[start:end]:
                            stream.write((json.dumps(claim.model_dump(), ensure_ascii=False,
                                                     sort_keys=True) + "\n").encode())
                        count_work("claim_wire_serialized", end - start)
                    ranges[key] = [position, stream.tell() - position]
                stream.truncate()
            if source:
                def identity(info):
                    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
                if identity(source.stat()) != identity(prior) or Path(ref.verify_file()) != source:
                    raise ValueError("CHANGED_CLAIM_RANGE")
            result = seal(PATH, target)
            _cache.write(self.file, self._key(result.sha256), ranges)
            return result
