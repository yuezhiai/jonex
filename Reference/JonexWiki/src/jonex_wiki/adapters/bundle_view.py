"""BundleView 读取协议在 dev 目录布局上的实现。

dev 目录布局：``Layout.published`` symlink → ``compile/versions/{bundle_sha}``，
内含 ``indexes/manifest.json``（BundleManifest：bundle_sha/files/pages/segmenter）
与 ``revision.json``（tenant_id/kb_id/page_count/claim_count/doc_fingerprints/...）。

本适配器把该布局映射成 ``kernel.ports.BundleView``：identity 里
``revision_id == manifest_hash == manifest.bundle_sha``；``list_entries`` 从
``manifest.files`` 派生；``read_bytes`` 校验 sha256；``open_sqlite`` 以只读
immutable URI 打开。core 引擎读 ``view.manifest``（容器 manifest 形状），这里
在 dev revision.json/manifest.json 之上合成一个兼容 dict（fingerprints/counts）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from bisect import bisect_left, insort
from functools import cached_property, lru_cache
from pathlib import Path
from threading import RLock
from collections import OrderedDict
from typing import Any, Dict, List, Mapping, Tuple

from jonex_wiki.kernel.ports import BundleView,RevisionFileReference


def bundle_sha_from_files(files: Mapping[str, str]) -> str:
    digest = hashlib.sha256()
    for path, checksum in sorted(files.items()):
        digest.update(path.encode())
        digest.update(b"\0")
        decoded = bytes.fromhex(checksum)
        if len(decoded) != digest.digest_size:
            raise ValueError("invalid bundle file checksum")
        digest.update(decoded)
    return digest.hexdigest()


def _media_type(path: str) -> str:
    if path.endswith(".md"):
        return "text/markdown"
    if path.endswith(".json"):
        return "application/json"
    if path.endswith(".sqlite"):
        return "application/vnd.sqlite3"
    if path.endswith(".bin"):
        return "application/octet-stream"
    return "application/octet-stream"


_REVISION_HEADER_LOCK = RLock()
_FILE_PROOF_LOCK = RLock()
_FILE_PROOFS = OrderedDict()

def _verify_batch(batch):
    """Hash a bounded batch without touching another thread's view or cache."""
    checked = []
    retries = 0
    for rel, path, stat, expected in batch:
        target = Path(path)
        for attempt in range(3):
            with target.open("rb", buffering=0) as stream:
                if stat.st_size < 65536:
                    data = stream.read(65536)
                    if len(data) == stat.st_size:
                        actual = hashlib.sha256(data).hexdigest()
                    else:
                        stream.seek(0)
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                else:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                read_id = DirectoryBundleView._file_identity(os.fstat(stream.fileno()))
            after = target.lstat()
            before_id = DirectoryBundleView._file_identity(stat)
            after_id = DirectoryBundleView._file_identity(after)
            if before_id == read_id == after_id:
                break
            # Sibling hard-link retirement changes ctime. Only a stable
            # re-read of the same inode and bytes can accept that race.
            if (before_id[:-1] != read_id[:-1] or read_id[:-1] != after_id[:-1]
                    or actual != expected or attempt == 2):
                raise ValueError(f"bundle artifact changed during verification: {rel}")
            stat = after
            retries += 1
        if actual != expected:
            raise ValueError(f"bundle artifact checksum mismatch: {rel}")
        checked.append((rel, after_id, expected))
    return checked, retries


def remember_verified_file(identity, checksum):
    """Remember a hash proven by reading, or by this process's own write/link.

    The full device/inode/size/mtime/ctime identity must still match on use.
    A link creates a new ctime; recording that known operation also lets the
    next version share its proof without weakening external-change detection.
    """
    with _FILE_PROOF_LOCK:
        key = (identity, checksum)
        _FILE_PROOFS[key] = True
        _FILE_PROOFS.move_to_end(key)
        while len(_FILE_PROOFS) > 32768:
            _FILE_PROOFS.popitem(last=False)


def _has_file_proof(identity, checksum):
    with _FILE_PROOF_LOCK:
        key = (identity, checksum)
        if key not in _FILE_PROOFS:
            return False
        _FILE_PROOFS.move_to_end(key)
        return True


@lru_cache(maxsize=32)
def _cached_revision_header(path: str, file_identity: tuple) -> Dict[str, Any]:
    # The identity argument invalidates a replaced/edited file. Published versions
    # are immutable; only their small header is retained, never compiler history.
    payload = json.loads(Path(path).read_text("utf-8"))
    return {key: value for key, value in payload.items() if key != "compiler_state"}


def read_revision_header(revision_dir: str | Path) -> Dict[str, Any]:
    """Share one bounded header read across task entry and directory views."""
    path = (Path(revision_dir) / "revision.json").resolve()
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {}
    identity = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    # Serialize cold reads too: simultaneous first queries must not decode the
    # same large compiler history twice before the cache has been populated.
    with _REVISION_HEADER_LOCK:
        return dict(_cached_revision_header(str(path), identity))


class DirectoryBundleView(BundleView):
    """Read-only, revision-pinned view over one published dev directory bundle."""

    def __init__(
        self,
        *,
        tenant_id: str,
        context_id: str,
        revision_dir: str | Path,
    ) -> None:
        self._dir = Path(revision_dir)
        self.is_published_revision = self._dir.parent.name != "staging"
        self._verified_files: Dict[str, tuple] = {}
        from .layer_manifest import read_index
        index = self._index = read_index(self._dir)
        self._manifest_raw = {key: index[key] for key in ("bundle_sha", "files") if key in index}
        from .editor_layer import shared_directories
        self._shared = shared_directories(self._dir, self._manifest_raw.get("files", {}))
        self._revision_raw = read_revision_header(self._dir)

        bundle_sha = self._manifest_raw.get("bundle_sha") or self._dir.name
        self.tenant_id = self._revision_raw.get("tenant_id", tenant_id)
        self.context_id = self._revision_raw.get("kb_id", context_id)
        # 双重身份（§7 L773）：manifest_hash 保持 dev 目录哈希（bundle_sha），
        # revision_id 用 core 内容派生身份（revision.json.revision_id = rev_*），
        # 供 decode_previous_files 校验（其内容哈希 corpus_sha256 都在
        # rev_* 之上算出，不能换成 bundle_sha）。
        self.revision_id = self._revision_raw.get("revision_id") or bundle_sha
        from .source_stage import KEY, INPUT_KEY, ParentFiles, InputFiles
        self.manifest_hash = bundle_sha
        self._inherited = ParentFiles(self, index[KEY]) if KEY in index else None
        if INPUT_KEY in index:
            self._inherited = InputFiles(self, index[INPUT_KEY])

    @cached_property
    def _packs(self):
        from .immutable_packs import Packs
        # Single-page reads use only one pack. The integrity walk below
        # still explicitly verifies every pack, including unlisted ones.
        return Packs(self._dir, self._shared, defer_payload=True)

    def _pack(self, path):
        from .immutable_packs import DIR, kind
        if DIR in path.split("/"):
            raise ValueError("unregistered physical pack")
        if kind(path):
            return self._packs.get(path, self._manifest_raw["files"].get(path))
        return None

    @cached_property
    def manifest(self) -> Dict[str, Any]:
        """Build the compatibility projection when a caller requests it."""
        files_raw = self._manifest_raw.get("files", {})
        if "fact-overlay.json" in files_raw:
            # This public listing describes readable bytes. The storage
            # manifest (including the delta) still seals the revision ID.
            files_raw = self._effective._manifest_raw["files"]
        counts = {
            "sources": self._revision_raw.get("source_count", 0),
            "pages": self._revision_raw.get("page_count", 0),
            "claims": self._revision_raw.get("claim_count", 0),
            "open_errors": self._revision_raw.get("open_errors", 0),
        }
        return {
            "format": "jonex-wiki-directory",
            "schema_version": 1,
            "revision_id": self.revision_id,
            "tenant_id": self.tenant_id,
            "context_id": self.context_id,
            "parent_revision": self._revision_raw.get("parent_revision"),
            "files": [
                {"path": p, "sha256": s, "size": 0, "media_type": _media_type(p)}
                for p, s in sorted(files_raw.items())
            ],
            "fingerprints": self._revision_raw.get("fingerprints") or {},
            "counts": counts,
        }

    @cached_property
    def _ordered_paths(self) -> tuple[str, ...]:
        # A view is bound to one immutable manifest. All entries with a
        # common prefix are contiguous in lexicographic order.
        return tuple(sorted(self._manifest_raw.get("files", {})))

    @cached_property
    def _local_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._manifest_raw["files"].local))

    def list_entries(self, prefix: str = "") -> List[str]:
        from .editor_layer import PREFIXES
        from .layer_manifest import FileMap
        files = self._manifest_raw.get("files", {})
        if (prefix and isinstance(files, FileMap) and not prefix.startswith(PREFIXES)
                and not any(p.startswith(prefix) for p in PREFIXES)):
            paths = self._local_paths
        else:
            paths = self._ordered_paths
        if prefix:
            start = end = bisect_left(paths, prefix)
            while end < len(paths) and paths[end].startswith(prefix):
                end += 1
            keys = list(paths[start:end])
        else:
            keys = list(paths)
        # indexes/manifest.json 因自指被排除在 files 清单外，但 core decode_previous_files
        # 需要读取它（lexical 身份）；补回以兼容两套读者。
        manifest = "indexes/manifest.json"
        if ((not prefix or manifest.startswith(prefix)) and manifest not in self._manifest_raw.get("files", {})
                and (self._dir / manifest).is_file()):
            insort(keys, manifest)
        return keys

    @cached_property
    def _effective(self):
        from .fact_overlay import materialized
        return materialized(self)

    def _requires_projection(self, path):
        if "fact-overlay.json" not in self._manifest_raw.get("files", {}):
            return False
        from .fact_overlay import derived
        return derived(path)

    def read_bytes(self, path: str) -> bytes:
        if self._requires_projection(path):
            from .fact_overlay import METADATA, claim_lines, metadata_bytes
            if path in METADATA:
                return metadata_bytes(self, path)
            if path == "claims/index.jsonl":
                return b"".join(claim_lines(self))
            return self._effective.read_bytes(path)
        return self._storage_bytes(path)

    def _storage_bytes(self, path: str) -> bytes:
        if ("fact-overlay.json" in self._manifest_raw.get("files", {}) or self._index.get("effective_parent")):
            if path == "indexes/manifest.json":
                return json.dumps(self._effective._index, sort_keys=True, separators=(",", ":"),
                                  ensure_ascii=False).encode()
            if path not in self._manifest_raw["files"]:
                raise FileNotFoundError(path)
        if self._inherited and path in self._inherited.paths:
            return self._inherited.parent.read_bytes(path)
        if pack := self._pack(path):
            return pack.read(self._manifest_raw["files"][path])
        self._check_shared(path)
        target = self._dir / path
        before = target.stat()
        expected = self._manifest_raw.get("files", {}).get(path)
        proven = bool(expected and self.has_verified_file(path, expected, before))
        data = target.read_bytes()
        after = target.stat()
        stable = self._file_identity(before) == self._file_identity(after)
        if expected:
            from jonex_wiki.kernel.telemetry import count_work
            count_work('bundle_read_hashes_reused' if proven and stable else 'bundle_read_hashes_computed')
        if expected and not (proven and stable) and hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(f"bundle artifact checksum mismatch: {path}")
        if expected and stable:
            self._verified_files[path] = self._file_identity(after)
            remember_verified_file(self._file_identity(after),expected)
        return data

    @staticmethod
    def _file_identity(stat) -> tuple:
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    def has_verified_file(self, path: str, checksum: str, stat) -> bool:
        """Reuse a byte check only while the pinned file identity is unchanged."""
        return (self._manifest_raw.get("files", {}).get(path) == checksum
                and (self._verified_files.get(path) == self._file_identity(stat)
                     or _has_file_proof(self._file_identity(stat),checksum)))

    def verified_file_path(self, path):
        if self._requires_projection(path):
            return self._effective.verified_file_path(path)
        return self._storage_path(path)

    def _storage_path(self, path):
        if self._inherited and path in self._inherited.paths:
            return self._inherited.parent.verified_file_path(path)
        if pack := self._pack(path):
            from .immutable_packs import project_path
            return project_path(self, path, self._manifest_raw["files"][path], pack)
        self._check_shared(path)
        target=self._dir/path;checksum=self._manifest_raw['files'][path];before=target.stat()
        if not self.has_verified_file(path,checksum,before):
            if path == "catalog.sqlite":
                from .editor_layer import verified_catalog
                if verified_catalog(self, checksum, before):
                    self._verified_files[path] = self._file_identity(before)
                    remember_verified_file(self._file_identity(before), checksum)
                    return str(target)
            with target.open('rb') as stream:actual=hashlib.file_digest(stream,'sha256').hexdigest()
            after=target.stat()
            if actual!=checksum or self._file_identity(before)!=self._file_identity(after):
                raise ValueError('bundle artifact checksum mismatch: '+path)
            self._verified_files[path]=self._file_identity(after)
            remember_verified_file(self._file_identity(after),checksum)
        return str(target)

    def _check_shared(self, path):
        from .editor_layer import PREFIXES, _shared
        if not self._shared or not path.startswith(PREFIXES):
            return
        if path not in self._manifest_raw["files"] or ".." in Path(path).parts:
            raise ValueError("UNREGISTERED_SHARED_FILE")
        directory, relative = path.split("/", 1)
        base = self._shared[directory]
        target = _shared(self._dir, directory, base.parent.name)
        if target != base or (self._dir / path).resolve() != target.resolve() / relative:
            raise ValueError("INVALID_SHARED_PATH")

    def verify_manifest_identity(self) -> None:
        """Verify the content address using the pinned file list, without reading bodies."""
        files = self._manifest_raw.get("files")
        from .layer_manifest import FileMap
        if isinstance(files, FileMap):
            if files.base == self.manifest_hash:
                files.check_root()
                if files.local != files.projection["header"]["files"]:
                    raise ValueError("bundle manifest identity mismatch")
                return
            files = files.local
        if not isinstance(files, dict) or bundle_sha_from_files(files) != self.manifest_hash:
            raise ValueError("bundle manifest identity mismatch")

    def file_reference(self,path):
        if self._requires_projection(path):
            return self._effective.file_reference(path)
        if self._inherited and path in self._inherited.paths:
            return self._inherited.parent.file_reference(path)
        if pack := self._pack(path):
            from .immutable_packs import MemberReference
            checksum = self._manifest_raw["files"][path]
            return MemberReference(path, checksum, lambda: self.read_bytes(path),
                                   extent=(str(pack.path), *pack.index[checksum]))
        return RevisionFileReference(path,self._manifest_raw['files'][path],lambda:self.read_bytes(path),
            str(self._dir/path),lambda:self.verified_file_path(path))

    def verify_publication(self) -> None:
        """Validate a frozen edit without opening files inherited from its pinned base."""
        from .layer_manifest import FileMap
        from .editor_layer import MARKER
        files = self._manifest_raw["files"]
        if not isinstance(files, FileMap) or MARKER not in files or not self._shared:
            return self.verify_integrity()
        files.check_root()
        self._verify_files(files.local, inherited=True)
        # Hard links change ctime. Carry only the exact post-verification
        # identities across worker restarts. Losing the cache is harmless.
        from .editor_layer import save_local_proofs
        try:
            save_local_proofs(self)
        except OSError:
            pass

    def verify_integrity(self) -> None:
        """Verify every file and the directory's content-addressed identity."""
        listed = self._manifest_raw.get("files")
        from .layer_manifest import FileMap
        if isinstance(listed, FileMap):
            listed.all_shared()
        if not isinstance(listed, Mapping):
            raise ValueError("bundle file manifest is missing")
        self._verify_files(listed, inherited=False)

    def _verify_files(self, listed, *, inherited):
        self.verify_manifest_identity()
        if self.is_published_revision and self.manifest_hash != self._dir.name:
            raise ValueError("bundle directory identity mismatch")
        # Enumerate and prove in filesystem order. The manifest identity is
        # already derived from the ordered checksums, so file bodies need
        # neither a second traversal nor a sorted list of stat objects.
        from jonex_wiki.kernel.telemetry import count_work
        seen = set()
        if self._inherited:
            self._inherited.verify()
            seen.update(self._inherited.paths)
        reused = 0

        def accept(result):
            checked, retries = result
            if retries:
                count_work("bundle_integrity_ctime_rechecks", retries)
            for rel, identity, checksum in checked:
                self._verified_files[rel] = identity
                remember_verified_file(identity, checksum)

        # On a fresh APFS clone, thousands of small first reads dominate
        # publication. Queue bounded batches; a warm walk starts no threads.
        from concurrent.futures import ThreadPoolExecutor
        from collections import deque
        import sys
        parallel = sys.platform == "darwin" and len(listed) >= 4096
        pending, batch = deque(), []
        from .editor_layer import shared_directories
        shared = shared_directories(self._dir, self._manifest_raw["files"])
        from .immutable_packs import DIR
        stack = [(self._dir, "")]
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="wiki-hash") as pool:
            while stack:
                directory, prefix = stack.pop()
                with os.scandir(directory) as entries:
                    for entry in entries:
                        rel = prefix + entry.name
                        if rel in ("wiki/" + DIR, "json-shards/" + DIR):
                            if not entry.is_dir(follow_symlinks=False) or inherited:
                                raise ValueError("unexpected immutable pack directory")
                            continue
                        if rel in shared:
                            if not inherited:
                                stack.append((shared[rel], rel + "/"))
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append((entry.path, rel + "/"))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            raise ValueError("unexpected bundle entry: " + rel)
                        if rel == "indexes/manifest.json":
                            continue
                        expected = listed.get(rel)
                        if expected is None or rel in seen:
                            raise ValueError("bundle file manifest differs from directory contents")
                        seen.add(rel)
                        stat = entry.stat(follow_symlinks=False)
                        if self.has_verified_file(rel, expected, stat):
                            # A new view can reuse the compiler's process-wide
                            # proof. Retain that exact identity in the view too:
                            # the durable edit seal is built from this walk.
                            self._verified_files[rel] = self._file_identity(stat)
                            reused += 1
                            continue
                        batch.append((rel, entry.path, stat, expected))
                        if len(batch) == 128:
                            if parallel:
                                pending.append(pool.submit(_verify_batch, batch))
                                if len(pending) >= 8:
                                    accept(pending.popleft().result())
                            else:
                                accept(_verify_batch(batch))
                            batch = []
            accept(_verify_batch(batch))
            for future in pending:
                accept(future.result())
        if not inherited:
            # Refresh the physical directory, even for an already opened
            # view. Verification must observe a removed or replaced pack.
            self.__dict__.pop("_packs", None)
            from .immutable_packs import verify_coverage, remember_coverage
            if verify_coverage(self, seen, listed):
                count_work("bundle_integrity_hashes_reused", reused)
                count_work("bundle_files_verified", len(seen))
                return
            loose = frozenset(seen)
            self._packs.verify(self._dir, listed, seen)
            if seen == listed.keys():
                remember_coverage(self, loose, listed)
        count_work("bundle_integrity_hashes_reused", reused)
        count_work("editor_local_files_verified" if inherited else "bundle_files_verified", len(seen))
        if seen != listed.keys():
            raise ValueError("bundle file manifest differs from directory contents")

    def open_sqlite(self, path: str):
        if self._requires_projection(path):
            self._effective.verified_file_path(path)
            return self._effective.open_sqlite(path)
        # dev search.py opens FTS read/write today; this protocol pins read-only
        # immutable so a published bundle can never be mutated by a query.
        target = (self._dir / path).resolve()
        uri = f"file:{target}?mode=ro&immutable=1"
        db = sqlite3.connect(uri, uri=True)
        if path == "catalog.sqlite" and "editor-layer.json" in self._manifest_raw["files"]:
            from .article_indexes import attach, members
            try:
                attach(db, [Path(self.verified_file_path(n)) for n in members(self._manifest_raw["files"])],
                       view=self)
            except BaseException:
                db.close()
                raise
        return db

    def resolve_evidence(self, ref: Mapping[str, Any]) -> Dict[str, Any]:
        # table_reader.py reads tables straight through open_sqlite; no live
        # call site yet, so keep the contract explicit rather than guessing.
        raise NotImplementedError("resolve_evidence is not wired for the dev layout yet")
