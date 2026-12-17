"""规制抽取服务：分段 → LLM → 解析 → 草稿（执行计划 §5.4）。

LLM 调用经 llm-gateway（`LOGIC_LLM_*` 级联回落到 `ONTOLOGY_LLM_*`），带 X-Jonex-* 计量头。
`chat` 可注入，便于单测与本地替换。
"""

from __future__ import annotations

import os
import uuid
from typing import Awaitable, Callable, Optional

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.tenant import require_tenant

from ..fact_catalog import build_fact_catalog
from ..regulation_extract import (
    PROMPT_VERSION,
    build_extraction_prompt,
    parse_extraction_response,
    split_regulation_text,
)
from ..ruleset_ir import load_ruleset, ruleset_to_dict, validate_ruleset
from ..domain_package import load_domain_package  # noqa: F401  (类型提示用)
from .config_service import LogicConfigService

ChatFn = Callable[[list[dict]], Awaitable[str]]

def _ensure_rule_source(rule: dict, chunk_text: str, anchor: str) -> None:
    """保证每条规则都有条款原文：模型给了就保留（source 缺省 = 模型），没给就回退定位。"""
    existing = rule.get("rule_source") or {}
    if str(existing.get("quote") or "").strip():
        return
    rule["rule_source"] = _fallback_rule_source(chunk_text, str(rule.get("title") or ""), anchor)


def _fallback_rule_source(chunk_text: str, title: str, anchor: str) -> dict:
    """模型没给条款原文时的回退：在来源段落里挑与规则标题最像的一行。

    判定口径只做"字重叠"（去标点后按 2 字滑动窗口取交集），够用来指向那一句；
    标 source="chunk_line" 是为了让界面能区分"模型给的原文"与"回退定位"。
    """
    lines = [line.strip() for line in (chunk_text or '').splitlines() if line.strip()]
    if not lines:
        return {"quote": "", "locator": anchor or "", "source": "chunk_line"}

    def _bigrams(value: str) -> set[str]:
        cleaned = ''.join(char for char in value if char.isalnum())
        return {cleaned[i:i + 2] for i in range(len(cleaned) - 1)} or {cleaned}

    wanted = _bigrams(title)
    best = max(lines, key=lambda line: len(wanted & _bigrams(line)) if wanted else 0)
    return {
        "quote": best[:200],
        "locator": anchor or "",
        "source": "chunk_line",
    }

DEFAULT_MODEL_ENV = ("LOGIC_LLM_MODEL", "ONTOLOGY_LLM_MODEL")
DEFAULT_HOST_ENV = ("LOGIC_LLM_BINDING_HOST", "ONTOLOGY_LLM_BINDING_HOST")
DEFAULT_KEY_ENV = ("LOGIC_LLM_BINDING_API_KEY", "ONTOLOGY_LLM_BINDING_API_KEY")


def _first_env(names: tuple[str, ...], default: str = "") -> str:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return default


async def default_chat(messages: list[dict], *, tenant_id: str, knowledge_base_id: str) -> str:
    """默认 LLM 调用：走 llm-gateway，带计量头。"""
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        base_url=_first_env(DEFAULT_HOST_ENV, "http://llm-gateway:8787/v1"),
        api_key=_first_env(DEFAULT_KEY_ENV, ""),
        timeout=180.0,
        default_headers={
            "X-Jonex-Tenant-Id": tenant_id,
            "X-Jonex-Kb-Id": knowledge_base_id,
            "X-Jonex-Scene": "logic_regulation_extract",
        },
    )
    response = await client.chat.completions.create(
        model=_first_env(DEFAULT_MODEL_ENV, "deepseek/deepseek-flash"),
        messages=messages,
        temperature=0.0,
        max_tokens=4000,
    )
    return response.choices[0].message.content or ""


class RegulationExtractionService:
    """把规制原文抽成规则草稿。"""

    def __init__(self, config_service: Optional[LogicConfigService] = None) -> None:
        self._config = config_service or LogicConfigService()

    async def extract_draft(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        source_text: str = "",
        *,
        document_id: Optional[str] = None,
        name: Optional[str] = None,
        chat: Optional[ChatFn] = None,
        persist: bool = True,
        max_chunks: int = 20,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        if not document_id and not (source_text or "").strip():
            raise InvalidParameterError(
                message="需要提供 source_text 或 document_id",
                details={"fields": ["source_text", "document_id"]},
            )
        if document_id:
            # 走规则引擎自己的文件表里的解析产物（MinerU/VLM 文本块），而不是让调用方自己贴正文
            from .document_service import LogicDocumentService

            documents = LogicDocumentService()
            await documents.ensure_parsed(tenant_id, document_id)
            parsed = await documents.parsed_text(tenant_id, document_id)
            if not (parsed or "").strip():
                return {"ruleset": None, "stats": {"chunks": 0}, "issues": [
                    {"code": "empty_document_parse", "message": f"文档没有可用的解析正文: {document_id}"},
                ]}
            source_text = parsed
        catalog, constants = await self._config.catalog_for(tenant_id, knowledge_base_id, scope)

        chunks = split_regulation_text(source_text)[:max_chunks]
        if not chunks:
            return {"ruleset": None, "stats": {"chunks": 0}, "issues": [
                {"code": "empty_source", "message": "没有可抽取的条文"},
            ]}

        chat = chat or (lambda messages: default_chat(
            messages, tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
        ))

        rules: list[dict] = []
        issues: list[dict] = []
        seen_ids: set[str] = set()
        for chunk in chunks:
            messages = build_extraction_prompt(catalog, chunk_text=chunk.text, scope=scope)
            raw = await chat(messages)
            parsed, chunk_issues = parse_extraction_response(raw, catalog)
            for issue in chunk_issues:
                issues.append({**issue, "chunk": chunk.index, "anchor": chunk.anchor})
            for index, rule in enumerate(parsed):
                rule_id = str(rule.get("id") or f"EXT-{chunk.index}-{index}")
                while rule_id in seen_ids:
                    rule_id = f"{rule_id}-dup"
                seen_ids.add(rule_id)
                rule["id"] = rule_id
                # 条款原文要**始终**有：模型给不给 rule_source 是随机的（实测同一份文本
                # 两次抽取，一次带 quote 一次不带）。缺了就回退到"这一条最像的原文行"，
                # 并标清楚它是回退结果 —— 审核至少要能点回原文，而不是看到一个空列。
                _ensure_rule_source(rule, chunk.text, chunk.anchor)
                rules.append(rule)

        # 单条结构错误（例如 all 没写 checks）不能拖垮整批：逐条试解析，坏的进 issues。
        valid_rules: list[dict] = []
        for rule in rules:
            try:
                load_ruleset({"id": "probe", "rules": [rule]})
            except InvalidParameterError as exc:
                issues.append({
                    "code": "rule_invalid",
                    "rule_id": rule.get("id"),
                    "message": getattr(exc, "message", str(exc)),
                })
                continue
            valid_rules.append(rule)

        if not valid_rules:
            return {"ruleset": None, "stats": {"chunks": len(chunks), "rules": 0}, "issues": issues}

        # 抽取自评只随元数据走：`extraction_confidence` 不留在规则 dict 里，
        # 否则 round-trip 时会被当成未知字段带进 payload。
        confidences: dict[str, float] = {}
        for rule in valid_rules:
            rule_id = str(rule.get("id") or "")
            confidence = rule.pop("extraction_confidence", None)
            if rule_id and isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
                confidences[rule_id] = float(confidence)

        draft = load_ruleset({
            "id": name or f"extracted-{uuid.uuid4().hex[:8]}",
            "status": "draft",
            "rules": valid_rules,
        })
        gate_issues = validate_ruleset(draft, catalog, constants=constants)

        result: dict = {
            "ruleset": ruleset_to_dict(draft),
            "ruleset_hash": draft.hash(),
            "stats": {
                "chunks": len(chunks),
                "rules": len(draft.rules),
                "invalid": len([i for i in issues if i.get("code") == "rule_invalid"]),
                "unsupported": len([i for i in issues if i.get("code") == "unsupported_clause"]),
                "gate_issues": len(gate_issues),
                "prompt_version": PROMPT_VERSION,
            },
            "issues": issues,
            "gate_issues": gate_issues,
        }

        if persist:
            row = await self._config.persist_extracted_draft(
                tenant_id, knowledge_base_id, scope, draft, name=name,
                source={
                    "document_id": document_id or "",
                    "document_name": name or "",
                    "prompt_version": PROMPT_VERSION,
                    # 逐条抽取自评（rule_id → 0~1）；没自评的规则不出现
                    "confidences": confidences,
                },
            )
            result["regulation_id"] = row.get("id")
        return result
