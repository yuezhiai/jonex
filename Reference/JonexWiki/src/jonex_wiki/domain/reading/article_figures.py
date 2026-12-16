"""Find original figures explicitly named beside a source citation."""

import json
import re
import unicodedata
from functools import lru_cache

from jonex_wiki.domain.engine.compile.image_catalog import raw_items
from jonex_wiki.domain.image_identity import source_image_caption
from jonex_wiki.domain.engine.json_artifacts import load_json_artifact
from jonex_wiki.domain.reading.article_links import MARKDOWN_LINK
from jonex_wiki.domain.reading.image_service import ASSET_ID


_FIGURE = re.compile(r"(?:[图圖]\s*|\b(?:figure|fig\.?)\s*)(\d+(?:\s*[-‐‑–—.]\s*\d+)*)", re.I)
_SOURCE_ARTICLE = re.compile(r"sources/articles/[^/]+\.md")
_DECORATION = re.compile(r"标志|水印|装饰图|背景图|吉祥物|logo|watermark|decorative", re.I)
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_NON_PARAGRAPH = re.compile(r"^(?:#{1,6}\s|[|<!>]|[-+*]\s|\d+[.)]\s| {4}|\t)")
_MAX_SOURCE_ASSETS = 2000


def _figure_number(match):
    return re.sub(r"\s+", "", match[1]).translate(str.maketrans("‐‑–—", "----"))


def _paragraph_figures(body, source_links):
    parts = re.split(r"(\r?\n[ \t]*\r?\n)", body)
    paragraphs = []
    article_documents = tuple(dict.fromkeys(source_links.values()))
    fence = ""
    for index in range(0, len(parts), 2):
        block = parts[index]
        fenced = bool(fence)
        for line in block.splitlines():
            if match := _FENCE.match(line):
                fenced = True
                marker, suffix = match.groups()
                if not fence:
                    fence = marker
                elif marker.startswith(fence) and not suffix.strip():
                    fence = ""
        if fenced or _NON_PARAGRAPH.match(block.lstrip('\r\n')) or '![' in block:
            continue
        prose = re.sub(r"(\x60+)[^\n]*?\1(?!\x60)", "", block)
        documents = tuple(dict.fromkeys(source_links[m[2]] for m in MARKDOWN_LINK.finditer(prose)
                                        if m[2] in source_links)) or article_documents
        text = MARKDOWN_LINK.sub(lambda match: match[1], prose)
        numbers = {_figure_number(m) for m in _FIGURE.finditer(unicodedata.normalize('NFKC', text))}
        if 1 <= len(documents) <= 2 and len(numbers) == 1:
            paragraphs.append((index, documents, numbers.pop()))
    return parts, paragraphs


def supplement_article_figures(view, db, body, source_links, images, limit):
    """Place uniquely numbered figures without modifying the published Bundle."""
    if not source_links or limit <= 0 or not _FIGURE.search(unicodedata.normalize('NFKC', body)):
        return body
    parts, paragraphs = _paragraph_figures(body, source_links)
    if not paragraphs:
        return body

    registered = set(view.list_entries('media/assets/'))
    wanted = {(document, number) for _, documents, number in paragraphs for document in documents}

    @lru_cache(maxsize=8)
    def original_items(source_path, document, generation):
        # Old indexes may have dropped the caption field while retaining the
        # observed caption in the sealed source span.
        if not _SOURCE_ARTICLE.fullmatch(source_path) or type(generation) is not int:
            return {}
        digest_path = source_path.replace('sources/articles/', 'sources/digests/', 1)[:-3] + '.json'
        if not view.list_entries(digest_path):
            return {}
        try:
            digest = load_json_artifact(view.read_bytes, digest_path)
        except (OSError, ValueError, TypeError):
            return {}
        if (not isinstance(digest, dict) or digest.get('document_id') != document
                or digest.get('content_generation') != generation):
            return {}
        return {item['position']: item for item in raw_items(digest.get('source_metadata') or {})
                if item.get('type') in {'image', 'chart'}}

    candidates = {}
    for document in sorted({document for document, _ in wanted}):
        rows = db.execute('SELECT payload FROM images WHERE document_id=? LIMIT ?',
                          (document, _MAX_SOURCE_ASSETS + 1)).fetchall()
        if len(rows) > _MAX_SOURCE_ASSETS:
            continue
        for (raw,) in rows:
            asset = json.loads(raw)
            caption = str(asset.get('caption') or '')
            if not caption:
                item = original_items(asset.get('source_path') or '', document,
                                      asset.get('content_generation')).get(asset.get('image_idx'), {})
                relative = item.get('img_path') or item.get('image_path') or item.get('chart_path')
                if relative and relative == asset.get('source_relative_path'):
                    caption = source_image_caption(item)
            for line in caption.splitlines():
                match = _FIGURE.match(unicodedata.normalize('NFKC', line.strip()))
                if not match:
                    continue
                key = document, _figure_number(match)
                if key in wanted:
                    candidates.setdefault(key, {})[asset.get('asset_id')] = (asset, line.strip())

    used = {asset.get('path') for asset in images}
    added = 0
    for index, documents, number in paragraphs:
        choices = [candidates.get((document, number), {}) for document in documents]
        if any(len(matches) != 1 for matches in choices):
            continue
        matches = [next(iter(choice.values())) for choice in choices]
        if len({asset.get('path') for asset, _ in matches}) != 1:
            continue
        asset, label = matches[0]
        page = (asset.get('source_locator') or {}).get('page_number')
        path = asset.get('path')
        if (not ASSET_ID.fullmatch(asset.get('asset_id') or '') or path not in registered or path in used
                or type(page) is not int or page < 1 or _DECORATION.search(label)):
            continue
        used.add(path)
        label = re.sub(r'([\\\[\]])', r'\\\1', label[:160])
        parts[index] += f"\n\n![{label}](#wiki-image/{asset['asset_id']})"
        images.append({**asset, 'caption': label, 'bundle_sha': view.manifest_hash, 'placement': 'inline',
                       'association_method': 'cited_source_figure', 'usage': 'illustration'})
        added += 1
        if added >= limit:
            break
    return ''.join(parts)
