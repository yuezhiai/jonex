"""Explicit, editor-private review prompts. Suggestions are never publications."""

import hashlib
import re

from sqlalchemy import text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError


def _prompt(data):
    kind = data.get("kind", "review")
    prompt = data.get("prompt")
    if (kind not in ("review", "question") or not isinstance(prompt, str)
            or not 1 <= len(prompt.strip()) <= 1000 or "\x00" in prompt):
        raise InvalidParameterError(message="请用 1 到 1000 个字描述希望核对的内容")
    return kind, prompt.strip()


def preview_options(data, max_bytes):
    kind, prompt = _prompt(data)
    selected = {"kind": kind, "prompt": prompt}
    for field, length in (("path", 512), ("selection", 1200), ("issue_id", 160), ("digest", 128)):
        value = data.get(field, "")
        if not isinstance(value, str) or len(value) > length:
            raise InvalidParameterError(message="核对范围无效")
        if value:
            selected[field] = value
    draft = data.get("draft")
    if draft is not None:
        if not isinstance(draft, str) or len(draft.encode()) > max_bytes or not selected.get("path"):
            raise InvalidParameterError(message="请使用当前文章的草稿试问")
        selected["draft"] = draft
    if selected.get("selection") and (not draft or selected["selection"] not in draft):
        raise InvalidParameterError(message="所选文字已更改，请重新选取")
    if "issue_id" in selected:
        state = data.get("state", "open")
        if (state not in ("open", "deferred") or not selected.get("digest")
                or kind != "review" or draft is not None):
            raise InvalidParameterError(message="请重新打开待核对项")
        selected["state"] = state
    return selected


_FILTER = "tenant_id=:tenant AND knowledge_base_id=:kb AND actor_id=:actor"


async def manage_guides(scope, actor_id, data):
    # Persist only the explicit instruction, never excerpts, generated decisions or draft data.
    params = dict(tenant=scope[0], kb=scope[1], actor=actor_id)
    operation = data["operation"]
    async with get_db_session() as session:
        if operation == "delete":
            key = data.get("guide_id")
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
                raise InvalidParameterError(message="核对提示无效")
            await session.execute(text(f"DELETE FROM knowledge_base.wiki_review_guides WHERE {_FILTER} "
                                       "AND guide_id=:key"), dict(params, key=key))
        elif operation == "save":
            kind, prompt = _prompt(data)
            key = hashlib.sha256((kind + "\n" + prompt).encode()).hexdigest()[:32]
            await session.execute(text("""INSERT INTO knowledge_base.wiki_review_guides
                (tenant_id, knowledge_base_id, actor_id, guide_id, kind, prompt)
                VALUES (:tenant, :kb, :actor, :key, :kind, :prompt)
                ON CONFLICT (tenant_id, knowledge_base_id, actor_id, guide_id)
                DO UPDATE SET updated_at=now()"""), dict(params, key=key, kind=kind, prompt=prompt))
        elif operation != "list":
            raise InvalidParameterError(message="未知核对操作")
        rows = (await session.execute(text("SELECT guide_id, kind, prompt FROM knowledge_base.wiki_review_guides "
            f"WHERE {_FILTER} ORDER BY updated_at DESC, guide_id LIMIT 101"), params)).mappings().all()
        if len(rows) > 100:
            raise InvalidParameterError(message="每个库可保存 100 条个人提示，请先移除不再使用的提示")
        return {"items": [dict(row) for row in rows]}
