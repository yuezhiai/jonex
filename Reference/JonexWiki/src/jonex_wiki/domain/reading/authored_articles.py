"""Expose indexed Agent-written articles without changing immutable Bundles.

Only links reachable from the registered authored index become pages. Source
membership is derived from explicit links to registered source material; it is
not a claim that every sentence has been verified against that source.
"""
from __future__ import annotations

from collections import deque
from functools import lru_cache
import hashlib
import logging
import posixpath
import re
import unicodedata
from pathlib import Path
from jonex_wiki.domain.reading.article_links import (
    MARKDOWN_LINK as _LINK,
    authored_link_targets,
    resolve_link as _target,
)
from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess, _metadata
from jonex_wiki.domain.reading.article_source_location import locate_article_source

log = logging.getLogger(__name__)
_ROOT_INDEX = 'articles/authored/index.md'
_MAX_ARTICLES = 10000
_MAX_ARTICLE_BYTES = 4 * 1024 * 1024
_TABLE_INDEX = "articles/tables/index.md"


def check_authored_table_links(view, files):
    """Keep registered table links and flag links that name a different table."""
    registered = set(view.list_entries("full-tables/"))
    aliases = {}

    def label_key(label):
        return " ".join(unicodedata.normalize("NFKC", label).casefold().split())

    has_index = _TABLE_INDEX in view.list_entries(_TABLE_INDEX)
    if has_index:
        from jonex_wiki.adapters.fact_overlay import MARKER
        data = (view._storage_bytes(_TABLE_INDEX) if MARKER in view.list_entries(MARKER)
                else view.read_bytes(_TABLE_INDEX))
        for line in data.decode("utf-8").splitlines():
            sheet = re.search(r"；工作表：([^；]+)", line)
            for match in _LINK.finditer(line):
                target = _target(_TABLE_INDEX, match.group(2))
                if target in registered:
                    aliases.setdefault(label_key(match.group(1)), set()).add(target)
                    if sheet:
                        aliases.setdefault(label_key(sheet.group(1)), set()).add(target)

    checked = dict(files)
    issues = []
    for article, data in files.items():
        body = data.decode("utf-8", errors="replace")

        def check(match):
            label = match.group(1)
            target = _target(article, match.group(2))
            if not target or not target.startswith("full-tables/"):
                return match.group()
            named = aliases.get(label_key(label), set())
            if target in registered and (not named or target in named):
                return match.group()
            issues.append({"article": article, "label": label, "target": target})
            recovery = ""
            if has_index:
                index_link = posixpath.relpath(_TABLE_INDEX, posixpath.dirname(article))
                recovery = f"，见[完整表格目录]({index_link})"
            return f"{label}（表链接待核对{recovery}）"

        adjusted = _LINK.sub(check, body)
        if adjusted != body:
            checked[article] = adjusted.encode("utf-8")
    return checked, issues


def _title(body: str, fallback: str) -> str:
    match = re.search(r'^#\s+(.+?)\s*$', body, re.MULTILINE)
    return (match.group(1).strip() if match else fallback)[:500]


def _description(body: str) -> str:
    text = re.sub(r'^#\s+.*$', '', body, count=1, flags=re.MULTILINE)
    for paragraph in re.split(r'\n\s*\n', text):
        paragraph = paragraph.strip()
        if paragraph and not paragraph.startswith(('#', '|', '```', '- ', '* ')):
            return re.sub(r'\s+', ' ', paragraph)[:500]
    return ''


def _safe_read(access: _BundleEvidenceAccess, path: str) -> str:
    target = access.path(path)
    if target.stat().st_size > _MAX_ARTICLE_BYTES:
        raise ValueError('ARTICLE_TOO_LARGE')
    return target.read_text(encoding='utf-8')


def _source_paths(access: _BundleEvidenceAccess, *, wanted=None) -> dict[str, tuple[str, str]]:
    from jonex_wiki.domain.engine.compile.table_navigation import full_table_path
    owners = {}
    articles = wanted is None or any(name.startswith('sources/articles/') for name in wanted)
    tables = wanted is None or any(name.startswith('full-tables/') for name in wanted)
    if not articles and not tables:
        return {}
    for source_id, source in access.by_source.items():
        document_id = source.get('document_id')
        if not document_id:
            continue
        paths = [access.article(source_id)] if articles else []
        if tables:
            paths.extend(full_table_path(source_id, table_id) for table_id in source.get('table_ids') or [])
        for path in paths:
            if path and (wanted is None or path in wanted) and path in access.files:
                owners.setdefault(path, set()).add((source_id, str(document_id)))
    return {path: next(iter(values)) for path, values in owners.items() if len(values) == 1}


def _walk_authored_contents(files, read, *, include_bodies):
    """Walk the registered index hierarchy in its published order."""
    if _ROOT_INDEX not in files:
        return
    indexes = deque([_ROOT_INDEX])
    seen = set()
    while indexes and len(seen) < _MAX_ARTICLES:
        index = indexes.popleft()
        if index in seen:
            continue
        seen.add(index)
        for match in _LINK.finditer(read(index)):
            if len(seen) >= _MAX_ARTICLES:
                break
            target = _target(index, match.group(2))
            if not target or not target.startswith('articles/authored/') or not target.endswith('.md'):
                continue
            if target not in files or target in seen:
                continue
            if Path(target).name == 'index.md':
                indexes.append(target)
                continue
            fallback = match.group(1).strip() or Path(target).stem
            if not include_bodies:
                seen.add(target)
                yield target, fallback, None
                continue
            try:
                article = read(target)
            except (OSError, ValueError, UnicodeError):
                log.warning('Skipping invalid registered authored article %s', target)
                continue
            seen.add(target)
            yield target, _title(article, fallback), article


def iter_authored_articles(files, read):
    yield from _walk_authored_contents(files, read, include_bodies=True)


def _linked_source_owners(access: _BundleEvidenceAccess, path: str | None) -> set[tuple[str, str]]:
    """Resolve an explicit link to a registered source-bearing Wiki page.

    An article-to-article navigation link is deliberately not followed: it
    does not establish that the first article used the second one's sources.
    """
    prefixes = ('wiki/source-evidence/', 'wiki/source-articles/', 'wiki/sources/', 'wiki/tables/')
    if not path or not path.startswith(prefixes) or path not in access.files or not path.endswith('.md'):
        return set()
    try:
        metadata = _metadata(access.read_text(path, max_bytes=_MAX_ARTICLE_BYTES, structural=True))
        if metadata.get('kind') != 'page' or metadata.get('path') != path.removeprefix('wiki/'):
            return set()
        scope = metadata.get('scope') if isinstance(metadata.get('scope'), dict) else {}
        declared = metadata.get('source_ids')
        scoped = scope.get('source_ids')
        if not isinstance(declared, list) or not declared or (scoped is not None and
                (not isinstance(scoped, list) or set(scoped) != set(declared))):
            return set()
        result = set()
        for source_id in declared:
            source = access.by_source.get(source_id)
            if not isinstance(source, dict) or not source.get('document_id'):
                return set()
            result.add((source_id, str(source['document_id'])))
        return result
    except (OSError, ValueError, TypeError, UnicodeError):
        return set()


def _article_metadata(access, target, title, article, owners, linked_owners, *, targets=None):
    """Both the listing and single-page reader use the published body's evidence."""
    if targets is None:
        targets = list(dict.fromkeys(authored_link_targets(target, article)))[:512]
    linked = set()
    for path in targets:
        if direct := owners.get(path):
            linked.add(direct)
        if path not in linked_owners:
            linked_owners[path] = _linked_source_owners(access, path)
        linked.update(linked_owners[path])
    return {
        'path': target, 'title': title, 'type': 'article',
        'description': _description(article),
        'source_ids': sorted({source for source, _ in linked}),
        'document_ids': sorted({document for _, document in linked}),
        '_link_candidates': targets,
    }


def _table_entries(access):
    """Inspect only registered table pages, retaining all ambiguous matches."""
    from jonex_wiki.domain.engine.json_artifacts import load_json_artifact

    def read(path):
        return access.path(path, structural=True).read_bytes()

    navigation = load_json_artifact(read, 'query/navigation.json', lazy_fields={
        'source_scopes', 'page_source_ids', 'fact_mentions', 'page_links',
        'page_index', 'claim_ids', 'page_number_map', 'page_graph', 'evidence_fallback',
    })
    pages = navigation.get('page_index') or {}
    for name in pages:
        if name.startswith('tables/'):
            yield name, pages[name]


@lru_cache(maxsize=4)
def _catalog(root: str, stamp: tuple[int, int]) -> tuple[dict, ...]:
    del stamp
    try:
        access = _BundleEvidenceAccess(Path(root))
        if _ROOT_INDEX not in access.files:
            return ()
        from .article_reader_metadata import ReaderSourceOutline

        owners = _source_paths(access)
        reader = ReaderSourceOutline(access)
        articles = {}
        linked_owners = {}
        for target, title, article in iter_authored_articles(access.files, lambda path: _safe_read(access, path)):
            item = _article_metadata(access, target, title, article, owners, linked_owners)
            item['reading'] = reader.article(target, title, article, set(item['source_ids']), owners)
            articles[target] = item
        # Article-to-article links are navigation, not evidence inheritance.
        for path, article in articles.items():
            article['links'] = [{'target_id': target, 'kind': 'navigation'}
                                for target in article.pop('_link_candidates')
                                if target in articles and target != path]
        return tuple(articles[path] for path in sorted(articles))
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        log.warning('Cannot read the registered authored article index', exc_info=True)
        return ()


def authored_articles(pub: Path) -> list[dict]:
    manifest = pub / 'indexes/manifest.json'
    try:
        stat = manifest.stat()
    except OSError:
        return []
    return [dict(item) for item in _catalog(str(pub.resolve()), (stat.st_mtime_ns, stat.st_size))]


def read_authored(pub: Path, page_id: str, *, body_override: str | None = None) -> dict | None:
    # Resolve the registered index hierarchy first. Directory membership is
    # necessary even for previews and is never inferred from a file name.
    if not page_id.startswith("articles/authored/") or not (pub / "indexes/manifest.json").is_file():
        return None
    access = _BundleEvidenceAccess(pub)
    indexes = set()

    def read_index(name):
        indexes.add(name)
        return _safe_read(access, name)

    labels = {path: label for path, label, _ in _walk_authored_contents(
        access.files, read_index, include_bodies=False)}
    if page_id not in labels:
        if len(labels) + len(indexes) < _MAX_ARTICLES:
            return None
        # At the traversal limit, invalid siblings can change which pages
        # fit. Preserve the original admission order for this rare case.
        labels = {path: title for path, title, _ in iter_authored_articles(
            access.files, lambda name: _safe_read(access, name))}
        if page_id not in labels:
            return None
    published = _safe_read(access, page_id)
    wanted = dict.fromkeys(authored_link_targets(page_id, published))
    targets = list(wanted)[:512]
    if body_override is not None:
        wanted.update(dict.fromkeys(authored_link_targets(page_id, body_override)))
    owners = _source_paths(access, wanted=wanted)
    linked_owners = {}
    item = _article_metadata(access, page_id, _title(published, labels[page_id]), published,
                             owners, linked_owners, targets=targets)
    item['links'] = [{'target_id': target, 'kind': 'navigation'} for target in targets
                     if target in labels and target != page_id]
    body = published if body_override is None else body_override
    title = item['title'] if body_override is None else _title(body, item['title'])
    description = item['description'] if body_override is None else _description(body)
    # Convert only registered source-article links to platform document links.
    # The document viewer still performs the platform's authorization check.
    from urllib.parse import quote
    source_documents = {path: (sid, doc) for path, (sid, doc) in owners.items()
                        if path.startswith('sources/articles/') and doc in item['document_ids']}
    # Existing table pages provide the bounded human-readable table projection.
    # Only map a registered full-table file when its source and table identity
    # uniquely agree with a page in this same publication.
    table_pages = {}
    if 'query/navigation.json' in access.files and any(name.startswith('full-tables/') for name in owners):
        from jonex_wiki.domain.engine.compile.table_navigation import full_table_path
        table_sources = {}
        for source_id, source in access.by_source.items():
            for table_id in source.get('table_ids') or []:
                table_sources.setdefault(table_id, []).append((source_id, source.get('document_id')))
        for page, entry in _table_entries(access):
            # A raw table may have many chunk pages with the same object_id.
            # They are not competing human-readable table destinations.
            if not isinstance(entry, dict):
                continue
            scope = entry.get('scope') if isinstance(entry.get('scope'), dict) else {}
            table_id = entry.get('object_id') or scope.get('table_id')
            for source_id, document_id in table_sources.get(table_id, []):
                if scope.get('source_id') and scope['source_id'] not in {source_id, document_id}:
                    continue
                if scope.get('source_ids') and source_id not in scope['source_ids']:
                    continue
                table = full_table_path(source_id, table_id)
                if table in owners:
                    table_pages.setdefault(table, []).append(page)

    article_tables = {}
    source_link_documents = {}
    source_links = {}
    source_items = {}

    def source_link(match):
        target = _target(page_id, match.group(2))
        pages = table_pages.get(target) or []
        if target in owners and target.startswith("full-tables/"):
            page = pages[0] if len(pages) == 1 else target
            article_tables.setdefault(page, {"page": page, "label": match.group(1), "document_id": owners[target][1]})
            if len(pages) != 1:
                return match.group(1)
            return f"[{match.group(1)}](#wiki/{quote(page, safe='')})"
        direct = source_documents.get(target)
        if not direct and target not in linked_owners:
            linked_owners[target] = _linked_source_owners(access, target)
        linked = {direct} if direct else linked_owners[target]
        if len(linked) != 1:
            return match.group(0)
        sid, document = next(iter(linked))
        if document not in item['document_ids']:
            return match.group(0)
        try:
            location = locate_article_source(access, sid, target, match.group(2), match.group(1), source_items)
        except (OSError, ValueError, TypeError, AttributeError):
            location = {}
        if not location and target.startswith('wiki/source-evidence/'):
            href = '#wiki/' + quote(target.removeprefix('wiki/'), safe='')
            source_link_documents[href] = document
            source_links[href] = {'document_id': document, 'label': match.group(1)}
            return f"[{match.group(1)}]({href})"
        href = '#wiki-source/' + quote(document, safe='')
        if location:
            href += '#ref=' + hashlib.sha256(match.group(0).encode()).hexdigest()[:16]
            source_links[href] = {'document_id': document, 'label': match.group(1), **location}
        source_link_documents[href] = document
        return f"[{match.group(1)}]({href})"

    body = _LINK.sub(source_link, body)
    return {
        'path': page_id, 'type': 'article',
        'index': {'title': title, 'description': description},
        'page': {'version': 0, 'related_pages': [], 'links': item['links'], 'source_ids': item['source_ids']},
        'body': body, 'content': body,
        'article_tables': list(article_tables.values()),
        'source_link_documents': source_link_documents,
        'source_links': source_links,
        'references': [{'document_id': doc, 'excerpts': [], 'claim_count': 0} for doc in item['document_ids']],
    }


_ORIGINAL_FIGURE_ASSET = re.compile(r"media/assets/[a-f0-9]{64}\.(?:jpg|jpeg|png|webp)")


def _matches_original_figure(view, asset, figure):
    """Confirm that a plain asset link names an illustration on its original page."""
    import json
    from jonex_wiki.domain.engine.compile.resource_context import numbered_figure_caption

    path, source_path = asset.get('path') or '', asset.get('source_path') or ''
    caption = asset.get('caption') or ''
    locator = asset.get('source_locator') or {}
    box = asset.get('bbox')
    source_marker = asset.get('source_marker') or ''
    if (asset.get('usage') != 'illustration' or not isinstance(caption, str)
            or numbered_figure_caption(caption) != figure
            or not _ORIGINAL_FIGURE_ASSET.fullmatch(path)
            or not re.fullmatch(r'sources/articles/[^/]+\.md', source_path)
            or not isinstance(locator, dict)
            or locator.get('kind') != 'pdf_image'
            or type(locator.get('page_number')) is not int or locator['page_number'] < 1
            or locator['page_number'] != asset.get('pdf_page')
            or not isinstance(box, list) or len(box) != 4 or box != locator.get('bbox')
            or not isinstance(source_marker, str)
            or not source_marker.startswith('#wiki-source-image/')):
        return False
    try:
        source_id = Path(source_path).stem
        from jonex_wiki.adapters.fact_overlay import MARKER, _base, descriptor, move_map
        fact_view = getattr(view, "_manifest_raw", {}).get("files", {})
        info = descriptor(view).get(source_id) if MARKER in fact_view else None
        original_view = _base(view) if info else view
        digest_path = f'sources/digests/{source_id}.json'
        digest = json.loads(original_view._storage_bytes(digest_path) if MARKER in fact_view
                            else original_view.read_bytes(digest_path))
        if (digest.get('source_id') != source_id or digest.get('document_id') != asset.get('document_id')
                or digest.get('content_generation') != asset.get('content_generation')):
            return False
        original = original_view.read_bytes(source_path)
        source = original.decode('utf-8')
        start, end = asset.get('source_span') or ()
        if (not 0 <= start < end <= len(source) or source[start:end] != source_marker
                or hashlib.sha256(original).hexdigest() != asset.get('source_body_sha256')):
            return False
        if info:
            offsets = move_map(info)
            start, end = offsets.move(start), offsets.move(end, end=True)
            source = view.read_text(source_path)
        if source[start:end] != source_marker or sum(line.strip() == caption for line in source.splitlines()) != 1:
            return False
        registered = getattr(view, "_manifest_raw", {}).get("files")
        expected = (registered.get(path) if registered is not None else
                    next((entry['sha256'] for entry in view.manifest['files'] if entry['path'] == path), None))
        if expected != asset.get('sha256') or expected != Path(path).stem:
            return False
        view.verified_file_path(path)
        return True
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return False


def _bind_numbered_asset_links(text, page_id, bind):
    from jonex_wiki.domain.engine.compile.resource_context import _numbered_references

    parts = re.split(r'(\r?\n[ \t]*\r?\n)', text)
    for i in range(0, len(parts), 2):
        paragraph = parts[i]
        if paragraph.lstrip().startswith(('#', '>', '|')):
            continue
        links = {}
        for match in _LINK.finditer(paragraph):
            raw = match.group(2)
            path = _target(page_id, raw)
            if path and _ORIGINAL_FIGURE_ASSET.fullmatch(path) and not any(mark in raw for mark in ('#', '?')):
                links.setdefault(path, match)
        if len(links) != 1:
            continue
        prose = _LINK.sub(lambda match: match.group(1), paragraph)
        figures = {key for _, key in _numbered_references(unicodedata.normalize('NFKC', prose))
                   if key[0] == 'image'}
        if len(figures) != 1:
            continue
        path, match = next(iter(links.items()))
        asset = bind(path, 'authored_numbered_figure_asset_link', figure=next(iter(figures)))
        if asset:
            label = asset['caption'].replace('[', '(').replace(']', ')')
            prose = paragraph[:match.start()] + match.group(1) + paragraph[match.end():]
            parts[i] = f"{prose.rstrip()}\n\n![{label}](#wiki-image/{asset['asset_id']})"
    return ''.join(parts)


def bind_article_images(view, page_id: str, body: str, document_ids: list[str], limit: int = 6, *,
                        source_links=None):
    """Bind authors' image choices and supplement precisely cited numbered figures.

    The bound pictures are illustrations. Other images remain available in picture search.
    """
    import json
    from contextlib import closing
    from jonex_wiki.domain.reading.article_figures import supplement_article_figures
    from jonex_wiki.domain.reading.image_service import ASSET_ID, INDEX, _validate_index, open_index

    if not document_ids or INDEX not in view.list_entries(INDEX):
        return body, [], 0
    pattern = re.compile(r'!\[([^\]\n]*)\]\(([^\s)]+)(?:\s+"[^"]*")?\)')
    selected = []
    seen = set()
    with closing(open_index(view)) as db:
        _validate_index(db)

        def bind(path, method, *, figure=None):
            if len(selected) >= limit:
                return None
            if not path or not path.startswith('media/assets/') or path not in view.list_entries(path):
                return None
            rows = db.execute(
                "SELECT payload FROM images WHERE json_extract(payload, '$.path') = ? "
                "AND document_id IN (SELECT value FROM json_each(?)) LIMIT 2",
                (path, json.dumps(document_ids)),
            ).fetchall()
            matches = [json.loads(row[0]) for row in rows]
            if (len(matches) != 1 or not ASSET_ID.fullmatch(matches[0].get('asset_id') or '')
                    or matches[0]['asset_id'] in seen):
                return None
            asset = matches[0]
            if figure and not _matches_original_figure(view, asset, figure):
                return None
            seen.add(asset['asset_id'])
            selected.append({**asset, 'bundle_sha': view.manifest_hash, 'placement': 'inline',
                             'association_method': method,
                             'source_page': page_id, 'usage': 'illustration'})
            return asset

        def replace(match):
            asset = bind(_target(page_id, match.group(2)), 'authored_explicit_image_link')
            if not asset:
                return match.group(0)
            return f"![{match.group(1)}](#wiki-image/{asset['asset_id']})"

        body = pattern.sub(replace, body)
        # Some writers explicitly identify one asset in prose without using
        # Markdown image syntax. Render that single unambiguous choice; never
        # infer a choice from proximity or insert all pictures. Code spans and
        # existing Markdown destinations remain literal.
        parts = re.split(r'(```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]+`)', body)
        for index in range(0, len(parts), 2):
            parts[index] = _bind_numbered_asset_links(parts[index], page_id, bind)
        plain = re.compile(r'(?<![\w/(])media/assets/[0-9a-f]{64}\.(?:png|jpe?g|webp)(?![\w/])', re.I)
        choices = {match.group(0) for part in parts[::2] for match in plain.finditer(part)}
        if len(choices) == 1:
            path = next(iter(choices))
            asset = bind(path, 'authored_explicit_asset_mention')
            if asset:
                for index in range(0, len(parts), 2):
                    parts[index], count = plain.subn(
                        lambda match: f"![Source illustration](#wiki-image/{asset['asset_id']})"
                        if match.group(0) == path else match.group(0), parts[index], count=1)
                    if count:
                        break
        body = ''.join(parts)
        body = supplement_article_figures(
            view, db, body, source_links, selected, min(2, limit - len(selected)))
    return body, selected, len(selected)
