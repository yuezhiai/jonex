"""提取器的输出模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

MediaKind = Literal["document", "av", "audio"]


@dataclass(frozen=True)
class SpanDraft:
    """一个内容块（content_list item / av 分组项）的不可变表示。

    字段语义见 spec §6。注意：
    - `content_index` 与 `reading_order` 当前恒等，但语义不同（回指产物 vs 表达顺序）
    - `bbox` 缺失时为 `[]`，不用 None
    - `document` 的 `reading_order` 允许有洞（畸形 item 被跳过）
    - **不可哈希**：`bbox` 是 list，`hash()` 会抛 TypeError；不要拿它当 set/dict 键
    - **浅可变**：`frozen=True` 只冻结字段绑定，**不做深拷贝** —— `bbox` 是 list，
      `draft.bbox.append(...)` 照样能改到这个实例（`text` 是 str 才真的改不动）。
      写入路径因此按 `list(d.bbox)` 复制后再落库；跨模块传递时别把它当深不可变值共享
    """

    content_index: int
    reading_order: int
    span_type: str
    page_idx: int | None
    bbox: list[float]
    time_start: float | None
    time_end: float | None
    text: str | None
    caption: str | None = None
    footnote: str | None = None
    list_items: str | None = None
    text_level: int | None = None


@dataclass(frozen=True, kw_only=True)
class SpanRecord:
    """从 `parsed_spans` 读出的一行 —— P2（切片层）的输入单位（spec §5.0）。

    `content_index` 只在一处用到：编排层把 spans **原样重提交**给 `replace_projection`
    时要还原成 `SpanDraft`（P1 的 `uq_spans_doc_order` 与 `content_index` 都要求原值）。
    纯切片逻辑不读它。

    **住在 `domain/span/` 而不是 `domain/chunk/`**：`domain/chunk/models.py` 要用
    `storage.repository.SpanRef`，若本类型也在 chunk 侧，就会与
    `storage.repository.fetch_spans_by_doc`（Task 10）形成模块级双向 import。
    """

    content_index: int = 0
    reading_order: int
    span_type: str
    page_idx: int | None
    bbox: list[float]
    time_start: float | None
    time_end: float | None
    text: str | None
    caption: str | None
    footnote: str | None
    list_items: str | None
    text_level: int | None = None
