#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""Article writing timeout: queue wait must not consume the per-call budget."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import pydantic

if not hasattr(pydantic, "model_validator"):
    pytest.skip(
        "JonexWiki requires pydantic v2; run engine tests with its own environment",
        allow_module_level=True,
    )

from jonex_wiki.adapters import agent_compile as ac


class _Settings:
    agent_compile_batch_concurrency = 1
    agent_compile_batch_timeout_seconds = 0.15
    agent_compile_turn_max_output_tokens = 1024
    article_reasoning_effort = "off"
    llm_temperature = 0.0
    llm_max_attempts = 2


class _Packet:
    def __init__(self, index):
        self.messages = []
        self.topics = [{
            "path": f"articles/authored/{index}.md",
            "title": f"T{index}",
            "seed": f"seed-{index}",
            "items": [{"kind": "text", "source": "s", "text": "evidence"}],
            "figures": [],
            "followups": [],
        }]
        self.bytes = 1
        self.key = f"key-{index}"
        self.tables = []


class _Gateway:
    def __init__(self, delay):
        self.delay = delay
        self.calls = 0

    async def complete(self, *args, **kwargs):
        self.calls += 1
        await asyncio.sleep(self.delay)
        return {"content": json.dumps({"articles": []}), "usage": {}}


class _View:
    _dir = Path("/tmp/fake-bundle")
    manifest_hash = "manifest-1"

    def read_bytes(self, name):
        if name == "indexes/manifest.json":
            return b'{"files": []}'
        raise FileNotFoundError(name)


def _install(monkeypatch, packet_count, delay, timeout):
    monkeypatch.setattr(
        ac, "prepare_one_writes",
        lambda *args, **kwargs: tuple(_Packet(i) for i in range(packet_count)),
    )
    monkeypatch.setattr(
        ac, "render_one_write",
        lambda packet, text: ({packet.topics[0]["path"]: b"Title\nbody"}, []),
    )
    monkeypatch.setattr(ac, "render_table_cards", lambda packet, text: {})
    monkeypatch.setattr(ac, "composed_index", lambda files, composition: b"index")
    settings = _Settings()
    settings.agent_compile_batch_timeout_seconds = timeout
    gateway = _Gateway(delay)
    compiler = ac.AgentArticleCompiler(gateway, settings)
    return compiler, gateway


async def test_queue_wait_does_not_consume_writing_timeout(monkeypatch):
    # 5 packets serialized on the concurrency slot: total ~0.3s > timeout 0.15s,
    # but each individual writing call is ~0.06s < timeout, so no timeout.
    compiler, gateway = _install(monkeypatch, packet_count=5, delay=0.06, timeout=0.15)
    result = await compiler.compile(
        view=_View(), model="m", tenant_id="t", context_id="kb", run_id="r",
    )
    assert result["model_calls"] == 5
    assert gateway.calls == 5


async def test_single_writing_call_timeout_still_fails(monkeypatch):
    compiler, _gateway = _install(monkeypatch, packet_count=1, delay=0.3, timeout=0.1)
    with pytest.raises(RuntimeError, match="AGENT_COMPILE_BATCH_TIMEOUT"):
        await compiler.compile(
            view=_View(), model="m", tenant_id="t", context_id="kb", run_id="r",
        )
