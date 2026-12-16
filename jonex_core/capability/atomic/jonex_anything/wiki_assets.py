"""Bind Wiki images to the bytes observed by the same Anything parse task."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile

_ASSET_PATH = re.compile(r"images/[A-Za-z0-9_.-]+\.(?:jpg|jpeg|png|gif|webp|bmp)", re.IGNORECASE)
_IMAGE_TYPES = ("image", "chart")
_SPAN_FIELDS = (
    "content_index", "span_type", "page_idx", "bbox", "time_start", "time_end",
    "text", "caption", "footnote", "list_items", "text_level",
)
logger = logging.getLogger(__name__)


@dataclass
class _Submission:
    scope: tuple[str, str, str, int]
    task_id: str | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)


_submission: ContextVar[_Submission | None] = ContextVar("wiki_asset_submission", default=None)


@contextmanager
def wiki_parse_submission(tenant_id, kb_id, doc_id, generation, artifact_kind):
    if artifact_kind != "content_list" or type(generation) is not int or generation < 0:
        yield None
        return
    # Anything schedules its worker during submit_ingest. The task copies the
    # ContextVar binding and waits for submit_ingest to provide its persisted ID.
    submission = _Submission((tenant_id, kb_id, doc_id, generation))
    token = _submission.set(submission)
    try:
        yield submission
    finally:
        _submission.reset(token)
        submission.ready.set()


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()


def _sha(value):
    return hashlib.sha256(value).hexdigest()


def _span_fingerprint(spans):
    return _sha(_encoded([[getattr(span, key) for key in _SPAN_FIELDS] for span in spans]))


def _proof_path(scope, task_id):
    _, _, doc_id, _ = scope
    root = Path(os.getenv("KB_INPUT_DIR", "/app/inputs")).resolve() / "parsed"
    folder = root / doc_id
    if Path(doc_id).name != doc_id or folder.is_symlink() or folder.resolve().parent != root.resolve():
        raise ValueError("WIKI_INPUT_UNSAFE_DOCUMENT_ID")
    proofs = folder / ".wiki-image-proofs"
    if proofs.is_symlink():
        raise ValueError("WIKI_INPUT_IMAGE_PROOF_PATH_INVALID")
    return proofs / (_sha(_encoded([*scope, task_id])) + ".json")


def _write_proofs(scope, task_id, parsed):
    from jonex_anything.domain.span.extractor import extract_spans

    spans = extract_spans(parsed.content_list, media_kind=parsed.media_kind)
    assets = {}
    for span in spans:
        if span.span_type not in _IMAGE_TYPES:
            continue
        name = parsed.content_list[span.content_index].get("img_path")
        if not isinstance(name, str) or not _ASSET_PATH.fullmatch(name):
            continue
        raw = parsed.images.get(name)
        if raw:
            assets[str(span.content_index)] = {"path": name, "sha256": _sha(raw)}
    if not assets:
        return
    target = _proof_path(scope, task_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The projection tables are document-scoped. The fingerprint detects a
    # different task replacing those rows before this task's delivery is read.
    contents = _encoded({
        "scope": scope, "task_id": task_id, "spans_sha256": _span_fingerprint(spans), "assets": assets,
    })
    with tempfile.NamedTemporaryFile(dir=target.parent) as candidate:
        candidate.write(contents)
        candidate.flush()
        try:
            os.link(candidate.name, target)
        except FileExistsError:
            if target.read_bytes() != contents:
                raise ValueError("WIKI_INPUT_IMAGE_PROOF_CONFLICT")


async def capture_wiki_parse(path, *, preset, media_kind):
    from jonex_anything.service.orchestrator import _real_parse

    parsed = await _real_parse(path, preset=preset, media_kind=media_kind)
    submission = _submission.get()
    if submission is not None and parsed.media_kind == "document" and parsed.images:
        await submission.ready.wait()
        if submission.task_id is not None:
            try:
                await asyncio.to_thread(_write_proofs, submission.scope, submission.task_id, parsed)
            except (OSError, ValueError):
                logger.warning("wiki_parse_image_proof_unavailable", exc_info=True)
    return parsed


def load_wiki_image_proofs(tenant_id, kb_id, doc_id, task, spans):
    if task is None or task.status != "SUCCEEDED" or type(task.content_generation) is not int:
        return {}
    scope = (tenant_id, kb_id, doc_id, task.content_generation)
    try:
        proof = json.loads(_proof_path(scope, task.task_id).read_bytes())
    except FileNotFoundError:
        return {}
    if (proof.get("scope") != list(scope) or proof.get("task_id") != task.task_id
            or proof.get("spans_sha256") != _span_fingerprint(spans)):
        raise ValueError("WIKI_INPUT_IMAGE_PROOF_PROJECTION_MISMATCH")
    return proof["assets"]


def read_wiki_image(legacy_dir, proof):
    """Copy only bytes attested by the producer, even if the old path was overwritten."""
    name = proof["path"]
    if not isinstance(name, str) or not _ASSET_PATH.fullmatch(name):
        raise ValueError("WIKI_INPUT_IMAGE_PROOF_PATH_INVALID")
    source = (legacy_dir / name).resolve()
    if not source.is_relative_to(legacy_dir.resolve()):
        raise ValueError("WIKI_INPUT_IMAGE_PROOF_PATH_INVALID")
    try:
        raw = source.read_bytes()
    except FileNotFoundError as exc:
        raise ValueError("WIKI_INPUT_VERIFIED_IMAGE_MISSING") from exc
    if _sha(raw) != proof["sha256"]:
        raise ValueError("WIKI_INPUT_VERIFIED_IMAGE_CHANGED")
    return raw
