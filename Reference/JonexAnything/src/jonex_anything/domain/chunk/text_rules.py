"""标题 / 噪音判据（与旧实现同值，保证 A/B 可比）。

**故意不引入模型**（spec §5.2 规则 5）：误判后果仅是「该句从正文位置挪到包头首行」，
零信息损失。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

HEADING_MAX_LEN = 40

# 标题不能以句末符结尾 —— 那说明它是正文。
# **中文冒号在列**（2026-10-08 sticky 修复）：「…情况如下：」这类**表格 / 清单
# 引言句**是粘连型无结构文档里最常见的误判形态 —— 独立成段、短、以「：」结尾，
# 旧表（"。！？；."）整条放行，消费进包头后粘滞到文末（力源 96/184 块）。
# 漏判代价不对称：真标题以「：」结尾罕见，被漏判只是留在正文、零污染。
_HEADING_SENTENCE_END = "。！？；.："

# 机器占位符（`<|TABLE_xxxx_yyyy.xlsx|>`，上游抽表后留下的引用标记）不是标题：
# 短 + 无换行 + 以 `>` 结尾，三道闸全过 —— 会被消费出正文、并占住包头槽位
# （2026-10-08 sticky 修复；三份招股书 3/3 中招）。`<|…|>` 是机器标记形态
# （同族如 `<|endoftext|>`），自然中文正文不会出现。
_PLACEHOLDER_MARKER_RE = re.compile(r"^<\|[^|<>]*\|>$")

_HEADING_PATTERNS = (
    r"^第[一二三四五六七八九十百零〇\d]+[章节条款部分篇]",   # 第一节 / 第3章
    r"^[\d]+(\.[\d]+)*[\s、.]",                            # 1. / 1.2.3 / 3、
    r"^[（(][一二三四五六七八九十\d]+[)）]",                 # （一） / (3)
    r"^(图|表|附录|附表|附图)\s*[\d一二三四五六七八九十]+",   # 图1 / 表 3 / 附录A
    r"^[A-Z][.、]\s",                                       # A. / B、
)

_NOISE_NUM_RE = re.compile(r"^[\d]{1,4}$")
_NOISE_ROMAN_RE = re.compile(r"^[ivxlcdmIVXLCDM]{1,4}$")
_NOISE_SYMBOL_RE = re.compile(r"^[\W_]{1,4}$")

_REPEAT_MAX_LEN = 20
_REPEAT_THRESHOLD = 3


def build_repeat_index(texts: Iterable[str]) -> dict[str, int]:
    """预扫全文档的短块（≤ 20 字）出现次数，供 `is_noise_block` 判页眉页脚。"""
    index: dict[str, int] = {}
    for raw in texts:
        t = raw.strip()
        if t and len(t) <= _REPEAT_MAX_LEN:
            index[t] = index.get(t, 0) + 1
    return index


def is_noise_block(text: str, repeat_index: Mapping[str, int] | None = None) -> bool:
    """C2：≤ 4 字且通篇纯数字 / 罗马数字 / 符号；C3：≤ 20 字且全文重复 ≥ 3 次。

    （空串 / 纯空白恒判 `True`，见下方 `if not t` —— T4 之前这条也在给打包器
    兜空 span，该职责现已移交 `sentence.split_sentences`。）

    **甲阶段 T4 起 `src/` 内的生产调用者只有 `text_packer.observe_noise_gate_hits`
    （只做观测、不丢弃任何块）**，但**定义要留着**：①
    `domain.quality.views.corpus_items`（`views.py:80-86`）在构建历史口径语料时仍会
    调用它（`views.py:30-31` 是唯一生产引用方；`evals/run.py` 已不再 import 本函数），
    删定义会打断它；② 将来若「按类型分列启用」真正丢弃时复用。
    """
    t = text.strip()
    if not t:
        return True
    if len(t) <= 4 and (
        _NOISE_NUM_RE.match(t) or _NOISE_ROMAN_RE.match(t) or _NOISE_SYMBOL_RE.match(t)
    ):
        return True
    if repeat_index is not None and len(t) <= _REPEAT_MAX_LEN:
        return repeat_index.get(t, 0) >= _REPEAT_THRESHOLD
    return False


def is_heading_like(text: str, max_len: int = HEADING_MAX_LEN) -> bool:
    """短 + 无换行 + 不以句末符结尾 → 标题。编号命中时**长度**闸门放宽到 `max(2*max_len, 80)`。

    编号放宽的只该是**长度**（「1.2.3 节标题」这类可能比 40 字长），不是三道闸本身：
    换行与句末符判据对编号形态同样成立。旧实现把这两闸一并绕开，导致以数字起头的
    **长句**（「2008 年 3 月之后，…如下：」）整段被判标题、粘滞 96 块
    （2026-10-08 sticky 修复，ESWiki 侧报告 + 平台侧三语料复现）。
    """
    t = text.strip()
    if not t:
        return False
    if _PLACEHOLDER_MARKER_RE.match(t):
        return False
    limit = max(max_len * 2, 80) if any(re.match(p, t) for p in _HEADING_PATTERNS) else max_len
    if len(t) > limit:
        return False
    if "\n" in t:
        return False
    return t[-1] not in _HEADING_SENTENCE_END


def is_valid_text_level(value: object) -> bool:
    """MinerU 标题层级是否有效（spec I2）。

    **`type(v) is int`，不是 `isinstance`** —— `isinstance(True, int) is True`，
    用 isinstance 会让 `text_level: true` 变成 1 级标题。提取期已归一（`_text_level_of`），
    此处是第二道闸：domain 层不该假设上游一定干净。
    """
    return type(value) is int and value >= 1
