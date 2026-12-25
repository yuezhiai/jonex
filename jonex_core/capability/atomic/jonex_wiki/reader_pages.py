"""Small version-scoped cache of long articles before Platform URL signing."""

import asyncio
from collections import OrderedDict
import json


def _remember(cache, key, data):
    cache[key] = data
    cache.move_to_end(key)
    while len(cache) > 8 or sum(map(len, cache.values())) > 6 * 1024 * 1024:
        cache.popitem(last=False)


def inherit_plain_pages(app, tenant_id, kb_id, receipt):
    # Only the engine knows whether an outline request actually touched no
    # other files. A request's declared kind is not enough. Content is held
    # before URL signing and without any version tags, handles or attachments.
    previous = receipt.get("unchanged_articles_from")
    current = receipt.get("bundle_sha")
    if (not previous or not current or receipt.get("previous_bundle_sha") != previous
            or receipt.get("edit_base") != "immutable_base" or previous == current):
        return
    cache = getattr(app, "_platform_article_pages", None)
    if cache:
        for (tenant, kb, rev, path), data in list(cache.items()):
            if (tenant, kb, rev) == (tenant_id, kb_id, previous):
                _remember(cache, (tenant, kb, current, path), data)


def _verify_article(pub, path):
    from jonex_wiki.domain.reading.direct_file_evidence import _BundleEvidenceAccess

    _BundleEvidenceAccess(pub).path(path)


async def read_pinned_article(app, tenant_id, kb_id, path, revision):
    # Never cache an unversioned read, editable draft, table or redirect.
    if not revision or not path.startswith("articles/authored/"):
        return await app.read_page(tenant_id, kb_id, path, **({"bundle_sha": revision} if revision else {}))
    cache = app.__dict__.setdefault("_platform_article_pages", OrderedDict())
    key = tenant_id, kb_id, revision, path
    if key in cache:
        async with app.layout.version_lock(tenant_id, kb_id):
            pub = app._read_version(tenant_id, kb_id, revision)
            # A publication can still exist after its material was withdrawn.
            # Permission checks and source visibility are never cached.
            await app._ensure_read_visible(tenant_id, kb_id, pub)
            await asyncio.to_thread(_verify_article, pub, path)
            if key in cache:
                cache.move_to_end(key)
                return dict(json.loads(cache[key]), bundle_sha=revision)

    result = await app.read_page(tenant_id, kb_id, path, bundle_sha=revision)
    if (result.get("bundle_sha") != revision or result.get("type") != "article"
            or result.get("path") != path or result.get("image_error") or result.get("images")
            or result.get("images_total") or result.get("article_tables") or result.get("table_data")
            or not 48_000 <= len(result.get("body") or "") <= 1_000_000):
        return result
    try:
        plain = {k: v for k, v in result.items() if k != "bundle_sha"}
        data = json.dumps(plain, ensure_ascii=False, separators=(",", ":")).encode()
    except (TypeError, ValueError):
        return result
    if len(data) <= 2 * 1024 * 1024 and revision.encode() not in data:
        _remember(cache, key, data)
    return result
