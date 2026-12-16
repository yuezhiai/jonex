"""Carry a registered illustration without interpreting its pixels."""

import hashlib
import json
import re
from urllib.parse import quote

from jonex_wiki.domain.engine.compile.resource_context import numbered_figure_caption


IMAGE_LINE = re.compile(r"(?m)^!\[(?P<caption>[^\]\n]+)\]\((?P<marker>#wiki-source-image/[a-z0-9_]+)\)[ \t]*$")
FIGURE_REFERENCE = re.compile(r"\b(?:fig(?:ure)?s?|charts?|plots?)\b|图(?:像|表|中|\s*[0-9])", re.I)
_SPLIT_STATEMENT = re.compile(r"\band\b|[;；。]|,\s+(?=[A-Za-z\u3400-\u9fff])", re.I)
_TABLE_LABEL = re.compile(r"^table\s*[0-9]+[.:]?\s*", re.I)
_ASSET_PATH = re.compile(r"media/assets/[0-9a-f]{64}\.(?:jpg|jpeg|png|webp)")
_MAX_PROOF_BYTES = 2 * 1024 * 1024


def caption_context(text, figure):
    """Leave every sentence except the separately recorded caption and marker."""
    return "\n".join(line for line in text.split("\n")
                     if line.strip() != figure["caption"] and figure["marker"] not in line)


def registered_illustration_markdown(figure, relative_root):
    label = figure["caption"].replace("[", "(").replace("]", ")")
    return f"![{label}]({relative_root}{quote(figure['path'])})"


def _read_registered(bundle, path, expected, verified):
    artifact = (bundle / path).resolve()
    if not artifact.is_relative_to(bundle) or not artifact.is_file() or artifact.stat().st_size > _MAX_PROOF_BYTES:
        return False
    if path not in verified:
        with artifact.open("rb") as stream:
            verified[path] = hashlib.file_digest(stream, "sha256").hexdigest()
    return verified[path] == expected


def _independent_totals(text, unit, changes):
    totals = [row for row in changes["rows"] if row["label"].casefold() in {"total", "合计", "总计"}]
    if len(totals) != 1:
        return False
    periods = [header.split()[0] for header in changes["period_headers"]]
    if not all(re.fullmatch(r"[0-9]{4}", period) for period in periods):
        return False
    amounts = [totals[0]["earlier"], totals[0]["later"]]
    for line in text.splitlines():
        clauses = _SPLIT_STATEMENT.split(line)
        if all(any(period in clause and unit in clause and re.search(
                   r"(?<![\d.,])" + re.escape(amount) + r"(?![\d.,])", clause)
                   for clause in clauses) for period, amount in zip(periods, amounts, strict=True)):
            return True
    return False


def caption_only_illustration(bundle, db, unit, source_id, revision, text, outside, table, entries, verified):
    """Admit a literal caption plus original asset when prose and table stand alone."""
    markers = list(IMAGE_LINE.finditer(outside))
    changes = table.get("comparisons")
    if len(markers) != 1 or not changes or not table.get("page"):
        return None
    image, = markers
    caption, marker = image.group("caption", "marker")
    label = numbered_figure_caption(caption)
    if not label or not label[1].isdecimal() or len(caption) > 200 or not _independent_totals(
            outside, changes["unit"], changes):
        return None
    heading = _TABLE_LABEL.sub("", table["title"]).split(" by ", 1)[0].strip()
    if len(heading.split()) < 2 or heading.casefold() not in caption.casefold():
        return None
    if f"({changes['unit']})" not in caption:
        return None
    plain = outside[:image.start()] + outside[image.end():]
    lines = plain.splitlines(keepends=True)
    if sum(line.strip() == caption for line in lines) != 1:
        return None
    plain = "".join(line for line in lines if line.strip() != caption)
    if FIGURE_REFERENCE.search(plain):
        return None

    rows = db.execute(
        "SELECT i.path,i.payload FROM objects u JOIN resource_links r ON r.unit=u.id "
        "JOIN objects i ON i.id=r.resource AND i.kind='image' "
        "WHERE u.kind='unit' AND u.path=? AND i.parent=? AND r.status='located' "
        "AND r.basis LIKE 'exact_source_image_marker%'",
        (unit, source_id),
    ).fetchall()
    if len(rows) != 1:
        return None
    path, raw = rows[0]
    asset = json.loads(raw)
    start = text.find(marker)
    if (not isinstance(path, str) or not _ASSET_PATH.fullmatch(path) or start < 0
            or text.count(marker) != 1 or asset.get("source_span") != [start, start + len(marker)]
            or asset.get("source_marker") != marker or asset.get("source_body_sha256") != revision
            or asset.get("caption") != caption or asset.get("pdf_page") != table["page"]
            or asset.get("ocr_text") or asset.get("description") or asset.get("located_context")
            or asset.get("source_locator", {}).get("kind") != "pdf_image"):
        return None
    digest = asset.get("sha256")
    if not digest or entries.get(path) != digest or not _read_registered(bundle, path, digest, verified):
        return None
    return {"caption": caption, "marker": marker, "path": path, "sha256": digest,
            "page": table["page"], "kind": "caption_only"}, plain
