"""Validate the platform consumer contract before any document/database mutation."""
import hashlib
import json
from pathlib import Path
import shutil


def read_consumer_receipt(full: Path, *, tenant_id: str, kb_id: str, document_id: str,
                          input_sha256: str | None = None) -> dict | None:
    path = full.parent / "wiki-input.json"
    if not path.is_file():
        return None  # Existing standalone/legacy parser routes remain explicit legacy inputs.
    encoded = path.read_bytes()
    receipt = json.loads(encoded)
    if receipt.get("schema") != "jonex.wiki.input.v1":
        raise ValueError("WIKI_INPUT_SCHEMA_UNSUPPORTED")
    for key, expected in (("tenant_id", tenant_id), ("kb_id", kb_id), ("document_id", document_id)):
        if receipt.get(key) != expected:
            raise ValueError("WIKI_INPUT_SCOPE_MISMATCH")
    if full.name != receipt.get("input_path") or not receipt.get("quality", {}).get("publishable"):
        raise ValueError("WIKI_INPUT_NOT_PUBLISHABLE")
    expected = {receipt["original_path"]: receipt["original_sha256"],
                "content_list.json": receipt["parsed_sha256"], **receipt.get("assets", {})}
    if receipt.get("upstream_sha256"):
        expected["upstream.json"] = receipt["upstream_sha256"]
    for relative, digest in expected.items():
        target = (full.parent / relative).resolve()
        if not target.is_relative_to(full.parent.resolve()) or not target.is_file():
            raise ValueError("WIKI_INPUT_ASSET_MISSING")
        if relative == receipt["input_path"] and input_sha256 is not None:
            if target != full.resolve() or input_sha256 != digest:
                raise ValueError("WIKI_INPUT_CHANGED_DURING_READ")
            continue
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("WIKI_INPUT_HASH_MISMATCH")
    receipt["receipt_sha256"] = hashlib.sha256(encoded).hexdigest()
    return receipt


def copy_consumer_assets(source: Path, destination: Path, assets: dict[str, str]) -> None:
    """Copy only assets registered in the same receipt and verify copied bytes."""
    source, destination = source.resolve(), destination.resolve()
    for relative, digest in assets.items():
        original = (source / relative).resolve()
        target = (destination / relative).resolve()
        if not original.is_relative_to(source) or not target.is_relative_to(destination):
            raise ValueError("WIKI_INPUT_ASSET_PATH_CHANGED")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, target)
        with target.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError("WIKI_INPUT_ASSET_CHANGED_DURING_COPY")
