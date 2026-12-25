"""ArtifactStore 适配器：engine ArtifactStore → dev Layout 目录布局。

引擎产物内容换成 core（revision.json/manifest.json/provenance.json/wiki/*/query/*/
sources/*/indexes/{lexical.sqlite}），发布/读取走 dev Layout（staging →
versions/{bundle_sha} + published symlink）。这里完成三件 dev 独有的事：

1. ``revision.json`` 增补 dev 字段（kb_id/page_count/claim_count/doc_fingerprints/
   fingerprints/prompt_shas），core 字段（compiler_state/digest_map/source_digests）
   原样保留供 ``decode_previous_files`` 增量还原；
2. ``indexes/manifest.json`` 用 dev BundleManifest（bundle_sha/files/pages/segmenter）
   覆盖，并把 core 的 index_manifest（lexical 身份）合并进去，两套读者都能读；
3. bundle_sha = 除 indexes/manifest.json 外全部文件的聚合哈希（dev 口径）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any, Dict, Iterable, Mapping, Tuple

from jonex_wiki.adapters.bundle_view import DirectoryBundleView, bundle_sha_from_files, read_revision_header, remember_verified_file
from jonex_wiki.kernel.ports import ArtifactStore, BundleView, RevisionFileReference,RevisionFileArtifact
from jonex_wiki.kernel.telemetry import current_runtime_telemetry, telemetry_stage
from jonex_wiki.storage.layout import Layout, UNCONDITIONAL

_MANIFEST_EXCLUDED = "indexes/manifest.json"
_REVISION_SCHEMA = "jonex_wiki.bundle_revision.v1"
# Cache keys are sha256 hex digests produced by the engine, never user text.
_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def _fork_editor_tree(parent: Path, staging: Path, *, independent=False) -> None:
    """Copy-on-write on APFS, immutable hard links on other local stores."""
    import sys
    if sys.platform == "darwin":
        import ctypes
        clone = getattr(ctypes.CDLL(None, use_errno=True), "clonefile", None)
        if clone is not None:
            staging.parent.mkdir(parents=True, exist_ok=True)
            clone.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            clone.restype = ctypes.c_int
            if clone(os.fsencode(parent), os.fsencode(staging), 0) == 0:
                return
    shutil.copytree(parent, staging, copy_function=shutil.copyfile if independent else os.link, symlinks=True)


def _detach_catalog(path: Path) -> None:
    """Keep a private catalogue update off any published inode."""
    if path.stat().st_nlink > 1:
        from tempfile import TemporaryDirectory
        from jonex_wiki.domain.engine.compile import catalog_snapshot
        from jonex_wiki.kernel.telemetry import count_work
        with TemporaryDirectory(dir=path.parent) as work:
            detached = Path(work) / path.name
            if catalog_snapshot._clone(path, detached):
                count_work("catalog_detach_cloned_bytes", detached.stat().st_size)
            else:
                shutil.copyfile(path, detached)
                count_work("catalog_detach_copied_bytes", detached.stat().st_size)
            os.replace(detached, path)


def _purge_postings(path: Path, *, authored_only=False) -> None:
    """Merge FTS5 tombstones before hashing the public copy, never the parent."""
    from contextlib import closing
    from tempfile import NamedTemporaryFile
    import sqlite3
    with NamedTemporaryFile(dir=path.parent, delete=False) as out:
        compact = Path(out.name)
    try:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            tables = ("authored_search",) if authored_only else ("search", "catalog_search", "authored_search")
            for name in tables:
                if name in names and name+"_data" in names:
                    db.execute(f"INSERT INTO {name}({name}) VALUES('optimize')")
            # FTS compaction leaves stale bytes in live pages. Rebuild once
            # without journalling a second copy back over the private file.
            db.commit()
            db.execute("VACUUM INTO ?", (str(compact),))
        os.replace(compact, path)
    finally:
        compact.unlink(missing_ok=True)


def _update_article_parts(parent, staging, checksums, registry, complete, changed, spans, lines, bindings):
    """Detach only a changed article's owning index, including binding changes.

    All names on entry are immutable links. Neither SQLite nor a failed
    speculative edit may ever write through one of those links.
    """
    from collections import ChainMap
    from . import article_indexes, editor_layer, fact_overlay
    from jonex_wiki.domain.engine.compile.coherent_catalog import index_authored_articles, link_effective_facts
    from jonex_wiki.domain.reading.authored_edits import EDITS
    from jonex_wiki.kernel.telemetry import count_work

    groups = spans.groups
    if not changed <= groups.keys():
        raise ValueError("MISSING_EDITED_ARTICLE")
    marker = staging / editor_layer.MARKER
    data = json.loads(marker.read_bytes())
    links = data["article_targets"]
    previous = json.loads(parent.read_bytes(EDITS)).get("bindings", {}) if EDITS in registry else {}
    moved = [item for k in bindings.keys() | previous.keys() if previous.get(k) != bindings.get(k)
             for item in (previous.get(k), bindings.get(k)) if item]
    touched = changed | article_indexes.affected(links, moved) | {i.get("path") for i in moved}
    dirty = {groups[p] for p in touched if p in groups}
    directories = {p:b for p,b in complete.items() if p.endswith("/index.md")}
    offsets = None
    if fact_overlay.MARKER in checksums:
        sources = json.loads((staging / fact_overlay.MARKER).read_bytes())["sources"]
        offsets = fact_overlay.inverse_maps(sources)
    with spans:
        for group in sorted(dirty):
            name = article_indexes.NAMES[group]
            path = staging / name
            temp = staging / (name + ".new")
            editor_layer._copy_article_index(path, temp)
            if editor_layer._digest(temp) != checksums[name]:
                raise ValueError("INVALID_ARTICLE_INDEX")
            os.replace(temp, path)
            subset = {p:complete[p] for p in changed if groups[p] == group}
            if subset:
                indexed = index_authored_articles(
                    path, ChainMap(checksums, registry), directories | subset, rebuild=True,
                    previous={p:parent.read_text(p) for p in subset}, cached_spans=spans,
                    source_catalog=staging / editor_layer.CATALOG,
                    tokenize_body=editor_layer.line_tokenizer(lines), same_bindings=not moved,
                    base_offsets=offsets)
                if not indexed:
                    raise ValueError("MISSING_EDITED_ARTICLE")
            else:
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("PRAGMA secure_delete=ON")
                    link_effective_facts(db, staging, article_only=True)
            _purge_postings(path, authored_only=True)
            checksums[name] = editor_layer._digest(path)
            remember_verified_file(DirectoryBundleView._file_identity(path.stat()), checksums[name])
            count_work("editor_article_shards_rewritten", 1)
            count_work("editor_article_bytes_rewritten", path.stat().st_size)
    count_work("editor_article_shards_reused", data["article_parts"] - len(dirty))
    updates = {p:article_indexes.targets(p, complete[p].decode()) for p in changed}
    if any(links[p] != targets for p, targets in updates.items()):
        links.update(updates)
        payload = json.dumps(data, separators=(",", ":")).encode()
        marker.write_bytes(payload)
        checksums[editor_layer.MARKER] = hashlib.sha256(payload).hexdigest()


def _bundle_sha_of(staging: Path) -> str:
    """dev 口径：除 indexes/manifest.json 外全部文件（相对路径排序）的聚合哈希。"""
    h = hashlib.sha256()
    rels = sorted(
        p.relative_to(staging).as_posix()
        for p in staging.rglob("*")
        if p.is_file() and p.relative_to(staging).as_posix() != _MANIFEST_EXCLUDED
    )
    for rel in rels:
        h.update(rel.encode())
        h.update(b"\0")
        with (staging / rel).open("rb") as stream:
            h.update(hashlib.file_digest(stream, "sha256").digest())
    return h.hexdigest()


class ArtifactStoreAdapter(ArtifactStore):
    supports_file_references = True
    supports_private_artifacts = True
    supports_json_shards = True
    article_source_key = "article-source"
    def __init__(self, layout: Layout, *, tenant_id: str, kb_id: str) -> None:
        self._layout = layout
        self._tenant_id = tenant_id
        self._kb_id = kb_id
        # One operation's pinned view, not a cache of decoded compiler objects.
        self._last_view: DirectoryBundleView | None = None
        self.deferred_private = None
        self.editor_base = None
        self.reserve_proofs = None
        self.reserve_source = None
        self.layered_edit = False

    # ── legacy blob hooks（dev 目录布局不用，保留显式 NotImplementedError）──

    async def put_bundle(self, context_id: str, revision_id: str, bundle_bytes: bytes) -> str:
        raise NotImplementedError("dev layout stores directory revisions, not blob bundles")

    async def get_bundle(self, key: str) -> bytes:
        raise NotImplementedError("dev layout stores directory revisions, not blob bundles")

    # ── write path ─────────────────────────────────────────────────────

    def private_index_directory(self):
        directory=self._layout.kb_dir(self._tenant_id,self._kb_id)/'compile'/'.index-work'
        directory.mkdir(parents=True,exist_ok=True)
        return directory

    @staticmethod
    def release_compiler_buffers():
        """Let glibc return free pages between large staging and writer jobs.

        Collect unreachable compiler cycles before asking the allocator to
        return its free arenas. Small jobs never pay for a generation-two pass.
        """
        from jonex_wiki.kernel.telemetry import _process_memory_kib
        if _process_memory_kib().get("rss_kib", 0) < 512 * 1024:
            return
        import gc
        gc.collect(2)
        try:
            import ctypes
            trim = ctypes.CDLL(None).malloc_trim
            trim.argtypes = [ctypes.c_size_t]
            trim.restype = ctypes.c_int
            trim(0)
        except (ImportError, OSError, AttributeError):
            return

    def open_staged_revision(self,key):
        """Open a sealed PRIVATE candidate without advancing publication."""
        view = DirectoryBundleView(tenant_id=self._tenant_id,context_id=self._kb_id,
            revision_dir=self._layout.staging_dir(self._tenant_id,self._kb_id,key))
        if self.reserve_proofs and self.reserve_proofs[0] == key:
            _, proof, digests = self.reserve_proofs
            view._verified_files.update({p:stamp for p,stamp in proof.items()
                                         if view._manifest_raw["files"].get(p) == digests.get(p)})
        return view

    async def resume_article_source(self, identity: str) -> DirectoryBundleView | None:
        def load():
            try:
                view = self.open_staged_revision(self.article_source_key)
                if (view.tenant_id, view.context_id) != (self._tenant_id, self._kb_id):
                    return None
                if (view.manifest["fingerprints"].get("article_source") != identity
                        or json.loads(view.read_bytes(_MANIFEST_EXCLUDED)).get("private_source") is not True):
                    return None
                view.verify_integrity()
            except (OSError, ValueError, TypeError, KeyError):
                return None
            return view
        return await asyncio.to_thread(load)

    async def clear_article_source(self) -> None:
        path = self._layout.staging_dir(self._tenant_id, self._kb_id, self.article_source_key)
        await asyncio.to_thread(shutil.rmtree, path, True)

    async def stage_revision(
        self,
        tenant_id: str,
        context_id: str,
        revision_id: str,
        files: Mapping[str, bytes] | Iterable[Tuple[str, bytes | RevisionFileReference]],
        *,
        attempt_id: str | None = None,
        parent_revision: str | None = None,
        fingerprints: Mapping[str, str] | None = None,
        private_source: bool = False,
    ) -> str:
        return await asyncio.to_thread(
            self._stage_revision, tenant_id, context_id, revision_id, files,
            attempt_id, parent_revision, fingerprints, private_source,
        )

    def _stage_revision(self, tenant_id, context_id, revision_id, files,
                        attempt_id, parent_revision, fingerprints, private_source=False) -> str:
        staging_key = attempt_id or revision_id
        staging = self._layout.staging_dir(tenant_id, context_id, staging_key)
        # A restarted compile has already decoded its completed prior stage.
        # Replace the private tree so removed files cannot survive the delta.
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)

        parent = self._layout.resolve_published(tenant_id, context_id)
        verified_parent = self._last_view
        if verified_parent is not None and verified_parent._dir != parent:
            verified_parent = None
        old_files = {}
        if verified_parent is not None:
            old_files = verified_parent._manifest_raw["files"]
        elif parent is not None:
            try:
                from .layer_manifest import registered
                old_files = registered(parent)
            except (OSError, ValueError, KeyError, TypeError):
                pass  # A damaged old manifest cannot prevent a fresh publication.
        file_digests = {}
        from . import source_stage
        deferred = []
        inherit = (private_source and staging_key == self.article_source_key and parent is not None
                   and verified_parent is not None and verified_parent.is_published_revision
                   and verified_parent.revision_id == parent_revision
                   and verified_parent.manifest_hash == parent.name
                   and (verified_parent.tenant_id, verified_parent.context_id) == (tenant_id, context_id))
        from .immutable_packs import Builder
        compiler = None
        if inherit:
            compiler = getattr(verified_parent, "_validated_compiler_input", None)
            if compiler is not None and (
                    compiler._dir.parent != parent.parent.parent / "authored-input"
                    or compiler._dir.name != compiler.manifest_hash or compiler._dir.is_symlink()
                    or compiler._dir.parent.is_symlink() or not compiler._index.get("private_source")
                    or (compiler.tenant_id, compiler.context_id) != (tenant_id, context_id)):
                raise ValueError("invalid private compiler input")
        packs = Builder(staging, verified_parent if inherit else None, compiler=compiler) if private_source else None
        directories = {staging}
        def ensure_directory(directory):
            if directory not in directories:
                directory.mkdir(parents=True, exist_ok=True)
                directories.add(directory)
        def checked_parent_file(path, checksum, old_path):
            stat = old_path.stat()
            if verified_parent is not None and verified_parent.has_verified_file(path, checksum, stat):
                count_work("bundle_file_checks_reused")
                return True, stat.st_size
            with old_path.open("rb") as stream:
                valid = hashlib.file_digest(stream, "sha256").hexdigest() == checksum
            count_work("bundle_file_checks_read")
            return valid, stat.st_size
        from jonex_wiki.kernel.telemetry import count_work

        core_index_manifest: bytes | None = None
        for path, data in (files.items() if isinstance(files, Mapping) else files):
            if path == _MANIFEST_EXCLUDED:
                core_index_manifest = data
                continue
            if packs is not None and packs.add(path, data, file_digests):
                continue
            if (inherit and isinstance(data, RevisionFileReference) and data.path == path
                    and source_stage.eligible(path) and old_files.get(path) == data.sha256):
                deferred.append(path)
                file_digests[path] = data.sha256
                count_work("stage_parent_members_deferred")
                continue
            target = staging / path
            ensure_directory(target.parent)
            if isinstance(data,RevisionFileArtifact):
                if data.path!=path:raise ValueError('private artifact path mismatch')
                source=Path(data.source_file);stat=source.stat()
                identity=(stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns)
                if identity!=data.verified_identity:
                    with source.open('rb') as stream:actual=hashlib.file_digest(stream,'sha256').hexdigest()
                    after=source.stat()
                    if actual!=data.sha256 or (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns,after.st_ctime_ns)!=identity:
                        raise ValueError('private artifact checksum mismatch')
                try:os.replace(source,target)
                except OSError:
                    shutil.copyfile(source,target);data.cleanup()
                file_digests[path]=data.sha256
                remember_verified_file(DirectoryBundleView._file_identity(target.stat()),data.sha256)
                count_work('bundle_files_moved_private');count_work('bundle_bytes_written',stat.st_size)
                continue
            if isinstance(data, RevisionFileReference):
                # References are offered only for byte-identical rendered files.
                # Pin the parent and verify disk bytes before sharing an inode.
                if data.path != path or parent is None or old_files.get(path) != data.sha256:
                    raise ValueError("immutable file reference does not match parent: " + path)
                old_path = parent / path
                loose = old_path.is_file()
                if loose:
                    valid, size = checked_parent_file(path, data.sha256, old_path)
                    if not valid:
                        raise ValueError("bundle artifact checksum mismatch: " + path)
                try:
                    if not loose:
                        # A packed parent has no individually linkable inode.
                        raise FileNotFoundError(path)
                    os.link(old_path, target)
                    count_work("bundle_files_reused")
                    count_work("bundle_files_reused_early")
                    count_work("bundle_bytes_reused", size)
                except OSError:
                    content = data.read_bytes()
                    if hashlib.sha256(content).hexdigest() != data.sha256:
                        raise ValueError("bundle artifact checksum mismatch: " + path)
                    target.write_bytes(content)
                    count_work("bundle_files_written")
                    count_work("bundle_bytes_written", len(content))
                file_digests[path] = data.sha256
                remember_verified_file(DirectoryBundleView._file_identity(target.stat()),data.sha256)
                continue
            checksum = hashlib.sha256(data).hexdigest()
            file_digests[path] = checksum
            reused = False
            if path != "revision.json" and old_files.get(path) == checksum:
                old_path = parent / path
                # Validate the actual bytes before sharing an immutable inode;
                # a damaged old publication must never taint a new version.
                if old_path.is_file():
                    valid, _ = checked_parent_file(path, checksum, old_path)
                    if valid:
                        try:
                            os.link(old_path, target)
                            reused = True
                        except OSError:
                            pass  # Cross-filesystem stores keep the ordinary write.
            if reused:
                count_work("bundle_files_reused")
                count_work("bundle_bytes_reused", len(data))
            else:
                target.write_bytes(data)
                count_work("bundle_files_written")
                count_work("bundle_bytes_written", len(data))
            remember_verified_file(DirectoryBundleView._file_identity(target.stat()),checksum)
            del data

        if packs:
            packs.finish()
        # Source identities and media belong to this publication, independently
        # of how the Wiki organizer groups its reading pages.
        from jonex_wiki.domain.engine.compile.media_catalog import PATH as MEDIA_PATH, build_catalog
        def resolve_media(doc, generation, relative):
            base = self._layout.raw_dir(tenant_id, context_id, doc, generation).resolve()
            # Parser paths must be relative to this document's parse generation.
            if not relative or Path(relative).is_absolute() or not re.fullmatch(r"[A-Za-z0-9._-]+", doc):
                return None
            target = (base / relative).resolve()
            return target if target.is_relative_to(base) else None
        previous_publication = self._layout.resolve_published(tenant_id, context_id)
        media = build_catalog(staging, resolve_media,
                              reuse_assets=previous_publication / "media/assets" if previous_publication else None)
        from jonex_wiki.domain.engine.compile.image_index import INDEX as IMAGE_INDEX
        if (staging / IMAGE_INDEX).is_file():
            file_digests[IMAGE_INDEX] = hashlib.sha256((staging / IMAGE_INDEX).read_bytes()).hexdigest()
        from jonex_wiki.domain.engine.compile.resource_catalog import build_resources, PATH as RESOURCE_PATH
        resources = build_resources(staging, resolve_media, media=media)
        from jonex_wiki.domain.engine.compile.navigation_graph import build as build_navigation_graph, PATH as NAV_GRAPH_PATH
        with telemetry_stage(current_runtime_telemetry(), "bundle_graph"):
            build_navigation_graph(staging, registered=file_digests)
        with (staging / NAV_GRAPH_PATH).open("rb") as stream:
            file_digests[NAV_GRAPH_PATH] = hashlib.file_digest(stream, "sha256").hexdigest()
        file_digests[RESOURCE_PATH] = hashlib.sha256((staging / RESOURCE_PATH).read_bytes()).hexdigest()
        for relative in resources.get("auxiliary_files", []):
            file_digests[relative] = hashlib.sha256((staging / relative).read_bytes()).hexdigest()
        media_paths = [staging / MEDIA_PATH, *(staging / "media/assets").glob("*")]
        for target in media_paths:
            with target.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            if target.parent.name == "assets" and re.fullmatch(r"[0-9a-f]{64}", target.stem) and checksum != target.stem:
                raise ValueError("MEDIA_ASSET_CHANGED_DURING_PUBLICATION")
            file_digests[target.relative_to(staging).as_posix()] = checksum

        # The common catalog is completed while this is still a private
        # candidate. Native media and grids retain their original handlers.
        from jonex_wiki.domain.engine.compile.coherent_catalog import enrich_resources, PATH as CATALOG_PATH, COVERAGE
        catalog_path = staging / CATALOG_PATH
        sealed_empty = False
        if catalog_path.is_file() and COVERAGE in file_digests and not media.get("assets") and not any(
                name.startswith("sources/") and name.endswith("/tables.sqlite") for name in file_digests):
            # Legacy producers may not have sealed the empty native index.
            uri = catalog_path.resolve().as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                sealed_empty = db.execute(
                    "SELECT 1 FROM meta WHERE key='native_cells_index' "
                    "AND NOT EXISTS (SELECT 1 FROM objects WHERE kind='table')").fetchone()
        if sealed_empty:
            count_work("catalog_empty_enrichment_skipped")
        elif catalog_path.is_file():
            _detach_catalog(catalog_path)
            with telemetry_stage(current_runtime_telemetry(), "bundle_enrich_catalog"):
                enrich_resources(staging)
            for relative in (CATALOG_PATH,COVERAGE):
                with (staging / relative).open("rb") as stream:
                    file_digests[relative] = hashlib.file_digest(stream, "sha256").hexdigest()

        with telemetry_stage(current_runtime_telemetry(), "bundle_revision_enrich"):
            self._enrich_revision(
                staging, tenant_id, context_id, parent_revision, fingerprints
            )
        # bundle_sha 必须在 indexes/manifest.json 写入前计算（它排除自身）。
        file_digests["revision.json"] = hashlib.sha256((staging / "revision.json").read_bytes()).hexdigest()
        sha = bundle_sha_from_files(file_digests)
        with telemetry_stage(current_runtime_telemetry(), "bundle_manifest_write"):
            if private_source:
                header = json.loads(core_index_manifest or b"{}")
                header["private_source"] = True
                if deferred:
                    header[source_stage.KEY] = {"sha": parent.name, "paths": sorted(deferred)}
                core_index_manifest = json.dumps(header).encode()
            self._write_index_manifest(staging, core_index_manifest, sha, file_digests=file_digests)
        return staging_key

    async def finish_authored_revision(self, key, view, revision_id, overlays, *, fingerprints,
                                       output_key=None):
        """Seal authored files and new headers on the already staged source artifacts."""
        return await asyncio.to_thread(
            self._finish_authored_revision, key, view, revision_id, overlays, fingerprints, output_key
        )

    def _finish_authored_revision(self, key, view, revision_id, overlays, fingerprints, output_key):
        staging = self._layout.staging_dir(self._tenant_id, self._kb_id, key)
        header = json.loads((staging / _MANIFEST_EXCLUDED).read_bytes())
        if (view._dir != staging or view.is_published_revision
                or (view.tenant_id, view.context_id) != (self._tenant_id, self._kb_id)
                or header.get("bundle_sha") != view.manifest_hash
                or header.pop("private_source", None) is not True):
            raise ValueError("EXPECTED_PRIVATE_SOURCE_CANDIDATE")
        file_digests = header.pop("files")
        if file_digests != view._manifest_raw["files"]:
            raise ValueError("bundle manifest identity mismatch")
        telemetry = current_runtime_telemetry()
        with telemetry_stage(telemetry, "final_source_verify"):
            view.verify_integrity()
        from .source_stage import KEY
        if header.pop(KEY, None) != view._index.get(KEY):
            raise ValueError("CHANGED_SOURCE_INHERITANCE")
        with telemetry_stage(telemetry, "final_save_compiler_input"):
            self._save_compiler_input(view, overlays, fresh=True)
        if output_key is not None and output_key != key:
            output = self._layout.staging_dir(self._tenant_id, self._kb_id, output_key)
            if output.exists():
                shutil.rmtree(output)
            with telemetry_stage(telemetry, "final_fork_source"):
                from .immutable_packs import link_member
                shutil.copytree(staging, output, copy_function=link_member)
            staging, key = output, output_key
        if view._inherited:
            with telemetry_stage(telemetry, "final_materialize_parent_links"):
                view._inherited.checkout(staging)
        # The source candidate is never exposed to published readers. Replacing
        # a header atomically also detaches it from any parent hard link.
        allowed = {
            "revision.json", "manifest.json", "query/corpus.json", "query/navigation.json",
            "sources/registry.json", "provenance.json", "articles/index.md",
            "compile_agent.json", "coverage.json",
        }
        from jonex_wiki.adapters.authored_facts import CORRECTIONS
        from jonex_wiki.domain.reading.authored_edits import ASSETS, EDITS, OUTLINE
        allowed.update({EDITS, OUTLINE, CORRECTIONS})
        for path, data in overlays.items():
            authored_markdown = (path.startswith("articles/authored/") and path.endswith(".md")
                                 and ".." not in Path(path).parts)
            authored_image = path.startswith(ASSETS) and re.fullmatch(
                r"[0-9a-f]{64}\.(?:png|jpg|gif|webp)", path.removeprefix(ASSETS))
            if path not in allowed and not authored_markdown and not authored_image:
                raise ValueError("INVALID_AUTHORED_PUBLICATION_PATH")
            if path == "revision.json":
                data = json.dumps({**json.loads(data), "fingerprints": dict(fingerprints)},
                                  ensure_ascii=False, separators=(",", ":")).encode()
            self._layout.atomic_write(staging / path, data)
            checksum = hashlib.sha256(data).hexdigest()
            file_digests[path] = checksum
            remember_verified_file(DirectoryBundleView._file_identity((staging / path).stat()), checksum)
        from jonex_wiki.domain.engine.compile.coherent_catalog import PATH as CATALOG_PATH, index_authored_articles
        changes_material = EDITS in overlays and bool(json.loads(overlays[EDITS]).get("pending"))
        with telemetry_stage(telemetry, "final_seal_edits"):
            self._seal_edits(staging, file_digests, overlays, digest_catalog=not changes_material)
        if "indexes/lexical.sqlite" not in file_digests and "lexical" in header:
            header["lexical"] = {"format":"none"}
        catalog = staging / CATALOG_PATH
        if catalog.is_file():
            with telemetry_stage(telemetry, "final_index_authored"):
                _detach_catalog(catalog)
                indexed = index_authored_articles(catalog, file_digests, overlays)
            if indexed and EDITS in overlays and json.loads(overlays[EDITS]).get("bindings"):
                with telemetry_stage(telemetry, "final_purge_postings"):
                    _purge_postings(catalog)
            if indexed or changes_material:
                with catalog.open("rb") as stream:
                    checksum = hashlib.file_digest(stream, "sha256").hexdigest()
                file_digests[CATALOG_PATH] = checksum
                remember_verified_file(DirectoryBundleView._file_identity(catalog.stat()), checksum)
        header["revision_id"] = revision_id
        final_sha = bundle_sha_from_files(file_digests)
        self._write_index_manifest(staging, json.dumps(header).encode(), final_sha, file_digests=file_digests)
        if not changes_material:
            from .immutable_packs import carry_coverage
            carry_coverage(view, final_sha, overlays)
        return key

    def _save_compiler_input(self, source, overlays, *, fresh, records=None):
        """Keep one immutable input per automatic generation, outside the Bundle.

        A hard-linked snapshot costs directory entries only. Successive human
        publications keep the same input, including when the source is removed.
        """
        from jonex_wiki.domain.reading.authored_edits import EDITS, encoded
        from tempfile import TemporaryDirectory

        if EDITS not in overlays:
            return
        if records is None:
            records = json.loads(overlays[EDITS])
        if fresh and not (records.get("facts") or records.get("source_effects")):
            records.pop("compiler_input",None)
            overlays[EDITS]=encoded(records)
            return
        if not (records.get("facts") or records.get("source_effects")) or (not fresh and records.get("compiler_input")):
            return
        root = self._layout.kb_dir(self._tenant_id, self._kb_id) / "compile" / "authored-input"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = source.manifest_hash
        if not _CACHE_KEY_RE.fullmatch(key):
            raise ValueError("INVALID_AUTOMATIC_INPUT")
        target = root / key
        if not target.exists():
            with TemporaryDirectory(dir=root) as tmp:
                copy = Path(tmp) / "source"
                from .immutable_packs import link_member
                shutil.copytree(source._dir, copy, copy_function=link_member)
                if getattr(source, "_inherited", None):
                    from .source_stage import KEY, INPUT_KEY, input_anchor
                    header = dict(source._index)
                    header.pop(KEY)
                    anchor, shared = input_anchor(source)
                    if shared:
                        header[INPUT_KEY] = {"sha": anchor.manifest_hash, "paths": sorted(shared)}
                        from jonex_wiki.kernel.telemetry import count_work
                        count_work("compiler_input_members_shared", len(shared))
                    source._inherited.checkout(copy, skip=shared)
                    self._layout.atomic_write(copy / _MANIFEST_EXCLUDED, json.dumps(header).encode())
                from .layer_manifest import COMPACT, materialized_index
                if source._index.get("file_layout") == COMPACT:
                    self._layout.atomic_write(copy / _MANIFEST_EXCLUDED, materialized_index(source))
                try:
                    copy.rename(target)
                except OSError:
                    if not target.is_dir():
                        raise
        records["compiler_input"] = key
        overlays[EDITS] = encoded(records)

    def _seal_edits(self, staging, checksums, overlays, *, records=None, digest_catalog=True):
        from jonex_wiki.domain.reading.authored_edits import EDITS, encoded
        from jonex_wiki.domain.engine.compile.effective_material import materialize

        if EDITS not in overlays:
            return
        if records is None:
            records = json.loads(overlays[EDITS])
        records.pop("manual_preview", None)
        def write(path, content):
            if path not in checksums or not (staging/path).resolve().is_relative_to(staging.resolve()):
                raise ValueError("UNREGISTERED_EFFECTIVE_MATERIAL")
            self._layout.atomic_write(staging / path, content)
            checksums[path] = hashlib.sha256(content).hexdigest()
            if path in overlays:
                overlays[path] = content

        from jonex_wiki.kernel.telemetry import current_runtime_telemetry, telemetry_stage
        recorder = current_runtime_telemetry()
        with telemetry_stage(recorder, "final_materialize"):
            cache = self._layout.kb_dir(self._tenant_id, self._kb_id) / "compile" / "reader-projection-cache"
            materialize(staging, checksums, records, write, _detach_catalog, dependency_cache=cache,
                        stream_claims=not ({"claims.jsonl", "claims/index.jsonl"} & overlays.keys()),
                        digest_catalog=digest_catalog)
        from jonex_wiki.domain.reading.semantic_review import relink_projected_reviews
        with telemetry_stage(recorder, "final_relink_reviews"):
            relink_projected_reviews(records, staging, checksums, overlays, write)
        from jonex_wiki.domain.engine.compile.authored_conflicts import table_warnings
        all_facts = {**records.get("facts", {}), **records.get("source_effects", {})}
        all_facts = {k: f for k, f in all_facts.items() if not f.get("suspended")}
        with telemetry_stage(recorder, "final_table_warnings"):
            warnings = table_warnings(staging, checksums, all_facts)
        records["table_warnings"] = warnings
        # Base texts, tombstones and old values must not be accessible through
        # any Bundle reader. Only the merge service needs this private state.
        content = encoded(records)
        sha = hashlib.sha256(content).hexdigest()
        private = self._layout.kb_dir(self._tenant_id, self._kb_id) / "compile" / "authored-private"
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = private / (sha + ".json")
        if self.deferred_private is not None:
            self.deferred_private[path] = content
        else:
            self._layout.atomic_write(path, content)
        knowledge = {key: fact["value"] for key,fact in all_facts.items()}
        knowledge.update({path: entry["id"] for path,entry in records["articles"].items()
                          if not entry.get("orphaned")})
        bindings = {key: {k: v for k,v in fact.items() if k in (
                    "source_id", "document_id", "table_id", "row", "column", "record_id",
                    "path", "table_path", "source_path", "start", "kind")}
                    for key, fact in all_facts.items()}
        write(EDITS, encoded({"bindings": bindings, "knowledge_sha256": hashlib.sha256(encoded(knowledge)).hexdigest() if knowledge else None,
                              "table_warnings": warnings,
                              "schema": "wiki.authored_edits.v2", "private_sha256": sha,
                              "assets": records.get("assets", {}),
                              "protected_documents": sorted({f["document_id"] for f in all_facts.values()})}))

    def confirm_review_time(self, key, view, decisions):
        """Seal the audit timestamp on actual confirmation, never at preview."""
        from datetime import datetime, timezone
        from jonex_wiki.domain.reading.authored_edits import EDITS, encoded

        root = self._layout.staging_dir(self._tenant_id, self._kb_id, key)
        public = json.loads(view.read_bytes(EDITS))
        (path, content), = self.deferred_private.items()
        if hashlib.sha256(content).hexdigest() != public["private_sha256"]:
            raise ValueError("PREPARED_EDIT_STATE_CHANGED")
        private = json.loads(content)
        history = private["history"][-len(decisions):]
        if [(r["id"], r["action"]) for r in history] != [(d["id"], d["action"]) for d in decisions]:
            raise ValueError("PREPARED_DECISION_HISTORY_MISMATCH")
        now = datetime.now(timezone.utc).isoformat()
        for event in history:
            event["time"] = now
        content = encoded(private)
        public["private_sha256"] = hashlib.sha256(content).hexdigest()
        self.deferred_private = {path.with_name(public["private_sha256"] + ".json"): content}
        data = encoded(public)
        self._layout.atomic_write(root / EDITS, data)
        manifest = json.loads((root / _MANIFEST_EXCLUDED).read_bytes())
        manifest["files"][EDITS] = hashlib.sha256(data).hexdigest()
        sha = bundle_sha_from_files(manifest["files"])
        self._write_index_manifest(root, encoded(manifest), sha, file_digests=manifest["files"])
        self.open_staged_revision(key).verify_publication()
        return sha

    def prime_editor(self, key, parent, path):
        """Prepare private, disposable storage while the user edits the article.

        Remove the old article from the private FTS index *before* editing. The
        empty slot has no user content and can be filled without a second VACUUM.
        A primed directory is never a valid publication on its own.
        """
        from jonex_wiki.domain.engine.compile.coherent_catalog import PATH as CATALOG, index_authored_articles
        from jonex_wiki.domain.reading.authored_edits import EDITS

        staging = self._layout.staging_dir(self._tenant_id, self._kb_id, key)
        parent.verify_manifest_identity()
        checksums = parent._manifest_raw["files"]
        from .editor_layer import MARKER
        if MARKER in checksums or path not in checksums or CATALOG not in checksums:
            return None
        _fork_editor_tree(parent._dir, staging)
        # Prove the actual clone against the pinned parent before any writes.
        # Link creation changes ctime, so proofs from before the copy would
        # not be usable here.
        if (staging / _MANIFEST_EXCLUDED).is_symlink() or (staging / "revision.json").is_symlink():
            raise ValueError("EDITOR_BASE_CHANGED")
        clone = self.open_staged_revision(key)
        if (clone.manifest_hash != parent.manifest_hash or clone._manifest_raw["files"] != checksums
                or (clone.tenant_id, clone.context_id) != (self._tenant_id, self._kb_id)):
            raise ValueError("EDITOR_BASE_CHANGED")
        # The FTS rewrite and the walk of the immutable tree are independent.
        # The worker only reads staging. The new database stays outside that
        # tree until *both* checks have succeeded.
        from concurrent.futures import ThreadPoolExecutor
        from tempfile import TemporaryDirectory
        if (staging / CATALOG).is_symlink():
            raise ValueError("EDITOR_BASE_CHANGED")
        with TemporaryDirectory(dir=staging.parent) as tmp, ThreadPoolExecutor(max_workers=1) as pool:
            verified = pool.submit(clone.verify_integrity)
            private = Path(tmp) / CATALOG
            shutil.copyfile(staging / CATALOG, private)
            with private.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != checksums[CATALOG]:
                    raise ValueError("EDITOR_BASE_CHANGED")
            if "compile_agent.json" in checksums:
                (private.parent / "compile_agent.json").write_bytes(parent.read_bytes("compile_agent.json"))
            if EDITS in checksums:
                # Existing source decisions remain dependencies even if
                # another article is edited. A *new* binding is never primed.
                state = private.parent / EDITS
                state.parent.mkdir(parents=True, exist_ok=True)
                state.write_bytes(parent.read_bytes(EDITS))
            complete = {name: parent.read_bytes(name) for name in parent.list_entries("articles/authored/")
                        if name.endswith(".md")}
            if not index_authored_articles(private, checksums, complete, rebuild=True,
                                           previous={path: parent.read_text(path)}, vacant=path):
                return None
            _purge_postings(private, authored_only=True)
            verified.result()
            catalog = staging / CATALOG
            os.replace(private, catalog)
        with closing(sqlite3.connect(catalog.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='block_placements'").fetchone():
                return None
            bound = db.execute("SELECT count(*) FROM collection_predicates WHERE article LIKE 'articles/authored/%'").fetchone()[0]
            if not bound or bound != db.execute("SELECT count(*) FROM authored_articles").fetchone()[0]:
                return None
            if not db.execute("SELECT 1 FROM authored_articles WHERE path=?", (path,)).fetchone():
                return None
        # Only this exact inode may skip re-scrubbing. Check it before
        # moving the directory, not after mutating the catalogue.
        return staging, parent.manifest_hash, path, DirectoryBundleView._file_identity(catalog.stat())

    def stage_human_revision(self, key, parent, overlays, removed, revision_id):
        """Fork the pinned publication without modifying its files or indexes."""
        from jonex_wiki.domain.engine.compile.coherent_catalog import PATH as CATALOG, index_authored_articles
        from jonex_wiki.domain.reading.authored_edits import ASSETS, _retitle_index, encoded

        staging = self._layout.staging_dir(self._tenant_id, self._kb_id, key)
        from jonex_wiki.domain.reading.authored_edits import CORRECTIONS, EDITS, OUTLINE
        edit_state = json.loads(overlays[EDITS]) if EDITS in overlays else {}
        facts_changed = bool(edit_state.get("pending"))
        plain_edit = (bool(edit_state) and not facts_changed
                      and not any(p.startswith(("sources/", "full-tables/")) for p in overlays))
        # A single edit can also refresh the generated directory. Its bytes
        # still get hashed below, but it has no authored_search row.
        changed_articles = {p for p in overlays if p.startswith("articles/authored/")
                            and p.endswith(".md") and not p.endswith("/index.md")}
        primed = False
        cached_spans = None
        carry = self.reserve_source = None
        from . import editor_layer
        source_layer = editor_layer.MARKER in parent._manifest_raw["files"]
        index_files = {}
        expanded = None
        self.layered_edit = False
        from . import fact_overlay
        live = fact_overlay.MARKER in parent._manifest_raw["files"]
        directory_only = plain_edit and OUTLINE in overlays and overlays.keys() <= {OUTLINE, EDITS, CORRECTIONS}
        self.outline_parent = parent.manifest_hash if directory_only and not removed else None
        prepared = (not removed and (changed_articles or directory_only) and parent.is_published_revision
                    and editor_layer.ready(parent)
                    and not any(name.startswith((*editor_layer.PREFIXES, "sources/", "full-tables/"))
                                for name in overlays))
        planned = fact_overlay.plan(parent, edit_state) if prepared and facts_changed else None
        if prepared and (plain_edit or planned is not None):
            try:
                stamps, cached_spans, index_files, lines = editor_layer.fork(parent, staging)
            except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
                shutil.rmtree(staging, ignore_errors=True)
            else:
                self.reserve_proofs = (key, stamps, parent._manifest_raw["files"])
                self.layered_edit = True
                primed, base = True, parent.manifest_hash
        if (not primed and not source_layer and not self.editor_base and not facts_changed
                and not removed and len(changed_articles) == 1
                and parent.is_published_revision):
            from jonex_wiki.adapters.editor_reserve import acquire, _root
            path, = changed_articles
            parent.verify_manifest_identity()
            acquired = acquire(parent, staging, path) if (_root(parent) / "seal.json").is_file() else None
            if acquired is not None:
                stamps, cached_spans, carry = acquired
                self.reserve_proofs = (key, stamps, parent._manifest_raw["files"])
                primed = True
                base = parent.manifest_hash
        if not primed and not source_layer and self.editor_base and not facts_changed and not removed:
            ready, base, path, stamp = self.editor_base
            if (base == parent.manifest_hash and changed_articles == {path}
                    and not ready.is_symlink() and (ready / CATALOG).is_file()
                    and DirectoryBundleView._file_identity((ready / CATALOG).lstat()) == stamp):
                parent.verify_manifest_identity()
                ready.rename(staging)
                primed = True
        if not primed and source_layer:
            if live:
                # E.g. an unsupported grid edit or an evicted prepared base.
                # Never apply it to the stale physical compatibility artifacts.
                effective = fact_overlay.materialized(parent)
                effective.verify_integrity()
                expanded = dict(effective._manifest_raw["files"])
                shutil.copytree(effective._dir, staging, copy_function=os.link)
            else:
                expanded = editor_layer.expand(parent, staging)
        elif not primed:
            parent.verify_integrity()
            if parent._packs.packs:
                _fork_editor_tree(parent._dir, staging)
            elif facts_changed and os.name == "posix" and len(parent._verified_files) >= editor_layer.MIN_FILES:
                # An ordinary copytree(os.link) loses every positive byte
                # proof on the ctime change. Witness exactly our own links.
                staging.mkdir(parents=True)
                directories = {staging}
                for name, digest in parent._manifest_raw["files"].items():
                    dest = staging / name
                    if dest.parent not in directories:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        directories.add(dest.parent)
                    editor_layer._link(parent._dir / name, dest, digest, parent,
                                       verified=parent._verified_files.get(name, ()))
            else:
                _fork_editor_tree(parent._dir, staging)
        if not (self.layered_edit and (planned is not None or live)):
            original = fact_overlay._base(parent) if live else parent
            self._save_compiler_input(original, overlays, fresh=False, records=edit_state)
        from .layer_manifest import COMPACT, FileMap
        registry = parent._manifest_raw["files"]
        if self.layered_edit and isinstance(registry, FileMap) and registry.projection is not None:
            header = dict(parent._index)
            header.pop("files")
            header.pop("pages", None)
            header["file_layout"] = COMPACT
            checksums = dict(registry.local)
        else:
            if live:
                header = dict(effective._index)
                header.pop("effective_parent", None)
            else:
                header = json.loads(parent.read_bytes(_MANIFEST_EXCLUDED))
            header.pop("file_layout", None)
            checksums = header.pop("files")
            if primed and (header["bundle_sha"] != base or checksums != registry):
                raise ValueError("EDITOR_BASE_CHANGED")
        if expanded is not None:
            checksums = expanded
        checksums.update(index_files)
        if self.layered_edit and planned is not None:
            fact_overlay.apply(staging, edit_state, checksums, overlays, planned)
        for path in removed:
            if not path.startswith(ASSETS) or path not in checksums:
                raise ValueError("INVALID_AUTHORED_ASSET_REMOVAL")
            (staging / path).unlink()
            checksums.pop(path)

        articles_changed = (expanded is not None or facts_changed
                            or any(path.startswith("articles/authored/") for path in overlays))
        if articles_changed:
            # A layer keeps existing bindings and postings for unchanged
            # articles. Only directory links and changed Markdown are read.
            complete = {path: overlays[path] if path in overlays else parent.read_bytes(path)
                        for path in parent.list_entries("articles/authored/") if path.endswith(".md")
                        and (not self.layered_edit or path.endswith("/index.md") or path in overlays)}
            for path, original in complete.items():
                if path.rsplit("/", 1)[-1] == "index.md":
                    updated = _retitle_index(path, original, overlays)
                    if updated != original:
                        overlays[path] = updated
                        complete[path] = updated

        templates = cached_spans.templates if isinstance(cached_spans, editor_layer.SeedLookups) else {}
        for path in ("revision.json", "manifest.json", "query/corpus.json",
                     "query/navigation.json", "sources/registry.json", "provenance.json"):
            if path not in checksums:
                continue
            data = parent._storage_bytes(path) if self.layered_edit and live else parent.read_bytes(path)
            if path == "revision.json":
                content = json.loads(data)
                if self.layered_edit and planned is not None:
                    content.pop("compiler_state", None)
                    content.pop("compiler_state_file", None)
                content["revision_id"] = revision_id
                content["parent_revision"] = parent.revision_id
                overlays[path] = encoded(content)
            else:
                overlays[path] = editor_layer.rewrite_revision_json(
                    data, parent.revision_id, revision_id, templates.get(path))
        for path, data in overlays.items():
            if path == EDITS and self.layered_edit:
                # Register the path for sealing. Only its public projection
                # should ever hit disk in the speculative version.
                checksums[path] = hashlib.sha256(data).hexdigest()
                continue
            self._layout.atomic_write(staging / path, data)
            checksums[path] = hashlib.sha256(data).hexdigest()
            identity = DirectoryBundleView._file_identity((staging / path).stat())
            remember_verified_file(identity, checksums[path])

        # A pending fact necessarily passes through the indexer and the
        # final catalogue digest below. Do not hash its intermediate bytes.
        self._seal_edits(staging, checksums, overlays, records=edit_state if self.layered_edit else None,
                         digest_catalog=not facts_changed)
        if "indexes/lexical.sqlite" not in checksums and "lexical" in header:
            header["lexical"] = {"format":"none"}
        index_name = editor_layer.ARTICLES if self.layered_edit else CATALOG
        catalog = staging / index_name
        if (articles_changed or directory_only) and self.layered_edit and getattr(cached_spans, "transaction", False):
            # Even an empty article delta needs an index. Preserve prior overrides on a directory fork.
            from . import article_transaction
            bindings = json.loads(overlays[EDITS]).get("bindings", {})
            article_transaction.seal(parent, staging, checksums, complete if articles_changed else {},
                                     changed_articles, cached_spans, bindings)
        elif directory_only and self.layered_edit and catalog.is_file():
            # Legacy single-index bundles do not carry a transaction delta.
            with catalog.open("rb") as stream:
                checksums[index_name] = hashlib.file_digest(stream, "sha256").hexdigest()
        elif articles_changed and self.layered_edit and getattr(cached_spans, "groups", None):
            bindings = json.loads(overlays[EDITS]).get("bindings", {})
            _update_article_parts(parent, staging, checksums, registry, complete, changed_articles,
                                  cached_spans, lines, bindings)
        elif articles_changed and catalog.is_file():
            _detach_catalog(catalog)
            affected_sources = {edit["source_id"] for edit in edit_state.get("pending", ())}
            affected_articles = set()
            if affected_sources and expanded is None:
                with closing(sqlite3.connect(catalog)) as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='authored_articles'").fetchone():
                        affected_articles = {path for path, source in db.execute(
                            "SELECT authored_articles.path, json_each.value FROM authored_articles, json_each(source_ids)")
                            if source in affected_sources}
            # An expanded source-only catalog has no previous authored rows.
            # For a full parent, rebuild bindings for every affected article,
            # including unchanged bodies whose evidence identity has moved.
            changed = {path: "" if primed and not self.layered_edit else parent.read_text(path) for path in complete
                       if (path in overlays or path in affected_articles) and path.rsplit("/", 1)[-1] != "index.md"}
            if live and expanded is not None:
                # The compatibility tree already has an authored index. A
                # fallback edit can shift unchanged articles' source ranges.
                changed = None
            kwargs = {"tokenize_body": editor_layer.line_tokenizer(lines)} if self.layered_edit else {}
            if self.layered_edit:
                if fact_overlay.MARKER in checksums:
                    source_map = json.loads((staging / fact_overlay.MARKER).read_bytes())["sources"]
                    kwargs["base_offsets"] = fact_overlay.inverse_maps(source_map)
                previous_state = json.loads(parent.read_bytes(EDITS)) if EDITS in registry else {}
                kwargs["same_bindings"] = ((previous_state.get("bindings") or {}) ==
                                           (json.loads(overlays[EDITS]).get("bindings") or {}))
            registered_files = checksums
            if header.get("file_layout") == COMPACT:
                from collections import ChainMap
                registered_files = ChainMap(checksums, registry)
            with cached_spans if isinstance(cached_spans, editor_layer.SeedLookups) else nullcontext():
                indexed = index_authored_articles(catalog, registered_files, complete, rebuild=True,
                    previous=changed, **kwargs, cached_spans=cached_spans,
                    source_catalog=staging / CATALOG if self.layered_edit else None)
                if self.layered_edit and not indexed:
                    raise ValueError("MISSING_EDITED_ARTICLE")
            if facts_changed and not indexed:
                from jonex_wiki.domain.engine.compile.coherent_catalog import link_effective_facts
                with closing(sqlite3.connect(catalog)) as db, db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name='dependencies'").fetchone():
                        link_effective_facts(db, staging)
            if self.layered_edit:
                _purge_postings(catalog, authored_only=True)
            elif not primed:
                _purge_postings(catalog)
            with catalog.open("rb") as stream:
                checksums[index_name] = hashlib.file_digest(stream, "sha256").hexdigest()
            remember_verified_file(DirectoryBundleView._file_identity(catalog.stat()), checksums[index_name])

        header["revision_id"] = revision_id
        bundle_sha = bundle_sha_from_files(checksums)
        self._write_index_manifest(staging, encoded(header), bundle_sha, file_digests=checksums)
        # A speculative stage cannot be activated here. _accept_prepared
        # will verify the actual directory exactly at confirmation, including
        # changes made since the save. Synchronous callers verify here.
        if self.deferred_private is None:
            self.open_staged_revision(key).verify_publication()
        if carry:
            # Keep the private spare tree off the request's cleanup path.
            # Only an unchanged source state may retain its compact DB.
            from jonex_wiki.adapters.editor_reserve import SCHEMA, same_source_state
            carry["compact"] = plain_edit and same_source_state(parent, edit_state, json.loads(overlays[EDITS]))
            carry["identity"] = [SCHEMA, self._tenant_id, self._kb_id, bundle_sha]
            self.reserve_source = carry
        return bundle_sha

    async def publish_revision(
        self,
        staging_key: str,
        *,
        tenant_id: str,
        context_id: str,
        revision_id: str,
        transaction: dict | None = None,
        expected_parent=UNCONDITIONAL,
    ) -> str:
        staging = self._layout.staging_dir(tenant_id, context_id, staging_key)
        manifest = json.loads((staging / _MANIFEST_EXCLUDED).read_text("utf-8"))
        from .source_stage import KEY, INPUT_KEY
        if manifest.get("private_source") or KEY in manifest or INPUT_KEY in manifest:
            raise ValueError("PRIVATE_SOURCE_CANDIDATE_CANNOT_PUBLISH")
        sha = manifest["bundle_sha"]
        existing = self._layout.versions_dir(tenant_id, context_id, sha)
        if existing.is_dir():
            # A rebuilt candidate can have the same content address as a
            # damaged publication. Never report success by reactivating the
            # damaged directory while silently discarding the healthy stage.
            DirectoryBundleView(tenant_id=tenant_id, context_id=context_id,
                                revision_dir=existing).verify_integrity()
        kwargs = {} if transaction is None else {"transaction": transaction}
        if expected_parent is not UNCONDITIONAL:
            kwargs["expected_parent"] = expected_parent
        await asyncio.to_thread(self._layout.publish_bundle, tenant_id, context_id, staging_key, sha, **kwargs)
        return sha

    # ── read path ──────────────────────────────────────────────────────

    def open_revision(self, revision_ref: str) -> BundleView:
        d = self._layout.versions_dir(self._tenant_id, self._kb_id, revision_ref)
        if not d.is_dir():
            d = self._layout.staging_dir(self._tenant_id, self._kb_id, revision_ref)
        view = DirectoryBundleView(
            tenant_id=self._tenant_id, context_id=self._kb_id, revision_dir=d
        )
        self._last_view = view
        return view

    def current_publication(self):
        published = self._layout.resolve_published(self._tenant_id, self._kb_id)
        return self.open_revision(published.name) if published is not None else None

    async def published_revision_id(self, tenant_id: str, context_id: str) -> str:
        """The revision id the published pointer resolves to (S7-B).

        Read from the published revision's own ``revision.json``: the directory
        name is the bundle content address, not the revision identity, so the
        parent recheck has to compare the identity the engine published.
        """
        published = await asyncio.to_thread(
            self._layout.resolve_published, tenant_id, context_id)
        if published is None:
            return ""
        revision = await asyncio.to_thread(read_revision_header, published)
        return str(revision.get("revision_id") or "")

    async def get_revision_files(self, header: Mapping[str, Any]) -> Dict[str, bytes]:
        revision_id = str(header.get("revision_id") or header.get("bundle_sha"))
        d = self._layout.versions_dir(self._tenant_id, self._kb_id, revision_id)
        if (d / _MANIFEST_EXCLUDED).is_file():
            view = self.open_revision(revision_id)
            if "fact-overlay.json" in view._manifest_raw["files"]:
                view = view._effective
            return {name: view.read_bytes(name) for name in view.list_entries()}
        return {
            p.relative_to(d).as_posix(): p.read_bytes()
            for p in d.rglob("*")
            if p.is_file()
        }

    # ── source-understanding checkpoints (S7.1) ────────────────────────
    # One small JSON document per source understanding, under this KB's own
    # directory, so tenant/kb isolation is structural rather than a convention.
    # The write is atomic: a temp file in the same directory is fsynced and
    # then renamed, so a crash or cancellation can leave the old bytes or the
    # new bytes but never a half-written checkpoint.

    def _checkpoint_path(self, namespace: str, cache_key: str) -> Path:
        if not _CACHE_KEY_RE.match(cache_key or ""):
            raise ValueError(f"unsafe checkpoint cache key: {cache_key!r}")
        directory = self._layout.checkpoint_dir(self._tenant_id, self._kb_id, namespace)
        return directory / f"{cache_key}.json"

    async def put_checkpoint(self, namespace: str, cache_key: str, payload: bytes) -> str:
        import os
        import tempfile

        path = self._checkpoint_path(namespace, cache_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return path.as_posix()

    async def get_checkpoint(self, namespace: str, cache_key: str) -> bytes:
        path = self._checkpoint_path(namespace, cache_key)
        data = path.read_bytes()
        # A truncated or half-written file must never look like a complete
        # understanding: JSON validity is the completeness check here.
        json.loads(data.decode("utf-8"))
        return data

    async def remove_checkpoint_namespace(self, namespace: str) -> None:
        directory = self._layout.checkpoint_dir(self._tenant_id, self._kb_id, namespace)
        if directory.is_dir():
            await asyncio.to_thread(shutil.rmtree, directory)

    # ── internals ──────────────────────────────────────────────────────

    def _enrich_revision(
        self,
        staging: Path,
        tenant_id: str,
        context_id: str,
        parent_revision: str | None,
        fingerprints: Mapping[str, str] | None,
    ) -> None:
        rev_path = staging / "revision.json"
        revision = json.loads(rev_path.read_text("utf-8"))

        manifest_payload: Dict[str, Any] = {}
        mpath = staging / "manifest.json"
        if mpath.is_file():
            manifest_payload = json.loads(mpath.read_text("utf-8"))
        counts = manifest_payload.get("counts") or {}
        input_manifest = manifest_payload.get("manifest") or {}

        revision.setdefault("tenant_id", tenant_id)
        revision.setdefault("context_id", context_id)
        revision["schema"] = _REVISION_SCHEMA
        revision["kb_id"] = context_id
        revision["page_count"] = int(counts.get("pages", 0))
        revision["claim_count"] = int(counts.get("claims", 0))
        revision["source_count"] = int(counts.get("sources", 0))
        if fingerprints:
            revision["fingerprints"] = dict(fingerprints)
        if revision.get("digest_map"):
            revision["doc_fingerprints"] = dict(revision["digest_map"])
        prompt_shas = input_manifest.get("prompt_shas")
        if prompt_shas:
            revision["prompt_shas"] = dict(prompt_shas)
        elif revision.get("prompt_checksum"):
            revision["prompt_shas"] = {"default": revision["prompt_checksum"]}
        if parent_revision:
            revision["parent_revision"] = parent_revision

        with rev_path.open("w", encoding="utf-8") as stream:
            # A compact dump uses the C encoder and one write, rather than
            # millions of pretty-print fragments for large compiler histories.
            stream.write(json.dumps(revision, ensure_ascii=False, separators=(",", ":")))

    def _write_index_manifest(
        self, staging: Path, core_index_manifest: bytes | None, sha: str,
        *, file_digests: Mapping[str, str] | None = None,
    ) -> None:
        idx_dir = staging / "indexes"
        idx_dir.mkdir(parents=True, exist_ok=True)

        merged: Dict[str, Any] = {}
        if core_index_manifest:
            try:
                merged.update(json.loads(core_index_manifest.decode("utf-8")))
            except (ValueError, UnicodeDecodeError):
                merged = {}

        files = dict(file_digests) if file_digests is not None else {}
        if file_digests is None:
            for p in sorted(staging.rglob("*")):
                if p.is_file() and p.relative_to(staging).as_posix() != _MANIFEST_EXCLUDED:
                    with p.open("rb") as stream:
                        files[p.relative_to(staging).as_posix()] = hashlib.file_digest(stream, "sha256").hexdigest()
        import jieba

        merged.update({
            "bundle_sha": sha,
            "files": files,
            "pages": sorted(
                path[len("wiki/"):-3] for path in files
                if path.startswith("wiki/") and path.endswith(".md")
            ),
            "segmenter": {"lib": "jieba", "version": jieba.__version__},
        })
        self._layout.atomic_write(idx_dir / "manifest.json",
                                  json.dumps(merged, ensure_ascii=False, indent=2).encode("utf-8"))
