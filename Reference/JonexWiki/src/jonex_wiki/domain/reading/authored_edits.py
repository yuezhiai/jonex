"""Versioned revisions to registered authored articles and their directory."""

from __future__ import annotations

import base64
import binascii
from collections import ChainMap
from collections.abc import Mapping
from difflib import SequenceMatcher
import hashlib
from io import BytesIO
import json
from pathlib import PurePosixPath
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from PIL import Image

from jonex_wiki.adapters.authored_facts import CORRECTIONS, verified_corrections
from jonex_wiki.domain.engine.compile import authored_conflicts
from jonex_wiki.domain.engine.compile.fact_changes import CellEdit, compile_changes, upgrade_edits, project_native, combined
from jonex_wiki.domain.engine.compile.effective_material import anchored_quote, propagate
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
    operations: list[CellEdit] = Field(default_factory=list, max_length=500)
    resolved_conflicts: list[str] = Field(default_factory=list, max_length=200)
    resolutions: dict[str, str] = Field(default_factory=dict, max_length=200)
    intent: str = Field(default="correct", pattern="^(correct|editorial|rule)$")


class AuthoredAsset(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=250)
    content_base64: str = Field(min_length=1, max_length=12 * 1024 * 1024)


class AuthoredPublication(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,79}$")
    base_bundle_sha: str = Field(pattern=SHA_PATTERN)
    articles: list[ArticleEdit] = Field(default_factory=list, max_length=100)
    actor_id: str = Field(default="", max_length=128)
    decisions: list[dict[str, Any]] = Field(default_factory=list, max_length=100)
    outline: dict[str, Any] | None = None
    base_outline: dict[str, Any] | None = None
    assets: list[AuthoredAsset] = Field(default_factory=list, max_length=50)


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def metadata(view):
    if EDITS not in view.list_entries(EDITS):
        return {"articles": {}, "assets": {}}
    published = json.loads(view.read_bytes(EDITS))
    key = published.get("private_sha256")
    if key is None:
        return published
    if not re.fullmatch(SHA_PATTERN, key):
        raise ValueError("INVALID_EDIT_STATE")
    data = (view._dir.parent.parent / "authored-private" / (key + ".json")).read_bytes()
    if hashlib.sha256(data).hexdigest() != key:
        raise ValueError("EDIT_STATE_CHECKSUM_MISMATCH")
    return json.loads(data)


def compiler_input(view):
    """Only internal incremental compilation can restore the pristine inputs."""
    if not getattr(view, "_dir", None) or EDITS not in view.list_entries(EDITS):
        return view
    key = metadata(view).get("compiler_input")
    if not key:
        if "fact-overlay.json" in view.list_entries("fact-overlay.json"):
            from jonex_wiki.adapters.fact_overlay import _base
            return compiler_input(_base(view))
        return view
    if not re.fullmatch(SHA_PATTERN, key):
        raise ValueError("INVALID_AUTOMATIC_INPUT")
    from jonex_wiki.adapters.bundle_view import DirectoryBundleView
    directory = view._dir.parent.parent / "authored-input" / key
    source = DirectoryBundleView(tenant_id=view.tenant_id, context_id=view.context_id, revision_dir=directory)
    if (source.manifest_hash, source.tenant_id, source.context_id) != (key, view.tenant_id, view.context_id):
        raise ValueError("AUTOMATIC_INPUT_IDENTITY_MISMATCH")
    return source


class _RegisteredArticles(Mapping):
    """Resolve membership through registered indexes, decode exact bytes on demand."""

    def __init__(self, labels, read, overflow, legacy):
        self.labels = labels
        self.overflow = overflow
        self.legacy = legacy
        self.read = read
        self.loaded = {}

    def __getitem__(self, path):
        from jonex_wiki.domain.reading.authored_articles import _title

        if path in self.overflow:
            self._resolve_limit()
        label = self.labels[path]
        if path not in self.loaded:
            try:
                body = self.read(path)
            except (OSError, ValueError, UnicodeError) as exc:
                raise KeyError(path) from exc
            self.loaded[path] = (_title(body, label), body)
        return self.loaded[path]

    def _resolve_limit(self):
        # Only unreadable earlier leaves can admit another leaf past the cap.
        # Preserve that historical rule if a caller actually requests it.
        self.loaded = self.legacy()
        self.labels = {p: title for p, (title, _) in self.loaded.items()}
        self.overflow = set()

    def __iter__(self):
        if self.overflow:
            self._resolve_limit()
        # Full-scan compatibility callers skip unreadable registered members.
        return (path for path in self.labels if path in self)

    def __len__(self):
        return sum(1 for _ in self)


def registered_articles(view):
    from jonex_wiki.domain.reading.authored_articles import (
        _MAX_ARTICLES, _walk_authored_contents, iter_authored_articles,
    )

    paths = set(view.list_entries("articles/authored/"))

    def read(path):
        return view.read_bytes(path).decode("utf-8")

    indexes = set()
    def read_index(path):
        indexes.add(path)
        return read(path)

    labels = {p: label for p, label, _ in _walk_authored_contents(paths, read_index, include_bodies=False)}
    overflow = set()
    if len(labels) + len(indexes) >= _MAX_ARTICLES:
        overflow = {p for p in paths - labels.keys() - indexes if p.endswith(".md") and not p.endswith("/index.md")}
    def legacy():
        return {p: (title, body) for p, title, body in iter_authored_articles(paths, read)}
    return _RegisteredArticles(labels, read, overflow, legacy)


def read_edit(view, path):
    from jonex_wiki.domain.reading.authored_articles import _MAX_ARTICLES, _title, _walk_authored_contents

    paths = set(view.list_entries("articles/authored/"))
    if path not in paths or not path.endswith(".md") or path.endswith("/index.md"):
        raise NotFoundError("这篇文章没有可编辑稿")

    def read(name):
        return view.read_bytes(name).decode("utf-8")

    for name, label, _ in _walk_authored_contents(paths, read, include_bodies=False):
        if name == path:
            try:
                body = read(path)
            except (OSError, ValueError, UnicodeError) as exc:
                raise NotFoundError("这篇文章没有可编辑稿") from exc
            title = _title(body, label)
            break
    else:
        if len(paths) < _MAX_ARTICLES:
            raise NotFoundError("这篇文章没有可编辑稿")
        try:
            title, body = registered_articles(view)[path]
        except KeyError as exc:
            raise NotFoundError("这篇文章没有可编辑稿") from exc
    state = metadata(view)["articles"].get(path, {})
    return {"path": path, "title": title, "body": body, "bundle_sha": view.manifest_hash,
            "conflicts": state.get("conflicts", []), "revision_id": state.get("id")}


def _patches(base, edited):
    if base == edited:
        return []
    # Long articles often contain hundreds of repeated blank lines. A unique
    # one-line replacement preserves the same alignment without asking the
    # general matcher to compare all of those repeated separators. Keep the
    # full matcher for edits involving repeated text or several positions.
    if isinstance(base, list) and len(base) == len(edited):
        first = next(i for i, (old, new) in enumerate(zip(base, edited)) if old != new)
        if (base[first + 1:] == edited[first + 1:] and base.count(base[first]) == 1
                and edited.count(edited[first]) == 1 and base[first] not in edited
                and edited[first] not in base):
            return [(first, first + 1, edited[first:first + 1])]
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
                # A numeric literal is indivisible: 10 -> 100 and 10 -> 20
                # must never synthesize 200.
                numbers = list(re.finditer(r"[-+]?\d+(?:[.,]\d+)*", original[0]))
                def same_number(a, b):
                    return any(a[0] <= m.end() and a[1] >= m.start()
                               and b[0] <= m.end() and b[1] >= m.start() for m in numbers)
                # A word, unit, negation and subject can all qualify one assertion.
                # Only a hard sentence boundary proves independent text edits.
                def independent(a, b):
                    earlier, later = sorted((a, b), key=lambda p: p[0])
                    gap = original[0][earlier[1]:later[0]]
                    return bool(re.search(r"[。！？]|[.!?]\s+", gap) or
                                (re.fullmatch(r"[\w.-]+\s+[-+\d.]+(?:,\s*[\w.-]+\s+[-+\d.]+)+\s*",original[0])
                                 and "," in gap and all(str(p[2]).strip("0123456789.-+")=="" for p in (a,b))))
                if all(a == b or (independent(a,b) and not _overlaps(a,b) and not same_number(a,b))
                       for a in left for b in right):
                    new = left + [part for part in right if part not in left]
                    merged.append((start, end, ["".join(_apply(original[0], new))]))
                    continue
            conflict = {"line": start + 1, "base": "".join(original),
                        "human": "".join(mine), "incoming": "".join(theirs)}
            conflict["id"] = hashlib.sha256(encoded(conflict)).hexdigest()
            conflicts.append(conflict)
        merged.append((start, end, mine))
    return "".join(_apply(base_lines, merged)), conflicts


def _change_ranges(before, after):
    """Align long revisions without letting repeated blank lines dominate.

    Re-parsing a document can move *every* link offset, leaving only the
    separators equal. Align on visible text but emit every byte difference,
    including link-only changes. These ranges never decide a merge.
    """
    # A short list of lines may contain book-length paragraphs. A shifted
    # citation followed by an insertion must not mark the whole paragraph as
    # an unrelated manual assertion. Keep the raw patch for reconstruction.
    from jonex_wiki.adapters.authored_facts import visible_text
    lo = 0
    end, stop = len(before), len(after)
    while lo < min(end, stop) and before[lo] == after[lo]:
        lo += 1
    while end > lo and stop > lo and before[end-1] == after[stop-1]:
        end -= 1
        stop -= 1
    left = [visible_text(line) for line in before[lo:end]]
    right = [visible_text(line) for line in after[lo:stop]]
    large = max(len(left), len(right)) >= 200
    for op, i, j, a, b in SequenceMatcher(None, left, right, autojunk=large).get_opcodes():
        if op != "equal":
            yield lo+i, lo+j, lo+a, lo+b
            continue
        for old, new in zip(range(lo+i, lo+j), range(lo+a, lo+b)):
            if before[old] != after[new]:
                yield old, old+1, new, new+1


def _with_changes(record, base, revised):
    before = base.splitlines(keepends=True)
    after = revised.splitlines(keepends=True)
    record["changes"] = [
        {"line": start + 1, "after_line": pos + 1,
         "before": "".join(before[start:end]), "after": "".join(after[pos:stop])}
        for start, end, pos, stop in _change_ranges(before, after)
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


def _remember_writer_input(records, path, before, after):
    """Keep a reversible delta only for auto drafts changed by propagation.

    Source effects are expressed in pristine source coordinates. A retained
    draft must go back to that input before the next projection. These deltas
    belong exclusively to the private edit ledger, never the public index.
    """
    if before == after:
        records.get("writer_derivations", {}).pop(path, None)
        return
    from jonex_wiki.domain.engine.compile.effective_material import _patch
    left, right = before.splitlines(keepends=True), after.splitlines(keepends=True)
    if len(left) == len(right):
        patches = []
        offset = 0
        for a, b in zip(left, right):
            if a != b:
                patches.append(_patch(b, a, offset))
            offset += len(b)
    else:
        patches = [_patch(after, before)]
    records.setdefault("writer_derivations", {})[path] = {
        "input": hashlib.sha256(before.encode()).hexdigest(),
        "output": hashlib.sha256(after.encode()).hexdigest(),
        "undo": patches,
    }


def _writer_input(records, path, text):
    proof = records.get("writer_derivations", {}).get(path)
    if proof is None:
        return text
    digest = hashlib.sha256(text.encode()).hexdigest()
    if digest == proof["input"]:
        return text
    if digest != proof["output"]:
        raise ValueError("WRITER_DERIVATION_CHANGED")
    pieces, cursor = [], 0
    for start, end, original in proof["undo"]:
        if not cursor <= start <= end <= len(text):
            raise ValueError("INVALID_WRITER_DERIVATION")
        pieces.extend((text[cursor:start], original))
        cursor = end
    pieces.append(text[cursor:])
    restored = "".join(pieces)
    if hashlib.sha256(restored.encode()).hexdigest() != proof["input"]:
        raise ValueError("WRITER_INPUT_MISMATCH")
    return restored


def _project_drafts(records, bodies):
    records.pop("writer_derivations", None)
    projected = propagate(bodies, records["pending"])
    for path, result in projected.items():
        _remember_writer_input(records, path, bodies[path], result.decode())
    return projected


class _ArticleBodies(Mapping):
    def __init__(self, paths, read):
        self.paths = paths
        self.read = read

    def __len__(self):
        return len(self.paths)

    def __iter__(self):
        return iter(self.paths)

    def __getitem__(self, path):
        if path not in self.paths:
            raise KeyError(path)
        return self.read(path)


def _propagation_paths(view, changes, locally_changed, articles):
    from jonex_wiki.adapters.editor_layer import propagation_paths

    matches = propagation_paths(view, changes)
    if matches is None:
        return articles
    return sorted(p for p in matches.union(locally_changed) if p in articles)


def _table_corrections(view, records, bodies, *, strict, locally_changed=None):
    from jonex_wiki.domain.reading.authored_tables import project_table_edits

    previous = records.pop("table_derived", {})
    source_bodies = _ArticleBodies(bodies, lambda p: _undo_derived(bodies[p], previous[p])
                                    if p in previous else bodies[p])
    manuscripts = {p: row for p, row in records["articles"].items() if row.get("intent") != "editorial"}
    def candidates(tables):
        if locally_changed is None:
            return bodies
        changes = [{"table_path": p} for p in tables]
        return _propagation_paths(view, changes, previous.keys() | locally_changed, bodies)

    projected, cells = project_table_edits(view, manuscripts, source_bodies, strict=strict, candidates=candidates)
    for path, result in projected.items():
        summary = {}
        _with_changes(summary, source_bodies[path], result)
        records.setdefault("table_derived", {})[path] = summary["changes"]
    written = dict(projected)
    for path in previous.keys() - projected.keys():
        if path in bodies:
            written[path] = source_bodies[path]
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
    # Only effective citations are reader-visible. Old text belongs exclusively
    # to the private three-way merge state.
    return encoded({"changes": [{**row, "original": "", "original_key": ""} for row in changes],
                    "native": [{k: v for k,v in cell.items() if k != "original"} for cell in cells]})


def prepare_edits(view, request, outline):
    """Compute change locations against one fixed publication."""
    from jonex_wiki.domain.source_visibility import bundle_document_ids

    articles = registered_articles(view)
    records = metadata(view)
    from jonex_wiki.domain.reading import semantic_review
    prior_review = semantic_review.attach(view, records)
    migrated = upgrade_edits(view, records)
    from jonex_wiki.domain.reading.authored_articles import authored_link_targets, _source_paths
    from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess
    owners = _source_paths(_BundleEvidenceAccess(view._dir)) if request.articles else {}
    records["schema"] = "wiki.authored_edits.v1"
    records["batch_id"] = request.batch_id
    records["previous_bundle_sha"] = view.manifest_hash
    records["request_sha256"] = hashlib.sha256(encoded(request.model_dump(mode="json"))).hexdigest()
    staged = {}
    decisions=[]
    if request.decisions:
        from jonex_wiki.domain.engine.compile.fact_decisions import decide
        if request.articles or request.outline is not None or request.base_bundle_sha!=view.manifest_hash:
            raise ConflictError("请单独核对当前发布版")
        seen=set()
        for command in request.decisions:
            if not isinstance(command.get("id"),str) or command["id"] in seen or not isinstance(command.get("action"),str):
                raise ValidationError("核对操作缺失或重复")
            seen.add(command["id"])
            if command["id"].startswith((authored_conflicts.PREFIX, semantic_review.PREFIX)):
                if len(request.decisions) != 1:
                    raise ValidationError("请逐项核对人工描述")
                bodies = ChainMap({}, _ArticleBodies(articles, lambda path: articles[path][1]))
                records["manual_preview"] = authored_conflicts.resolve(records, command, request.actor_id, bodies)
                for path, body in bodies.maps[0].items():
                    if body != articles[path][1]:
                        if len(body.encode()) > 4 * 1024 * 1024:
                            raise ValidationError("修订后的文章超过 4 MB")
                        staged[path] = body.encode()
                        records["articles"][path].update(
                            id=hashlib.sha256(encoded([request.batch_id, path])).hexdigest(),
                            actor_id=request.actor_id, intent="correct")
            else:
                decisions.extend(decide(records,command,actor=request.actor_id))
    # Pure conflict decisions do not contain an article edit. The resolver
    # identifies the exact affected articles, including legacy source repairs.
    paths = {item["source_path"] for item in records.get("manual_preview", ())} if request.decisions else set()
    for edit in request.articles:
        if edit.path not in articles or edit.path in paths:
            raise ValidationError(f"待发布文章不存在或重复：{edit.path}")
        paths.add(edit.path)
        current = articles[edit.path][1]
        revised, conflicts = merge_article(edit.base_body, edit.body, current)
        if conflicts:
            raise ConflictError(f"文章与当前发布版有重叠改动：{edit.path}。请检查最新正文后保存。")
        if len(revised.encode()) > 4 * 1024 * 1024 or not revised.strip():
            raise ValidationError(f"文章为空或超出 4 MB：{edit.path}")
        previous = records["articles"].get(edit.path) or {}
        pending = previous.get("conflicts", [])
        resolutions = set(edit.resolved_conflicts) | set(edit.resolutions)
        if resolutions != set(edit.resolutions) or any(
            action not in ("human", "source", "manual") or (action=="manual" and revised==current)
            for action in edit.resolutions.values()
        ):
            raise ConflictError("请明确选择每条冲突的处理方式，自行修改必须填写实际改动")
        for conflict in pending:
            action=edit.resolutions.get(conflict["id"])
            if not action:
                continue
            before=conflict["human"]
            after=conflict["incoming"]
            if ((action=="source" and (not before or current.count(before)!=1 or
                    before in revised and before not in after or after and after not in revised))
                    or (action=="human" and before and before not in revised)
                    or (action=="manual" and before and before in revised)):
                raise ConflictError("正文与所选处理方式不一致，请重新核对")
        if resolutions.difference(item["id"] for item in pending):
            raise ConflictError(f"待核对冲突已变化：{edit.path}")
        if revised == current and not resolutions:
            continue
        still_pending = [item for item in pending if item["id"] not in resolutions]
        if any(row["human"] and row["human"] in current and row["human"] not in revised for row in still_pending):
            raise ConflictError("未核对的段落也有修改，请先明确该段落的处理方式")
        auto_base = previous.get("automatic_body", current)
        edit_source_ids = sorted({owners[link][1] for link in authored_link_targets(edit.path,current)
                                  if link in owners}) or sorted(bundle_document_ids(view._dir))
        source_ids = (previous.get("source_document_ids", edit_source_ids)
                      if revised == current else edit_source_ids)
        record = {"intent":edit.intent, "id": hashlib.sha256(encoded([request.batch_id, edit.path])).hexdigest(),
                  "automatic_body": auto_base, "conflicts": still_pending, "actor_id": edit.actor_id,
                  "source_document_ids": source_ids,
                  "base_bundle_sha": edit.base_revision or request.base_bundle_sha}
        _with_changes(record, auto_base, revised)
        if revised == auto_base and not still_pending:
            records["articles"].pop(edit.path, None)
        else:
            records["articles"][edit.path] = record
        for row in pending:
            if row["id"] in resolutions:
                from jonex_wiki.domain.engine.compile.fact_decisions import record_action
                record_action(records,{"id":row["id"],"title":edit.path},edit.actor_id,edit.resolutions[row["id"]])
        if revised != current:
            staged[edit.path] = revised.encode()

    new_assets, asset_files = edited_assets(request.assets)
    all_assets = {**new_assets, **records["assets"]}
    # Decode each edited body once. Later derived projections can replace
    # those bytes, so cache against the particular staged byte object.
    decoded = {}

    def current_body(path):
        data = staged.get(path)
        if data is None:
            return articles[path][1]
        cached = decoded.get(path)
        if cached is None or cached[0] is not data:
            cached = decoded[path] = (data, data.decode())
        return cached[1]

    # Only new/edited text can introduce an asset in a publication with no
    # registered assets. Existing assets still require a complete usage check.
    asset_paths = articles if all_assets else tuple(staged)
    used_assets = {identifier for path in asset_paths for identifier in ASSET_REF.findall(current_body(path))}
    unknown_assets = used_assets - all_assets.keys()
    if unknown_assets:
        raise ValidationError("文章引用了不可用的图片，请重新选择附件")
    records["assets"] = {key: all_assets[key] for key in sorted(used_assets)}
    retain = {value["path"] for value in records["assets"].values()}
    removed = set(view.list_entries(ASSETS)) - retain
    staged.update({path: content for path, content in asset_files.items() if path in retain})
    changes = compile_changes(view, request, {p: current_body(p) for p in paths}, records, owners)
    table_updates, native = _table_corrections(
        view, records, _ArticleBodies(articles, current_body), strict=True, locally_changed=staged.keys())
    staged.update(table_updates)
    from jonex_wiki.domain.engine.compile.fact_comparison import review_changes
    edits=combined(migrated, changes, project_native(view, records, native))
    records["pending"] = combined(edits,decisions,review_changes(view,records,edits))
    propagated = {}
    if records["pending"]:
        relevant = _propagation_paths(view, records["pending"], staged, articles)
        propagated = propagate({p: current_body(p) for p in relevant}, records["pending"])
    for path, result in propagated.items():
        if path not in records["articles"] and path not in records.get("table_derived", {}):
            original = _writer_input(records, path, current_body(path))
            _remember_writer_input(records, path, original, result.decode())
    staged.update(propagated)
    if request.decisions:
        for key, row in list(records["articles"].items()):
            if key not in articles or row.get("orphaned"):
                continue
            if current_body(key)==row["automatic_body"] and not row.get("conflicts"):
                records["articles"].pop(key)
            else:
                _with_changes(row,row["automatic_body"],current_body(key))
    corrections = _review_corrections(records, current_body, articles, view)
    records.pop("new_review_rows", None)
    if corrections:
        previous_rows = (json.loads(view.read_bytes(CORRECTIONS))["changes"]
                         if CORRECTIONS in view.list_entries(CORRECTIONS) else ())
        known = {(row["path"], row["quote"]) for row in previous_rows}
        semantic_review.mark_increment(corrections, previous_rows, prior_review, records["pending"])
        if request.articles:
            records["new_review_rows"] = [row["id"] for row in corrections
                                          if (row["path"], row["quote"]) not in known][:256]
    staged[EDITS] = encoded(records)
    if corrections or native or CORRECTIONS in view.list_entries(CORRECTIONS):
        staged[CORRECTIONS] = _correction_payload(corrections, native)
    if request.articles and "compile_agent.json" in view.list_entries("compile_agent.json"):
        summary = json.loads(view.read_bytes("compile_agent.json"))
        if summary.get("article_navigation"):
            from jonex_wiki.domain.engine.compile.article_composition import INDEX_PATH, refresh_index
            current_index = view.read_bytes(INDEX_PATH)
            updated = _navigation_files(articles, current_body, staged, summary, view, current_index)
            if updated is not None:
                refresh_index(updated, summary, view)
                if updated[INDEX_PATH] != current_index:
                    staged[INDEX_PATH] = updated[INDEX_PATH]
    if outline is not None:
        staged[OUTLINE] = encoded({"schema": "wiki.authored_outline.v1", "outline": outline})

    return staged, removed


def _navigation_files(articles, current_body, staged, summary, view, current_index):
    """Re-render an index when its inputs changed, keeping legacy directories readable."""
    from html import unescape
    from jonex_wiki.domain.engine.compile.article_composition import (
        ArticleComposition, HEADING, INDEX_MARKER, WikiContentComposition, cited_fields, composed_index, routes,
    )

    comp = ArticleComposition.from_settings(WikiContentComposition.parse_obj(summary["article_navigation"]))
    changed = {p: current_body(p) for p in staged if p.startswith("articles/authored/") and p in articles}
    topics, sources = summary.get("article_subjects") or {}, summary.get("article_sources") or {}
    if not comp.plan and comp.directory in ("auto", "topic") and not articles.overflow:
        # These layouts use only the first heading. Prove the existing directory
        # can be reconstructed from its own labels before using that shortcut.
        files = {p: ("# " + unescape(title)).encode() for p, title in articles.labels.items()}
        if composed_index(files, comp, topics, sources, view=view) == current_index:
            files.update({p: text.encode() for p, text in changed.items()})
            return files

    def signature(path, body):
        headings = HEADING.findall(body)
        if not comp.plan:
            return headings
        fields = {}
        if "field" in (comp.directory, comp.plan.secondary):
            registered = set(view.list_entries("sources/articles/"))
            fields = cited_fields(path, body, comp, lambda p: view.read_text(p) if p in registered else None)
        groups = routes(path, body, comp, topics.get(path, ""), sources.get(path, ""), fields)
        return headings[:1], [(group["primary"], group["secondary"]) for group in groups]

    if INDEX_MARKER.encode() in current_index.split(b"\n", 4)[:4] and all(
            signature(p, text) == signature(p, articles[p][1]) for p, text in changed.items()):
        return None
    return {p: current_body(p).encode() for p in articles}


def _review_corrections(records, read, articles, view):
    rows = verified_corrections(records, read, articles, include_editorial=True)
    authored_conflicts.index_conflicts(records, rows, articles, view)
    from jonex_wiki.domain.reading.semantic_review import relink, defer_projected_reviews
    defer_projected_reviews(records)
    relink(records, rows, view)
    return [row for row in rows if row.get("disputes")
            or records["articles"][row["path"]].get("intent") != "editorial"]


def rebase_automatic(parent, files, candidate=None):
    """Carry forward human edits while accepting independent source changes."""
    from jonex_wiki.domain.engine.compile.fact_comparison import plan
    if parent is None or EDITS not in parent.list_entries(EDITS):
        if candidate is None:
            return {}
        records={"articles":{}, "assets":{}, "schema":"wiki.authored_edits.v1"}
        records["pending"]=plan(candidate,records)
        if not records.get("observation_index"):
            return {}
        if records["pending"]:
            files.update(_project_drafts(records, {p:b.decode() for p,b in files.items() if p.endswith(".md")}))
        return {EDITS:encoded(records)}
    from jonex_wiki.domain.reading.authored_articles import iter_authored_articles

    records = metadata(parent)
    from jonex_wiki.domain.reading.semantic_review import attach
    attach(parent, records)
    upgrade_edits(parent, records)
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
    if candidate is not None:
        records["pending"] = plan(candidate, records)
        # Project changes onto the *fresh* article, once. A manual paragraph
        # already carries effective offsets, including inserted characters.
        files.update(_project_drafts(records, {path: files[path].decode() for path in current}))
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
        if any(f.get("suspended") and f["path"]==path for f in records.get("facts",{}).values()):
            record["human_body"]=parent.read_bytes(path).decode()
            record["orphaned"]=True
            continue
        old = parent.read_bytes(path).decode()
        old = _undo_derived(old, records.get("table_derived", {}).get(path, []))
        upstream = files[path].decode()
        automatic_base = record.get("automatic_body", upstream)
        if not possibly_withdrawn:
            # Remove only decisions *already present* in the same cited evidence
            # before line-based merging. Otherwise a paragraph split can restore
            # a whole old paragraph and create a spurious second review.
            accepted = [f for f in records.get("facts",{}).values() if not f.get("suspended") and f["path"]==path
                        and anchored_quote(path,upstream,f,"value")]
            if accepted:
                projected = propagate({path:automatic_base},accepted)
                if path in projected:
                    automatic_base = projected[path].decode()
        body, conflicts = merge_article(automatic_base, old, upstream)
        prior_conflicts = record.get("conflicts", [])
        if withdrawn:
            # Withdrawal may restore the material that predated an earlier
            # incoming conflict. The same human correction still applies.
            if not possibly_withdrawn:
                conflicts = [conflict for conflict in conflicts if not any(
                    old_conflict["base"] == conflict["incoming"] and old_conflict["human"] == conflict["human"]
                    for old_conflict in prior_conflicts)]
            if possibly_withdrawn:
                prior_conflicts = []
        # Expire obsolete alternatives for the same passage. Never erase
        # an unrelated article's queue after a different source is withdrawn.
        prior_conflicts = [prior for prior in prior_conflicts
                           if not (prior["human"] and prior["human"] in upstream)
                           and not any(c["human"] == prior["human"] and c["line"] == prior["line"]
                                       for c in conflicts)]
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
        record["automatic_body"] = current[path][1]
        record.pop("human_body", None)
        if not possibly_withdrawn:
            # An automatic rendering of an already decided field is not a
            # competing human decision. Keep other independent conflicts.
            decided = [f for f in records.get("facts", {}).values() if f["path"] == path]
            conflicts = [c for c in conflicts if not decided or
                         propagate({path:c["base"]},decided).get(path) != c["human"].encode()]
        record["conflicts"] = list({item["id"]: item for item in (
            *prior_conflicts, *conflicts)}.values())
        record.pop("orphaned", None)
        _with_changes(record, record["automatic_body"], body)
        files[path] = body.encode()

    records.pop("derived", None)
    records.pop("table_derived", None)
    native = []
    if candidate is not None:
        updates, native = _table_corrections(
            candidate, records, {path: files[path].decode() for path in current}, strict=False)
        files.update(updates)
    corrections = _review_corrections(records, lambda path: files[path].decode(), current, candidate)
    # The new bundle can introduce counterevidence even for a previously
    # reviewed sentence. Its semantic result belongs to the previous source
    # set. Guard the first query, including the race before a worker starts.
    for row in corrections:
        if "source_ids" in row:
            row["review_pending"] = True

    # Preserve custom index structure and re-label links in place.
    # The existing authored index keeps article registration stable.
    for path in files:
        if path.rsplit("/", 1)[-1] == "index.md":
            files[path] = _retitle_index(path, files[path], files)
    records.pop("batch_id", None)
    records.pop("previous_bundle_sha", None)
    records.pop("request_sha256", None)
    records.pop("new_review_rows", None)
    if corrections and CORRECTIONS in parent.list_entries(CORRECTIONS):
        # A broad automatic rewrite may keep a conflict region consisting
        # mostly of previously generated text. Reserve the first comparisons
        # for the actual edits that survived a change of line numbers.
        prior = {(r["path"], r["quote"]) for r in json.loads(parent.read_bytes(CORRECTIONS))["changes"]}
        records["new_review_rows"] = [r["id"] for r in corrections if (r["path"], r["quote"]) in prior][:256]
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


def normalized_outline(raw, pages, *, automatic=None):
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
    if automatic:
        # Manual membership always wins. Only place genuinely new articles.
        pinned = set(assigned)

        def place(suggestion, siblings, depth):
            if depth > MAX_DEPTH:
                return
            matches = [n for n in siblings if n["title"] == suggestion["title"]]
            target = next((n for n in siblings if n["id"] == suggestion["id"]), None)
            if target is None and len(matches) == 1:
                target = matches[0]
            if target is None:
                if suggestion["id"] in seen_ids or len(seen_ids) >= MAX_TOTAL_NODES:
                    return
                target = {**suggestion, "order": len(siblings)+1, "entries": [], "children": []}
            present = {item["path"] for item in target["entries"]}
            for entry in suggestion.get("entries", []):
                path = entry["path"]
                if path in lookup and path not in pinned and path not in present:
                    target["entries"].append({**entry, "order": len(target["entries"])+1})
                    assigned.add(path)
                    present.add(path)
            for child in suggestion.get("children", []):
                place(child, target["children"], depth+1)
            if target not in siblings and (target["entries"] or target["children"]):
                siblings.append(target)
                seen_ids.add(target["id"])

        for suggestion in automatic.get("topics", []):
            place(suggestion, topics, 1)
    remaining = [page for page in pages if page["path"] not in assigned]
    if remaining:
        identifier = "authored-unassigned"
        while identifier in seen_ids:
            identifier += "-new"
        existing = next((node for node in topics if node["id"] == "authored-unassigned"
                         and node["kind"] == "unclassified"), None)
        if existing:
            existing["entries"].extend({"path": page["path"], "title": page["title"],
                                        "role": page.get("type", "article"), "category": page.get("category", ""),
                                        "note": "", "order": index}
                                       for index, page in enumerate(remaining, len(existing["entries"])+1))
            return {**raw, "topics": topics}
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
        upgrade_edits(publication, self._records)
        self.facts = self._records.get("facts", {})

    @property
    def manifest(self):
        # Most writing requests use only compile_agent.json and a handful
        # of authored members. Do not expand a public compatibility view.
        return self._publication.manifest

    def protect_regrouping(self, new_paths):
        """An ambiguous split/merge must never silently drop a published human edit."""
        protected = {path for path, row in self._records["articles"].items() if not row.get("orphaned")}
        if OUTLINE in self._publication.list_entries(OUTLINE):
            raw = json.loads(self._publication.read_bytes(OUTLINE))["outline"]
            def visit(nodes):
                for node in nodes:
                    protected.update(item["path"] for item in node.get("entries", [])
                                     if item["path"].startswith("articles/authored/"))
                    visit(node.get("children", []))
            visit(raw.get("topics", []))
        # Old outlines also remember withdrawn articles. They cannot block future regrouping.
        if protected.intersection(self._publication.list_entries("articles/authored/")) - set(new_paths):
            raise ConflictError("合篇或拆篇会使人工编辑的文章失去对应位置。请保留原文章组织方式或先调整人工内容。")

    def read_bytes(self, path):
        article = self._records["articles"].get(path)
        if article and "automatic_body" in article:
            return _writer_input(self._records, path, article["automatic_body"]).encode()
        raw = self._publication.read_bytes(path)
        duplicate = self._records.get("derived", {}).get(path, [])
        table = self._records.get("table_derived", {}).get(path, [])
        if not duplicate and not table and path not in self._records.get("writer_derivations", {}):
            return raw
        text = _undo_derived(_undo_derived(raw.decode(), table), duplicate)
        return _writer_input(self._records, path, text).encode()

    def read_text(self, path):
        return self.read_bytes(path).decode()
