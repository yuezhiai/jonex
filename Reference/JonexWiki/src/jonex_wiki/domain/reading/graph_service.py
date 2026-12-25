"""Resolve a pinned publication and execute bounded graph reads."""
import asyncio
import logging
import os
import re
import threading
import time

from jonex_wiki.domain.reading.knowledge_graph import INDEX_PATH, SCHEMA_VERSION, GraphIndex, build_index
from jonex_wiki.kernel.errors import NotFoundError, ValidationError

log = logging.getLogger(__name__)

QUERY_FIELDS = {
    "media": ("graph_revision", "document_id", "asset_id", "include_content"),
    "types": ("graph_revision", "document_id"),
    "search": ("graph_revision", "document_id", "query", "node_type", "limit", "cursor"),
    "node": ("graph_revision", "document_id", "node_id", "include_content"),
    "neighbors": ("graph_revision", "document_id", "node_id", "direction", "families", "limit", "cursor"),
    "evidence": ("graph_revision", "document_id", "node_id", "edge_id", "evidence_id", "limit", "cursor"),
}

# [perf] 首次图查询会派生 GB 级 sqlite 索引（大库实测 1.4GB / 分钟级）：
# 不再在请求里持 KB 的 version_lock 同步构建，否则同库的 outline/contents 全被
# 阻塞 100+ 秒、甚至撞上网关超时。改为后台单飞线程构建，请求立即返回 building。
_build_guard = threading.Lock()
_building: set[str] = set()
_build_failures: dict[str, tuple[float, str]] = {}
_build_locks: dict[str, threading.Lock] = {}
_BUILD_RETRY_SECONDS = 60
# 小库（小 navigation.json）首次建索引耗时毫秒级，保持同步返回不改变既有契约；
# 大库（>= 阈值）才改后台单飞构建 + building 响应。
GRAPH_BACKGROUND_MIN_NAV_BYTES = int(
    os.getenv("JONEX_WIKI_GRAPH_BACKGROUND_MIN_NAV_MB", "2")) * 1024 * 1024


def _build_index_sync(view, pub, destination, tenant_id: str, kb_id: str) -> None:
    """Small-bundle build outside the KB version lock (single-flight per path)."""
    key = str(destination)
    with _build_guard:
        lock = _build_locks.setdefault(key, threading.Lock())
    with lock:
        if destination.is_file():
            return
        if view is not None:
            view.verify_integrity()
        build_index(pub, destination, tenant_id, kb_id)
        with _build_guard:
            _build_failures.pop(key, None)


def _start_graph_build(view, pub, destination, tenant_id: str, kb_id: str,
                       layout=None, revision: str = "") -> str:
    """Start one background build per index path.

    返回 "started"（本次启动了构建，调用方把发布版本 pin 的责任交给线程）/
    "building"（已有构建在跑）/ "failed"（刚失败过，暂不重试）。
    """
    key = str(destination)
    with _build_guard:
        if key in _building:
            return "building"
        failed = _build_failures.get(key)
        if failed is not None and time.monotonic() - failed[0] < _BUILD_RETRY_SECONDS:
            return "failed"
        _build_failures.pop(key, None)
        _building.add(key)

    def run() -> None:
        try:
            if view is not None:
                view.verify_integrity()
            build_index(pub, destination, tenant_id, kb_id)
        except Exception as exc:  # noqa: BLE001 — 后台线程边界：失败记下来供后续请求报错
            log.warning("wiki graph index build failed path=%s error=%s", key, type(exc).__name__)
            with _build_guard:
                _build_failures[key] = (time.monotonic(), type(exc).__name__)
        finally:
            with _build_guard:
                _building.discard(key)
            if layout is not None and revision:
                try:
                    layout.release_publication_read(tenant_id, kb_id, revision)
                except KeyError:
                    pass

    threading.Thread(target=run, name="wiki-graph-index", daemon=True).start()
    return "started"


def _building_result(kb_id: str, revision: str) -> dict:
    return {
        "knowledge_base_id": kb_id, "graph_revision": revision,
        "items": [], "total": 0, "returned": 0, "has_more": False, "next_cursor": None,
        "building": True,
    }


async def query_graph(layout, tenant_id: str, kb_id: str, operation: str, options: dict, *, visibility_guard=None) -> dict:
    options = dict(options)
    revision = str(options.pop("graph_revision", "") or "")
    include_content = options.pop("include_content", False)
    if operation not in QUERY_FIELDS:
        raise ValidationError("未知图查询操作")
    if operation not in ("types", "search") and not revision:
        raise ValidationError("后续图查询必须携带 graph_revision；请先搜索节点")
    if revision and not re.fullmatch(r"[0-9a-f]{64}", revision):
        raise ValidationError("graph_revision 必须是发布版本的 64 位哈希")
    # Retention cannot remove this publication while the request is reading it.
    # 版本锁只覆盖「解析发布版本 + 校验身份」这段轻量逻辑，重活全部放锁外。
    async with layout.version_lock(tenant_id, kb_id):
        versions = (layout.kb_dir(tenant_id, kb_id) / "compile" / "versions").resolve()
        pub = layout.versions_dir(tenant_id, kb_id, revision) if revision else layout.resolve_published(tenant_id, kb_id)
        if pub is None or not pub.is_dir() or pub.resolve().parent != versions:
            raise NotFoundError("图发布版本不存在或已过期，请重新搜索")
        pub = pub.resolve()
        if visibility_guard:
            await visibility_guard(pub)
        revision = pub.name
        view = None
        if (pub / "indexes/manifest.json").is_file():
            from jonex_wiki.adapters.bundle_view import DirectoryBundleView
            view = DirectoryBundleView(tenant_id=tenant_id, context_id=kb_id, revision_dir=pub)
            if (view.manifest_hash != revision or view.tenant_id != tenant_id or view.context_id != kb_id):
                raise ValidationError("发布版本身份不匹配")
        if operation == "media":
            from jonex_wiki.domain.reading.media_service import read_media
            if view is None:
                raise ValidationError("图片发布版本清单缺失")
            return await asyncio.to_thread(read_media, view, options.get("asset_id"), options.get("document_id"), include_content)
        index_path = pub / INDEX_PATH
        bundled_index = index_path.is_file()
        if bundled_index and view is not None:
            expected = next((entry["sha256"] for entry in view.manifest["files"] if entry["path"] == INDEX_PATH), None)
            if not expected:
                raise ValidationError("图索引不在发布清单中")
        # pin 住该发布版本，锁外做重活/后台建索引期间避免被 retention GC 删除。
        layout.pin_publication_read(tenant_id, kb_id, revision)

    pin_transferred = False
    try:
        if bundled_index:
            if view is not None:
                # 校验捆绑索引的完整性同样移出版本锁，避免大文件哈希阻塞同库阅读请求。
                await asyncio.to_thread(view.verified_file_path, INDEX_PATH)
        else:
            index_path = layout.kb_dir(tenant_id, kb_id) / "compile" / "graph-cache" / SCHEMA_VERSION / (revision + ".sqlite")
            if not index_path.is_file():
                nav_file = pub / "query" / "navigation.json"
                nav_size = nav_file.stat().st_size if nav_file.is_file() else 0
                if nav_size >= GRAPH_BACKGROUND_MIN_NAV_BYTES:
                    status = _start_graph_build(view, pub, index_path, tenant_id, kb_id, layout, revision)
                    if status == "started":
                        pin_transferred = True
                    if status == "failed":
                        raise ValidationError("图谱索引构建失败，请稍后重试")
                    if operation in ("types", "search"):
                        return _building_result(kb_id, revision)
                    raise ValidationError("图谱索引构建中，请稍后重试")
                await asyncio.to_thread(_build_index_sync, view, pub, index_path, tenant_id, kb_id)
        return await _run(index_path, pub, view, operation, options, include_content, tenant_id, kb_id, revision)
    finally:
        if not pin_transferred:
            try:
                layout.release_publication_read(tenant_id, kb_id, revision)
            except KeyError:
                pass


async def _run(index_path, pub, view, operation, options, include_content, tenant_id, kb_id, revision):
    index = GraphIndex(index_path, revision, tenant_id, kb_id)
    try:
        result = await asyncio.to_thread(getattr(index, operation), **options)
        if operation == "node" and include_content and result["node"].get("page_path"):
            from jonex_wiki.domain.reading.bundle_reader import _strip_frontmatter
            target = (pub / "wiki" / result["node"]["page_path"]).resolve()
            if not target.is_relative_to((pub / "wiki").resolve()) or (view is None and not target.is_file()) or (view is not None and "wiki/" + result["node"]["page_path"] not in view._manifest_raw["files"]):
                raise NotFoundError("该版本的 Wiki 页面不存在")
            if view is not None:
                body = (await asyncio.to_thread(view.read_bytes, "wiki/" + result["node"]["page_path"])).decode("utf-8")
            else:
                body = await asyncio.to_thread(target.read_text, "utf-8")
            result["node"]["content"] = _strip_frontmatter(body)
        return result
    except TypeError as exc:
        raise ValidationError("图查询参数无效") from exc
