"""Resolve source filenames and exact indexed frame times in a pinned publication."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote, urlencode

from jonex_wiki.kernel.errors import NotFoundError, ValidationError

IMAGE_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif",
}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".m4v", ".avi", ".mkv"}
_FILE_MENTION = re.compile(
    r"\.(?:png|jpe?g|webp|gif|mp4|mov|webm|m4v|avi|mkv)(?![\w.-])", re.I | re.ASCII
)
_QUOTED_NAME = re.compile(r"""[《“「"`]([^《》“”「」"`\n]{1,250})[》”」"`]""")
_OTHER_FILE = re.compile(r"\.(?:pdf|docx?|xlsx?|csv|pptx?|txt)(?![\w.-])", re.I | re.ASCII)
_SECONDS = r"\d{1,8}(?:\.\d{1,6})?"
_SECOND_GROUP = re.compile(
    rf"(?<![\d.:])({_SECONDS}(?:\s*[,，、和与/–—~-]\s*{_SECONDS})*)\s*(?:秒|seconds?\b|secs?\b|s\b)",
    re.I,
)
_CLOCK = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,2}):(\d{2}(?:\.\d{1,6})?)(?![\d:])")
MAX_TARGETS = 8
MAX_IMAGE_BYTES = 16 * 1024 * 1024


def _normal(value):
    return unicodedata.normalize("NFKC", value).casefold()


def _mentioned(question, name):
    return bool(re.search(r"(?<![a-z0-9_.-])" + re.escape(_normal(name))
                          + r"(?![a-z0-9_.-])", question))


def _times(question):
    found = []
    for match in _SECOND_GROUP.finditer(question):
        for part in re.finditer(_SECONDS, match[1]):
            found.append((match.start(1) + part.start(), Decimal(part[0])))
    for match in _CLOCK.finditer(question):
        hour, minute, second = int(match[1] or 0), int(match[2]), Decimal(match[3])
        if second < 60 and (match[1] is None or minute < 60):
            found.append((match.start(), hour * 3600 + minute * 60 + second))
    return tuple(dict.fromkeys(value for _, value in sorted(found)))


def _registered_catalog(view, path, key):
    if path not in view.list_entries(path):
        return []
    return json.loads(view.read_bytes(path)).get(key, [])


def _position(obj):
    try:
        value = Decimal(str(obj.get("locator", {}).get("start_seconds")))
        return value if value.is_finite() and value >= 0 else None
    except (InvalidOperation, TypeError):
        return None


def source_original_path(layout, tenant_id, kb_id, source):
    original = source.get("original") or {}
    expected = source.get("source_sha256")
    name = original.get("path")
    generation = source.get("content_generation")
    if (not isinstance(name, str) or not name or type(generation) is not int or generation < 1
            or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
            or original.get("sha256") != expected):
        raise NotFoundError("RESOURCE_ORIGINAL_UNAVAILABLE")
    root = layout.raw_dir(tenant_id, kb_id, source["document_id"], generation).resolve()
    path = (root / name).resolve()
    if (not root.is_relative_to(layout.kb_dir(tenant_id, kb_id).resolve())
            or not path.is_relative_to(root) or not path.is_file()):
        raise NotFoundError("RESOURCE_ORIGINAL_UNAVAILABLE")
    return path, expected


@dataclass(frozen=True)
class VisualTarget:
    filename: str
    kind: str
    document_id: str = ""
    resource_id: str = ""
    timestamp: Decimal | None = None
    record: dict | None = None
    error: str | None = None
    sampled: bool = False

    def location(self, kb_id, revision):
        if not self.resource_id:
            return None
        kb = quote(kb_id, safe="")
        rid = quote(self.resource_id, safe="")
        params = {"revision": revision}
        if self.kind == "image_asset":
            path = f"/api/v1/kbs/{kb}/images/{rid}"
            params.update(document_id=self.document_id, variant="original")
        else:
            path = f"/api/v1/kbs/{kb}/resources/media/{rid}"
        return path + "?" + urlencode(params)

    def metadata(self, kb_id, revision):
        return {
            "filename": self.filename, "resource_kind": self.kind,
            "document_id": self.document_id, "resource_id": self.resource_id,
            "requested_seconds": str(self.timestamp) if self.timestamp is not None else None,
            "reference_url": self.location(kb_id, revision),
            **({"sampled": True} if self.sampled else {}),
        }


def _frame_targets(filename, source, times, objects, question=""):
    doc = source["document_id"]
    by_time = {}
    for frame in objects:
        if frame.get("kind") == "video_frame" and frame.get("document_id") == doc:
            by_time.setdefault(_position(frame), []).append(frame)
    sampled = not times
    if sampled:
        # Only use frames registered to this document.
        times = sorted(t for t, matches in by_time.items() if t is not None and len(matches) == 1)
        edge_start = re.search(r"开头|片头|开场|\b(?:beginning|opening|start)\b", question, re.I)
        edge_end = re.search(r"结尾|片尾|最后|\b(?:ending|end|final)\b", question, re.I)
        if bool(edge_start) != bool(edge_end):
            # Consecutive observations preserve a short scene before a fade
            # or after a title card. Exact user timestamps never enter here.
            times = times[:MAX_TARGETS] if edge_start else times[-MAX_TARGETS:]
        if len(times) > MAX_TARGETS:
            # Sample the middle of each interval as well as near the ends.
            # The first and last indexed frames often contain only transitions.
            times = [times[int((i + 0.5) * len(times) / MAX_TARGETS)] for i in range(MAX_TARGETS)]
    for timestamp in times:
        matches = by_time.get(timestamp, [])
        if len(matches) == 1:
            yield VisualTarget(filename, "video_frame", doc, matches[0]["object_id"], timestamp, matches[0],
                               sampled=sampled)
        else:
            error = "ambiguous_frame_time" if matches else "exact_frame_not_indexed"
            yield VisualTarget(filename, "video_frame", doc, timestamp=timestamp, error=error)


def locate_named_visuals(view, question):
    """Match whole file identities. A sparse nearby keyframe cannot verify a requested instant."""
    original_question = question
    question = _normal(original_question)
    mentions = _FILE_MENTION.findall(question)
    if not mentions or _OTHER_FILE.search(question):
        return []
    objects = _registered_catalog(view, "query/resources.json", "objects")
    names = {}

    def add(name, item):
        names.setdefault(_normal(name), (name, []))[1].append(item)

    for item in objects:
        if item.get("kind") == "document":
            name = item.get("label")
            if isinstance(name, str) and _mentioned(question, name):
                add(name, item)
    # Older publications and embedded images can have an image catalog entry
    # without a standalone image document.
    if any(ext in IMAGE_TYPES for ext in mentions):
        catalog = _registered_catalog(view, "query/media_catalog.json", "assets")
        standalone = set(names)
        for item in catalog:
            label = item.get("label")
            source_path = item.get("source_relative_path")
            for name in {label, Path(source_path).name if isinstance(source_path, str) else None}:
                if (isinstance(name, str) and _normal(name) not in standalone
                        and Path(name).suffix.lower() in IMAGE_TYPES and _mentioned(question, name)):
                    add(name, item)
    targets = []
    times = _times(question)
    timed_sources = sum(Path(name).suffix.lower() in VIDEO_EXTENSIONS for name in names)
    # Speech questions still need time-aligned transcript retrieval. For an
    # unqualified single clip, only route visual questions to the frame reader.
    sample_clip = (not times and timed_sources == len(names) == 1 and not re.search(
        r"旁白|说(?:了|的|[，,])|台词|声音|对话|解说|字幕内容|转写|\b(?:say|says|said|speech|narrat\w*|audio|transcri\w*)\b",
        question,
    ))
    if len(times) > MAX_TARGETS:
        return [VisualTarget("", "video_frame", error="visual_target_limit")]
    for name, items in names.values():
        suffix = Path(name).suffix.lower()
        if suffix not in IMAGE_TYPES and not (suffix in VIDEO_EXTENSIONS and (times or sample_clip)):
            continue
        matches = {item.get("object_id") or item.get("asset_id"): item for item in items}
        if len(matches) != 1:
            targets.append(VisualTarget(name, "source", error="ambiguous_filename"))
            continue
        rid, record = next(iter(matches.items()))
        doc = record["document_id"]
        if suffix in IMAGE_TYPES:
            kind = "original_image" if record.get("kind") == "document" else "image_asset"
            targets.append(VisualTarget(name, kind, doc, rid, record=record))
        elif timed_sources == 1:
            targets.extend(_frame_targets(name, record, times, objects, question))
        else:
            targets.append(VisualTarget(name, "video_frame", doc, error="ambiguous_video_times"))
    for match in _QUOTED_NAME.finditer(original_question):
        name = Path(match[1].strip()).name
        suffix = Path(name).suffix.lower()
        if _normal(name) in names:
            continue
        if suffix in IMAGE_TYPES:
            targets.append(VisualTarget(name, "original_image", error="source_not_found"))
        elif suffix in VIDEO_EXTENSIONS:
            targets.extend(VisualTarget(name, "video_frame", timestamp=time, error="source_not_found")
                           for time in times)
    unique = {(t.resource_id or t.filename, t.timestamp, t.error): t for t in targets}
    return (list(unique.values()) if len(unique) <= MAX_TARGETS
            else [VisualTarget("", "source", error="visual_target_limit")])


def read_visual_target(view, layout, tenant_id, kb_id, target, max_bytes):
    """Read the registered original or frame and verify the bytes delivered."""
    obj = target.record
    if target.kind in ("original_image","video_frame"):
        from jonex_wiki.domain.source_visibility import ensure_original_visible
        ensure_original_visible(view,obj.get("document_id"))
    if target.kind == "original_image":
        path, digest = source_original_path(layout, tenant_id, kb_id, obj)
        mime = IMAGE_TYPES.get(path.suffix.lower())
    elif target.kind == "image_asset":
        from jonex_wiki.domain.reading.image_service import image_file

        path, info = image_file(view, obj, variant="original")
        digest, mime = info["sha256"], info["mime_type"]
    else:
        path = Path(view.verified_file_path(obj["asset_path"]))
        digest = obj["asset_sha256"]
        mime = IMAGE_TYPES.get(path.suffix.lower())
    if mime not in IMAGE_TYPES.values():
        raise ValidationError("VISUAL_MEDIA_TYPE_UNSUPPORTED")
    with path.open("rb") as stream:
        data = stream.read(max_bytes + 1)
    if not data or len(data) > max_bytes:
        raise ValidationError("VISUAL_INPUT_BUDGET")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValidationError("VISUAL_ASSET_HASH_MISMATCH")
    return data, mime, digest


def reopen_visual_reference(view, layout, tenant_id, kb_id, document_id, ref):
    """Reconstruct a citation URL from the registered object and delivered hash."""
    if ref.get("bundle_sha") != view.manifest_hash or ref.get("document_id") != document_id:
        raise ValidationError("VISUAL_REFERENCE_SCOPE_MISMATCH")
    kind, rid = ref.get("resource_kind"), ref.get("resource_id")
    if not isinstance(rid, str) or not rid:
        raise ValidationError("VISUAL_RESOURCE_ID_REQUIRED")
    timestamp = None
    if kind == "image_asset":
        from jonex_wiki.domain.reading.image_service import get_image

        obj = get_image(view, rid, document_id)
    elif kind in {"original_image", "video_frame"}:
        expected_kind = "document" if kind == "original_image" else "video_frame"
        objects = _registered_catalog(view, "query/resources.json", "objects")
        obj = next((o for o in objects if o.get("object_id") == rid
                    and o.get("document_id") == document_id and o.get("kind") == expected_kind), None)
        if obj is None:
            raise NotFoundError("VISUAL_RESOURCE_NOT_REGISTERED")
        if kind == "video_frame":
            timestamp = _position(obj)
            if timestamp is None or timestamp != Decimal(ref["requested_seconds"]):
                raise ValidationError("VISUAL_REFERENCE_TIME_MISMATCH")
    else:
        raise ValidationError("VISUAL_RESOURCE_KIND_INVALID")
    target = VisualTarget(ref["filename"], kind, document_id, rid, timestamp, obj)
    _, mime, digest = read_visual_target(view, layout, tenant_id, kb_id, target, MAX_IMAGE_BYTES)
    if digest != ref.get("delivered_sha256"):
        raise ValidationError("VISUAL_REFERENCE_HASH_MISMATCH")
    return {**target.metadata(kb_id, view.manifest_hash), "mime_type": mime, "sha256": digest}
