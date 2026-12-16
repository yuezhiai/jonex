#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""钉住引擎 LLM 重试预算的配置入口（2026-12-14）。

编译写作此前显式传 `max_attempts=1`：一次 DNS/502 就让整批编译失败，日志里表现为
`llm complete 重试耗尽(... 尝试 1 次)`。现在改为读 `LLM_MAX_ATTEMPTS`（默认 2 = 首次 +
一次重试，仍受 60s 单次超时与 900s 批次预算约束）。
"""

import pytest
import pydantic

if not hasattr(pydantic, "field_validator") or not hasattr(pydantic, "model_validator"):
    pytest.skip(
        "JonexWiki Settings requires pydantic v2; run engine tests with its own environment",
        allow_module_level=True,
    )

pydantic_settings = pytest.importorskip("pydantic_settings")
from pydantic import ValidationError

from jonex_wiki.infra.settings import Settings


@pytest.fixture(autouse=True)
def _required_env(monkeypatch):
    """`Settings` 对 API key 做 fail-fast；单测给一个占位值即可。"""
    monkeypatch.setenv("JONEX_WIKI_API_KEY", "test-key")


def test_default_llm_max_attempts_is_two(monkeypatch):
    monkeypatch.delenv("LLM_MAX_ATTEMPTS", raising=False)
    assert Settings().llm_max_attempts == 2


def test_llm_max_attempts_env_override(monkeypatch):
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "3")
    assert Settings().llm_max_attempts == 3


def test_llm_max_attempts_rejects_out_of_range(monkeypatch):
    monkeypatch.setenv("LLM_MAX_ATTEMPTS", "4")
    with pytest.raises(ValidationError):
        Settings()
