"""句子化器：把 span 切成句子级的打包单位（spec §5.2）。

**自写状态机，不引入分句库**（spec §5.2 规则 5）：分句错了代价低（边界略偏），
而新依赖要跟着 Python 版本与语料验证；分句质量本身进评估台可观测。
"""

from __future__ import annotations

from collections.abc import Sequence

from jonex_anything.domain.chunk.models import SpanUnit
from jonex_anything.domain.span.models import SpanRecord

# 中文句末符：无歧义，不做「后接空白」守卫（否则中文永远分不了句）
_CN_TERMINATORS = "。！？；"
# 西文句末符：`.` 有歧义（小数 / 缩写 / 版本号），必须保守
_EN_TERMINATORS = ".!?"
# 紧随句末符的收尾引号 / 括号，归属**前一句**
_CLOSERS = "”）」』\"')]"

# 西文缩写：`.` 前是这个词时不切。是**数据**不是算法，随语料增补。
_ABBREVIATIONS = frozenset(
    {
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc",
        "fig", "no", "inc", "ltd", "co", "dept", "approx", "est", "vol",
        "al", "e.g", "i.e", "cf", "resp",
    }
)


def _sentence_end(text: str, i: int) -> int | None:
    """`text[i]` 是句末符时返回句子的结束位置（含收尾引号/括号），否则 `None`。"""
    ch = text[i]
    n = len(text)

    if ch in _CN_TERMINATORS:
        j = i + 1
    elif ch in _EN_TERMINATORS:
        if ch == ".":
            # 省略号：与相邻的 "." 连成一片时不切
            if (i + 1 < n and text[i + 1] == ".") or (i > 0 and text[i - 1] == "."):
                return None
            # 小数 / 版本号：两侧都是数字
            if i > 0 and text[i - 1].isdigit() and i + 1 < n and text[i + 1].isdigit():
                return None
            # 缩写词（Mr. / etc.）
            k = i - 1
            while k >= 0 and (text[k].isalpha() or text[k] == "."):
                k -= 1
            word = text[k + 1 : i].lower().rstrip(".")
            if word in _ABBREVIATIONS:
                return None
            # 首字母缩写（J. Smith）：单个字母且前面是空白或串首
            if len(word) == 1 and (k < 0 or text[k].isspace()):
                return None
        # 西文句末符必须后接空白或结尾（保守分句，spec §5.2 规则 2）
        if i + 1 < n and not text[i + 1].isspace():
            return None
        j = i + 1
    else:
        return None

    while j < n and text[j] in _CLOSERS:
        j += 1
    return j


def split_sentences(span: SpanRecord, *, is_heading: bool) -> list[SpanUnit]:
    """把一个 span 切成句子级 unit。空 / 纯空白文本**不产 unit**（不是空 chunk）。

    **`is_heading` 由调用方传入，本函数不再自己判**（甲阶段 D5）——
    判据是 `span.text_level` 这个 MinerU 真值，不是文本正则。
    正则那条路只在「整篇真值不可用」时由 `pack_text_spans` 兜底（D6），
    兜底时同样通过本参数传进来，本函数对此无感知。
    """
    text = span.text or ""
    if not text.strip():
        return []

    units: list[SpanUnit] = []
    start = 0
    i = 0
    n = len(text)

    while i < n:
        end = _sentence_end(text, i)
        if end is None:
            i += 1
            continue
        seg = text[start:end]
        if seg.strip():
            units.append(
                SpanUnit(
                    span_reading_order=span.reading_order,
                    span_type=span.span_type,
                    text=seg,
                    char_offset=start,
                    is_boundary_forced=False,
                    is_heading=is_heading,
                )
            )
        start = end
        i = end

    tail = text[start:]
    if tail.strip():
        units.append(
            SpanUnit(
                span_reading_order=span.reading_order,
                span_type=span.span_type,
                text=tail,
                char_offset=start,
                is_boundary_forced=True,  # 右边界不是句末符
                is_heading=is_heading,
            )
        )
    return units


def is_unsplittable(units: Sequence[SpanUnit]) -> bool:
    """整块分不出句：只有一个 unit，且它的右边界不是句末符（spec §8）。"""
    return len(units) == 1 and units[0].is_boundary_forced
