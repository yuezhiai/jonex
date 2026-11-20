"""content 组装与长度预算（spec §5.7 / D5）。纯函数，token 计数由调用方注入。

**为什么 token 计数要注入**：真实现走 `domain/chunk/tokenizer.py::count_tokens`，
它**可能返回 `None`**（tiktoken 离线不可用时降级，P2 spec §11）。把它做成参数，
这段逻辑的两种口径（有编码 / 无编码）就能用同一批用例覆盖 —— 而不是等真机
跑出超限才发现降级路径没走过。

⚠ 无编码时的口径是**跳过检查、放行**，与 P2 逐字一致（`text_packer.py:365` 的
`if n is not None and n > max_tokens`）。**不要**在这里另发明一套字符预算。
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

# P2 不变量 4 的红线
DEFAULT_BUDGET = 1200

_FENCE = re.compile(r"```[a-zA-Z]*\s*\n(.*?)```", re.DOTALL)


@dataclass(frozen=True)
class ComposeResult:
    """`text is None` ⇒ 调用方保留原 content（三种降级各有一种 `degraded`）。"""

    text: str | None
    # 用 `Literal` 而不是裸 `str`：Task 7 会按这个值分支，写错（如 `"nojson"`）
    # 在裸 `str` 下**能编译也能跑**，只是静默走错分支。
    degraded: Literal["full", "no_json", "abandoned", "empty_reply"]


def _split_reply(reply: str) -> tuple[str, str | None]:
    """把回复切成 `(自然语言段, JSON 段或 None)`。

    取**最后一个** fenced block 作 JSON：模型常把推理/说明也放进 fence，
    而结构化数据按 prompt 要求在后半段。没有 fence 时整段当自然语言 ——
    格式不整齐不该让内容丢掉（有内容比格式整齐重要）。

    ⚠ **切法是「只摘掉最后那一段围栏」**（2026-09-24 实施期两次订正）：
    - 最初写的是 `re.sub` 删光**全部**围栏 —— 「推理围栏 + JSON 围栏」这种（prompt 明确
      允许的）形态会让自然语言段变成**空串**、content 只剩 JSON，**却仍报 `degraded="full"`**。
    - 第一次改成 `reply[: last.start()]` 后仍不完整：**围栏之后的收尾文字同样被静默丢掉**
      （`` ```json {…} ``` `` + 「图中纵轴为容值变化率。」→ 那句话没了），报的还是 `full`。
      **两次都是同一类失败**：正文没了、信号还说没降级。
    - 所以两侧都要收：`reply[: start] + reply[end:]`。围栏**之外**的一切
      （更早的围栏、收尾的句子）原样留在自然语言段 —— 这才与本函数 docstring 的承诺、
      以及「坏 JSON ⇒ 退回整段原文」那个分支的口径真正一致。
    """
    matches = list(_FENCE.finditer(reply))
    if not matches:
        stripped = reply.strip()
        # 裸 JSON（模型没加 fence）也认：整段就是个合法 JSON 对象时直接当 JSON 段
        if stripped.startswith("{"):
            try:
                json.loads(stripped)
            except ValueError:
                return reply.strip(), None
            return "", stripped
        return reply.strip(), None

    last = matches[-1]
    candidate = last.group(1).strip()
    try:
        json.loads(candidate)
    except ValueError:
        # JSON 段不合法 ⇒ **退回整段原文**，不是丢掉它
        return reply.strip(), None
    # 围栏**两侧**都留下：掐头留尾同样是「正文没了、信号还说 full」
    prose = (reply[: last.start()] + reply[last.end() :]).strip()
    return prose, candidate


def _fits(text: str, budget: int, count_tokens: Callable[[str], int | None]) -> bool:
    """`count_tokens` 返回 `None` = **编码不可用**（离线降级，tokenizer.py 的 `_load`）。

    此时**跳过检查、放行** —— 与 P2 的既有口径一致（`text_packer.py:365` 的
    `if n is not None and n > max_tokens`）：编码不可用时那条 1200-token 断言整条跳过，
    `oversize_text_chunks` 因此恒为 0，读它前要先看 `tokenizer_available`。
    **不在降级路径上另发明一套字符预算** —— 两套口径会让「超限」的含义分叉。
    """
    n = count_tokens(text)
    return n is None or n <= budget


def compose(
    reply: str, *, budget: int = DEFAULT_BUDGET, count_tokens: Callable[[str], int | None]
) -> ComposeResult:
    """把 VLM 回复组装成可写回的 content，并守住 token 预算。"""
    if not reply or not reply.strip():
        # **思考没关的指纹**（spec §6.5）：HTTP 200 + 空正文。
        # 绝不写空串进库 —— 空 content 会让这条 chunk 静默变成「不进检索」。
        return ComposeResult(text=None, degraded="empty_reply")

    prose, payload = _split_reply(reply)

    if payload is None:
        full = prose
    else:
        full = f"{prose}\n{payload}" if prose else payload

    if _fits(full, budget, count_tokens):
        return ComposeResult(text=full, degraded="full")

    if payload is not None and prose:
        # 降级 2：丢 JSON，保自然语言
        if _fits(prose, budget, count_tokens):
            return ComposeResult(text=prose, degraded="no_json")

    # 降级 3：放弃本次富化，调用方保留原 content
    return ComposeResult(text=None, degraded="abandoned")
