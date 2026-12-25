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
    _SCHEMA, _packet, article_fingerprint, article_relocation_basis, join_article_parts,
    prepare_one_writes, relocate_article, render_one_write, render_table_cards, split_packet, unreturned_topics,
)
from jonex_wiki.domain.engine.compile.understanding import SOURCE_CLAIM_RULE
from jonex_wiki.infra.gateway import GwModelNotConfigured, GwOutputTooLong, GwUpstreamRejected
from jonex_wiki.kernel.errors import CompileModelUnavailable
from jonex_wiki.kernel.telemetry import count_work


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
    def writer_implementation_sha(self):
        """Identity of the prompt, rendering and article reuse contract."""
        digest = hashlib.sha256()
        for relative in ("adapters/agent_compile.py", "domain/engine/compile/one_write_authoring.py",
                         "domain/engine/compile/article_material.py", "domain/engine/compile/article_composition.py",
                         "domain/engine/compile/composition_schema.py", "domain/reading/article_links.py",
                         "domain/query/thinking.py"):
            digest.update(hashlib.sha256((_ROOT / relative).read_bytes()).digest())
        digest.update(json.dumps([getattr(self.settings, "article_reasoning_effort", "off"),
                                  getattr(self.settings, "llm_temperature", 0.0)]).encode())
        return digest.hexdigest()

    @property
    def implementation_sha(self):
        """Compile dependency identity, including effective material and publication."""
        digest = hashlib.sha256(self.writer_implementation_sha.encode())
        for relative in ("domain/engine/compile/quantity_edits.py", "domain/engine/compile/effective_material.py",
                         "domain/engine/compile/fact_comparison.py", "domain/engine/compile/fact_decisions.py",
                         "domain/engine/compile/fact_changes.py", "domain/engine/compile/publication_projection.py",
                         "domain/reading/authored_edits.py"):
            digest.update(hashlib.sha256((_ROOT / relative).read_bytes()).digest())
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
        implementation = self.writer_implementation_sha
        # Effective material is regenerated and each article's fingerprint
        # includes the actual evidence, coordinates, figures and table cards.
        # Changes to edit reading or publication therefore invalidate the
        # compile dependency without invalidating unrelated writer output.
        identity = hashlib.sha256(json.dumps((implementation, model, composition.writer_identity(),
                                              article_preference)).encode()).hexdigest()
        namespace = "article-packets-" + hashlib.sha256(
            f"{tenant_id}:{context_id}:{view.manifest_hash}:{identity}".encode()).hexdigest()[:24]
        registered = json.loads(view.read_bytes("indexes/manifest.json"))["files"]
        from copy import deepcopy
        from jonex_wiki.domain.engine.compile.effective_material import writer_material
        effective = None
        if registered:
            # An empty manifest has no material to compare or rewrite.
            snapshot = getattr(previous_view, "_records", None)
            if snapshot is None:
                snapshot = {"facts": getattr(previous_view, "facts", {})}
            effective = await asyncio.to_thread(writer_material, view, {}, deepcopy(snapshot))
        if effective:
            namespace += "-" + hashlib.sha256(repr(effective).encode()).hexdigest()[:12]
        if self.checkpoints is not None:
            self._namespaces.add(namespace)
        previous = {}
        retained = {}
        retained_cards = {}
        subjects = {}
        prior_subjects = {}
        if previous_view is not None:
            try:
                previous = json.loads(previous_view.read_bytes("compile_agent.json"))
                if previous.get("authoring_identity") == identity:
                    retained = previous.get("completed_article_packets") or {}
                    prior_subjects = previous.get("article_subjects") or {}
                    retained_cards = previous.get("table_navigation") or {}
            except (OSError, KeyError, ValueError, TypeError):
                pass
        packets = await asyncio.to_thread(
            lambda: tuple(prepare_one_writes(Path(bundle), registered=registered, preference=preference,
                                             combine=composition.articles != "item", effective=effective,
                                             organization=composition.articles if composition.plan else "auto",
                                             cross_source=bool(composition.plan and composition.plan.cross_source),
                                             object_field=composition.plan.object_field if composition.plan else "",
                                             previous=previous.get("article_anchors", {})))
        )
        organization = [composition.articles, composition.plan.object_field if composition.plan else "",
                        bool(composition.plan and composition.plan.cross_source)]
        if (getattr(previous_view, "protect_regrouping", None) and
                previous.get("article_organization", ["auto", "", False]) != organization):
            await asyncio.to_thread(previous_view.protect_regrouping,
                                    {topic["path"] for packet in packets for topic in packet.topics})
        prior_stamps = previous.get("article_fingerprints", {}) if previous.get("authoring_identity") == identity else {}
        stamps, source_stamps = {}, {}
        relocation_bases = {}
        prior_bases = previous.get("article_relocation_bases", {}) if prior_stamps else {}
        prior_table_stamps = (previous.get("table_navigation_fingerprints", {})
                              if previous.get("authoring_identity") == identity else {})
        table_cards = {card["id"]: card for packet in packets for card in packet.tables}
        table_stamps = {tid: hashlib.sha256(json.dumps(card, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                        for tid, card in table_cards.items()}
        unchanged_edited = set()
        prior_sources = previous.get("article_source_fingerprints", prior_stamps) if prior_stamps else {}
        by_source = {}
        for edit in getattr(previous_view, "facts", {}).values():
            by_source.setdefault(edit["source_id"], set()).add(edit["path"])
        for packet in packets:
            for topic in packet.topics:
                linked = {item["table_id"] for item in topic["items"] if "table_id" in item}
                cards = [table_cards[tid] for tid in sorted(linked) if tid in table_cards]
                def stamp(prior=False):
                    return hashlib.sha256(json.dumps(
                        [article_fingerprint(topic, prior=prior), cards],
                        ensure_ascii=False, sort_keys=True).encode()).hexdigest()

                path = topic["path"]
                stamps[path] = stamp()
                if basis := article_relocation_basis(topic):
                    relocation_bases[path] = basis
                # A previously published correction already covers this change. Replaying
                # it over its automatic parent avoids a second, conflicting model rewrite.
                edited = {item["source"] for item in topic["items"] if "_prior_text" in item}
                source_stamps[path] = stamp(prior=True) if edited else stamps[path]
                if (edited and prior_sources.get(path) == source_stamps[path]
                        and all(by_source.get(source) == {path} for source in edited)):
                    unchanged_edited.add(path)
        slots = asyncio.Semaphore(max(1, getattr(self.settings, "agent_compile_batch_concurrency", 4)))
        max_output = getattr(self.settings, "agent_compile_turn_max_output_tokens", 65_536)
        batch_timeout = float(getattr(self.settings, "agent_compile_batch_timeout_seconds", 900.0))

        async def write(packet, requests, *, format_retry=False):
            paths = [topic["path"] for topic in packet.topics]
            if cancel:
                cancel.raise_if_cancelled()
            if packet.topics and not packet.tables and all(
                    item["kind"] == "image" for topic in packet.topics for item in topic["items"]):
                files, missing = render_one_write(packet, "{}")
                return files, missing, {}, 0, {}
            if retained.get(packet.key) == paths and all(t["id"] in retained_cards for t in packet.tables):
                try:
                    cards = {table["id"]: retained_cards[table["id"]] for table in packet.tables
                             if table["id"] in retained_cards}
                    subjects.update({p: prior_subjects[p] for p in paths if p in prior_subjects})
                    return {path: previous_view.read_bytes(path) for path in paths}, [], {}, 0, cards
                except (OSError, KeyError, ValueError):
                    pass
            if self.checkpoints is not None:
                try:
                    saved = json.loads(await self.checkpoints.get_checkpoint(namespace, packet.key))
                    if saved.get("paths") == paths:
                        subjects.update(saved.get("subjects") or {})
                        return ({path: b64decode(saved["files"][path], validate=True) for path in paths},
                                [], {}, 0, saved.get("table_cards") or {})
                except (AttributeError, KeyError, OSError, TypeError, ValueError):
                    pass
            overflow = False
            async with slots, self.model_slots or nullcontext():
                if cancel:
                    cancel.raise_if_cancelled()
                try:
                    messages = packet.messages
                    if format_retry:
                        system, *rest = messages
                        messages = [{**system, "content": system["content"] + (
                            " Return a single complete article object with id 1 for this topic."
                            " Keep all the evidence numbers in their original numbering."
                            " Use separate sections within the article instead of creating separate articles."
                            " The articles array must contain that article with its title and nonempty sections.")}, *rest]
                    if composition.plan and composition.plan.layout == "comparison":
                        # A user-selected template is a formatting requirement. Keep
                        # source data and user-provided field names in the user message.
                        system, *rest = messages
                        messages = [{**system, "content": system["content"] + (
                            " Required output format for this run: a comparison article."
                            " For two or more comparable observations, put the comparison in"
                            " a single section's text as a GitHub Markdown table, with a separate"
                            " header, separator, and data rows, each on its own line."
                            " Use columns for the quantities, dates or entities being compared."
                            " Include the supporting evidence IDs in that section's evidence list."
                            " Do not repeat the rows in prose or invent a missing comparator."
                            " Do not duplicate a linked editable grid.")}, *rest]
                    # Start the batch timeout only after acquiring the model slots.
                    request = {
                        "article_paths": paths,
                        "source_ids": sorted({item["source"] for topic in packet.topics for item in topic["items"]}
                                             | {table["source_id"] for table in packet.tables}),
                        "table_ids": [table["id"] for table in packet.tables],
                        "evidence_rows": sum(len(topic["items"]) for topic in packet.topics),
                        "output_limit": max_output,
                        "input_bytes": sum(len(message["content"].encode()) for message in messages),
                        **({"format_retry": True} if format_retry else {}),
                    }
                    requests.append(request)
                    response = await asyncio.wait_for(
                        self.gateway.complete(
                            messages, scene="jonex_wiki_source_understanding", tenant_id=tenant_id,
                            kb_id=context_id, trace_id=f"compile:{run_id}", model=model, schema=_SCHEMA,
                            max_tokens=max_output, **reasoning,
                            request_timeout=min(
                                batch_timeout, getattr(self.settings, "agent_compile_batch_idle_seconds", 60)
                            ),
                            max_attempts=getattr(self.settings, "llm_max_attempts", 2),
                            compile_phase="writing",
                        ),
                        timeout=batch_timeout,
                    )
                    text, usage = response.get("content") or "", response.get("usage") or {}
                    request["finish_reason"] = response.get("finish_reason") or "returned"
                except asyncio.TimeoutError as exc:
                    raise RuntimeError(
                        f"AGENT_COMPILE_BATCH_TIMEOUT: article writing exceeded {batch_timeout:g}s"
                    ) from exc
                except GwOutputTooLong as error:
                    overflow = True
                    request["finish_reason"] = "length"
                    text, usage = "", error.usage or {}
                except GwModelNotConfigured as error:
                    raise CompileModelUnavailable(str(error)) from error
                except GwUpstreamRejected as error:
                    if error.model_unavailable:
                        raise CompileModelUnavailable(str(error)) from error
                    if not error.context_too_large:
                        raise
                    overflow = True
                    request["finish_reason"] = "context_limit"
                    text, usage = "", {}
                request["completion_tokens"] = usage.get("completion_tokens", usage.get("output_tokens"))
            files, missing = render_one_write(
                packet, text, subjects=subjects,
                section_order=composition.plan.sections if composition.plan else (),
                comparison=bool(composition.plan and composition.plan.layout == "comparison"),
            )
            cards = render_table_cards(packet, text)
            request["missing_drafts"] = len(missing)
            for path in missing:
                subjects.pop(path, None)
            retry_format = (not overflow and missing and len(packet.topics) == 1 and not format_retry)
            children = ([packet] if retry_format else split_packet(packet, preference) if overflow
                        else unreturned_topics(packet, missing, preference))
            calls = 1
            if children:
                files = {path: data for path, data in files.items() if path not in missing}
                missing = []
                total = Counter({k: v for k, v in usage.items() if type(v) is int})
                for child in children:
                    drafts, absent, metered, count, navigation = await write(child, requests, format_retry=bool(retry_format))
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
                    "table_cards": cards, "subjects": {p: subjects[p] for p in paths if p in subjects},
                }).encode())
            return files, missing, usage, calls, cards

        async def write_packet(packet):
            prior, relocated, requests = {}, [], []
            # Reuse each independently grounded article, irrespective of packet
            # boundaries. A missing or ambiguous old dependency rewrites that topic.
            for topic in packet.topics:
                path = topic["path"]
                if path not in prior_stamps:
                    continue
                try:
                    if path in unchanged_edited or prior_stamps[path] == stamps[path]:
                        prior[path] = previous_view.read_bytes(path)
                    elif path in prior_bases and path in relocation_bases:
                        draft = relocate_article(previous_view.read_bytes(path), topic,
                                                 prior_bases[path], relocation_bases[path])
                        if draft is not None:
                            prior[path] = draft
                            relocated.append(path)
                except (OSError, KeyError, ValueError):
                    pass
            subjects.update({p: prior_subjects[p] for p in prior if p in prior_subjects})
            changed = [topic for topic in packet.topics if topic["path"] not in prior]
            needed = {item["table_id"] for topic in changed for item in topic["items"] if "table_id" in item}
            cards = {t["id"]: retained_cards[t["id"]] for t in packet.tables if t["id"] in retained_cards
                     and prior_table_stamps.get(t["id"]) == table_stamps[t["id"]]}
            tables = [table for table in packet.tables if table["id"] in needed or table["id"] not in cards]
            if changed or tables:
                work = packet if changed == packet.topics and tables == packet.tables else _packet(changed, tables, preference)
                fresh, absent, usage, count, new_cards = await write(work, requests)
                cards.update(new_cards)
            else:
                fresh, absent, usage, count = {}, [], {}, 0
            return {**prior, **fresh}, absent, usage, count, cards, requests, list(prior), relocated

        results = await asyncio.gather(
            *(write_packet(packet) for packet in packets), return_exceptions=True,
        )
        if cancel:
            cancel.raise_if_cancelled()
        files, usage, completed, missing, work, table_navigation = {}, Counter(), {}, [], [], {}
        calls = 0
        reused_paths = set()
        for packet, result in zip(packets, results, strict=True):
            if isinstance(result, BaseException):
                raise result
            drafts, absent, metered, count, cards, requests, reused, relocated = result
            reused_paths.update(reused)
            files.update(drafts)
            table_navigation.update(cards)
            missing.extend(absent)
            usage.update({key: value for key, value in metered.items() if type(value) is int})
            calls += count
            if not absent:
                completed[packet.key] = list(drafts)
            work.append({"topics": len(packet.topics), "tables": len(packet.tables), "input_bytes": packet.bytes,
                         "calls": count, "missing_drafts": len(absent),
                         "reused_article_paths": reused, "relocated_article_paths": relocated,
                         "model_requests": requests,
                         "request_input_bytes": sum(request["input_bytes"] for request in requests)})
            count_work("compile_writing_articles_reused", len(reused))
            count_work("compile_writing_articles_relocated", len(relocated))
            count_work("compile_writing_model_requests", len(requests))
            count_work("compile_writing_topics_requested", sum(len(request["article_paths"]) for request in requests))
            count_work("compile_writing_request_input_bytes", work[-1]["request_input_bytes"])
        titles = set()
        all_topics = [topic for packet in packets for topic in packet.topics]
        # A new draft with a colliding title must not rename a retained article.
        for topic in sorted(all_topics, key=lambda topic: topic["path"] not in reused_paths):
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
        from jonex_wiki.domain.engine.compile.article_composition import navigation_settings
        sources = {topic["path"]: topic.get("source_label", "") for packet in packets for topic in packet.topics}
        if composition.plan:
            files[INDEX_PATH] = composed_index(files, composition, subjects, sources, view=view)
        else:
            files[INDEX_PATH] = composed_index(files, composition, subjects, sources)
        return {
            "files": files, "model": model, "model_calls": calls,
            "usage": dict(usage), "gateway_calls": calls, "gateway_usage": dict(usage),
            "elapsed_seconds": round(time.monotonic() - started, 3), "batches": len(packets),
            "writer_implementation_sha256": implementation, "authoring_identity": identity,
            "compile_dependency_sha256": self.implementation_sha,
            "programmatic_authoring_enabled": True, "programmatic_authoring_batches": len(packets),
            "article_sources": sources,
            "article_organization": organization,
            **({"article_navigation": navigation_settings(composition)} if composition.plan else {}),
            "article_anchors": {t["path"]:t["anchors"] for packet in packets for t in packet.topics},
            "article_fingerprints": {path:value for path,value in stamps.items() if path not in missing},
            "article_source_fingerprints": {p: v for p, v in source_stamps.items() if p not in missing},
            "article_relocation_bases": {p: v for p, v in relocation_bases.items() if p not in missing},
            "article_inputs": {
                topic["path"]: sorted({record for item in topic["items"]
                                       for record in (item.get("records") or [item.get("table_id") or item["path"]])})
                for packet in packets for topic in packet.topics
            },
            "completed_article_packets": completed, "source_only_articles": missing,
            "table_navigation": table_navigation, "article_subjects": subjects,
            "table_navigation_fingerprints": {tid: stamp for tid, stamp in table_stamps.items()
                                              if tid in table_navigation},
            "direct_writer_draft_work": work, "agent_authoring_calls": 0,
            "sandbox": {"passed": True, "mode": "tool_free"},
        }
