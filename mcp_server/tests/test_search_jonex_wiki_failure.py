"""MCP 检索工具：jonex_wiki 全部 KB 引擎故障不再作为成功结果返回。"""
from unittest.mock import AsyncMock

import pytest

from mcp_server import tools


def _payload(kb_ids, outcomes):
    return {
        "source": "none",
        "answer": "jonex_wiki 检索服务暂时不可用",
        "references": [],
        "incomplete": True,
        "knowledge_base_ids": kb_ids,
        "query_outcomes": outcomes,
    }


def _outcome(kb_id, stop_reason):
    return {
        "kb_id": kb_id,
        "incomplete": stop_reason != "answered",
        "stop_reason": stop_reason,
    }


@pytest.mark.parametrize("action", ["search_mix", "search_jonex_wiki"])
def test_all_requested_wiki_engine_errors_raise_32000(action):
    payload = _payload(
        ["wiki_1", "wiki_2"],
        [_outcome("wiki_1", "engine_error"), _outcome("wiki_2", "engine_error")],
    )
    with pytest.raises(tools.McpToolError) as exc_info:
        tools._postprocess_invoke_payload(
            payload, action, "tenant_jonex_demo", degraded_as_error=False,
        )
    assert exc_info.value.code == -32000
    assert exc_info.value.message == "知识库服务暂不可用"


def test_partial_wiki_engine_error_is_passed_through():
    payload = _payload(
        ["wiki_1", "wiki_2"],
        [_outcome("wiki_1", "engine_error"), _outcome("wiki_2", "answered")],
    )
    result = tools._postprocess_invoke_payload(
        payload, "search_mix", "tenant_jonex_demo", degraded_as_error=False,
    )
    assert result is payload


def test_requested_kb_outside_outcomes_prevents_all_failed_verdict():
    payload = _payload(
        ["wiki_1", "other"],
        [_outcome("wiki_1", "engine_error")],
    )
    result = tools._postprocess_invoke_payload(
        payload, "search_mix", "tenant_jonex_demo", degraded_as_error=False,
    )
    assert result is payload


@pytest.mark.parametrize("stop_reason", ["empty_kb", "answered"])
def test_empty_or_answered_wiki_is_not_engine_failure(stop_reason):
    payload = _payload(
        ["wiki_1"],
        [_outcome("wiki_1", stop_reason)],
    )
    result = tools._postprocess_invoke_payload(
        payload, "search_mix", "tenant_jonex_demo", degraded_as_error=False,
    )
    assert result is payload


def test_all_outcomes_engine_error_without_kb_list_is_failure():
    payload = _payload([], [_outcome("wiki_1", "engine_error")])
    with pytest.raises(tools.McpToolError) as exc_info:
        tools._postprocess_invoke_payload(
            payload, "search_jonex_wiki", "tenant_jonex_demo", degraded_as_error=False,
        )
    assert exc_info.value.code == -32000


def test_other_action_is_not_remapped():
    payload = _payload(["wiki_1"], [_outcome("wiki_1", "engine_error")])
    result = tools._postprocess_invoke_payload(
        payload, "search_llmwiki", "tenant_jonex_demo", degraded_as_error=False,
    )
    assert result is payload


@pytest.mark.asyncio
async def test_call_gateway_ext_maps_all_wiki_engine_errors_to_tool_error():
    payload = _payload(["wiki_1"], [_outcome("wiki_1", "engine_error")])
    client = AsyncMock()
    resp = AsyncMock()
    resp.raise_for_status = lambda: None
    resp.json = lambda: {
        "code": 0,
        "message": "success",
        "request_id": "rid-1",
        "data": payload,
    }
    client.post = AsyncMock(return_value=resp)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(tools, "get_http_client", AsyncMock(return_value=client))
        with pytest.raises(tools.McpToolError) as exc_info:
            await tools.call_gateway_ext(
                "search_jonex_wiki", "tenant_jonex_demo", "key-1", {"query": "q"},
            )
    assert exc_info.value.code == -32000
