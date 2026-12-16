"""Versioned revisions to registered authored articles and their directory."""

from __future__ import annotations

import base64
import binascii
from difflib import SequenceMatcher
import hashlib
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from PIL import Image

from jonex_wiki.adapters.authored_facts import CORRECTIONS, replace_duplicate_facts, verified_corrections
from jonex_wiki.kernel.errors import ConflictError, NotFoundError, ValidationError

EDITS = "indexes/authored_edits.json"
OUTLINE = "indexes/authored_outline.json"
ASSETS = "media/authored/"
ASSET_REF = re.compile(r"#wiki-authored-asset/([0-9a-f]{64})(?![0-9a-f])")
SHA_PATTERN = r"^[0-9a-f]{64}$"
_IMAGE_TYPES = {"PNG": ("png", "image/png"), "JPEG": ("jpg", "image/jpeg"),
                "WEBP": ("webp", "image/webp"), "GIF": ("gif", "image/gif")}


class ArticleEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(max_length=512)
    body: str = Field(max_length=4 * 1024 * 1024)
    base_body: str = Field(max_length=4 * 1024 * 1024)
    base_revision: str | None = Field(default=None, pattern=SHA_PATTERN)
    actor_id: str = Field(default="", max_length=128)
    title: str | None = Field(default=None, max_length=500)
    resolved_conflicts: list[str] = Field(default_factory=list, max_length=200)


class AuthoredAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=250)
    content_base64: str = Field(min_length=1, max_length=12 * 1024 * 1024)


class AuthoredPublication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    base_bundle_sha: str = Field(pattern=SHA_PATTERN)
    articles: list[ArticleEdit] = Field(default_factory=list, max_length=100)
    outline: dict[str, Any] | None = None
    base_outline: dict[str, Any] | None = None
    assets: list[AuthoredAsset] = Field(default_factory=list, max_length=50)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def metadata(view):
    if EDITS not in view.list_entries(EDITS):
        return {"articles": {}, "assets": {}}
    return json.loads(view.read_bytes(EDITS))


def registered_articles(view):
    from jonex_wiki.domain.reading.authored_articles import iter_authored_articles
    paths = view.list_entries("articles/authored/")
    return {path: (title, body) for path, title, body in iter_authored_articles(paths, view.read_text)}


def read_edit(view, path):
    articles = registered_articles(view)
    if path not in articles:
        raise NotFoundError("这篇文章没有可编辑稿")
    title, _ = articles[path]
    # Read the registered bytes directly. Path.read_text() in the reader may
    # normalize line endings, and the presentation view rewrites link targets.
    body = view.read_bytes(path).decode()
    state = metadata(view)["articles"].get(path, {})
    return {"path": path, "title": title, "body": body, "bundle_sha": view.manifest_hash,
            "conflicts": state.get("conflicts", []), "revision_id": state.get("id")}


def _patches(base, edited):
    return [(start, end, edited[new_start:new_end]) for op, start, end, new_start, new_end
            in SequenceMatcher(None, base, edited, autojunk=False).get_opcodes() if op != "equal"]


def _overlaps(first, second):
    a, b, _ = first
    c, d, _ = second
    if a == b == c == d:
        return True
    if a == b:
        return c < a < d
    if c == d:
        return a < c < b
    return a < d and c < b


def _apply(base, patches, offset=0):
    result = list(base)
    for start, end, replacement in sorted(patches, key=lambda patch: patch[:2], reverse=True):
        result[start - offset:end - offset] = replacement
    return result


def _illustrations_only(lines):
    content = [line.strip() for line in lines if line.strip()]
    return bool(content) and all(re.fullmatch(r"!\[[^]\n]*\]\([^)\n]+\)", line) for line in content)


def merge_article(base, human, upstream):
    """Three-way line merge. Keep the authored wording at ambiguous locations."""
    if upstream == base or upstream == human:
        return human, []
    if human == base:
        return upstream, []
    base_lines = base.splitlines(keepends=True)
    manual = _patches(base_lines, human.splitlines(keepends=True))
    automatic = _patches(base_lines, upstream.splitlines(keepends=True))
    pending = [("manual", row) for row in manual] + [("automatic", row) for row in automatic]
    merged = []
    conflicts = []
    while pending:
        component = [pending.pop(0)]
        while True:
            adjacent = [
                entry for entry in pending
                if any(entry[0] != other[0] and _overlaps(entry[1], other[1])
                       for other in component)
            ]
            if not adjacent:
                break
            component.extend(adjacent)
            pending = [entry for entry in pending if entry not in adjacent]
        if len(component) == 1:
            merged.append(component[0][1])
            continue
        start = min(entry[1][0] for entry in component)
        end = max(entry[1][1] for entry in component)
        original = base_lines[start:end]
        mine = _apply(original, [row for owner, row in component if owner == "manual"], start)
        theirs = _apply(original, [row for owner, row in component if owner == "automatic"], start)
        if mine != theirs:
            if start == end and (_illustrations_only(mine) or _illustrations_only(theirs)):
                merged.append((start, end, theirs + mine))
                continue
            # Distinct changes on the same line can still merge safely. Use
            # character offsets inside this short line only.
            if len(original) == len(mine) == len(theirs) == 1 and len(original[0]) <= 4000:
                left = _patches(original[0], mine[0])
                right = _patches(original[0], theirs[0])
                if all(not _overlaps(a, b) or a == b for a in left for b in right):
                    new = left + [part for part in right if part not in left]
                    merged.append((start, end, ["".join(_apply(original[0], new))]))
                    continue
            conflict = {"line": start + 1, "base": "".join(original),
                        "human": "".join(mine), "incoming": "".join(theirs)}
            conflict["id"] = hashlib.sha256(encoded(conflict)).hexdigest()
            conflicts.append(conflict)
        merged.append((start, end, mine))
    return "".join(_apply(base_lines, merged)), conflicts


def _with_changes(record, base, revised):
    before = base.splitlines(keepends=True)
    after = revised.splitlines(keepends=True)
    record["changes"] = [
        {"line": start + 1, "before": "".join(before[start:end]), "after": "".join(replacement)}
        for start, end, replacement in _patches(before, after)
    ]


def edited_assets(items):
    records = {}
    files = {}
    size = 0
    for item in items:
        try:
            data = base64.b64decode(item.content_base64, validate=True)
            size += len(data)
            if len(data) > 8 * 1024 * 1024 or size > 32 * 1024 * 1024:
                raise ValidationError("单张图片不得超过 8 MB，本批图片不得超过 32 MB")
            with Image.open(BytesIO(data)) as image:
                image_type = _IMAGE_TYPES.get(image.format)
                if image_type is None or image.width * image.height > 25_000_000:
                    raise ValidationError("图片格式或像素尺寸不受支持")
                image.verify()
        except (OSError, ValueError, SyntaxError, binascii.Error, Image.DecompressionBombError) as exc:
            raise ValidationError("无法识别图片或校验图片内容") from exc
        extension, mime_type = image_type
        asset_id = hashlib.sha256(data).hexdigest()
        path = ASSETS + asset_id + "." + extension
        records[asset_id] = {"path": path, "mime_type": mime_type, "filename": PurePosixPath(item.filename).name}
        files[path] = data
    return records, files


def _undo_derived(text, patches):
    """Undo only unchanged, locally identified automatic duplicate changes."""
    lines = text.splitlines(keepends=True)
    for patch in patches:
        index = patch["line"] - 1
        if index < len(lines) and lines[index] == patch["after"]:
            lines[index] = patch["before"]
    return "".join(lines)


def _rebuild_duplicates(records, known_paths, read, corrections):
    previous = records.get("derived", {})
    records["derived"] = {}
    for path in known_paths:
        prior = read(path)
        base = _undo_derived(prior, previous.get(path, []))
        result = replace_duplicate_facts(base, corrections)
        if base != result:
            summary = {}
            _with_changes(summary, base, result)
            records["derived"][path] = summary["changes"]
        if result != prior:
            yield path, result.encode()


def _table_corrections(view, records, bodies, *, strict):
    from jonex_wiki.domain.reading.authored_tables import project_table_edits

    previous = records.pop("table_derived", {})
    source_bodies = {path: _undo_derived(text, previous.get(path, [])) for path, text in bodies.items()}
    projected, cells = project_table_edits(view, records["articles"], source_bodies, strict=strict)
    for path, result in projected.items():
        summary = {}
        _with_changes(summary, source_bodies[path], result)
        records.setdefault("table_derived", {})[path] = summary["changes"]
    written = {path: projected.get(path, text) for path, text in source_bodies.items()}
    return {path: body.encode() for path, body in written.items() if body != bodies[path]}, cells


def _correction_payload(changes, cells):
    locations = {(row["path"], row["line"]) for row in changes}
    for cell in cells:
        citation = cell["citation"]
        path, line = citation["path"], citation["line"]
        if (path, line) in locations:
            continue
        locations.add((path, line))
        revision = citation["authored_revision_id"]
        changes.append({"id": hashlib.sha256(encoded([revision, path, line])).hexdigest(),
                        "revision_id": revision, "path": path, "line": line,
                        "quote": citation["quote"], "original": "", "original_key": "",
                        "current_key": ""})
    return encoded({"changes": changes, "native": cells})


def prepare_edits(view, request, outline, *, legacy_base=None):
    """Compute change locations against one fixed publication."""
    from jonex_wiki.domain.source_visibility import bundle_document_ids

    articles = registered_articles(view)
    records = metadata(view)
    edit_source_ids = sorted(bundle_document_ids(view._dir))
    records["schema"] = "wiki.authored_edits.v1"
    records["batch_id"] = request.batch_id
    records["previous_bundle_sha"] = view.manifest_hash
    records["request_sha256"] = hashlib.sha256(encoded(request.model_dump(mode="json"))).hexdigest()
    staged = {}
    paths = set()
    for edit in request.articles:
        if edit.path not in articles or edit.path in paths:
            raise ValidationError(f"待发布文章不存在或重复：{edit.path}")
        paths.add(edit.path)
        current = view.read_bytes(edit.path).decode()
        revised, conflicts = merge_article(edit.base_body, edit.body, current)
        if conflicts:
            raise ConflictError(f"文章与当前发布版有重叠改动：{edit.path}。请检查最新正文后保存。")
        if len(revised.encode()) > 4 * 1024 * 1024 or not revised.strip():
            raise ValidationError(f"文章为空或超出 4 MB：{edit.path}")
        previous = records["articles"].get(edit.path) or {}
        pending = previous.get("conflicts", [])
        resolutions = set(edit.resolved_conflicts)
        if resolutions.difference(item["id"] for item in pending):
            raise ConflictError(f"待核对冲突已变化：{edit.path}")
        if revised == current and not resolutions:
            continue
        still_pending = [item for item in pending if item["id"] not in resolutions]
        if still_pending:
            raise ConflictError(f"请先处理文章中的来源冲突：{edit.path}")
        auto_base = previous.get("automatic_body", current)
        source_ids = (previous.get("source_document_ids", edit_source_ids)
                      if revised == current else edit_source_ids)
        record = {"id": hashlib.sha256(encoded([request.batch_id, edit.path])).hexdigest(),
                  "automatic_body": auto_base, "conflicts": [], "actor_id": edit.actor_id,
                  "source_document_ids": source_ids,
                  "base_bundle_sha": edit.base_revision or request.base_bundle_sha}
        _with_changes(record, auto_base, revised)
        if revised == auto_base:
            records["articles"].pop(edit.path, None)
        else:
            records["articles"][edit.path] = record
        if revised != current:
            staged[edit.path] = revised.encode()

    new_assets, asset_files = edited_assets(request.assets)
    all_assets = {**new_assets, **records["assets"]}
    used_assets = {
        identifier for path in articles
        for identifier in ASSET_REF.findall(staged[path].decode() if path in staged else articles[path][1])
    }
    unknown_assets = used_assets - all_assets.keys()
    if unknown_assets:
        raise ValidationError("文章引用了不可用的图片，请重新选择附件")
    records["assets"] = {key: all_assets[key] for key in sorted(used_assets)}
    retain = {value["path"] for value in records["assets"].values()}
    removed = set(view.list_entries(ASSETS)) - retain
    staged.update({path: content for path, content in asset_files.items() if path in retain})
    def current_body(path):
        return staged[path].decode() if path in staged else articles[path][1]

    corrections = verified_corrections(records, current_body, articles)
    staged.update(_rebuild_duplicates(records, articles.keys() - paths, current_body, corrections))
    table_updates, native = _table_corrections(
        view, records, {path: current_body(path) for path in articles}, strict=True)
    staged.update(table_updates)
    staged[EDITS] = encoded(records)
    if corrections or native or CORRECTIONS in view.list_entries(CORRECTIONS):
        corrections = verified_corrections(records, current_body, articles)
        staged[CORRECTIONS] = _correction_payload(corrections, native)
    if outline is not None:
        staged[OUTLINE] = encoded({"schema": "wiki.authored_outline.v1", "outline": outline})
    elif OUTLINE not in view.list_entries(OUTLINE) and legacy_base is not None:
        staged[OUTLINE] = encoded({"schema": "wiki.authored_outline.v1", "outline": legacy_base})
    return staged, removed


def rebase_automatic(parent, files, candidate=None):
    """Carry forward human edits while accepting independent source changes."""
    if parent is None or EDITS not in parent.list_entries(EDITS):
        return {}
    from jonex_wiki.domain.reading.authored_articles import iter_authored_articles

    records = metadata(parent)
    previous = registered_articles(parent)
    withdrawn = set()
    previous_scopes = {}
    if candidate is not None:
        from jonex_wiki.domain.reading.authored_articles import authored_articles
        from jonex_wiki.domain.source_visibility import bundle_document_ids
        withdrawn = bundle_document_ids(parent._dir) - bundle_document_ids(candidate._dir)
        if withdrawn:
            previous_scopes = {article["path"]: set(article["document_ids"])
                               for article in authored_articles(parent._dir)}
    current = {path: (title, body) for path, title, body in iter_authored_articles(
        files, lambda path: files[path].decode())}
    for path, record in records["articles"].items():
        existing = previous.get(path)
        scope = set(record["source_document_ids"]) if "source_document_ids" in record else previous_scopes.get(path)
        possibly_withdrawn = bool(withdrawn and (scope is None or scope & withdrawn))
        if path not in current or existing is None:
            # The current source inventory no longer has a matching article.
            # Never carry potentially withdrawn text into its searchable files.
            record["orphaned"] = True
            if possibly_withdrawn:
                for field in ("automatic_body", "human_body", "changes", "conflicts"):
                    record.pop(field, None)
            elif existing is not None:
                record["human_body"] = parent.read_bytes(path).decode()
            continue
        old = parent.read_bytes(path).decode()
        old = _undo_derived(old, records.get("table_derived", {}).get(path, []))
        upstream = files[path].decode()
        automatic_base = record.get("automatic_body", upstream)
        body, conflicts = merge_article(automatic_base, old, upstream)
        prior_conflicts = record.get("conflicts", [])
        if withdrawn:
            # Withdrawal may restore the material that predated an earlier
            # incoming conflict. The same human correction still applies.
            if not possibly_withdrawn:
                conflicts = [conflict for conflict in conflicts if not any(
                    old_conflict["base"] == conflict["incoming"] and old_conflict["human"] == conflict["human"]
                    for old_conflict in prior_conflicts)]
            prior_conflicts = []
        if possibly_withdrawn and conflicts:
            # Where a withdrawal and human edit overlap, carry the fresh
            # source-backed passage. Old source words cannot enter a new head.
            for conflict in conflicts:
                if conflict["human"] and body.count(conflict["human"]) == 1:
                    body = body.replace(conflict["human"], conflict["incoming"], 1)
                else:
                    body = upstream
                conflict["base"] = ""
                conflict["human"] = ""
        record["automatic_body"] = upstream
        record.pop("human_body", None)
        record["conflicts"] = list({item["id"]: item for item in (
            *prior_conflicts, *conflicts)}.values())
        record.pop("orphaned", None)
        _with_changes(record, upstream, body)
        files[path] = body.encode()

    corrections = verified_corrections(records, lambda path: files[path].decode(), current)
    records.pop("derived", None)
    records.pop("table_derived", None)
    files.update(_rebuild_duplicates(records, current.keys() - records["articles"].keys(),
                                     lambda path: files[path].decode(), corrections))
    native = []
    if candidate is not None:
        updates, native = _table_corrections(
            candidate, records, {path: files[path].decode() for path in current}, strict=False)
        files.update(updates)
        corrections = verified_corrections(records, lambda path: files[path].decode(), current)

    # Preserve custom index structure and re-label links in place.
    # The existing authored index keeps article registration stable.
    for path in files:
        if path.rsplit("/", 1)[-1] == "index.md":
            files[path] = _retitle_index(path, files[path], files)
    records.pop("batch_id", None)
    records.pop("previous_bundle_sha", None)
    records.pop("request_sha256", None)
    staged = {EDITS: encoded(records)}
    if corrections or native:
        staged[CORRECTIONS] = _correction_payload(corrections, native)
    if OUTLINE in parent.list_entries(OUTLINE):
        staged[OUTLINE] = parent.read_bytes(OUTLINE)
    used_assets = {identifier for path in current for identifier in ASSET_REF.findall(files[path].decode())}
    records["assets"] = {identifier: asset for identifier, asset in records["assets"].items()
                         if identifier in used_assets}
    staged[EDITS] = encoded(records)
    for asset in records["assets"].values():
        staged[asset["path"]] = parent.read_bytes(asset["path"])
    return staged


def _retitle_index(path, content, files):
    from jonex_wiki.domain.reading.authored_articles import _LINK, _title, _target

    def replace(match):
        target = _target(path, match.group(2))
        if target not in files or target.rsplit("/", 1)[-1] == "index.md":
            return match.group()
        title = _title(files[target].decode(), match.group(1))
        title = title.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        return f"[{title}]({match.group(2)})"

    return _LINK.sub(replace, content.decode()).encode()


def normalized_outline(raw, pages):
    """Validate a user directory while keeping its order, IDs and cross-links."""
    from jonex_wiki.domain.outline.outline import MAX_DEPTH, MAX_TOTAL_NODES, _clip

    if not isinstance(raw.get("topics"), list):
        raise ValidationError("目录缺少栏目清单")
    lookup = {page["path"]: page for page in pages}
    seen_ids = set()
    assigned = set()
    count = 0

    def visit(nodes, depth):
        nonlocal count
        if depth > MAX_DEPTH and nodes:
            raise ValidationError("目录层级超出限制")
        result = []
        for topic in nodes:
            count += 1
            if count > MAX_TOTAL_NODES or not isinstance(topic, dict):
                raise ValidationError("目录格式或栏目数量超出限制")
            title = _clip(topic.get("title"), 120)
            if not title:
                raise ValidationError("栏目名称不能为空")
            identifier = str(topic.get("id") or f"manual-{count}")
            if identifier in seen_ids or len(identifier) > 160:
                raise ValidationError("栏目编号重复或无效")
            seen_ids.add(identifier)
            found = set()
            entries = []
            for item in topic.get("entries") or []:
                path = item.get("path") if isinstance(item, dict) else None
                page = lookup.get(path)
                if page is None or path in found:
                    continue
                entries.append({"path": path, "title": page["title"],
                                "role": page.get("type", "article"), "category": page.get("category", ""),
                                "note": _clip(item.get("note"), 300), "order": len(entries) + 1})
                found.add(path)
                assigned.add(path)
            children = topic.get("children") or []
            if not isinstance(children, list):
                raise ValidationError("无效的子栏目清单")
            result.append({"id": identifier, "title": title,
                           "kind": str(topic.get("kind") or ("topic" if depth == 1 else "section")),
                           "order": len(result) + 1, "description": _clip(topic.get("description"), 500),
                           "entries": entries, "children": visit(children, depth + 1)})
        return result

    topics = visit(raw["topics"], 1)
    remaining = [page for page in pages if page["path"] not in assigned]
    if remaining:
        identifier = "authored-unassigned"
        while identifier in seen_ids:
            identifier += "-new"
        topics.append({"id": identifier, "title": "其他条目", "kind": "unclassified",
                       "order": len(topics) + 1, "description": "", "children": [],
                       "entries": [{"path": page["path"], "title": page["title"],
                                    "role": page.get("type", "article"), "category": page.get("category", ""),
                                    "note": "", "order": index}
                                   for index, page in enumerate(remaining, 1)]})
    return {**raw, "topics": topics}


class AutomaticParent:
    """Expose the pre-edit text to the automatic writer's reuse checks."""

    def __init__(self, publication):
        self._publication = publication
        self._records = metadata(publication)
        self.manifest = publication.manifest

    def read_bytes(self, path):
        article = self._records["articles"].get(path)
        if article and "automatic_body" in article:
            return article["automatic_body"].encode()
        raw = self._publication.read_bytes(path)
        duplicate = self._records.get("derived", {}).get(path, [])
        table = self._records.get("table_derived", {}).get(path, [])
        return _undo_derived(_undo_derived(raw.decode(), table), duplicate).encode() if duplicate or table else raw

    def read_text(self, path):
        return self.read_bytes(path).decode()
