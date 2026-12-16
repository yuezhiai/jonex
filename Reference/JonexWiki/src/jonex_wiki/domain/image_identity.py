"""Pure source-image anchors shared by consumption and publication."""

import hashlib
import json

IMAGE_SUFFIXES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
PERSISTED_SPAN_PROCESSOR = "jonex_anything.persisted_span"


def identity(kind, *parts):
    return (
        kind
        + "_"
        + hashlib.sha256(
            json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()
        ).hexdigest()[:32]
    )


def image_anchor(source_name, position, relative):
    return "#wiki-source-image/" + identity("anchor", source_name, position, relative)


def plain(value, limit=2048):
    if isinstance(value, list):
        value = "\n".join(v for v in value if isinstance(v, str))
    return value.strip()[:limit] if isinstance(value, str) else ""


def source_image_caption(item):
    """Read the parser caption or the original text of an Anything image span."""
    if item.get("evidence_kind") == "native_image_unread":
        return plain(item.get("source_caption"))
    caption = plain(item.get("source_caption") or item.get("image_caption") or item.get("img_caption")
                    or item.get("chart_caption") or item.get("caption"))
    if not caption and item.get("processor") == PERSISTED_SPAN_PROCESSOR:
        # The persisted image span's text holds the observed caption and footnote.
        return plain(item.get("text"))
    return caption
