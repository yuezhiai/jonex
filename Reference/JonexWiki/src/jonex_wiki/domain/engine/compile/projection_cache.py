"""Bounded, checksummed private projection descriptors. Never used as public evidence."""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tempfile
import zlib

from jonex_wiki.kernel.telemetry import count_work


@dataclass(frozen=True)
class ProjectionCache:
    metric: str
    max_bytes: int = 4 * 1024 * 1024
    max_decoded: int = 8 * 1024 * 1024

    def read(self, file, signature):
        try:
            if file.parent.is_symlink() or file.is_symlink() or not file.is_file():
                return None
            with file.open("rb") as stream:
                data = stream.read(self.max_bytes + 1)
            if len(data) > self.max_bytes:
                return None
            header, body = data.split(b"\n", 1)
            if header != hashlib.sha256(signature.encode() + body).hexdigest().encode():
                return None
            decoder = zlib.decompressobj()
            payload = decoder.decompress(body, self.max_decoded + 1)
            if len(payload) > self.max_decoded or not decoder.eof or decoder.unused_data:
                return None
            return json.loads(payload)
        except (OSError, ValueError, zlib.error):
            return None

    def write(self, file, signature, catalog):
        if file.parent.is_symlink():
            return
        payload = json.dumps(catalog, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        if len(payload) > self.max_decoded:
            count_work(self.metric + "_oversized")
            return
        body = zlib.compress(payload, level=1)
        if len(body) + 65 > self.max_bytes:
            count_work(self.metric + "_oversized")
            return
        tmp = None
        try:
            file.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=file.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(hashlib.sha256(signature.encode() + body).hexdigest().encode() + b"\n")
                stream.write(body)
            os.replace(tmp, file)
            count_work(self.metric + "_written_bytes", len(body) + 65)
        except OSError:
            count_work(self.metric + "_write_failed")
        finally:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    count_work(self.metric + "_cleanup_failed")
