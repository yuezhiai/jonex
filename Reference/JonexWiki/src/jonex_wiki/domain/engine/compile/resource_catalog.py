"""Small typed resource projection; source articles remain the only full-text store.

Only observed document structure is projected here. Optional semantic roles
are built in versioned scenario outputs, never in the base publication.
"""
from __future__ import annotations
import hashlib
import json
import re
import sqlite3
from pathlib import Path

from jonex_wiki.domain.image_identity import source_image_caption
from jonex_wiki.domain.image_identity import plain

PATH = "query/resources.json"
SCHEMA = "wiki.resources.v2"


def identity(prefix, *parts):
    return prefix + "_" + hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]


def _exact_source_span(body, text):
    if not text:
        return None
    # The source article can repeat the same caption in a Markdown image's
    # alt text. Only a unique standalone occurrence is a prose citation.
    pattern = re.compile(r"(?m)^" + re.escape(text) + r"(?=[ \t]*$)")
    matches = pattern.finditer(body)
    first = next(matches, None)
    return first.span() if first and next(matches, None) is None else None


def _region(chunk, meta, raw):
    page = chunk.get("page_number") or meta.get("page_number")
    index = raw.get("page_idx")
    if not page and type(index) is int and index >= 0:
        page = index + 1
    return page, meta.get("bbox") or raw.get("bbox")


def build_resources(pub: Path, resolve_asset=None, *, media=None) -> dict:
    result = {"schema": SCHEMA, "objects": [], "relations": [], "evidence": [], "gaps": [], "auxiliary_files": []}
    assets = {(asset["document_id"], asset["content_generation"], asset["image_idx"]): asset
              for asset in (media or {}).get("assets", [])}
    registry_path=pub/'sources/registry.json'
    registered={row['source_id']:row for row in json.loads(registry_path.read_text()).get('sources',[])} if registry_path.is_file() else {}
    for file in sorted((pub / "sources/digests").glob("*.json")):
        digest = json.loads(file.read_text("utf-8"))
        doc = str(digest["document_id"])
        generation = int(digest["content_generation"])
        metadata = digest.get("source_metadata") or {}
        receipt = metadata.get("consumer_receipt") or {}
        original_sha = receipt.get("original_sha256") or digest.get("content_sha256")
        source_path = f"sources/articles/{file.stem}.md"
        article = pub / source_path
        if not article.is_file():
            continue
        body = article.read_text("utf-8")
        body_sha = hashlib.sha256(body.encode()).hexdigest()
        version = {"document_id": doc, "source_sha256": original_sha,
                   "content_generation": generation, "platform_content_generation": receipt.get("content_generation"),
                   "edition": metadata.get("edition"), "curriculum": metadata.get("curriculum")}
        source_id = identity("obj", doc, original_sha, "document")

        def add(kind, label, start=0, end=None, locator=None, parent=None, *, source_spans=None, **extra):
            end = min(len(body), end if end is not None else len(body))
            start = max(0, start)
            location = locator or {"kind": "article_span", "start_char": start, "end_char": end}
            oid = identity("obj", doc, original_sha, kind, location)
            evidence_ids = []
            for first, last in dict.fromkeys(source_spans if source_spans is not None else [(start, end)]):
                if not 0 <= first <= last <= len(body):
                    continue
                evidence_id = identity("ev", oid, source_path, first, last)
                evidence_ids.append(evidence_id)
                result["evidence"].append({"evidence_id": evidence_id, "object_id": oid,
                    "document_id": doc, "path": source_path, "start_char": first, "end_char": last,
                    "body_sha256": body_sha, "locator": location, "evidence_kind": extra.get("evidence_kind", "source_text")})
            obj = {"object_id": oid, "kind": kind, "label": label, **version,
                "locator": location, "evidence_ids": evidence_ids, "parent_id": parent,
                "review_status": "source", **extra}
            result["objects"].append(obj)
            if parent:
                result["relations"].append({"relation_id": identity("rel", parent, "contains", oid),
                    "source": parent, "type": "contains", "target": oid, "family": "structure",
                    "evidence_ids": evidence_ids, "review_status": "source"})
            return obj

        source = add("document", metadata.get("source_name") or doc,
            original={"path": receipt.get("original_path"), "sha256": original_sha},
            quality=receipt.get("quality") or {"gaps": ["legacy_input_receipt_unavailable"]})
        source_id = source["object_id"]
        if resolve_asset:
            native = resolve_asset(doc, generation, "pdf-text-layer.json")
            if native and native.is_file():
                layer = json.loads(native.read_text("utf-8"))
                if layer["original_sha256"] != original_sha:
                    raise ValueError("PDF_TEXT_LAYER_ORIGINAL_IDENTITY_MISMATCH")
                relative = f"sources/{doc}/pdf-text-layer.json"
                target = pub / relative;target.parent.mkdir(parents=True, exist_ok=True);target.write_bytes(native.read_bytes())
                result["auxiliary_files"].append(relative);source["native_text_path"] = relative
                for index, page in enumerate(layer["pages"]):
                    obj = add("page", f'PDF 原生文本 · 第 {page["page_number"]} 页', end=0,
                        locator={"kind": "pdf_native_text", "page_number": page["page_number"]}, parent=source_id,
                        evidence_kind="native_pdf_text")
                    evidence = result["evidence"][-1]
                    evidence.update(path=relative, json_page=index, start_char=0, end_char=len(page["text"]),
                                    body_sha256=page["text_sha256"])
                result["gaps"].extend({"document_id": doc, "reason": gap} for gap in layer["gaps"])
        chunks = metadata.get("chunks") or [{"chunk_id": "source", "metadata": metadata}]
        table_ids = digest.get("table_ids") or []
        if table_ids:
            database = pub / (registered.get(digest.get('source_id',doc),{}).get('tables') or f'sources/{doc}/tables.sqlite')
            titles = {}
            if database.is_file():
                with sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True) as connection:
                    titles = dict(connection.execute("SELECT table_id,title FROM logical_tables"))
            table_chunks = {}
            for chunk in chunks:
                table_id = (chunk.get("metadata") or {}).get("table_id")
                if table_id:
                    table_chunks.setdefault(table_id, []).append(chunk)
            for table_id in table_ids:
                spans, native_locators = [], []
                for chunk in table_chunks.get(table_id, []):
                    meta = chunk["metadata"]
                    raw = meta.get("raw_item") or {}
                    page, bbox = _region(chunk, meta, raw)
                    native = meta.get("native_locator") or raw.get("native_locator")
                    if not native and page and bbox:
                        native = {"kind": "page_region", "page_number": page, "bbox": bbox}
                    if native and native not in native_locators:
                        native_locators.append(native)
                    caption = plain(meta.get("caption") or raw.get("table_caption"))
                    footnotes = plain(meta.get("footnote") or raw.get("table_footnote"))
                    spans.extend(span for text in (caption, *footnotes.splitlines())
                                 if (span := _exact_source_span(body, text)))
                add("table", titles.get(table_id) or table_id,
                    locator={"kind": "logical_table", "table_id": table_id}, parent=source_id,
                    source_spans=spans, table_id=table_id,
                    native_locator=native_locators[0] if len(native_locators) == 1 else None)
        seen_media = set()
        for number, chunk in enumerate(chunks):
            meta = chunk.get("metadata") or {}
            raw = meta.get("raw_item") or {}
            kind = meta.get("block_type") or raw.get("type")
            if kind not in {"audio", "video", "image", "chart"}:
                continue
            start, end = meta.get("time_start"), meta.get("time_end")
            page, bbox = _region(chunk, meta, raw)
            position = meta.get("source_position", chunk.get("position"))
            is_image = kind in {"image", "chart"}
            asset = assets.get((doc, generation, position)) if is_image else None
            image_path = raw.get("img_path") or raw.get("image_path") or raw.get("chart_path")
            marker = (kind, start, end, json.dumps(raw.get("native_locator"), sort_keys=True), image_path)
            if is_image:
                marker += (page, json.dumps(bbox, sort_keys=True))
            if marker in seen_media:
                continue
            seen_media.add(marker)
            media_kind = "media_segment" if kind in {"audio", "video"} else "image"
            location = {"kind": "time_range", "start_seconds": start, "end_seconds": end} if media_kind == "media_segment" else {"kind": "image_region", "page": page, "bbox": bbox, "ordinal": number}
            if media_kind == "image":
                caption = (asset or {}).get("caption") or source_image_caption(raw)
                span = _exact_source_span(body, caption)
                if not span and not caption:
                    span = _exact_source_span(body, plain(raw.get("text") or raw.get("description") or raw.get("ocr_text")))
                spans = [span] if span else []
                if asset and asset.get("source_body_sha256") == body_sha:
                    spans.extend((ref["start_char"], ref["end_char"])
                                 for ref in asset.get("located_context", []))
                obj = add("image", caption or f"{kind} {number + 1}",
                    locator=location, parent=source_id, media_kind=kind, source_spans=spans,
                    evidence_kind=meta.get("evidence_kind", "source_image_caption"),
                    alignment="literal_text" if spans else "metadata_only",
                    asset_path=asset["path"] if asset else image_path)
                obj["chunk_id"] = chunk.get("chunk_id")
                continue
            snippet = raw.get("text") or raw.get("description") or raw.get("ocr_text") or ""
            at = body.find(snippet) if isinstance(snippet, str) and snippet else -1
            obj = add(media_kind, f"{kind} {start or 0}–{end if end is not None else '?'}",
                start=max(at, 0), end=at + len(snippet) if at >= 0 else 0,
                locator=location, parent=source_id, media_kind=kind,
                evidence_kind=meta.get("evidence_kind", "generated_description"),
                alignment="literal_text" if at >= 0 else "metadata_only", upstream_spans=meta.get("spans") or [],
                asset_path=raw.get("img_path"))
            obj["chunk_id"] = chunk.get("chunk_id")
        # Headings are document structure, independent of a scenario's roles.
        headings = list(re.finditer(r"(?m)^#{1,6}\s+([^\n]{1,200})", body))
        for number, heading in enumerate(headings):
            end = headings[number + 1].start() if number + 1 < len(headings) else len(body)
            add("section", heading.group(1).strip(), start=heading.start(), end=end, parent=source_id)
        from jonex_wiki.domain.engine.compile.media_catalog import raw_items
        seen_labels = {o["label"] for o in result["objects"] if o["document_id"] == doc and o["kind"] == "section"}
        for item in raw_items(metadata):
            label = str(item.get("text") or "").strip()
            if item.get("text_level") and 1 <= len(label) <= 200 and label not in seen_labels:
                at = body.find(label)
                if at >= 0 and body.find(label, at + 1) < 0:
                    add("section", label, start=at, end=at + len(label), parent=source_id)
                    seen_labels.add(label)
        for gap in (receipt.get("quality") or {}).get("gaps", []):
            result["gaps"].append({"document_id": doc, "reason": gap})
        inventory = metadata.get("native_inventory") or {}
        for gap in inventory.get("gaps", []):
            result["gaps"].append({"document_id": doc, "reason": "native_" + str(gap) + "_needs_review"})
        if resolve_asset:
            index = resolve_asset(doc, generation, "media-timeline.json")
            if index and index.is_file():
                timeline = json.loads(index.read_text("utf-8"))
                for frame in timeline.get("frames", []):
                    target = resolve_asset(doc, generation, frame["path"])
                    if not target or not target.is_file():
                        continue
                    data = target.read_bytes();digest_sha = hashlib.sha256(data).hexdigest()
                    asset_path = "media/assets/" + digest_sha + ".jpg"
                    destination = pub / asset_path;destination.parent.mkdir(parents=True, exist_ok=True)
                    if not destination.exists():destination.write_bytes(data)
                    add("video_frame", f'Frame at {frame["start_seconds"]:.3f}s', end=0,
                        locator={"kind": "time_range", "start_seconds": frame["start_seconds"], "end_seconds": frame["end_seconds"]},
                        parent=source_id, asset_path=asset_path, asset_sha256=digest_sha,
                        evidence_kind="derived_video_frame", repeated_occurrences=frame.get("occurrences", []))
                result["gaps"].extend({"document_id": doc, "reason": reason} for reason in timeline.get("gaps", []))
    target = pub / PATH;target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), "utf-8")
    return result
