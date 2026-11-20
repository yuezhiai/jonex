"""audio 分组纯函数（A11 spec §4.3）：ASR segments → 组（1 组 = 1 span = 1 chunk）。

**无 IO、无 DB、无网络**。分组口径 = 用户裁定（2026-10-12）的**分组打包**：
按 ~1260 字符预算连续分组、无重叠，时间锚 = 组内首段 start / 末段 end；
chunker **零改动**（组作为 `segment` span 走契约路径 1:1 产块）。

`AsrSegment` / `AsrResult` 住在**本模块**而不是 `infra/asr.py`（相对 spec §4.2
伪代码的偏离，裁定于 T3）：`group_segments` 是本档的核心纯逻辑，它依赖的输入
类型放 infra 会成 domain → infra 反向依赖（先例：`infra/mineru.py` ←
`domain.span.models`）。`infra/asr.py` 只管把 HTTP 响应归一成这两个类型。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from jonex_anything.domain.chunk.text_packer import DEFAULT_BUDGET
from jonex_anything.kernel.numeric import finite

# 预算与文本包**同源**（1260 字符）—— 不是新常量而是同一口径的第二次消费：
# 两边各写一个数，将来调预算就是「改一处漏一处」的静默分叉。
DEFAULT_AUDIO_BUDGET = DEFAULT_BUDGET


@dataclass(frozen=True)
class AsrSegment:
    """ASR 的一段转写（`start`/`end` 为秒）。"""

    start: float
    end: float
    text: str


@dataclass(frozen=True)
class AsrResult:
    """一次转写的全量结果。`language` / `duration` 可缺失（对面没给 / 非有限）。"""

    language: str | None
    duration: float | None
    segments: list[AsrSegment]


@dataclass(frozen=True)
class AudioGroup:
    """一组连续 segments → 一条 `segment` span 的原料。

    `text` 是组内段文本以 `\\n` 连接（分隔符已计入预算）；`segment_count`
    供日志 / 断言复算。
    """

    start: float | None
    end: float | None
    text: str
    segment_count: int


def group_segments(
    segments: Sequence[AsrSegment], *, budget: int = DEFAULT_AUDIO_BUDGET
) -> list[AudioGroup]:
    """按预算连续分组。**单段超预算独立成组**（关上组后本段自开新组、不切开）——
    与 `text_packer` 的单-unit 豁免同口径（A13 ④）：切不动的输入不该被硬切。

    不变量（用例逐条钉住）：

    1. 组字符数 ≤ budget，**唯一豁免 = 单段组**（段本身 > budget 时独立成组）；
       分隔符 `\\n` **计入预算**（A13 纪律：记账不落缝）。
    2. 段不跨组、组内保持输入顺序。
    3. `start` = 组内首段 start、`end` = 末段 end；**任一非有限 → 双双 None**
       （成对语义，2026-10-12 用户裁定：payload 不许出现 NaN/Inf，
       extractor 的 `validate_inputs` 只认成对）。
    4. 空输入 → `[]`。
    5. `segment_count` = 组内段数、`text` = 段文本 `\\n` 连接（可复算）。
    """
    groups: list[AudioGroup] = []
    cur_texts: list[str] = []
    cur_len = 0
    cur_start: float | None = None
    cur_end: float | None = None

    def _close() -> None:
        nonlocal cur_texts, cur_len, cur_start, cur_end
        if cur_texts:
            # 成对语义：任一锚非有限 ⇒ 两锚同 None（不是各锚各自映射）。
            start, end = cur_start, cur_end
            if start is None or end is None:
                start = end = None
            groups.append(
                AudioGroup(
                    start=start,
                    end=end,
                    text="\n".join(cur_texts),
                    segment_count=len(cur_texts),
                )
            )
        cur_texts, cur_len, cur_start, cur_end = [], 0, None, None

    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue  # 防御性再滤（调用方已滤；两处都滤不越权）
        cost = len(text) + (1 if cur_texts else 0)  # 分隔符计入预算
        if cur_texts and cur_len + cost > budget:
            _close()
            cost = len(text)
        cur_texts.append(text)
        cur_len += cost
        if len(cur_texts) == 1:  # 组首段记 start —— 「组未开」勿与「锚非有限」共用 None 哨兵
            cur_start = finite(seg.start)
        cur_end = finite(seg.end)
    _close()
    return groups
