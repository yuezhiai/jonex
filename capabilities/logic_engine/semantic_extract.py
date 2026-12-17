"""语义抽取档：把解析文本（VLM 图片描述 / 散文式条文）抽成目录内的事实。

为什么单独一档：`reader` 只做确定性标签读取（「标签：值」），对「图片描述：…」这种散文无能为力；
而多模态解析产出的恰恰是散文。这一档把「读事实」从确定性匹配升级为模型抽取，**仍然只输出目录内的事实**：

- 路径必须在 `fact_catalog` 里，否则丢弃并记账（不允许模型编造事实）
- 值按目录声明类型归一（number/boolean/date），转不了就进 skipped，不猜
- 每条事实必须带原文片段（quote）作为证据，空 quote 视为无效
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Awaitable, Callable, Optional

from .fact_catalog import FactCatalog
from .fact_derivation import _as_date
from .reader import ReaderResult, _coerce
from .ruleset_eval import FactObservation

SEMANTIC_READER_PROFILE = "semantic-v1"
SCENE = "logic_fact_extract"

#: 单次 prompt 的正文上限（字符）。超过就切片：曾经硬截 12000，法规 PDF（20k+）尾部事实直接丢
CHUNK_CHARS_ENV = "LOGIC_FACT_EXTRACT_CHUNK_CHARS"
DEFAULT_CHUNK_CHARS = 12000

ChatFn = Callable[[list[dict]], Awaitable[str]]


def build_prompt(catalog: FactCatalog, *, text: str) -> list[dict]:
    lines = []
    for entry in catalog.entries:
        title = f"（{entry.title}）" if entry.title else ""
        lines.append(f"- {entry.path} : {entry.value_type}{title}")
    system = (
        "你是标签事实抽取器。从下面的解析文本里抽取事实，输出严格 JSON。\n"
        "只允许使用下列事实路径（不在清单里的路径一律丢弃）：\n" + "\n".join(lines) + "\n"
        "输出格式：{\"facts\": [{\"path\": 路径, \"value\": 值, \"confidence\": 0~1, \"quote\": 原文片段}]}\n"
        "规则：\n"
        "1) 文本里没有明确依据的事实不要输出；宁可少抽，不要猜测。\n"
        # 真标签核对发现的主要问题是**漏抽**（VLM 写了「净含量10克*30粒」，net_content 却没抽出来），
        # 所以补一条正向召回要求。注意：它必须写成**一行完整字符串**再加逗号，
        # 否则会把上一行的事实清单拼接吃掉（第一次改就踩了：prompt 里只剩一条事实路径）。
        "1b) 反过来，文本里明确写了的数值都要抽：数量加单位（如「净含量 10克*30粒」）、日期、"
        "属性名、配料表、致敏原提示、字符高度，只要能对上目录路径就不要漏。\n"
        "2) 值按类型写：number 写数字，boolean 写 true/false，date 写 YYYY-MM-DD，字符串照抄。\n"
        "3) quote 必须是文本里原样出现的片段，用来做证据；不能为空。\n"
        "4) 同一路径只输出一次。\n"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "解析文本：\n" + (text or "")[:12000]},
    ]


def _extract_json(raw: str) -> Optional[dict]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"```\s*$", "", text).strip()
    try:
        payload = json.loads(text)
        return payload if isinstance(payload, dict) else None
    except Exception:
        pass
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        try:
            payload = json.loads(text[start:end + 1])
            return payload if isinstance(payload, dict) else None
        except Exception:
            return None
    return None


def payload_to_result(
    payload: Optional[dict], catalog: FactCatalog, *, document_input_id: str = "", content_sha256: str = "",
    text: str = "", source: str = "",
) -> ReaderResult:
    """把模型返回的 facts 校验成观测；非法路径 / 转不了的值 / 缺证据都记账。"""
    allowed = {entry.path: entry for entry in catalog.entries}
    observations: list[FactObservation] = []
    evidence: list[dict] = []
    skipped: list[dict] = []
    if not payload:
        return ReaderResult(observations=(), evidence=(), skipped=({"path": "", "reason": "模型输出不是合法 JSON"},))

    seen: set[str] = set()
    for item in payload.get("facts") or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if path not in allowed:
            skipped.append({"path": path, "reason": "路径不在事实目录内"})
            continue
        if path in seen:
            continue
        quote = str(item.get("quote") or "").strip()
        if not quote or (text and quote[:40] not in text):
            skipped.append({"path": path, "reason": "缺少可核对的原文依据"})
            continue
        value_type = allowed[path].value_type
        raw_value = item.get("value")
        if value_type == "date":
            # 真标签踩过：模型把「见包装喷码处」写进 production_date，占了位置又阻塞反向派生。
            # 日期类事实必须是可解析的日期，否则不进账本（原文交给 see_package_note 那类路径）。
            day = _as_date(raw_value)
            if day is None:
                skipped.append({
                    "path": path,
                    "raw_value": str(raw_value),
                    "reason": "不是有效日期（占位说明或非日期文本）",
                })
                continue
            raw_value = day.isoformat()
        if isinstance(raw_value, bool):
            value: Any = raw_value
        elif isinstance(raw_value, (int, float)):
            value = _coerce(str(raw_value), value_type)
        else:
            value = _coerce(str(raw_value), value_type)
        if value is None:
            skipped.append({"path": path, "raw_value": str(raw_value), "reason": f"值不能转成 {value_type}"})
            continue
        confidence = item.get("confidence")
        confidence = float(confidence) if isinstance(confidence, (int, float)) else 0.8
        seen.add(path)
        observations.append(
            FactObservation(path=path, value=value, confidence=max(0.0, min(1.0, confidence)), qualified=True),
        )
        evidence.append({
            "document_input_id": document_input_id,
            "content_sha256": content_sha256,
            "source": source or SEMANTIC_READER_PROFILE,
            "confidence": max(0.0, min(1.0, confidence)),
            "locator": {"kind": "text", "text_span": {"quote": quote[:200]}},
            "fact_path": path,
        })
    return ReaderResult(observations=tuple(observations), evidence=tuple(evidence), skipped=tuple(skipped))


async def default_chat(messages: list[dict], *, tenant_id: str, knowledge_base_id: str) -> str:
    """复用抽取链的 chat 客户端：凭据、模型、计量头都在那里配好了。

    单独再实现一份的代价是真实的：第一版自己读 `LLMGW_API_KEY`/`GATEWAY_API_KEY`，
    结果网关按 401 拒掉，worker 重试三次后 job 挂掉 —— 而抽取链一直好好的。
    """
    from .services.extraction_service import default_chat as extraction_chat

    return await extraction_chat(messages, tenant_id=tenant_id, knowledge_base_id=knowledge_base_id)


def chunk_text(text: str, limit: int) -> list[str]:
    """按行切片，尽量不切断一行（切在行边界上，quote 校验才不会误伤）。"""
    body = text or ""
    limit = max(1000, int(limit or DEFAULT_CHUNK_CHARS))
    if len(body) <= limit:
        return [body]
    chunks: list[str] = []
    buffer: list[str] = []
    size = 0
    for line in body.splitlines(keepends=True):
        if size + len(line) > limit and buffer:
            chunks.append("".join(buffer))
            buffer, size = [], 0
        # 单行超长（表格/无换行文本）时也要切，否则永远塞不进一片
        while len(line) > limit:
            chunks.append(line[:limit])
            line = line[limit:]
        buffer.append(line)
        size += len(line)
    if buffer:
        chunks.append("".join(buffer))
    return chunks


async def extract_facts(
    text: str,
    catalog: FactCatalog,
    *,
    tenant_id: str = "",
    knowledge_base_id: str = "",
    document_input_id: str = "",
    content_sha256: str = "",
    chat: Optional[ChatFn] = None,
    source: str = "",
) -> ReaderResult:
    """散文 → 事实。模型只负责「看得懂」，校验与归一仍在本模块。

    长文本按行切片逐片抽取再合并：早先整段硬截 12000 字符，
    法规类 PDF（20k+ 字符，实测 GB7718/GB28050 都是）尾部事实会被静默丢掉。
    """
    chat = chat or (lambda messages: default_chat(
        messages, tenant_id=tenant_id, knowledge_base_id=knowledge_base_id,
    ))
    limit = int(os.getenv(CHUNK_CHARS_ENV, DEFAULT_CHUNK_CHARS) or DEFAULT_CHUNK_CHARS)
    results: list[ReaderResult] = []
    for chunk in chunk_text(text, limit):
        raw = await chat(build_prompt(catalog, text=chunk))
        results.append(payload_to_result(
            _extract_json(raw), catalog,
            document_input_id=document_input_id,
            content_sha256=content_sha256,
            text=chunk, source=source,
        ))
    return _merge_results(results)


def _merge_results(results: list[ReaderResult]) -> ReaderResult:
    """多片结果合并：同一路径只留首片（先读到的是更靠前的原文），其余记 skipped。"""
    if len(results) == 1:
        return results[0]
    observations: list[FactObservation] = []
    evidence: list[dict] = []
    skipped: list[dict] = []
    seen: set[str] = set()
    for result in results:
        for observation in result.observations:
            if observation.path in seen:
                skipped.append({
                    "path": str(observation.path),
                    "reason": "同一路径在后续切片中重复出现（保留首片）",
                })
                continue
            seen.add(str(observation.path))
            observations.append(observation)
        for item in result.evidence:
            path = str(item.get("fact_path") or "")
            if path and path not in seen:
                continue
            evidence.append(item)
        skipped.extend(result.skipped)
    return ReaderResult(
        observations=tuple(observations), evidence=tuple(evidence), skipped=tuple(skipped),
    )
