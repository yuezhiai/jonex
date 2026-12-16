"""Write reader articles from a pinned source candidate without a tool-writing session."""

from __future__ import annotations

import asyncio
from base64 import b64decode, b64encode
from collections import Counter
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import time

from jonex_wiki.domain.engine.compile.article_composition import (
    ArticleComposition, INDEX_PATH, composed_index, writing_scope_instruction,
)
from jonex_wiki.domain.engine.compile.one_write_authoring import (
    _SCHEMA, join_article_parts, prepare_one_writes, render_one_write, render_table_cards, split_packet, unreturned_topics,
)
from jonex_wiki.domain.engine.compile.understanding import SOURCE_CLAIM_RULE
from jonex_wiki.infra.gateway import GwModelNotConfigured, GwOutputTooLong, GwUpstreamRejected
from jonex_wiki.kernel.errors import CompileModelUnavailable


_ROOT = Path(__file__).resolve().parents[1]
_SKILL = _ROOT / "resources/skills/wiki-compile-files/SKILL.md"


class AgentArticleCompiler:
    """Keep the compile entry and publication format stable for existing callers."""

    RULE = "source-claim-groups-v2"
    source_claim_rule = SOURCE_CLAIM_RULE
    supports_parent_artifacts = True

    def __init__(self, gateway, settings, checkpoint_store=None, *, workers=None, model_slots=None):
        self.gateway = gateway
        self.settings = settings
        self.checkpoints = checkpoint_store
        self.model_slots = model_slots
        self._namespaces = set()

    @property
    def skill_sha(self):
        return hashlib.sha256(_SKILL.read_bytes()).hexdigest()

    @property
    def implementation_sha(self):
        digest = hashlib.sha256()
        for relative in ("adapters/agent_compile.py", "domain/engine/compile/one_write_authoring.py",
                         "domain/engine/compile/article_material.py", "domain/engine/compile/article_composition.py"):
            digest.update((_ROOT / relative).read_bytes())
        digest.update(json.dumps([getattr(self.settings, "article_reasoning_effort", "off"),
                                  getattr(self.settings, "llm_temperature", 0.0)]).encode())
        return digest.hexdigest()

    async def discard_checkpoints(self, run_id):
        if self.checkpoints is not None:
            for namespace in self._namespaces:
                await self.checkpoints.remove_checkpoint_namespace(namespace)
            self._namespaces.clear()

    async def compile(self, *, view, model, tenant_id, context_id, run_id, cancel=None,
                      article_preference="", previous_view=None, article_composition=None):
        if cancel:
            cancel.raise_if_cancelled()
        if not model:
            raise CompileModelUnavailable("No article writing model configured")
        bundle = getattr(view, "_dir", None)
        if bundle is None:
            raise RuntimeError("AGENT_COMPILATION_REQUIRES_LOCAL_DIRECTORY_BUNDLE")
        started = time.monotonic()
        composition = article_composition or ArticleComposition()
        preference = "\n".join((composition.scope_instruction(),
                                writing_scope_instruction(composition, article_preference))).strip()
        from jonex_wiki.domain.query.thinking import reasoning_options
        reasoning = reasoning_options(getattr(self.settings, "article_reasoning_effort", "off"))
        implementation = self.implementation_sha
        identity = hashlib.sha256(json.dumps((implementation, model, composition.checkpoint_identity(),
                                              article_preference)).encode()).hexdigest()
        namespace = "article-packets-" + hashlib.sha256(
            f"{tenant_id}:{context_id}:{view.manifest_hash}:{identity}".encode()).hexdigest()[:24]
        registered = json.loads(view.read_bytes("indexes/manifest.json"))["files"]
        packets = await asyncio.to_thread(
            lambda: tuple(prepare_one_writes(Path(bundle), registered=registered, preference=preference,
                                             combine=composition.articles != "item"))
        )
        if self.checkpoints is not None:
            self._namespaces.add(namespace)
        retained = {}
        retained_cards = {}
        if previous_view is not None:
            try:
                previous = json.loads(previous_view.read_bytes("compile_agent.json"))
                if previous.get("authoring_identity") == identity:
                    retained = previous.get("completed_article_packets") or {}
                    retained_cards = previous.get("table_navigation") or {}
            except (OSError, KeyError, ValueError, TypeError):
                pass
        slots = asyncio.Semaphore(max(1, getattr(self.settings, "agent_compile_batch_concurrency", 4)))
        max_output = getattr(self.settings, "agent_compile_turn_max_output_tokens", 16_384)

        async def write(packet):
            paths = [topic["path"] for topic in packet.topics]
            if cancel:
                cancel.raise_if_cancelled()
            if packet.topics and not packet.tables and all(
                    item["kind"] == "image" for topic in packet.topics for item in topic["items"]):
                files, missing = render_one_write(packet, "{}")
                return files, missing, {}, 0, {}
            if retained.get(packet.key) == paths:
                try:
                    cards = {table["id"]: retained_cards[table["id"]] for table in packet.tables
                             if table["id"] in retained_cards}
                    return {path: previous_view.read_bytes(path) for path in paths}, [], {}, 0, cards
                except (OSError, KeyError, ValueError):
                    pass
            if self.checkpoints is not None:
                try:
                    saved = json.loads(await self.checkpoints.get_checkpoint(namespace, packet.key))
                    if saved.get("paths") == paths:
                        return ({path: b64decode(saved["files"][path], validate=True) for path in paths},
                                [], {}, 0, saved.get("table_cards") or {})
                except (AttributeError, KeyError, OSError, TypeError, ValueError):
                    pass
            overflow = False
            async with slots, self.model_slots or nullcontext():
                if cancel:
                    cancel.raise_if_cancelled()
                try:
                    response = await self.gateway.complete(
                        packet.messages, scene="jonex_wiki_source_understanding", tenant_id=tenant_id,
                        kb_id=context_id, trace_id=f"compile:{run_id}", model=model, schema=_SCHEMA,
                        max_tokens=max_output, **reasoning,
                        # 单次调用 60s 超时；失败按 `LLM_MAX_ATTEMPTS`（默认 2）退避重试，
                        # 覆盖 408/409/425/429/5xx/连接失败。整批仍受
                        # `agent_compile_batch_timeout_seconds`（默认 900s）封顶。
                        request_timeout=60,
                        max_attempts=getattr(self.settings, "llm_max_attempts", 2),
                        compile_phase="writing",
                    )
                    text, usage = response.get("content") or "", response.get("usage") or {}
                except GwOutputTooLong as error:
                    overflow = True
                    text, usage = "", error.usage or {}
                except GwModelNotConfigured as error:
                    raise CompileModelUnavailable(str(error)) from error
                except GwUpstreamRejected as error:
                    if error.model_unavailable:
                        raise CompileModelUnavailable(str(error)) from error
                    if not error.context_too_large:
                        raise
                    overflow = True
                    text, usage = "", {}
            files, missing = render_one_write(packet, text)
            cards = render_table_cards(packet, text)
            children = (split_packet(packet, preference) if overflow
                        else unreturned_topics(packet, missing, preference))
            calls = 1
            if children:
                files = {path: data for path, data in files.items() if path not in missing}
                missing = []
                total = Counter({k: v for k, v in usage.items() if type(v) is int})
                for child in children:
                    drafts, absent, metered, count, navigation = await write(child)
                    for path, draft in drafts.items():
                        if path in files:
                            draft = join_article_parts(files[path], draft, packet.topics[0])
                        files[path] = draft
                    missing.extend(absent)
                    total.update({k: v for k, v in metered.items() if type(v) is int})
                    calls += count
                    cards.update(navigation)
                usage = total
            if not missing and self.checkpoints is not None:
                await self.checkpoints.put_checkpoint(namespace, packet.key, json.dumps({
                    "paths": paths, "files": {path: b64encode(data).decode() for path, data in files.items()},
                    "table_cards": cards,
                }).encode())
            return files, missing, usage, calls, cards

        batch_timeout = float(getattr(self.settings, "agent_compile_batch_timeout_seconds", 900.0))

        async def write_packet(packet):
            # 超时按**单个 packet** 计：大知识库 packet 数多时，整批串行/并发总耗时
            # 很容易超过 900s，包一层的全局 wait_for 会把已完成包也一起取消。
            # 单包超时后其余包仍继续写入，已完成 checkpoint 保留供下轮复用。
            try:
                return await asyncio.wait_for(write(packet), timeout=batch_timeout)
            except asyncio.TimeoutError as exc:
                raise RuntimeError(
                    f"AGENT_COMPILE_BATCH_TIMEOUT: article writing exceeded {batch_timeout:g}s"
                ) from exc

        results = await asyncio.gather(
            *(write_packet(packet) for packet in packets), return_exceptions=True,
        )
        if cancel:
            cancel.raise_if_cancelled()
        files, usage, completed, missing, work, table_navigation = {}, Counter(), {}, [], [], {}
        calls = 0
        for packet, result in zip(packets, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            drafts, absent, metered, count, cards = result
            files.update(drafts)
            table_navigation.update(cards)
            missing.extend(absent)
            usage.update({key: value for key, value in metered.items() if type(value) is int})
            calls += count
            if not absent:
                completed[packet.key] = list(drafts)
            work.append({"topics": len(packet.topics), "tables": len(packet.tables), "input_bytes": packet.bytes,
                         "calls": count, "missing_drafts": len(absent)})
        titles = set()
        for packet in packets:
            for topic in packet.topics:
                path = topic["path"]
                title, _, body = files[path].partition(b"\n")
                label = title.decode().strip()
                unique = label
                suffix = 1
                while unique.casefold() in titles:
                    suffix += 1
                    scope = topic["title"].split(" · ")[-1]
                    unique = f"{label} — {scope}" if suffix == 2 else f"{label} — {scope} ({suffix})"
                titles.add(unique.casefold())
                files[path] = unique.encode() + b"\n" + body
        files[INDEX_PATH] = composed_index(files, composition)
        return {
            "files": files, "model": model, "model_calls": calls,
            "usage": dict(usage), "gateway_calls": calls, "gateway_usage": dict(usage),
            "elapsed_seconds": round(time.monotonic() - started, 3), "batches": len(packets),
            "writer_implementation_sha256": implementation, "authoring_identity": identity,
            "programmatic_authoring_enabled": True, "programmatic_authoring_batches": len(packets),
            "completed_article_packets": completed, "source_only_articles": missing,
            "table_navigation": table_navigation,
            "direct_writer_draft_work": work, "agent_authoring_calls": 0,
            "sandbox": {"passed": True, "mode": "tool_free"},
        }
