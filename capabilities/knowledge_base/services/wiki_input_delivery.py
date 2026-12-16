"""Versioned Wiki consumer bundles. The upstream parser and its files stay untouched."""
from __future__ import annotations

from errno import EXDEV
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Any

SCHEMA = "jonex.wiki.input.v1"
ADAPTER_VERSION = "3"
MEDIA_SUFFIXES = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".mp4", ".mov", ".mkv", ".webm"}
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def _detect_original_format(original: bytes | Path) -> str:
    """按内容而不是文件名判断原件的真实容器格式。

    上传方把 `.doc` 改成 `.docx` 时，文件名会骗过下游按后缀分支的引擎
    （jonex_wiki 的 `supplement_docx` 会拿 zipfile 去开 OLE2）。这里在读原件的
    同一趟里嗅探，让交付回执写真实后缀，下游不需要再猜。

    只用于决定原件的交付后缀，不改变解析产物；返回值是
    `ole2_doc` / `ooxml_docx` / `ooxml_xlsx` / `ooxml_pptx` / `zip_other` / `unknown`。
    """
    try:
        if isinstance(original, Path):
            with original.open("rb") as stream:
                head = stream.read(8)
        else:
            head = bytes(original[:8])
    except OSError:
        return "unknown"
    if head == _OLE2_MAGIC:
        return "ole2_doc"
    if not head.startswith(b"PK"):
        return "unknown"
    try:
        archive = (zipfile.ZipFile(original) if isinstance(original, Path)
                   else zipfile.ZipFile(io.BytesIO(original)))
        with archive:
            names = set(archive.namelist())
    except (OSError, zipfile.BadZipFile):
        return "unknown"
    if "word/document.xml" in names:
        return "ooxml_docx"
    if "xl/workbook.xml" in names:
        return "ooxml_xlsx"
    if "ppt/presentation.xml" in names:
        return "ooxml_pptx"
    return "zip_other"


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _segment(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def _media_items(snapshot: dict, suffix: str) -> list[dict]:
    kind = "video" if suffix in {".mp4", ".mov", ".mkv", ".webm"} else "audio"
    items = []
    for chunk in snapshot.get("chunks", []):
        content = chunk.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        anchor = dict(part.split("=", 1) for part in str(chunk.get("file_source") or "").split("|") if "=" in part)
        spans = chunk.get("spans") or []
        starts = [s["time_start"] for s in spans if s.get("time_start") is not None]
        ends = [s["time_end"] for s in spans if s.get("time_end") is not None]
        start = min(starts) if starts else anchor.get("tstart")
        end = max(ends) if ends else anchor.get("tend")
        generated = anchor.get("ctype") == "chapter" or content.startswith("【全局摘要】")
        # Upstream segments may mix ASR with model summaries. Keep that distinction;
        # a segment-level anchor does not certify every word as literal speech.
        items.append({"type": kind, "text": content,
            "time_start": float(start) if start is not None else None,
            "time_end": float(end) if end is not None else None,
            "evidence_kind": "generated_summary" if generated else "mixed_transcript_description",
            "chunk_index": chunk["chunk_index"], "spans": spans,
            "file_source": chunk.get("file_source"), "processor": "jonex_anything.delivery"})
    return items


def native_input_path(root, tenant_id, kb_id, document_id, generation, marker):
    """Resolve only the immutable input verified during this parse, scoped to the current version."""
    if not isinstance(marker, dict) or marker.get("generation") != generation:
        return None
    digest = marker.get("receipt")
    if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("WIKI_INPUT_INVALID_RECEIPT")
    folder = _input_folder(root, tenant_id, kb_id, document_id, generation) / digest
    encoded = (folder / "wiki-input.json").read_bytes()
    if sha(encoded) != digest:
        raise ValueError("WIKI_INPUT_RECEIPT_CHANGED")
    return (folder / json.loads(encoded)["input_path"]).relative_to(root).as_posix()


def _input_folder(root, tenant_id, kb_id, document_id, generation):
    return root / "parsed" / "wiki" / _segment(tenant_id) / _segment(kb_id) / _segment(document_id) / f"gen-{generation}"


def publish_input_bundle(*, root: Path, tenant_id: str, kb_id: str, document_id: str,
                         generation: int, file_name: str, original: bytes | Path,
                         snapshot: dict | None, raw: bytes | None,
                         legacy_dir: Path | None = None, asset_bytes: dict[str, bytes] | None = None,
                         source_context: dict | None = None, take_captured_original: bool = False,
                         use_original: bool = False) -> str:
    """Validate first, then atomically publish an immutable, scope-bound input directory.

    The returned path is the only ingest pointer. Legacy sources are explicit and never
    receive a fabricated parser generation. A new JXA task must have a matching generation.
    The staging service can transfer its private download within the inputs volume.
    """
    if not tenant_id or not kb_id or not document_id or generation < 0:
        raise ValueError("WIKI_INPUT_SCOPE_REQUIRED")
    suffix = Path(file_name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = ".bin"
    declared_suffix = suffix
    detected_format = _detect_original_format(original)
    # 只纠正 .doc/.docx 这一对：其余格式即使发现不符也保持原后缀，
    # 避免改变媒体/表格等已有多分支的走向。
    if detected_format == "ole2_doc" and suffix == ".docx":
        suffix = ".doc"
    elif detected_format == "ooxml_docx" and suffix == ".doc":
        suffix = ".docx"
    gaps = []
    if suffix != declared_suffix:
        gaps.append(f"declared_extension_mismatch:{declared_suffix}->{suffix}")
    context_gaps = (source_context or {}).get("quality_gaps") or []
    if not isinstance(context_gaps, list):
        raise ValueError("WIKI_INPUT_QUALITY_GAPS_INVALID")
    gaps.extend(v for v in context_gaps[:100]
                if isinstance(v, str) and len(v) <= 500)
    if snapshot is not None:
        delivery_gaps = snapshot.get("delivery_quality_gaps") or []
        if not isinstance(delivery_gaps, list):
            raise ValueError("WIKI_INPUT_QUALITY_GAPS_INVALID")
        gaps.extend(v for v in delivery_gaps[:100] if isinstance(v, str) and len(v) <= 500)
        doc = snapshot.get("doc") or {}
        if any(doc.get(k) != v for k, v in (("tenant_id", tenant_id), ("kb_id", kb_id), ("doc_id", document_id))):
            raise ValueError("WIKI_INPUT_SCOPE_MISMATCH")
        if str(doc.get("status", "")).upper() != "SUCCEEDED":
            raise ValueError("WIKI_INPUT_PARSE_NOT_READY")
        actual_gen = (snapshot.get("version") or {}).get("content_generation")
        if actual_gen is None:
            raise ValueError("WIKI_INPUT_LEGACY_TASK_REPARSE_REQUIRED")
        if actual_gen != generation:
            raise ValueError("WIKI_INPUT_GENERATION_MISMATCH")
        chunks = snapshot.get("chunks") or []
        if len(chunks) != (snapshot.get("counts") or {}).get("chunks", len(chunks)):
            raise ValueError("WIKI_INPUT_TRUNCATED_SNAPSHOT")
    if use_original and (snapshot is not None or raw is not None or declared_suffix != suffix):
        raise ValueError("WIKI_INPUT_CONFLICTING_DELIVERY")
    if use_original and suffix not in {".xlsx", ".xlsm"}:
        from .wiki_native_input import read_original
        items, asset_bytes, limitations = read_original(original, suffix)
        gaps.extend(limitations)
    elif suffix in MEDIA_SUFFIXES:
        if snapshot is None:
            raise ValueError("WIKI_INPUT_MEDIA_DELIVERY_REQUIRED")
        items = _media_items(snapshot, suffix)
        gaps.append("segment_timing_only; generated and mixed descriptions are not verbatim transcripts")
        if suffix in {".mp4", ".mov", ".mkv", ".webm"}:
            gaps.append("upstream_keyframes_not_guaranteed; visual supplementation may be required")
    else:
        try:
            if snapshot is not None and suffix not in {".xlsx", ".xlsm"}:
                if "content_items" not in snapshot:
                    raise ValueError("WIKI_INPUT_VERSIONED_ITEMS_REQUIRED")
                items = snapshot["content_items"]
            else:
                items = json.loads(raw) if raw is not None else []
        except (ValueError, UnicodeError) as exc:
            raise ValueError("WIKI_INPUT_INVALID_CONTENT_LIST") from exc
        if not isinstance(items, list):
            raise ValueError("WIKI_INPUT_CONTENT_LIST_NOT_ARRAY")
    native = suffix in {".xlsx", ".xlsm"}
    if native and use_original:
        if detected_format != "ooxml_xlsx":
            raise ValueError("WIKI_INPUT_INVALID_WORKBOOK")
        # Read the workbook directory and a real row without materializing the
        # large grids a second time. The Wiki engine reads the original cells.
        from openpyxl import load_workbook
        with (original.open("rb") if isinstance(original, Path) else io.BytesIO(original)) as stream:
            workbook = load_workbook(stream, read_only=True, keep_links=False)
            try:
                if not any(next(sheet.values, None) for sheet in workbook.worksheets):
                    raise ValueError("WIKI_INPUT_EMPTY_WORKBOOK")
            finally:
                workbook.close()
        gaps.append("native_workbook_without_rendered_preview")
    if not native and not items and not (use_original and suffix == ".docx"):
        raise ValueError("WIKI_INPUT_EMPTY_DELIVERY")
    parsed = _json(items)
    if take_captured_original and (not isinstance(original, Path) or original.is_symlink()
                                   or original.parent.parent != root
                                   or not original.parent.name.startswith(".wiki-original-")):
        raise ValueError("WIKI_INPUT_ORIGINAL_NOT_PRIVATE_CAPTURE")
    if take_captured_original:
        original_sha = None
    elif isinstance(original, Path):
        with original.open("rb") as stream:
            original_sha = hashlib.file_digest(stream, "sha256").hexdigest()
    else:
        original_sha = sha(original)
    kind = "jxa" if snapshot is not None else "legacy_shared_artifact"
    if use_original:
        kind = "native_workbook" if native else "native_" + suffix[1:]
    receipt = {"schema": SCHEMA, "adapter_version": ADAPTER_VERSION,
        "tenant_id": tenant_id, "kb_id": kb_id, "document_id": document_id,
        "content_generation": generation, "source_name": file_name,
        "declared_suffix": declared_suffix, "detected_format": detected_format,
        "original_path": "original" + suffix,
        "parsed_sha256": sha(parsed), "input_path": "original" + suffix if native else "content_list.json",
        "parser_delivery": {"kind": kind,
            "task": (snapshot or {}).get("task"), "version": (snapshot or {}).get("version")},
        "counts": {"items": len(items), "chunks": len((snapshot or {}).get("chunks") or [])},
        "source_context": {k: v for k, v in (source_context or {}).items() if k in {
            "edition", "publisher", "curriculum", "subject", "grade", "province", "year", "category", "score_type",
            "origin_uri", "parent_source_sha256", "processor_id"}
            and isinstance(v, (str, int, float, bool))},
        "quality": {"publishable": True, "missing_assets": [], "gaps": gaps}, "assets": {}}
    upload_seq = (source_context or {}).get("upload_seq")
    if type(upload_seq) is int:
        receipt["source_context"]["upload_seq"] = upload_seq
    parent = _input_folder(root, tenant_id, kb_id, document_id, generation)
    parent.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".prepare-", dir=parent))
    try:
        target = temp / ("original" + suffix)
        if isinstance(original, Path):
            if take_captured_original:
                try:
                    original.rename(target)
                except OSError as exc:
                    if exc.errno != EXDEV:
                        raise
                    shutil.copyfile(original, target)
            else:
                shutil.copyfile(original, target)
            with target.open("rb") as stream:
                captured_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            if original_sha is not None and original_sha != captured_sha:
                raise ValueError("WIKI_INPUT_ORIGINAL_CHANGED_DURING_COPY")
            original_sha = captured_sha
        else:
            target.write_bytes(original)
        receipt["original_sha256"] = original_sha
        (temp / "content_list.json").write_bytes(parsed)
        # Copy only assets referenced by this delivery, with traversal protection.
        refs = set()
        for item in items:
            for key in ("img_path", "image_path", "chart_path"):
                value = item.get(key)
                if isinstance(value, str) and value:
                    refs.add(value)
        for relative in sorted(refs):
            path = Path(relative)
            if path.is_absolute() or ".." in path.parts:
                receipt["quality"]["missing_assets"].append(relative)
                continue
            if relative in (asset_bytes or {}):
                target = temp / path;target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(asset_bytes[relative]);receipt["assets"][relative] = sha(asset_bytes[relative])
                continue
            source = (legacy_dir / path).resolve() if legacy_dir else None
            if source is None or not source.is_relative_to(legacy_dir.resolve()) or not source.is_file():
                receipt["quality"]["missing_assets"].append(relative)
                continue
            target = temp / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            receipt["assets"][relative] = sha(target.read_bytes())
        if receipt["quality"]["missing_assets"]:
            raise ValueError("WIKI_INPUT_MISSING_ASSETS: " + ", ".join(receipt["quality"]["missing_assets"][:5]))
        # Keep raw upstream payload for audit, including non-text AV metadata.
        if raw is not None:
            (temp / "upstream.json").write_bytes(raw)
            receipt["upstream_sha256"] = sha(raw)
        encoded = _json(receipt)
        (temp / "wiki-input.json").write_bytes(encoded)
        destination = parent / sha(encoded)
        if destination.exists():
            if (destination / "wiki-input.json").read_bytes() != encoded:
                raise ValueError("WIKI_INPUT_PUBLICATION_CONFLICT")
        else:
            try:
                os.rename(temp, destination)
            except OSError:
                if not destination.is_dir() or (destination / "wiki-input.json").read_bytes() != encoded:
                    raise
        return (destination / receipt["input_path"]).relative_to(root).as_posix()
    finally:
        if temp.exists():
            shutil.rmtree(temp)
