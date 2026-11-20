"""边界提供者（spec §5.3）。

**只服务于文本路径**：表格的边界是确定性规则（行 / 分组 / 单元格），不需要模型；
若将来模型能改善表格分组判定，那是另一个接口（spec §5.1）。
`ModelProvider` 是本协议的下一个实现者（spec §10 的判别式 segmenter），本阶段不实现。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from jonex_anything.domain.chunk.models import SpanUnit

# 硬边界：表格 / 图片 / 公式 / 代码 / 图表之前必切。
#
# ⚠ 生产路径上，下面 `StructuralProvider` 里用到这个集合的那一支是**死代码**（判据在
# unit 流上恒不命中）：硬边界**从不进入 unit 流** —— `pack_text_spans` 只句子化文本路径
# （`text` / `page_footnote`）的 span，故 `SpanUnit.span_type` 与这个集合无交集。真正切断包
# 的是 `text_packer._hard_block_cuts`（在全量 spans 上按 reading_order 区间补判，判据 =
# 非文本路径的**全集**，比这五类宽）。不要为了「激活」这里而把硬块喂进 unit 流，也不要
# 据此删掉 `_hard_block_cuts`：两件事都会让包横跨 / 重复产出硬块。见 `ARCHITECTURE.md`
# 的「不跨硬边界由谁承载」。
HARD_BOUNDARY_TYPES: frozenset[str] = frozenset(
    {"table", "image", "equation", "code", "chart"}
)


class BoundaryProvider(Protocol):
    def boundaries(self, units: Sequence[SpanUnit]) -> frozenset[int]:
        """返回切点集合：`i ∈ 结果` 表示「units[i] 与 units[i+1] 之间切」。"""
        ...


class StructuralProvider:
    """结构边界：标题前 / 硬块前。跨页**不切**（页信息由 `pspans` 承载）。"""

    def boundaries(self, units: Sequence[SpanUnit]) -> frozenset[int]:
        cuts: set[int] = set()
        for i in range(len(units) - 1):
            nxt = units[i + 1]
            # 同一 span 内不切（句子化已经决定了 span 内的切法）
            if nxt.span_reading_order == units[i].span_reading_order:
                continue
            # 后半句在生产上恒不命中（硬块不在 unit 流里，见 HARD_BOUNDARY_TYPES 上方的
            # 说明）；这里真正生效的是 `is_heading`
            if nxt.is_heading or nxt.span_type in HARD_BOUNDARY_TYPES:
                cuts.add(i)
        return frozenset(cuts)


class UnionProvider:
    """把多个 provider 的切点**取并集**（spec §4.2 D3：语义档只加不减）。

    ⚠️ **为什么必须有这一层**（补白 B5）：`pack_text_spans` 只调
    `provider.boundaries(units)` **一次**，且 `provider = provider or StructuralProvider()`
    是**替换**不是叠加（`text_packer.py:249`）。把 `SemanticProvider` 直接递进去，
    结构档（标题前 / 硬块前）的切点**一条都不会生效** —— 而 `SemanticProvider`
    在 `discarded` 时恒返回空集，那是丢得更彻底的同一类退化。两者都**静默**：
    产物只是「包变大了」，没有红灯。

    并集在这一层兑现，于是两个 provider 各自保持干净的语义：
    `StructuralProvider` 只报结构档、`SemanticProvider` 只报语义档
    （且保持「弃用即空集」—— T3 的用例已钉死），谁也不用知道对方存在。
    """

    def __init__(self, *providers: BoundaryProvider) -> None:
        self._providers = providers

    def boundaries(self, units: Sequence[SpanUnit]) -> frozenset[int]:
        cuts: set[int] = set()
        for provider in self._providers:
            cuts |= provider.boundaries(units)
        return frozenset(cuts)
