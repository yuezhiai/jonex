"""解析文本的控制字符清洗 —— PostgreSQL text 存不下 NUL。

PDF 的正文不是文本，而是「在某个坐标画某个字形」的指令；字形编号 → Unicode
字符靠字体里的 ToUnicode 映射表翻译。个别 PDF 的映射表会把字形映射到 U+0000
（空字符），或用 0x00 做字符串填充/分隔，MinerU 会照实把这些字符带进抽取结果。

str 与 JSON 都允许 NUL，但 **PostgreSQL 的 text/varchar 不允许**：编码层直接拒收
0x00，asyncpg 抛 CharacterNotInRepertoireError，整批 `INSERT INTO parsed_spans`
随之回滚 —— 表现为「这份文档解析失败，一条 span 都没写进去」（2026-12-10 现场：
3M 的两份 10-K，第 1 页年报标题前带了一个 \x00）。

**清洗必须在抽取阶段做**（`domain/span/extractor.py`）：切片器按 span 文本算
`char_start`/`char_end`，先删字符再算偏移，偏移才与入库文本自洽；只在写库前删
会让偏移对不上。写入层的 `clean_text` 是**兜底**，防 rebuild / 内容富化等旁路
绕过抽取器。

NUL 与其余 C0 控制符在正文里没有语义，删掉不改变内容；保留换行 / 制表 / 回车。
"""

from __future__ import annotations

import re

#: 去掉 NUL 与其余 C0 控制符、DEL；保留 \n(0x0a) / \t(0x09) / \r(0x0d)。
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def strip_control_chars(value: str) -> str:
    """删掉 PG 存不下的控制字符（保留换行 / 制表 / 回车）。"""
    return _CONTROL_CHARS.sub("", value)


def clean_text(value: str | None) -> str | None:
    """清洗后的文本；清洗完为空则回 None（与抽取器「空即缺失」同语义）。"""
    if value is None:
        return None
    cleaned = _CONTROL_CHARS.sub("", value)
    return cleaned or None
