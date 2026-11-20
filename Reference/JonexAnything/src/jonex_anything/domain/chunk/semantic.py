"""语义档：连贯度打分的**协议**与切点判定的**纯算法**（spec §4.4）。

**本模块不做任何 IO** —— `EmbeddingScorer`（打网络）在 `infra/embedding.py`。
这条分工是 §4.4 说的「算法与信号分离」，也是本模块能被纯单测覆盖的原因。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

from jonex_anything.domain.chunk.boundaries import BoundaryProvider
from jonex_anything.domain.chunk.models import SpanUnit


class CoherenceScorer(Protocol):
    """相邻 unit 的连贯度。**换 scorer 不换算法** —— 未来的 LLMScorer / ClassifierScorer 同缝接入。"""

    async def scores(self, units: Sequence[SpanUnit]) -> list[float]:
        """返回相邻对的连贯度，**长度 = len(units) - 1**。越高越连贯。"""
        ...


def unit_key(unit: SpanUnit) -> tuple[int, int]:
    """unit 的**稳定身份** = `(span_reading_order, char_offset)`。

    语义 scores 按它键控（补白 B2）。为什么不用位置索引：位置索引下，
    「unit 流变了一处」会把**别处的 score 用在这里** —— 静默错配、且数字看起来正常。
    身份键控下同样的事只会**查不到**，安全失败。
    """
    return (unit.span_reading_order, unit.char_offset)


def linear_percentile(values: Sequence[float], p: float) -> float:
    """**线性插值**百分位（spec §4.4 写死：等价 `numpy.percentile(..., method="linear")`）。

    为什么不用 `statistics.quantiles`：它的默认方法不是 linear，小样本下结果有差 ——
    阈值差一点，切点就不同，而 A/B 要可复现。本仓无 numpy 依赖，故手写。

    调用方保证 `values` 非空（`SemanticProvider` 在 `len(scores) < 3` 时根本不进来）。
    """
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return ordered[0]
    pos = (p / 100.0) * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)


@dataclass(frozen=True)
class SemanticScores:
    """一篇文档的连贯度，按 unit 身份键控。

    `by_key[(reading_order, char_offset)] = ` **该 unit 与下一个 unit** 的连贯度。
    最后一个 unit 没有后继 ⇒ 没有键。

    **构造即校验**：含 NaN / inf 直接抛 —— spec §4.4 要求「整篇 semantic 档弃用」，
    而把校验放在数据结构上，就让 NaN **在构造那一刻**进不来（前置步构造它、
    转成 `semantic_nonfinite_score` 计数，见 `infra/embedding.score_units`）。
    ⚠️ `frozen=True` 只挡「给 `by_key` 这个属性重新赋值」，**不冻结它的内容**：
    构造之后 `scores.by_key[k] = float("nan")` 照样写得进去（dict 可变）。
    这道闸管的是「构造即校验」这一条不变量，不是「此后永远有限」。
    异常类型是 `ValueError`：这是**调用方（前置步）该拦下来转成计数**的情形，
    不是客户端输入错误。
    """

    by_key: dict[tuple[int, int], float]

    def __post_init__(self) -> None:
        for key, value in self.by_key.items():
            if not math.isfinite(value):
                raise ValueError(
                    f"连贯度含非有限值（{value!r}）@ {key} —— "
                    "整篇语义档必须弃用，绝不让 NaN 参与比较"
                )


# 少于 3 个 score 就不判局部最小（需要左右邻居）—— spec §4.4
_MIN_SCORES = 3


class SemanticProvider:
    """给定 scores 产出语义切点（spec §4.4：**算法与信号分离**）。

    它**不做 IO**、**不算 embedding** —— 只把预计算的 `SemanticScores` 变成切点集合。
    这样切点算法可以被纯单测覆盖，而网络那一侧（`EmbeddingScorer`）单独测。

    **并集语义**：调用方把它与 `StructuralProvider` 的切点取并集 ——
    语义档**只加切点**，不会取消结构档的任何切点。

    `discarded` / `reason` 供调用方转成**分类计数**（spec §4.5 要求计数必须分类，
    不能只有一个 `semantic_fallback_count`）。
    """

    def __init__(
        self,
        scores: SemanticScores,
        *,
        percentile: float = 25.0,
        max_units: int = 20000,
    ) -> None:
        self._scores = scores
        self._percentile = percentile
        self._max_units = max_units
        self.discarded = False
        self.reason: str | None = None

    def boundaries(self, units: Sequence[SpanUnit]) -> frozenset[int]:
        # 🔧 **每次调用先清空上一次的判定**（2026-09-27 补，来自 T3 评审的 Important 2）。
        # `discarded` / `reason` 的契约是「**描述刚刚这一次调用**」（下面的类 docstring
        # 明说它们是给调用方转分类计数的）—— 不重置的话，同一个实例「先失败后成功」时
        # 第二次调用**返回了正确的切点、却仍带着上一次的失败标记**，
        # `record_semantic_counters` 会把一次**成功**的切片记成降级计数（正是 spec §4.5
        # 要防的「数字对不上现象」）。
        # 今天不可达（T5 每篇文档新建实例），但一行成本换掉一个**静默错数**的地雷，值。
        self.discarded, self.reason = False, None

        if len(units) > self._max_units:
            self.discarded, self.reason = True, "too_many_units"
            return frozenset()

        # unit 太少 ⇒ 不判局部最小（需要左右邻居，spec §4.4）。
        # ⚠️ **这一条必须排在下面两道闸之前**：unit 太少时前置步**根本没打分**
        # （`by_key` 为空），先校长度会把它误报成「漂移」而不是「太小」。
        if len(units) - 1 < _MIN_SCORES:
            self.discarded, self.reason = True, "too_few_units"
            return frozenset()

        # 🔧 **总长度校验（2026-09-27 补，来自 T2 评审）** —— 补白 B2 的必要补强。
        # 只做「逐键查得到」抓不住**删掉一个 unit** 那种漂移：缺口**前一个** unit
        # 的键在两版流里都在、查得到，而它携带的 score 描述的是与**旧后继**的配对
        # ⇒ 被用在**新后继**上，静默错配。长度校验把「增」「删」两种漂移都变响亮。
        # （键的唯一性有保证：同 span 内 `char_offset` 严格递增、跨 span
        #   `reading_order` 唯一 ⇒ 不会有两次查找命中同一个键而掩盖缺口。）
        if len(self._scores.by_key) != len(units) - 1:
            self.discarded, self.reason = True, "unit_stream_drift"
            return frozenset()

        # 按身份查表重建 scores 数组。任一次查不到 ⇒ 整篇弃用（补白 B2）——
        # 与上面的长度校验是**两道**：长度挡「增删」，逐键挡「换了一个 unit」。
        values: list[float] = []
        for i in range(len(units) - 1):
            value = self._scores.by_key.get(unit_key(units[i]))
            if value is None:
                self.discarded, self.reason = True, "unit_stream_drift"
                return frozenset()
            values.append(value)

        threshold = linear_percentile(values, self._percentile)
        cuts: set[int] = set()
        # 只取拥有左右邻居的索引：i ∈ [1, len(values)-2]（spec §4.4 的 P0 边界）
        for i in range(1, len(values) - 1):
            if (
                values[i] < threshold
                and values[i] <= values[i - 1]
                and values[i] <= values[i + 1]
            ):
                cuts.add(i)
        return frozenset(cuts)


@dataclass(frozen=True)
class ScoringOutcome:
    """一次打分的**结果或失败** —— 失败时 `reason` 就是 `ChunkStats` 上的计数名。

    为什么不让 `score_units` 抛异常：语义档是**可选增强**，网关不可达是**预期内的
    降级路径**（spec §4.5 第一行「不阻塞 ingest」），不是错误。把「预期降级」做成
    异常，调用方就得用 `try/except` 表达正常流程 —— 而异常一旦被漏接，ingest 直接
    失败，正好违反「不阻塞」。

    `reason` **直接复用计数名**（`semantic_embedding_unavailable` 等），不是再起一套
    内部词汇：少一层映射 = 少一处漂移。唯一的例外是 T3 的 `SemanticProvider.reason`
    （`too_few_units` 等）——那一层由 T5 的映射表显式翻译，且有全量覆盖用例钉着。
    """

    scores: SemanticScores | None
    reason: str | None = None


@dataclass(frozen=True)
class SemanticOutcome:
    """前置步的产物：要么给出语义 provider，要么给出一个**分类过的**降级计数名。

    与 `ScoringOutcome` 的分工：那个在**打分**这一层（T4，只有 scores 或 reason），
    这个在**整条语义档**这一层（T5，还包含「没开」「unit 太少」「unit 太多」三种
    根本没走到打分的降级）。两层各自是 frozen dataclass，调用方按需取。

    `provider` 是**纯语义档**的 provider，**没有**并上结构档 —— 并集由
    `service/semantic_scoring.union_with_structural` 兑现（补白 B5），
    这样 `record_semantic_counters` 还能从它身上读到 `discarded` / `reason`。
    """

    provider: BoundaryProvider | None
    reason: str | None = None
