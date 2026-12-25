import asyncio
import json
import logging
import os
import re
import shutil
import tempfile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

KB_ID_RE_RAW = r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"
# Checkpoint namespaces and cache keys become path segments; both are
# program-generated (never model- or caller-supplied text).
_SAFE_NAMESPACE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
UNCONDITIONAL = object()  # None explicitly requires an empty knowledge base.


class Layout:
    def __init__(self, data_root: str | Path):
        self.root = Path(data_root).expanduser()
        self._version_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._compile_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._publication_reads: dict[tuple[str, str], dict[str, int]] = {}

    def compile_lock(self, tenant_id: str, kb_id: str) -> asyncio.Lock:
        """Run at most one compilation pipeline for a KB at a time."""
        return self._compile_locks.setdefault((tenant_id, kb_id), asyncio.Lock())

    def version_lock(self, tenant_id: str, kb_id: str) -> asyncio.Lock:
        """Serialize publication, query pinning, rollback and retention per KB.

        The deployed service is single-instance; this lock protects its
        coroutine interleavings, including the query-commit/GC window.
        """
        return self._version_locks.setdefault((tenant_id, kb_id), asyncio.Lock())

    def pin_publication_read(self, tenant_id: str, kb_id: str, revision: str) -> None:
        """Pin an immutable publication for local work outside the version lock."""
        pins = self._publication_reads.setdefault((tenant_id, kb_id), {})
        pins[revision] = pins.get(revision, 0) + 1

    def release_publication_read(self, tenant_id: str, kb_id: str, revision: str) -> None:
        scope = (tenant_id, kb_id)
        pins = self._publication_reads[scope]
        if pins[revision] == 1:
            del pins[revision]
        else:
            pins[revision] -= 1
        if not pins:
            del self._publication_reads[scope]

    @asynccontextmanager
    async def publication_lock(self, tenant_id: str, kb_id: str, wait_resume):
        lock = self.version_lock(tenant_id, kb_id)
        while True:
            await wait_resume()
            await lock.acquire()
            if not self.compilation_paused(tenant_id, kb_id):
                break
            lock.release()
        try:
            yield
        finally:
            lock.release()

    def kb_dir(self, tenant_id: str, kb_id: str) -> Path:
        return self.root / tenant_id / kb_id

    def compilation_paused(self, tenant_id: str, kb_id: str) -> bool:
        return (self.kb_dir(tenant_id, kb_id) / "compile" / "PAUSED").is_file()

    def set_compilation_paused(self, tenant_id: str, kb_id: str, paused: bool) -> None:
        path = self.kb_dir(tenant_id, kb_id) / "compile" / "PAUSED"
        if paused:
            self.atomic_write(path, b"paused\n")
        else:
            path.unlink(missing_ok=True)

    def checkpoint_dir(self, tenant_id: str, kb_id: str, namespace: str) -> Path:
        """Per-KB checkpoint root (S7.1): tenant/kb are part of the path, so
        one KB can never read another's source understanding."""
        if not _SAFE_NAMESPACE.match(namespace or ""):
            raise ValueError(f"unsafe checkpoint namespace: {namespace!r}")
        return self.kb_dir(tenant_id, kb_id) / "checkpoints" / namespace

    def upload_path(self, tenant_id: str, kb_id: str, document_id: str, ext: str) -> Path:
        return self.kb_dir(tenant_id, kb_id) / "uploads" / document_id / f"{document_id}{ext}"

    def gen_dir(self, tenant_id: str, kb_id: str, document_id: str, generation: int) -> Path:
        return self.kb_dir(tenant_id, kb_id) / "parse" / document_id / f"gen-{generation}"

    def raw_dir(self, tenant_id: str, kb_id: str, document_id: str, generation: int) -> Path:
        """raw-only parse 落盘目录:原始采集结果(content_list.json / source.txt)+ manifest.json。

        归一化/打包/投影全部推迟到 compile 的 source_prep,parse 只负责「原样拿到」。
        """
        return self.gen_dir(tenant_id, kb_id, document_id, generation) / "raw"

    def artifacts_path(self, tenant_id: str, kb_id: str, document_id: str, generation: int) -> Path:
        return self.gen_dir(tenant_id, kb_id, document_id, generation) / "source_artifacts.jsonl"

    def gen_manifest_path(self, tenant_id: str, kb_id: str, document_id: str, generation: int) -> Path:
        """代次清单:这一代次是**怎么切出来的**。

        `source_artifacts.jsonl` 里虽然每行都带 `chunk_policy`/`merged_from`,但那是隐式的——
        要知道 `mineru:chunk:N` 与 `mineru:block:N` 的命名约定才看得出产物是否经过重组。
        清单把它写成显式声明,不必读几十行 JSONL 就能判断这一代次的形态。
        """
        return self.gen_dir(tenant_id, kb_id, document_id, generation) / "manifest.json"

    def staging_dir(self, tenant_id: str, kb_id: str, task_id: str) -> Path:
        return self.kb_dir(tenant_id, kb_id) / "compile" / "staging" / task_id

    def versions_dir(self, tenant_id: str, kb_id: str, bundle_sha: str) -> Path:
        return self.kb_dir(tenant_id, kb_id) / "compile" / "versions" / bundle_sha

    def published_symlink(self, tenant_id: str, kb_id: str) -> Path:
        return self.kb_dir(tenant_id, kb_id) / "compile" / "published"

    def resolve_published(self, tenant_id: str, kb_id: str) -> Path | None:
        link = self.published_symlink(tenant_id, kb_id)
        if not link.is_symlink():
            return None
        return Path(os.path.realpath(link))

    def previous_publication(self, tenant_id: str, kb_id: str) -> Path | None:
        """Resolve the preceding activation, independent of retention pins."""
        active = self.resolve_published(tenant_id, kb_id)
        if active is None or not active.is_dir():
            return None
        history = self.kb_dir(tenant_id, kb_id) / "compile" / "activation"
        previous = history / active.name
        if previous.is_file():
            name = previous.read_text("utf-8").strip()
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}", name):
                return None
            target = active.parent / name
            return target if target != active and target.is_dir() else None
        # Legacy manifests recorded the revision parent, but not its Bundle
        # hash. Give a compatible history view when that parent is unambiguous.
        from jonex_wiki.adapters.bundle_view import read_revision_header

        try:
            parent_id = read_revision_header(active).get("parent_revision")
            if not parent_id:
                return None
            candidates = [
                path for path in active.parent.iterdir()
                if path != active and path.is_dir()
                and read_revision_header(path).get("revision_id") == parent_id
            ]
        except (OSError, ValueError):
            return None
        return candidates[0] if len(candidates) == 1 else None

    def atomic_write(self, path: Path, content: bytes) -> None:
        """临时文件 + os.replace 原子写(spec §3.2)。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise

    @staticmethod
    def _receipt_path(root, record):
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", record["batch_id"])
                or record["status"] != "published"
                or any(not re.fullmatch(r"[a-f0-9]{64}",record[k])
                       for k in ("previous_bundle_sha", "bundle_sha", "request_sha256"))):
            raise ValueError("INVALID_PUBLICATION_INTENT")
        return root / "authored-published" / (record["batch_id"] + ".json")

    def _settle(self, root):
        intent = root / "publish-intent.json"
        if not intent.exists():
            return
        data = intent.read_bytes()
        record = json.loads(data)
        path = self._receipt_path(root,record)
        # A crash before replace leaves an unactivated candidate. Never
        # complete it automatically. After replace, persist its reply before
        # allowing a subsequent rollback, manual or automatic publication.
        if (root/"published").resolve() == root.resolve()/"versions"/record["bundle_sha"]:
            self.atomic_write(path,data)
        intent.unlink()

    @contextmanager
    def _activation(self, root):
        """A short per-KB writer lock. The symlink swap is the commit point."""
        import fcntl
        root.mkdir(parents=True,exist_ok=True)
        fd = os.open(root/"publication.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(fd,fcntl.LOCK_EX)
            self._settle(root)
            yield
        finally:
            os.close(fd)

    def recover_publication(self, tenant_id: str, kb_id: str) -> None:
        root = self.kb_dir(tenant_id, kb_id) / "compile"
        if (root / "publish-intent.json").exists():
            with self._activation(root):
                pass  # The same writer lock reconciles any interrupted commit.

    def publish_bundle(self, tenant_id: str, kb_id: str, task_id: str, bundle_sha: str, *,
                       transaction: dict | None = None, expected_parent=UNCONDITIONAL) -> None:
        compile_dir = self.kb_dir(tenant_id, kb_id) / "compile"
        versions = compile_dir / "versions"
        versions.mkdir(parents=True, exist_ok=True)
        target = versions / bundle_sha
        with self._activation(compile_dir):
            if expected_parent is not UNCONDITIONAL:
                current = self.resolve_published(tenant_id, kb_id)
                if (current.name if current else None) != expected_parent:
                    raise FileExistsError("STALE_PUBLICATION")
            if transaction is not None:
                receipt = self._receipt_path(compile_dir,transaction)
                if transaction["bundle_sha"] != bundle_sha:
                    raise ValueError("INVALID_PUBLICATION_INTENT")
                if receipt.exists() or self.resolve_published(tenant_id,kb_id) != (
                        versions/transaction["previous_bundle_sha"]).resolve():
                    raise FileExistsError("STALE_PUBLICATION")
                self.atomic_write(compile_dir/"publish-intent.json",
                                  json.dumps(transaction,sort_keys=True).encode())
            if not target.exists():
                os.replace(self.staging_dir(tenant_id, kb_id, task_id), target)
            self._activate(tenant_id,kb_id,bundle_sha)
            if transaction is not None:
                try:
                    self._settle(compile_dir)
                except OSError:
                    # The visible pointer already committed. Leave the intent
                    # in place and recover the receipt before another activation.
                    logging.getLogger(__name__).warning("Publication receipt pending", exc_info=True)

    def activate_version(self, tenant_id: str, kb_id: str, bundle_sha: str, *,
                         expected_parent=UNCONDITIONAL) -> None:
        """Atomically select an existing immutable bundle for new readers."""
        with self._activation(self.kb_dir(tenant_id,kb_id)/"compile"):
            if expected_parent is not UNCONDITIONAL:
                current = self.resolve_published(tenant_id, kb_id)
                if (current.name if current else None) != expected_parent:
                    raise FileExistsError("STALE_PUBLICATION")
            self._activate(tenant_id,kb_id,bundle_sha)

    def _activate(self, tenant_id, kb_id, bundle_sha):
        compile_dir = self.kb_dir(tenant_id, kb_id) / "compile"
        target = self.versions_dir(tenant_id, kb_id, bundle_sha)
        if not target.is_dir():
            raise FileNotFoundError(target)
        link = self.published_symlink(tenant_id, kb_id)
        previous = self.resolve_published(tenant_id, kb_id)
        if previous == target:
            return
        # Prepare the new activation's history before switching. Readers of
        # the old pointer still select its own history entry if switching fails.
        if previous is not None and previous.is_dir() and previous.parent == target.parent:
            self.atomic_write(compile_dir / "activation" / bundle_sha, previous.name.encode())
        tmp_link = compile_dir / "published.tmp"
        if tmp_link.exists() or tmp_link.is_symlink():
            os.unlink(tmp_link)
        os.symlink(f"versions/{bundle_sha}", tmp_link)  # 相对路径目标
        os.utime(target, None)
        os.replace(tmp_link, link)

    def prune_versions(self, tenant_id: str, kb_id: str, keep_history: int | None,
                       protected_refs: set[str] | None = None, *, retired: list[Path] | None = None) -> list[str]:
        """Retain the active version, requested history and all protected pins."""
        if keep_history is None:
            return []
        versions = self.kb_dir(tenant_id, kb_id) / "compile" / "versions"
        if not versions.is_dir():
            return []
        active = self.resolve_published(tenant_id, kb_id)
        if active is None or not active.is_dir() or active.parent != versions:
            return []  # an invalid pointer must never authorize deletion
        history = sorted((path for path in versions.iterdir()
                          if path.is_dir() and path != active),
                         key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
        # A corrupt reference ledger cannot authorize deletion. Scenario jobs,
        # retained business selections and workbench runs share this ledger.
        try:
            durable_pins = self.version_pins(tenant_id, kb_id)
        except (ValueError, OSError):
            return []
        transient_reads = self._publication_reads.get((tenant_id, kb_id), {})
        keep = {active.name, *(protected_refs or set()), *durable_pins.values(), *transient_reads}
        previous = self.previous_publication(tenant_id, kb_id)
        if previous is not None:
            keep.add(previous.name)
        keep.update(path.name for path in history[:max(0, keep_history)])
        # Every retained edit addresses its complete base directly. Pin the
        # base before renaming anything, including when the reader is a
        # queued query, a previous activation or an explicit rollback pin.
        from jonex_wiki.adapters.editor_layer import MARKER, base_name, has_bulk, mark_for_refresh, remove_retired
        try:
            for version in (active, *history):
                if version.name in keep and (base := base_name(version)):
                    keep.add(base)
        except (OSError, ValueError, TypeError, KeyError):
            return []
        removed = []
        if any(path.name not in keep and has_bulk(path) for path in history):
            mark_for_refresh(active)
        graph_cache = versions.parent / "graph-cache"
        for path in history:
            if path.name not in keep:
                if retired is None and not (path / MARKER).is_file():
                    shutil.rmtree(path)
                else:
                    # Under the version lock, remove the name atomically.
                    # Physical cleanup can no longer race a pin/rollback.
                    import uuid
                    trash = self.staging_dir(tenant_id, kb_id, "retired-" + uuid.uuid4().hex)
                    trash.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(path, trash)
                    if retired is None:
                        # Startup cleanup and synchronous retention must
                        # preserve the same proofs as background retirement.
                        remove_retired(trash, (tenant_id, kb_id), strict=True)
                    else:
                        retired.append(trash)
                (versions.parent / "activation" / path.name).unlink(missing_ok=True)
                (versions.parent / "activation-outlines" / path.name).unlink(missing_ok=True)
                (versions.parent / "authored-semantic" / (path.name + ".json")).unlink(missing_ok=True)
                projection = versions.parent / "pack-reads" / path.name
                if projection.is_dir() and not projection.is_symlink() and not projection.parent.is_symlink():
                    if retired is None:
                        shutil.rmtree(projection)
                    else:
                        destination = trash.with_name(trash.name + "-pack-reads")
                        os.replace(projection, destination)
                        retired.append(destination)
                cache = versions.parent / "fact-read" / path.name
                if cache.is_dir() and not cache.is_symlink() and not cache.parent.is_symlink():
                    if retired is None:
                        shutil.rmtree(cache)
                    else:
                        destination = trash.with_name(trash.name + "-facts")
                        os.replace(cache, destination)
                        retired.append(destination)
                reserve = versions.parent / "editor-reserve" / path.name
                if reserve.is_dir() and not reserve.is_symlink():
                    if retired is None:
                        shutil.rmtree(reserve)
                    else:
                        destination = trash.with_name(trash.name + "-reserve")
                        os.replace(reserve, destination)
                        retired.append(destination)
                removed.append(path.name)
                if graph_cache.is_dir():
                    for schema in graph_cache.iterdir():
                        if schema.is_dir() and not schema.is_symlink():
                            (schema / (path.name + ".sqlite")).unlink(missing_ok=True)
        return removed

    def version_pins(self, tenant_id: str, kb_id: str) -> dict[str, str]:
        path = self.kb_dir(tenant_id, kb_id) / "compile" / "retention.json"
        if not path.is_file():
            return {}
        value = json.loads(path.read_text())
        if (not isinstance(value,dict) or value.get("schema") != "wiki.retention.v1" or not isinstance(value.get("pins"), dict)
                or any(not isinstance(owner, str) or not isinstance(sha,str) or not re.fullmatch(r"[0-9a-f]{64}", sha)
                       for owner, sha in value["pins"].items())):
            raise ValueError("VERSION_PINS_INVALID")
        return value["pins"]

    def set_version_pin(self, tenant_id: str, kb_id: str, owner: str, revision: str | None) -> None:
        """Caller holds version_lock. Releasing a pin never deletes an artifact."""
        if not owner or len(owner) > 240:
            raise ValueError("VERSION_PIN_OWNER_INVALID")
        pins = self.version_pins(tenant_id, kb_id)
        if revision is None:
            pins.pop(owner, None)
        else:
            if not isinstance(revision,str) or not re.fullmatch(r"[0-9a-f]{64}", revision) or not self.versions_dir(tenant_id, kb_id, revision).is_dir():
                raise ValueError("VERSION_PIN_REVISION_INVALID")
            pins[owner] = revision
        self.atomic_write(self.kb_dir(tenant_id, kb_id) / "compile" / "retention.json",
                          json.dumps({"schema": "wiki.retention.v1", "pins": pins}, sort_keys=True).encode())
