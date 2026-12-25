"""Published-bundle reading API (engine vocabulary).

Reads the published bundle files (``query/navigation.json``,
``indexes/links.json``, ``claims.jsonl``, ``wiki/*.md``) and returns
engine-domain structures: canonical paths, ``PageIndexEntry`` fields,
``PageLink`` dicts, and raw claim fields.

No platform display cleaning lives here — no HTML stripping, no truncation,
no title rewriting.  That projection belongs to the platform adapter, which
keeps the OpenKB vocabulary, stem compatibility and display formatting.

The bundle layout may be older than the reading indexes (a bundle compiled
before the sinkdown has no ``page_graph`` / ``indexes/links.json``); those
fields degrade to empty values instead of failing.

**页面身份**：标题相同也保留各自路径、正文、关系端点与引用。
普通读取没有权威实体归一记录，不自动合并同名页面。兼容 MergeMap 接口
只接受调用方明确提供的已确认身份；本模块默认返回恒等映射。

**claims 口径**：references / claims 一律来自 ``claims.jsonl``（编译期写出的
**全量** claim，实测 2743 条），**不做 ``support_status`` 过滤**。SUPPORTED
过滤只存在于检索侧（``claim_allowed``）与 ``navigation.json.claim_ids``
（无消费方），展示侧要用「编译时真正产出的全部 claim」。
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Tuple

from jonex_wiki.domain.engine.compile.mention_index import is_raw_page
from jonex_wiki.domain.reading.page_merge import (
    MergeMap,
    build_merge_map,
)
from jonex_wiki.kernel.errors import NotFoundError
from jonex_wiki.domain.engine.json_artifacts import load_json_artifact

_MAX_REFS_PER_PAGE = 12
_MAX_EXCERPTS_PER_DOC = 2
_MAX_CLAIMS_PER_QUERY = 500
_BACKLINK_LIMIT = 30
# [jonex] navigation.json 解析缓存槽位：单份解析后约 24MB，只在重新编译期间
# 新旧两个 bundle 会短暂共存，4 个槽位足以覆盖且不会失控。
# [perf] 大库会把槽位内存放大（50MB 级 navigation / 76MB claims），可通过环境变量
# JONEX_WIKI_READING_CACHE_SLOTS 收紧槽位，避免多库切换时把容器 RSS 顶满。
def _env_cache_slots(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


_NAVIGATION_CACHE_SIZE = _env_cache_slots("JONEX_WIKI_READING_CACHE_SLOTS", 4)
_PAGES_CACHE_SIZE = _env_cache_slots("JONEX_WIKI_PAGES_CACHE_SLOTS", 2)
_PAGE_DOCUMENTS_CACHE_SIZE = _env_cache_slots("JONEX_WIKI_PAGE_DOCS_CACHE_SLOTS", 4)


def _file_stamp(path: Path):
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _page_type(path: str) -> str:
    if path.startswith("sources/"):
        return "source"
    if path.startswith("tables/"):
        return "table"
    return "concept"


def _strip_frontmatter(md: str) -> str:
    """Return the body after the first YAML frontmatter block (``---``)."""
    if not md.startswith("---"):
        return md
    lines = md.splitlines()
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "\n".join(lines[i + 1 :])
    return md


def _merge_map(pub: Path, nav: Mapping[str, Any]) -> MergeMap:
    """Keep every saved page separate unless authoritative identity is supplied."""
    index = nav.get("page_index", {}) or {}
    return build_merge_map(index)


def merge_map(pub: Path) -> MergeMap:
    """Reading projection, identity by default; stored outlines stay unchanged."""
    return _merge_map(pub, load_navigation(pub, structural=True))


def merge_redirects(pub: Path) -> Dict[str, str]:
    """loser→winner 映射（``merge_map`` 的薄封装）。"""
    return dict(merge_map(pub).redirects)


def _remap_graph(graph: Mapping[str, Any], merge: MergeMap, owner: str) -> Dict[str, Any]:
    """page_graph 的 related_pages / links 指向 loser 时改指 winner。

    归并会把「winner → loser」这类边重定向成**自指**（winner → winner），
    `owner` 用于把它们丢掉。无归并时原样返回，行为与归并前逐字节一致。
    """
    if merge.is_identity():
        return dict(graph)
    related: List[str] = []
    for target in graph.get("related_pages", []) or []:
        resolved = merge.resolve(str(target))
        if resolved and resolved != owner and resolved not in related:
            related.append(resolved)
    links: List[Dict[str, Any]] = []
    seen = set()
    for link in graph.get("links", []) or []:
        if not isinstance(link, dict):
            continue
        resolved = merge.resolve(str(link.get("target_id") or ""))
        if not resolved or resolved == owner or resolved in seen:
            continue
        seen.add(resolved)
        links.append({**link, "target_id": resolved})
    return {**graph, "related_pages": related, "links": links}


def _merged_source_ids(page_graph: Mapping[str, Any], cluster: Iterable[str]) -> List[str]:
    """合并后页面的证据指纹 = 簇内全体成员的并集（否则会丢证据）。"""
    out: List[str] = []
    for member in cluster:
        for source_id in (page_graph.get(member, {}) or {}).get("source_ids") or []:
            if source_id not in out:
                out.append(source_id)
    return out


@lru_cache(maxsize=_NAVIGATION_CACHE_SIZE)
def _navigation_cached(pub_str: str, stamp: Tuple[int, int]) -> Dict[str, Any]:
    """[jonex] 按文件指纹缓存 ``navigation.json`` 的解析结果。

    发布 bundle 是不可变目录（按内容 sha 命名），重新编译会换目录，所以
    ``(mtime_ns, size)`` 一变就自然落到新缓存键上，不存在「读到旧内容」。

    动机：该文件实测 4.7MB、解析后约占 24MB 内存、单次解析约 110ms，而阅读
    链路（``list_pages`` / ``read_page`` / ``get_outline`` /
    ``list_page_documents``）每次请求都要读它一遍。缓存后这些路径都免掉重复
    解析，「冷态首击慢」与「重新编译后集体变慢」两个现象同时缓解。

    调用方一律只读——本模块内没有任何对 ``nav`` / ``page_index`` 的写操作，
    故可安全共享同一份对象。``maxsize`` 取小值：单份约 24MB，多 bundle 只在
    重新编译期间短暂共存。
    """
    pub = Path(pub_str)
    from jonex_wiki.adapters.fact_overlay import MARKER
    if (pub / MARKER).is_file():
        from jonex_wiki.adapters.bundle_view import DirectoryBundleView
        view = DirectoryBundleView(tenant_id="", context_id="", revision_dir=pub)
        view.verify_manifest_identity()
        if MARKER not in view._manifest_raw["files"]:
            raise ValueError("UNREGISTERED_FACT_OVERLAY")
        return load_json_artifact(view._storage_bytes, 'query/navigation.json')
    return load_json_artifact(lambda path: (pub / path).read_bytes(), 'query/navigation.json')


def load_navigation(pub: Path, *, structural: bool = False) -> Dict[str, Any]:
    # Structural consumers use only stable identities and ownership. Textual
    # metadata, summaries and excerpts require the effective projection.
    from jonex_wiki.adapters.fact_overlay import effective_root
    if not structural:
        pub = effective_root(pub)
    nav_file = pub / "query" / "navigation.json"
    try:
        stat = nav_file.stat()
    except OSError:
        # 文件缺失时保持原有行为：交给 read_text 抛 FileNotFoundError
        return json.loads(nav_file.read_text("utf-8"))
    return _navigation_cached(str(pub), (stat.st_mtime_ns, stat.st_size))


def load_links(pub: Path) -> Dict[str, Any]:
    """Read the backlink index; degrade to empty for pre-sinkdown bundles."""
    from jonex_wiki.adapters.fact_overlay import effective_root
    pub = effective_root(pub)
    path = pub / "indexes" / "links.json"
    if not path.is_file():
        return {"in_links": {}, "mentions": {}}
    data = load_json_artifact(lambda relative: (pub / relative).read_bytes(), "indexes/links.json")
    return {
        "in_links": data.get("in_links", {}),
        "mentions": data.get("mentions", {}),
    }


@lru_cache(maxsize=_NAVIGATION_CACHE_SIZE)
def _claims_by_page_cached(pub_str: str, stamp: tuple) -> tuple:
    """One JSONL scan per immutable revision; retain all statuses and evidence."""
    records = []
    grouped: Dict[str, list] = {}
    with (Path(pub_str) / "claims.jsonl").open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                claim = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(claim, dict):
                grouped.setdefault(str(claim.get("page_path") or ""), []).append(len(records))
                records.append(claim)
    return tuple(records), {path: tuple(indices) for path, indices in grouped.items()}


def iter_claims(pub: Path, pages: Iterable[str] | None = None) -> Iterator[Dict[str, Any]]:
    """Read all claims, or only the requested page clusters, without rescanning."""
    from jonex_wiki.adapters.fact_overlay import effective_root
    pub = effective_root(pub)
    path = pub / "claims.jsonl"
    try:
        stat = path.stat()
    except FileNotFoundError:
        return
    records, grouped = _claims_by_page_cached(str(pub.resolve()), (stat.st_mtime_ns, stat.st_size))
    indices = range(len(records)) if pages is None else sorted({i for page in pages for i in grouped.get(page, ())})
    for i in indices:
        yield records[i]


@lru_cache(maxsize=_PAGES_CACHE_SIZE)
def _list_pages_cached(pub_str: str, stamp: tuple) -> tuple:
    """[perf] 不可变 bundle 的页面清单缓存：热路径不再每次重跑 16k 页的投影。"""
    pub = Path(pub_str)
    nav = load_navigation(pub)
    page_index = nav.get("page_index", {})
    page_graph = nav.get("page_graph", {})
    merge = _merge_map(pub, nav)
    pages: List[Dict[str, Any]] = []
    for path in sorted(page_index):
        if is_raw_page(path):
            continue
        if merge.resolve(path) != path:
            # 已并入同名 winner：展示列表里不再单独出现
            continue
        entry = page_index[path]
        item = dict(entry) if isinstance(entry, dict) else {}
        item["path"] = path
        item["type"] = _page_type(path)
        cluster = merge.cluster(path)
        graph = _remap_graph(page_graph.get(path, {}), merge, path)
        item["page"] = {
            "version": graph.get("version", 0),
            "related_pages": graph.get("related_pages", []),
            "links": graph.get("links", []),
            "source_ids": _merged_source_ids(page_graph, cluster),
        }
        if len(cluster) > 1:
            item["merged_paths"] = list(cluster)
            item["merged_count"] = len(cluster)
        pages.append(item)
    from jonex_wiki.domain.reading.authored_articles import authored_articles
    for article in authored_articles(pub):
        pages.append({**article, "page": {"version": 0, "related_pages": [], "links": article.get("links", []),
                                          "source_ids": article["source_ids"]}})
    return tuple(pages)


def list_pages(pub: Path) -> List[Dict[str, Any]]:
    """Reading-tree pages with full ``PageIndexEntry`` metadata + type + snapshot.

    The nested ``page`` block carries the snapshot fields (source_ids/
    links/related_pages/version) so list projections (e.g. the graph view) do not need a per-page read.

    Same-title pages are merged: only the winner appears, and it carries
    ``merged_paths`` / ``merged_count`` so display surfaces can say how many
    pages collapsed into it.

    [perf] 结果按 (目录, 文件指纹) 缓存；返回浅拷贝的外层 dict，调用方改字段
    不会污染缓存（不可变发布目录下内部字段本就只读）。
    """
    pub = Path(pub)
    stamps = (_file_stamp(pub / "query/navigation.json"), _file_stamp(pub / "indexes/manifest.json"))
    return [dict(item) for item in _list_pages_cached(str(pub.resolve()), stamps)]


def count_pages(pub: Path) -> Dict[str, int]:
    """[jonex] 只统计展示侧页面数量，按 ``_page_type`` 口径分桶。

    与 ``list_pages`` 用同一套过滤规则（同样的 ``is_raw_page`` 剔除与
    ``merge.resolve`` 同名归并），但跳过逐页的 ``_remap_graph`` /
    ``_merged_source_ids`` 投影、也不构造页面对象：调用方（编译资产面板的
    「三类页数」卡片与 tab 计数）只需要数字，没必要为此组装上千个对象。

    返回 ``{source: n, table: n, concept: n}``；**不做**平台词汇映射——
    section 词汇属于展示侧 adapter。
    """
    nav = load_navigation(pub, structural=True)
    page_index = nav.get("page_index", {}) or {}
    merge = _merge_map(pub, nav)
    counts: Dict[str, int] = {}
    for path in sorted(page_index):
        if is_raw_page(path):
            continue
        if merge.resolve(path) != path:
            # 已并入同名 winner：与 list_pages 口径一致，不单独计数
            continue
        page_type = _page_type(path)
        counts[page_type] = counts.get(page_type, 0) + 1
    from jonex_wiki.domain.reading.authored_articles import authored_articles
    authored_count = len(authored_articles(pub))
    if authored_count:
        counts["article"] = authored_count
    return counts


def read_page(pub: Path, page_id: str) -> Dict[str, Any]:
    """Structured page: index metadata + snapshot fields + body + references.

    ``page_id`` 允许是已被归并的 loser：直接返回 winner 的内容，并附带
    ``requested_path`` / ``redirected_from``，让旧链接与收藏继续可用。
    """
    if page_id.startswith("full-tables/"):
        # Some older publications have a complete registered table but no
        # navigation page. Resolve only the exact path in this pinned inventory.
        from .direct_file_evidence import _BundleEvidenceAccess
        from .table_reading import read_table_data
        from jonex_wiki.domain.engine.compile.table_navigation import full_table_path
        access = _BundleEvidenceAccess(pub)
        matches = [(s, tid) for s in access.sources for tid in s.get("table_ids", ())
                   if page_id in access.files and full_table_path(s["source_id"],tid) == page_id]
        if len(matches) != 1:
            raise NotFoundError("表格未登记或来源不唯一")
        source, tid = matches[0]
        index = {"object_id":tid, "scope":{"source_id":source["source_id"]}}
        table_data = read_table_data(pub,index)
        if not table_data:
            raise NotFoundError("该表格不可读取")
        index["title"] = next(t["title"] for s in table_data["sheets"] for t in s["tables"] if t["table_id"] == tid)
        return {"path":page_id, "type":"table", "index":index, "body":"", "content":"",
                "page":{"version":0, "links":[], "related_pages":[], "source_ids":[source["source_id"]]},
                "references":[{"document_id":source["document_id"],"excerpts":[],"claim_count":0}],
                "table_data":table_data}
    if page_id.startswith("articles/authored/"):
        from jonex_wiki.domain.reading.authored_articles import read_authored
        article = read_authored(pub, page_id)
        if article is None:
            raise NotFoundError(f"页面 {page_id} 不存在")
        return article
    from jonex_wiki.adapters.fact_overlay import effective_root
    pub = effective_root(pub)
    nav = load_navigation(pub)
    page_index = nav.get("page_index", {})
    if page_id not in page_index:
        raise NotFoundError(f"页面 {page_id} 不存在")
    merge = _merge_map(pub, nav)
    target = merge.resolve(page_id)
    from jonex_wiki.adapters.editor_layer import member
    wiki_file = member(pub, "wiki/" + target)
    if not wiki_file.is_file():
        raise NotFoundError(f"页面 {page_id} 不存在")
    raw = wiki_file.read_text("utf-8")
    body = _strip_frontmatter(raw)
    page_graph = nav.get("page_graph", {})
    cluster = merge.cluster(page_id)
    graph = _remap_graph(page_graph.get(target, {}), merge, target)
    result: Dict[str, Any] = {
        "path": target,
        "type": _page_type(target),
        "index": page_index[target],
        "page": {
            "version": graph.get("version", 0),
            "related_pages": graph.get("related_pages", []),
            "links": graph.get("links", []),
            "source_ids": _merged_source_ids(page_graph, cluster),
        },
        "body": body,
        "content": body,  # deprecated alias, kept for standalone HTTP compat
        "references": _references_for(pub, cluster),
    }
    if result["type"] == "table":
        from jonex_wiki.domain.reading.table_reading import read_table_data
        table_data = read_table_data(pub, page_index[target])
        if table_data is not None:
            result["table_data"] = table_data
    if target != page_id:
        result["requested_path"] = page_id
        result["redirected_from"] = page_id
    if len(cluster) > 1:
        result["merged_paths"] = list(cluster)
        result["merged_count"] = len(cluster)
    return result


def get_backlinks(pub: Path, path: str) -> Dict[str, Any]:
    """"What links here": reversed navigation links + body mentions.

    簇内所有成员的链入合并到 winner 上；来源路径同样重定向到 winner，
    并丢掉「归并后指向自己」的自环。
    """
    merge = _merge_map(pub, load_navigation(pub))
    cluster = merge.cluster(path)
    target = merge.resolve(path)
    links = load_links(pub)
    combined: Dict[str, Dict[str, Any]] = {}
    for member in cluster:
        for entry in links["in_links"].get(member, []):
            source = merge.resolve(str(entry.get("path") or ""))
            if not source or source == target:
                continue
            item = combined.setdefault(source, {"path": source, "kind": "link"})
            if entry.get("why_visit") and not item.get("why_visit"):
                item["why_visit"] = entry["why_visit"]
        for source in links["mentions"].get(member, []):
            source = merge.resolve(str(source))
            if not source or source == target:
                continue
            item = combined.get(source)
            if item is None:
                combined[source] = {"path": source, "kind": "mention"}
            elif item["kind"] == "link":
                item["kind"] = "link+mention"
    items = sorted(
        combined.values(),
        key=lambda i: (0 if "link" in i["kind"] else 1, i["path"]),
    )
    mention_count = sum(1 for i in items if "mention" in i["kind"])
    return {
        "path": target,
        "total": len(items),
        "mention_count": mention_count,
        "items": items[:_BACKLINK_LIMIT],
    }


def get_claims(
    pub: Path,
    *,
    page_path: str = "",
    document_id: str = "",
    limit: int = _MAX_CLAIMS_PER_QUERY,
) -> Dict[str, Any]:
    """Claim-level provenance detail, filtered by page and/or document.

    ``page_path`` 命中整个同名簇（全量 claims，不做 support_status 过滤）。
    """
    if not page_path and not document_id:
        return {"items": [], "total": 0}
    wanted = None
    if page_path:
        wanted = set(_merge_map(pub, load_navigation(pub)).cluster(page_path))
    items: List[Dict[str, Any]] = []
    total = 0
    cap = max(1, min(limit, _MAX_CLAIMS_PER_QUERY))
    for claim in iter_claims(pub, wanted):
        row_page = str(claim.get("page_path") or "")
        if wanted is not None and row_page not in wanted:
            continue
        evidence = [e for e in (claim.get("evidence") or []) if isinstance(e, dict)]
        spans = [s for s in (claim.get("source_spans") or []) if isinstance(s, dict)]
        docs = {str(e.get("document_id") or "") for e in evidence}
        docs |= {str(s.get("document_id") or "") for s in spans}
        docs.discard("")
        if document_id and document_id not in docs:
            continue
        total += 1
        if len(items) >= cap:
            continue
        span = spans[0] if spans else {}
        excerpt = ""
        for e in evidence:
            excerpt = e.get("excerpt") or ""
            if excerpt:
                break
        items.append({
            "claim_id": str(claim.get("claim_id") or ""),
            "page_path": row_page,
            "text": claim.get("text") or "",
            "document_ids": sorted(docs),
            "excerpt": excerpt,
            "chunk_id": str(span.get("chunk_id") or ""),
            "start_char": span.get("start_char"),
            "end_char": span.get("end_char"),
            "support_status": str(claim.get("support_status") or ""),
        })
    return {"items": items, "total": total}


@lru_cache(maxsize=_PAGE_DOCUMENTS_CACHE_SIZE)
def _page_documents_cached(pub_str: str, stamps: tuple) -> Dict[str, tuple]:
    """[perf] page→documents 映射缓存：避免每次读请求重扫几十 MB claims.jsonl。"""
    pub = Path(pub_str)
    navigation = load_navigation(pub)
    merge = _merge_map(pub, navigation)
    documents: Dict[str, set] = {}
    # Native table/workbook navigation can have no semantic claims. Resolve
    # its declared source IDs through the published registry instead of making
    # claim generation a prerequisite for document-scoped reading.
    for path, ids in _page_source_documents(pub, navigation).items():
        documents.setdefault(merge.resolve(path), set()).update(ids)
    for claim in iter_claims(pub):
        page_path = str(claim.get("page_path") or "")
        if not page_path:
            continue
        page_path = merge.resolve(page_path)
        docs = documents.setdefault(page_path, set())
        for ref in (claim.get("evidence") or []):
            if isinstance(ref, dict) and ref.get("document_id"):
                docs.add(str(ref["document_id"]))
        for span in (claim.get("source_spans") or []):
            if isinstance(span, dict) and span.get("document_id"):
                docs.add(str(span["document_id"]))
    from jonex_wiki.domain.reading.authored_articles import authored_articles
    for article in authored_articles(pub):
        if article["document_ids"]:
            documents.setdefault(article["path"], set()).update(article["document_ids"])
    return {p: tuple(sorted(d)) for p, d in documents.items()}


def list_page_documents(pub: Path) -> Dict[str, List[str]]:
    """``page_path → 去重 document_id 列表`` (batch claim attribution).

    ``frontmatter`` 的 ``source_ids`` 是 passage 指纹而非 document_id,只有
    ``claims.jsonl`` 的 ``evidence``/``source_spans`` 带 document_id,是
    page→document 的权威归属,供列表按文档过滤与「来源文档数」计数。

    归并后归属取簇内并集并记在 winner 上：否则被并入的页面会把文档归属带走,
    「按文档过滤页面清单」会漏页。

    [perf] 映射按 (目录, 文件指纹) 缓存；每次调用复制外层 dict + 内层 list，
    调用方修改自己的副本不会污染缓存。
    """
    pub = Path(pub)
    stamps = (
        _file_stamp(pub / "query/navigation.json"),
        _file_stamp(pub / "claims.jsonl"),
        _file_stamp(pub / "sources/registry.json"),
        _file_stamp(pub / "indexes/manifest.json"),
    )
    cached = _page_documents_cached(str(pub.resolve()), stamps)
    return {p: list(d) for p, d in cached.items()}


def _page_source_documents(pub: Path, navigation: dict,
                           paths: Iterable[str] | None = None) -> Dict[str, set]:
    registry_path = pub / "sources" / "registry.json"
    if not registry_path.is_file():
        return {}
    registry = json.loads(registry_path.read_text("utf-8"))
    owners = {str(item["source_id"]): str(item["document_id"])
              for item in registry.get("sources") or []
              if item.get("source_id") and item.get("document_id")}
    graph = navigation.get("page_graph") or {}
    result = {}
    page_index = navigation.get("page_index") or {}
    entries = page_index.items() if paths is None else (
        (path, page_index[path]) for path in paths if path in page_index)
    for path, entry in entries:
        scope = entry.get("scope") or {}
        source_ids = set(scope.get("source_ids") or [])
        source_ids.update((graph.get(path) or {}).get("source_ids") or [])
        if scope.get("source_id"):
            source_ids.add(scope["source_id"])
        docs = {owners[source] for source in source_ids if source in owners}
        # A contradictory explicit document identity is not repaired by a
        # coincidental source ID. Keep it unassociated for review.
        declared = scope.get("document_id")
        if docs and (not declared or docs == {declared}):
            result[path] = docs
    return result


def _references_for(pub: Path, cluster: Iterable[str]) -> List[Dict[str, Any]]:
    """Page-level references: source documents behind this page's claims.

    One entry per source document, ranked by supporting claim count, capped at
    ``_MAX_REFS_PER_PAGE``; excerpts are raw (uncleaned), up to
    ``_MAX_EXCERPTS_PER_DOC`` per document.

    扫描 ``claims.jsonl`` 的**全量** claim（实测 2743 条，含 unsupported /
    not_enough_info）——展示侧不做 ``support_status`` 过滤，否则 References 会
    只剩 792 条 supported 支撑的那一部分。``cluster`` 是归并簇，单页时退化为
    单个 path，行为与归并前一致。
    """
    wanted = set(cluster)
    refs: Dict[str, Dict[str, Any]] = {}
    for claim in iter_claims(pub, wanted):
        if str(claim.get("page_path") or "") not in wanted:
            continue
        claim_text = str(claim.get("text") or "")
        for ref in (claim.get("evidence") or []):
            if not isinstance(ref, dict):
                continue
            doc_id = str(ref.get("document_id") or "")
            if not doc_id:
                continue
            entry = refs.setdefault(doc_id, {
                "document_id": doc_id,
                "excerpts": [],
                "claim_count": 0,
                "chunk_id": str(ref.get("chunk_id") or ""),
                "start_char": None,
                "end_char": None,
            })
            entry["claim_count"] += 1
            excerpt = ref.get("excerpt") or claim_text or ""
            if excerpt and len(entry["excerpts"]) < _MAX_EXCERPTS_PER_DOC:
                if excerpt not in entry["excerpts"]:
                    entry["excerpts"].append(excerpt)
        for span in (claim.get("source_spans") or []):
            if not isinstance(span, dict):
                continue
            doc_id = str(span.get("document_id") or "")
            if not doc_id:
                continue
            entry = refs.setdefault(doc_id, {
                "document_id": doc_id,
                "excerpts": [],
                "claim_count": 0,
                "chunk_id": str(span.get("chunk_id") or ""),
                "start_char": None,
                "end_char": None,
            })
            if entry.get("start_char") is None and span.get("start_char") is not None:
                entry["start_char"] = span["start_char"]
            if entry.get("end_char") is None and span.get("end_char") is not None:
                entry["end_char"] = span["end_char"]
    for documents in _page_source_documents(pub, load_navigation(pub), wanted).values():
        for document in documents:
            refs.setdefault(document, {"document_id": document, "excerpts": [],
                                      "claim_count": 0, "chunk_id": "",
                                      "start_char": None, "end_char": None,
                                      "basis": "published_source_identity"})
    references = sorted(
        refs.values(),
        key=lambda r: (-int(r.get("claim_count") or 0), str(r.get("document_id"))),
    )
    return references[:_MAX_REFS_PER_PAGE]


def get_references(pub: Path, path: str) -> List[Dict[str, Any]]:
    """References for ``path``, unioned over its same-title cluster."""
    return _references_for(pub, _merge_map(pub, load_navigation(pub)).cluster(path))
