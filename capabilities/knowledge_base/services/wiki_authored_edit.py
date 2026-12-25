"""Drafts live in Platform, while Engine owns the published version pointer."""

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import time
from datetime import datetime, timezone
import re
from difflib import SequenceMatcher

from sqlalchemy import select, text

from jonex_core.capability.atomic.jonex_wiki.client import get_jonex_wiki_client
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.tenant import require_tenant

from ..models.wiki_authored_edit import WikiAuthoredAsset, WikiAuthoredDraft, WikiAuthoredPublication
from .kb_type_service import get_kb_type_or_none
from .wiki_source_changes import _lock_upload_window

MAX_ARTICLE_BYTES = 512 * 1024
MAX_ASSET_BYTES = 2 * 1024 * 1024
MAX_BATCH_BYTES = 6 * 1024 * 1024
_OUTLINE_PATH = ""
_ASSET = re.compile(r"#wiki-authored-asset/([a-f0-9]{64})(?![a-f0-9])")
_SHA = re.compile(r"[a-f0-9]{64}")
_REQUEST_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def validate_review(item):
    allowed={"id","digest","action","evidence_id","value","conditions","reason"}
    if (not isinstance(item,dict) or set(item)-allowed or
            not all(isinstance(v,str) for k,v in item.items() if k!="conditions") or
            not _SHA.fullmatch(item.get("digest","")) or not 1<=len(item.get("id",""))<=160 or
            item.get("action") not in ("source","human","follow","independent","coexist","replace","rule","defer")
            or not isinstance(item.get("conditions",{}),dict)
            or len(json.dumps(item,ensure_ascii=False).encode())>131072):
        raise InvalidParameterError(message="核对参数无效")
    return item


def _validate_rebase_actions(conflicts,actions,body):
    for item in conflicts:
        human=item["human"]
        incoming=item["incoming"]
        action=actions.get(item["id"])
        if (action not in ("source","manual","human")
                or action=="human" and human and human not in body
                or action=="source" and (incoming and incoming not in body or
                    human and human not in incoming and human in body)
                or action=="manual" and (human and human in body or not body.strip())):
            raise ResourceConflictError(message="草稿与所选处理方式不符，请重新核对")


def _decision_payload(actor,data):
    request_id=data.get("request_id")
    if not isinstance(request_id,str) or not _REQUEST_ID.fullmatch(request_id):
        raise InvalidParameterError(message="核对请求标识无效")
    return dict(batch_id=request_id,actor_id=actor,base_bundle_sha=_require_revision(data.get("base_revision")),
                decisions=[validate_review(data.get("decision"))],asset_ids=[])


def _image_type(content):
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return "image/webp"
    raise InvalidParameterError(message="支持 PNG、JPEG、GIF 和 WebP 图片")


def _require_revision(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise InvalidParameterError(message="Wiki 发布版本无效")
    return value


def _expect_revision(row, expected):
    if type(expected) is not int or expected != (row.revision if row else 0):
        raise ResourceConflictError(message="这份稿件已有更新，请重新打开并核对改动")



def _draft_merge_conflict():
    return ResourceConflictError(message="其他编辑者修改了同一位置，请对照新稿合并")


def _merge_text(base, saved, incoming):
    if base in (incoming, saved):
        return incoming if base == saved else saved
    if saved == incoming:
        return saved
    lines = base.splitlines(keepends=True)

    def edits(text):
        current = text.splitlines(keepends=True)
        return [
            (start, end, current[left:right])
            for tag, start, end, left, right in SequenceMatcher(None, lines, current).get_opcodes()
            if tag != "equal"
        ]

    saved_edits = edits(saved)
    merged = list(saved_edits)
    for start, end, change in edits(incoming):
        if (start, end, change) in saved_edits:
            continue
        for old_start, old_end, _ in saved_edits:
            if (start == old_start or start < old_start < end or old_start < start < old_end):
                raise _draft_merge_conflict()
        merged.append((start, end, change))
    for start, end, change in sorted(merged, key=lambda edit: edit[0], reverse=True):
        lines[start:end] = change
    return "".join(lines)


def _merge_stale_article(row, expected, base_revision, title, body):
    if row is None or type(expected) is not int or expected >= row.revision:
        _expect_revision(row, expected)
    before = (row.recent_revisions or {}).get(str(expected))
    if expected == 0 and before is None and row.revision == 1:
        before = {"base_revision": row.base_revision, "change": None}
    if before is None or before["base_revision"] != base_revision:
        raise _draft_merge_conflict()
    saved_change = row.change
    if not saved_change:
        raise _draft_merge_conflict()
    open_change = before["change"]
    open_title = open_change["title"] if open_change else saved_change["base_title"]
    open_body = open_change["body"] if open_change else saved_change["base_body"]
    if open_title not in (title, saved_change["title"]) and title != saved_change["title"]:
        raise _draft_merge_conflict()
    merged_title = saved_change["title"] if title == open_title else title
    return merged_title, _merge_text(open_body, saved_change["body"], body)


def _cell_operations(operations):
    result = {}
    if not isinstance(operations, list) or len(operations) > 500:
        raise InvalidParameterError(message="表格修改超出限制")
    for item in operations:
        if (not isinstance(item, dict) or not isinstance(item.get("table_id"), str)
                or not 0 < len(item["table_id"]) <= 256
                or type(item.get("row")) is not int or not 1 <= item["row"] <= 1048576
                or type(item.get("column")) is not int or not 1 <= item["column"] <= 16384
                or item.get("op") not in ("add", "replace", "delete")
                or not all(isinstance(item.get(k), str) and len(item[k]) <= 32768 for k in ("expected", "value"))
                or (item["op"] == "delete") != (item["value"] == "")
                or (item["op"] == "add") != (item["expected"] == "")
                or set(item) != {"table_id", "row", "column", "op", "expected", "value"}):
            raise InvalidParameterError(message="请检查表格修改的目标和内容")
        key = item["table_id"], item["row"], item["column"]
        if key in result and result[key] != item:
            raise _draft_merge_conflict()
        result[key] = item
    if len(json.dumps(operations, ensure_ascii=False).encode()) > MAX_ARTICLE_BYTES:
        raise InvalidParameterError(message="表格修改超出限制")
    return result


def _merge_cells(row, expected, incoming):
    # _merge_stale_article already checked the revision and its base Bundle.
    snapshot = (row.recent_revisions or {}).get(str(expected)) or {}
    before = _cell_operations((snapshot.get("change") or {}).get("operations", []))
    current = _cell_operations(row.change.get("operations", []))
    edited = _cell_operations(incoming)
    for key in before.keys() | edited.keys():
        if edited.get(key) == before.get(key):
            continue
        if current.get(key) not in (before.get(key), edited.get(key)):
            raise _draft_merge_conflict()
        if key in edited:
            current[key] = edited[key]
        else:
            current.pop(key, None)
    return list(current.values())


def _summarize_changes(draft):
    lines = draft["base_body"].splitlines()
    edited = draft["body"].splitlines()
    changed = []
    if draft["title"] != draft["base_title"]:
        changed.append({"before": draft["base_title"], "after": draft["title"]})
    for action, start, end, left, right in SequenceMatcher(None, lines, edited).get_opcodes():
        if action != "equal":
            changed.append({"before": "\n".join(lines[start:end])[:200], "after": "\n".join(edited[left:right])[:200]})
        if len(changed) >= 6:
            break
    for cell in draft.get("operations", []):
        if len(changed) >= 6:
            break
        label = f"第{cell['row']}行第{cell['column']}列 "
        changed.append({"before": label + cell["expected"][:180], "after": label + cell["value"][:180]})
    return changed


def _outline_content(outline):
    if outline is None:
        return None

    def nodes(items):
        return [(item.get("id"), item.get("title"), item.get("description") or "",
                 [(entry.get("path"), entry.get("note") or "") for entry in item.get("entries", [])],
                 nodes(item.get("children", []))) for item in items]

    return outline.get("overview") or "", nodes(outline.get("topics", []))

def _matches_articles(drafts, revisions):
    return isinstance(revisions, dict) and revisions == {
        row.path: row.revision for row in drafts if row.path
    }


def _article_payload(drafts):
    return [
        {"path": row.path, "base_revision": row.base_revision, "actor_id": row.actor_id,
         "operations": row.change.get("operations", []),
         "intent": row.change.get("intent", "correct"), "resolutions": row.change.get("resolutions", {}),
         **{field: row.change[field] for field in ("body", "base_body", "title", "resolved_conflicts")}}
        for row in drafts if row.path
    ]


def _prepare_payload(scope, actor_id, base, drafts, articles):
    """The UI request ID only exists at confirmation. Key the engine batch
    by the exact persisted snapshot, including authors and draft generations."""
    if (not articles or len(articles) > 100 or len(articles) != len(drafts)
            or any(row.base_revision != base for row in drafts)
            or any(_ASSET.search(a["body"]) for a in articles)):
        return None
    data = dict(base_bundle_sha=base, actor_id=actor_id, articles=articles)
    identity = [scope, [(row.path, row.revision) for row in drafts], data]
    raw = json.dumps(identity, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    if len(raw) > MAX_BATCH_BYTES:
        return None
    return dict(data, batch_id="draft_" + hashlib.sha256(raw).hexdigest())


class WikiAuthoredEditService:
    def __init__(self, wiki=None):
        self._wiki_override = wiki

    @property
    def wiki(self):
        return self._wiki_override if self._wiki_override is not None else get_jonex_wiki_client()

    async def _scope(self, tenant_id, kb_id, actor_id):
        tenant_id = require_tenant(tenant_id)
        if not actor_id or actor_id == "anonymous":
            raise PermissionDeniedError(message="请先登录")
        if await get_kb_type_or_none(tenant_id, kb_id) != "jonex_wiki":
            raise ResourceNotFoundError(message="Jonex Wiki 知识库不存在")
        return tenant_id, kb_id

    async def _drafts(self, session, scope):
        result = await session.execute(select(WikiAuthoredDraft).where(
            WikiAuthoredDraft.tenant_id == scope[0],
            WikiAuthoredDraft.knowledge_base_id == scope[1],
            WikiAuthoredDraft.change.is_not(None),
        ).order_by(WikiAuthoredDraft.path))
        return [row for row in result.scalars() if row.change is not None]

    async def _current(self, scope):
        versions = await self.wiki.authored_edit(*scope, "versions")
        current = versions.get("active_bundle_sha")
        if not current:
            raise ResourceConflictError(message="请先生成百科")
        return current, versions.get("previous_bundle_sha")

    async def _base_article(self, scope, path, revision=""):
        if not isinstance(path, str) or len(path) > 512 or not path:
            raise InvalidParameterError(message="文章路径无效")
        return await self.wiki.authored_edit(*scope, "article", path=path, bundle_sha=revision)

    async def _workspace(self, session, scope, current, previous, drafts=None):
        if drafts is None:
            drafts = await self._drafts(session, scope)
        outline = await session.get(WikiAuthoredDraft, (*scope, _OUTLINE_PATH))
        outline_needs_review = False
        if outline and outline.change and outline.base_revision != current:
            published = (await self.wiki.get_outline(scope[1], *scope, bundle_sha=current, view="editor_base")).get("outline")
            outline_needs_review = _outline_content(published) != _outline_content(outline.change["base_outline"])
        return {
            "base_revision": current,
            "previous_revision": previous,
            "drafts": [
                {"path": row.path, "title": row.change["title"], "revision": row.revision,
                 "actor_id": row.actor_id, "base_revision": row.base_revision,
                 "changes": _summarize_changes(row.change)}
                for row in drafts if row.path
            ],
            "outline": outline.change["outline"] if outline and outline.change else None,
            "outline_revision": outline.revision if outline else 0,
            "outline_pending": bool(outline and outline.change),
            "outline_needs_review": outline_needs_review,
        }

    async def workspace(self, tenant_id, kb_id, actor_id):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        current, previous = await self._current(scope)
        async with get_db_session() as session:
            drafts = await self._drafts(session, scope)
            result = await self._workspace(session, scope, current, previous, drafts)
            prepared = _prepare_payload(scope, actor_id, current, drafts, _article_payload(drafts))
        if prepared:
            try:
                result["draft_review"] = await asyncio.wait_for(self.wiki.authored_edit(
                    *scope, "preparation_status", payload={"batch_id": prepared["batch_id"]}), timeout=.5)
            except Exception as exc:
                logging.getLogger(__name__).info("Wiki draft preview skipped type=%s", type(exc).__name__)
                result["draft_review"] = {"state": "unavailable"}
        return result

    @staticmethod
    def _article_response(article, row):
        draft = row.change if row else None
        return {
            "path": article["path"], "title": draft["title"] if draft else article["title"],
            "markdown": draft["body"] if draft else article["body"],
            "base_markdown": draft["base_body"] if draft else article["body"],
            "base_title": draft["base_title"] if draft else article["title"],
            "base_revision": row.base_revision if draft else article["bundle_sha"],
            "current_revision": article["bundle_sha"], "revision": row.revision if row else 0,
            "operations": (draft or {}).get("operations", []),
            "resolutions":(draft or {}).get("resolutions",{}),
            "intent":(draft or {}).get("intent","correct"),
            "pending": bool(draft), "conflicts": article.get("conflicts", []),
        }

    async def _rebase_article(self, scope, article, row):
        return await self.wiki.authored_edit(*scope, "merge_draft", base_body=row.change["base_body"],
                                             body=row.change["body"], published_body=article["body"])

    async def article(self, tenant_id, kb_id, actor_id, path):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        article = await self._base_article(scope, path)
        async with get_db_session() as session:
            row = await session.get(WikiAuthoredDraft, (*scope, article["path"]))
            result = self._article_response(article, row)
        if result["pending"]:
            from .wiki_media import attach_image_urls

            if row.base_revision != article["bundle_sha"]:
                merged = await self._rebase_article(scope, article, row)
                result.update(markdown=merged["markdown"], base_revision=article["bundle_sha"], resolutions={},
                              base_markdown=article["body"], base_title=article["title"],
                              conflicts=[*result["conflicts"], *merged["conflicts"]])
                if row.change["title"] == row.change["base_title"]:
                    result["title"] = article["title"]

            page = await self.wiki.authored_edit(*scope, "preview", path=article["path"],
                body=result["markdown"], bundle_sha=article["bundle_sha"])
            images = page.get("images") or []
            attach_image_urls(images, scope[0], actor_id, scope[1], article["bundle_sha"])
            result.update(rendered_content=page.get("content") or page.get("body"), images=images)
        return result

    async def save_article(self, tenant_id, kb_id, actor_id, data):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        base_revision = _require_revision(data.get("base_revision"))
        body, title = data.get("markdown"), data.get("title")
        resolutions = data.get("resolved_conflicts") or []
        actions=data.get("resolutions") or {}
        intent=data.get("intent","correct")
        if (intent not in ("correct","editorial","rule") or not isinstance(actions,dict) or len(actions)>200
                or any(v not in ("human","source","manual") for v in actions.values())
                or not isinstance(resolutions,list) or not all(isinstance(k,str) for k in resolutions)
                or set(resolutions)!=set(actions)):
            raise InvalidParameterError(message="请逐项明确处理方式")
        operations = data.get("operations")
        if operations is not None:
            operations = list(_cell_operations(operations).values())
        if (not isinstance(body, str) or len(body.encode("utf-8")) > MAX_ARTICLE_BYTES
                or not isinstance(title, str) or not title.strip() or len(title) > 256
                or not isinstance(resolutions, list) or len(resolutions) > 200
                or not all(isinstance(item, str) and len(item) <= 64 for item in resolutions)):
            raise InvalidParameterError(message="请填写有效的文章标题和正文")
        title = title.strip()
        current = await self._base_article(scope, data.get("path"))
        path = current["path"]
        async with get_db_session() as session:
            await _lock_upload_window(session, *scope, wait=True)
            row = await session.get(WikiAuthoredDraft, (*scope, path))
            expected_revision = data.get("expected_revision")
            if row and row.revision != expected_revision:
                if (resolutions or (row.change or {}).get("resolutions") or
                        (row.change or {}).get("intent","correct")!=intent):
                    raise _draft_merge_conflict()
                title, body = _merge_stale_article(row, expected_revision, base_revision, title, body)
                if operations is not None:
                    operations = _merge_cells(row, expected_revision, operations)
                    _cell_operations(operations)
                if len(body.encode("utf-8")) > MAX_ARTICLE_BYTES:
                    raise InvalidParameterError(message="合并后的文章超过大小限制")
            else:
                _expect_revision(row, expected_revision)
            draft = row.change if row else None
            if base_revision != current["bundle_sha"]:
                raise ResourceConflictError(message="已发布内容有更新，请重新打开后编辑")
            if draft and row.base_revision != base_revision:
                merged = await self._rebase_article(scope, current, row)
                _validate_rebase_actions(merged["conflicts"],actions,body)
            available = {item["id"] for item in current.get("conflicts", [])}
            prior_actions=draft.get("resolutions",{}) if draft and row.base_revision==base_revision else {}
            resolved = sorted(available.intersection([*resolutions, *prior_actions]))
            base_body, base_title = current["body"], current["title"]
            change = None
            if operations is None:
                operations = (draft or {}).get("operations", [])
            if operations and draft and row.base_revision != base_revision:
                raise ResourceConflictError(message="表格基础版本已更新，请核对后重新选择修改位置")
            if (body, title) != (base_body, base_title) or resolved or operations:
                await self._assets_in(session, scope, _ASSET.findall(body), _ASSET.findall(base_body))
                change = {"body": body, "title": title, "base_body": base_body,
                          "base_title": base_title, "resolved_conflicts": resolved, "operations": operations,
                          "intent":intent,"resolutions":{k:v for k,v in
                                {**prior_actions,**actions}.items() if k in resolved}}
            row = self._save(session, scope, path, row, base_revision, actor_id, change)
            response = self._article_response(current, row)
        # The draft has committed. A failed optimisation cannot fail the save,
        # and cannot bypass the normal upload lock or publication confirmation.
        try:
            async with get_db_session() as session:
                drafts = await self._drafts(session, scope)
                payload = _prepare_payload(scope, actor_id, base_revision, drafts, _article_payload(drafts))
            await asyncio.wait_for(self.wiki.authored_edit(*scope, "prepare", payload=payload), timeout=.5)
        except Exception as exc:
            logging.getLogger(__name__).info("Wiki prepublication skipped type=%s", type(exc).__name__)
        return response

    async def save_outline(self, tenant_id, kb_id, actor_id, data):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        base_revision = _require_revision(data.get("base_revision"))
        outline = data.get("outline")
        if not isinstance(outline, dict) or not isinstance(outline.get("topics"), list):
            raise InvalidParameterError(message="请提供有效的目录")
        try:
            intended = _outline_content(outline)
        except (AttributeError, TypeError, RecursionError) as exc:
            raise InvalidParameterError(message="目录层级无效") from exc
        current, previous = await self._current(scope)
        published = (await self.wiki.get_outline(kb_id, *scope, bundle_sha=current, view="editor_base")).get("outline")
        async with get_db_session() as session:
            await _lock_upload_window(session, *scope, wait=True)
            row = await session.get(WikiAuthoredDraft, (*scope, _OUTLINE_PATH))
            _expect_revision(row, data.get("expected_revision"))
            if base_revision != current:
                raise ResourceConflictError(message="目录基准已变化，请重新打开")
            change = None if intended == _outline_content(published) else {"outline": outline, "base_outline": published}
            self._save(session, scope, _OUTLINE_PATH, row, current, actor_id, change)
            await session.flush()
            return await self._workspace(session, scope, current, previous)

    @staticmethod
    def _remember(row):
        snapshots = dict(row.recent_revisions or {})
        snapshots[str(row.revision)] = {"base_revision": row.base_revision, "change": row.change}
        keep = sorted(snapshots, key=int)[-4:]
        row.recent_revisions = {revision: snapshots[revision] for revision in keep}

    def _save(self, session, scope, path, row, base_revision, actor_id, change):
        if row is None:
            row = WikiAuthoredDraft(tenant_id=scope[0], knowledge_base_id=scope[1], path=path, revision=0)
            session.add(row)
        if row.change != change or row.revision == 0 or row.base_revision != base_revision:
            if row.revision:
                self._remember(row)
            row.revision += 1
            row.base_revision = base_revision
            row.actor_id = actor_id
            row.change = change
        return row

    async def _assets_in(self, session, scope, asset_ids, existing_ids=()):
        assets = []
        for asset_id in sorted(set(asset_ids) - set(existing_ids)):
            asset = await session.get(WikiAuthoredAsset, (*scope, asset_id))
            if asset is None:
                raise InvalidParameterError(message="图片尚未上传到当前知识库")
            assets.append(asset)
        return assets

    async def upload_asset(self, tenant_id, kb_id, actor_id, data):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        encoded = data.get("content_base64")
        if not isinstance(encoded, str) or len(encoded) > ((MAX_ASSET_BYTES + 2) // 3) * 4:
            raise InvalidParameterError(message="图片须小于 2 MiB")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise InvalidParameterError(message="图片内容无效") from exc
        if not content or len(content) > MAX_ASSET_BYTES:
            raise InvalidParameterError(message="图片须小于 2 MiB")
        media_type = _image_type(content)
        asset_id = hashlib.sha256(content).hexdigest()
        filename = str(data.get("filename") or "image").replace("\\", "/").split("/")[-1][:250]
        async with get_db_session() as session:
            await _lock_upload_window(session, *scope, wait=True)
            if await session.get(WikiAuthoredAsset, (*scope, asset_id)) is None:
                session.add(WikiAuthoredAsset(tenant_id=scope[0], knowledge_base_id=scope[1],
                    asset_id=asset_id, filename=filename or "image", content=content,
                    media_type=media_type, actor_id=actor_id))
        return {"asset_id": asset_id, "markdown_url": f"#wiki-authored-asset/{asset_id}"}

    async def asset(self, tenant_id, kb_id, actor_id, asset_id, *, draft=False, bundle_sha=""):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        _require_revision(asset_id)
        if draft:
            async with get_db_session() as session:
                row = await session.get(WikiAuthoredAsset, (*scope, asset_id))
                if row:
                    return {"content_base64": base64.b64encode(row.content).decode(), "media_type": row.media_type}
        return await self.wiki.authored_edit(*scope, "asset", asset_id=asset_id, bundle_sha=bundle_sha)

    async def guide(self, tenant_id, kb_id, actor_id, data):
        from .wiki_review_guides import manage_guides, preview_options

        scope = await self._scope(tenant_id, kb_id, actor_id)
        if data["operation"] != "preview":
            return await manage_guides(scope, actor_id, data)
        revision = _require_revision(data.get("base_revision"))
        return await self.wiki.authored_edit(*scope, "guide", bundle_sha=revision,
                                             options=preview_options(data, MAX_ARTICLE_BYTES))

    async def conflicts(self,tenant_id,kb_id,actor_id,data):
        scope=await self._scope(tenant_id,kb_id,actor_id)
        options={k:data[k] for k in ("state","offset","limit") if k in data}
        page=await self.wiki.authored_edit(*scope,"reviews",options=options)
        if options.get("state","open") in ("open","deferred","active") and page["items"]:
            # Projection is keyed by immutable publication. Never store editor excerpts here.
            async with get_db_session() as session:
                for item in page["items"]:
                    params=dict(t=scope[0],kb=scope[1],sha=page["bundle_sha"],id=item["id"],
                                digest=item["digest"],state=item["state"],kind=item["kind"])
                    await session.execute(text("""INSERT INTO knowledge_base.wiki_conflicts
                        (tenant_id,knowledge_base_id,bundle_sha,issue_id,evidence_digest,state,kind)
                        VALUES (:t,:kb,:sha,:id,:digest,:state,:kind) ON CONFLICT DO NOTHING"""),params)
                    evidence=[dict(**params,ordinal=i,document=row["document_id"],
                                   location=row.get("coordinate") or str(row.get("start","")))
                              for i,row in enumerate(item["evidence"])]
                    if evidence:
                        await session.execute(text("""INSERT INTO knowledge_base.wiki_conflict_evidence
                          (tenant_id,knowledge_base_id,bundle_sha,issue_id,ordinal,document_id,location)
                          VALUES (:t,:kb,:sha,:id,:ordinal,:document,:location) ON CONFLICT DO NOTHING"""),evidence)
        return page

    async def preview_decision(self,tenant_id,kb_id,actor_id,data):
        scope=await self._scope(tenant_id,kb_id,actor_id)
        payload=_decision_payload(actor_id,data)
        payload.pop("asset_ids")
        return await self.wiki.authored_edit(*scope,"reviews",preview=payload)

    async def publish_decision(self,tenant_id,kb_id,actor_id,data):
        return await self.publish(tenant_id,kb_id,actor_id,data,decision=True)

    async def _freeze(self, session, scope, actor_id, data, *, decision=False):
        request_id = data.get("request_id")
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise InvalidParameterError(message="发布请求标识无效")
        base_revision = _require_revision(data.get("base_revision"))
        confirmation = {"base_revision": base_revision, "revisions": data.get("revisions"),
                        "outline_revision": data.get("outline_revision")}
        if not decision and data.get("only_selected") is True:
            confirmation["only_selected"] = True
        if decision:
            payload=_decision_payload(actor_id,data)
            confirmation["decision"]=payload["decisions"][0]
            confirmation.update(revisions={},outline_revision=None)
        batch = await session.get(WikiAuthoredPublication, (*scope, request_id))
        if batch is not None:
            if batch.confirmation != confirmation or batch.actor_id != actor_id:
                raise ResourceConflictError(message="发布请求标识已被使用")
            return batch
        if decision:
            batch=WikiAuthoredPublication(tenant_id=scope[0],knowledge_base_id=scope[1],request_id=request_id,
                actor_id=actor_id,confirmation=confirmation,payload=payload)
            session.add(batch)
            return batch
        drafts = await self._drafts(session, scope)
        requested_outline = confirmation["outline_revision"]
        if confirmation.get("only_selected"):
            requested = confirmation["revisions"]
            if not isinstance(requested, dict) or any(
                not path or type(revision) is not int or revision < 1 for path, revision in requested.items()
            ):
                raise InvalidParameterError(message="请选择有效的文章草稿")
            drafts = [row for row in drafts if (row.path in requested if row.path else bool(requested_outline))]
        outline = next((row for row in drafts if not row.path), None)
        if (not _matches_articles(drafts, confirmation["revisions"]) or
                (outline and outline.revision != requested_outline) or
                (not outline and requested_outline not in (None, 0)) or not drafts):
            raise ResourceConflictError(message="待发布内容有变化，请重新确认")
        base_outline = outline.change["base_outline"] if outline else None
        if outline and outline.base_revision != base_revision:
            published = (await self.wiki.get_outline(scope[1], *scope, bundle_sha=base_revision, view="editor_base")).get("outline")
            if _outline_content(published) != _outline_content(base_outline):
                raise ResourceConflictError(message="已发布目录有更新，请核对后重新保存目录草稿")
            base_outline = published
        articles = _article_payload(drafts)
        asset_ids = set(_ASSET.findall("\n".join(row["body"] for row in articles)))
        existing_ids = set(_ASSET.findall("\n".join(row["base_body"] for row in articles)))
        assets = await self._assets_in(session, scope, asset_ids, existing_ids)
        total_body = sum(len(row["body"].encode()) + len(row["base_body"].encode()) +
                         len(json.dumps(row["operations"],ensure_ascii=False).encode()) for row in articles)
        if (len(articles) > 100 or len(assets) > 50
                or total_body + sum(len(asset.content) for asset in assets) > MAX_BATCH_BYTES):
            raise InvalidParameterError(message="本批修改和图片超过 6 MiB")
        prepared = _prepare_payload(scope, actor_id, base_revision, drafts, articles)
        batch = WikiAuthoredPublication(tenant_id=scope[0], knowledge_base_id=scope[1],
            request_id=request_id, actor_id=actor_id, confirmation=confirmation,
            payload={**(prepared or {"batch_id": request_id, "base_bundle_sha": base_revision, "articles": articles}),
                     "outline": outline.change["outline"] if outline else None,
                     "base_outline": base_outline,
                     "asset_ids": [asset.asset_id for asset in assets]})
        session.add(batch)
        return batch

    async def publish(self, tenant_id, kb_id, actor_id, data, *, decision=False):
        started = time.monotonic()
        scope = await self._scope(tenant_id, kb_id, actor_id)
        async with get_db_session() as session:
            await _lock_upload_window(session, *scope, wait=True)
            batch = await self._freeze(session, scope, actor_id, data, decision=decision)
            if batch.result is not None:
                return batch.result
            payload = dict(batch.payload)
            assets = await self._assets_in(session, scope, payload.pop("asset_ids"))
            payload["assets"] = [{"filename": asset.filename, "content_base64": base64.b64encode(asset.content).decode()}
                                 for asset in assets]
            request_id = batch.request_id
            confirmation = batch.confirmation

        try:
            result = await self.wiki.authored_edit(*scope, "publish", payload=payload)
            # Store publication measurements in the idempotent receipt. Async
            # semantic reviews are metered separately against the same bundle.
            result = {**result, "publication": {
                "kind": ("decision" if decision else "edit" if confirmation["revisions"] else "outline"),
                "article_count": len(confirmation["revisions"]),
                "outline_changed": bool(confirmation["outline_revision"]),
                "published_at": datetime.now(timezone.utc).isoformat(),
                "wall_ms": round((time.monotonic() - started) * 1000),
            }}
            # Keep the public retry/receipt contract separate from the reusable engine batch.
            if payload["batch_id"] != request_id:
                result = {**result, "batch_id": request_id}
        except (InvalidParameterError, ResourceConflictError, ResourceNotFoundError) as exc:
            async with get_db_session() as session:
                await _lock_upload_window(session, *scope, wait=True)
                saved = await session.get(WikiAuthoredPublication, (*scope, request_id))
                if saved.result is None:
                    saved.error = str(exc)[:1000]
            raise
        async with get_db_session() as session:
            await _lock_upload_window(session, *scope, wait=True)
            saved = await session.get(WikiAuthoredPublication, (*scope, request_id))
            if saved.result is not None:
                return saved.result
            if decision:
                item=confirmation["decision"]
                await session.execute(text("""INSERT INTO knowledge_base.wiki_fact_decisions
                    (tenant_id,knowledge_base_id,request_id,actor_id,issue_id,evidence_digest,action,
                     previous_bundle_sha,bundle_sha) VALUES (:t,:kb,:req,:actor,:id,:digest,:action,:base,:sha)
                     ON CONFLICT DO NOTHING"""),
                    dict(t=scope[0],kb=scope[1],req=request_id,actor=actor_id,id=item["id"],
                         digest=item["digest"],action=item["action"],base=confirmation["base_revision"],
                         sha=result["bundle_sha"]))
                saved.result=result
                saved.error=None
                return result
            revisions = {**confirmation["revisions"], _OUTLINE_PATH: confirmation["outline_revision"]}
            for row in await self._drafts(session, scope):
                if row.revision == revisions.get(row.path):
                    row.revision += 1
                    row.change = None
                    row.recent_revisions = None
            saved.result = result
            saved.error = None
        return result

    async def restore(self, tenant_id, kb_id, actor_id, data):
        scope = await self._scope(tenant_id, kb_id, actor_id)
        current = _require_revision(data.get("base_revision"))
        target = _require_revision(data.get("target_revision"))
        return await self.wiki.authored_edit(*scope, "restore", bundle_sha=target, expected_current=current)
