"""乙阶段前置步（spec §4.4 / §4.5）：把 spans 变成**预计算的**语义切点 provider。

**为什么要有这一层**（补白 B1）：`CoherenceScorer.scores` 是 async 的（要走网络），
而 `BoundaryProvider.boundaries` 是**同步**的、`build_chunks` 又必须是**纯函数**
（`chunker.build_chunks` 的 docstring「**纯函数**（无 IO / 无 DB / 无网络）」，
P2 的明确设计）。三者不能同时满足 ⇒ 打分只能在
`build_chunks` **之前**的一个 async 前置步里做完，`SemanticProvider` 只吃结果
（这正是 spec §4.4 说的「给定 scores，产出切点集合」）。

**降级是这个模块的常态，不是异常**（spec §4.5）：开关关了、文档太小 / 太大、
网关连不上、scorer 有 bug —— 全部收敛成一个分类过的 `reason`，**绝不阻塞 ingest**。
"""

from __future__ import annotations

from collections.abc import Sequence

import structlog

from jonex_anything.domain.chunk.boundaries import (
    BoundaryProvider,
    StructuralProvider,
    UnionProvider,
)
from jonex_anything.domain.chunk.models import ChunkStats
from jonex_anything.domain.chunk.semantic import SemanticOutcome, SemanticProvider
from jonex_anything.domain.chunk.text_packer import build_text_units
from jonex_anything.domain.span.models import SpanRecord
from jonex_anything.infra.embedding import EmbeddingConfig, EmbeddingScorer, score_units
from jonex_anything.infra.settings import Settings, get_settings

logger = structlog.get_logger(__name__)

# `ChunkStats` 上属于乙阶段的全部计数名（spec §4.5 的 8 个 + 补白 B4 的 1 个）。
# `reason` 一律用这些**现成的字段名**，不再起第二套词汇 —— 少一层映射 = 少一处漂移。
SEMANTIC_COUNTERS: frozenset[str] = frozenset(
    {
        "semantic_disabled",
        "semantic_skipped_small",
        "semantic_skipped_large",
        "semantic_embedding_unavailable",
        "semantic_embedding_bad_length",
        "semantic_batch_failed",
        "semantic_scorer_error",
        "semantic_nonfinite_score",
        "semantic_unit_stream_drift",
    }
)

# T3 的 `SemanticProvider.reason` → 上面的计数名。
# **这张表必须全量**：漏一档就是一处静默的降级信号丢失
# （生产上表现为「语义档悄悄不生效，所有语义计数都是 0」）。
# 由 `test_每一条_provider_降级原因都有对应计数` 钉住全量性。
_PROVIDER_REASONS: dict[str, str] = {
    "too_few_units": "semantic_skipped_small",
    "too_many_units": "semantic_skipped_large",
    "unit_stream_drift": "semantic_unit_stream_drift",   # 补白 B4
}


# 语义向量化的计量 scene（固定值）。
_EMBED_SCENE = "jonex_anything_embed"


async def prepare_semantic_provider(
    spans: Sequence[SpanRecord],
    *,
    settings: Settings | None = None,
    tenant_id: str | None = None,
    kb_id: str | None = None,
    doc_id: str | None = None,
) -> SemanticOutcome:
    """spans → unit 流 → 分数 → 语义 provider。**任何一步失败都返回分类过的 `reason`。**

    ⚠️ **本函数用一份弃用的 `ChunkStats()`**：`build_text_units` 会写
    `text_level_invalid` / `text_level_unavailable` / `unsplittable_blocks`，
    而 `build_chunks → pack_text_spans` 里**还会再调一次**同一函数写同一批计数。
    两者共享一份 stats 就是**每篇文档双计**，且只在开语义档时发生 ——
    A/B 对照会因此系统性偏移。故这里借 unit 流、**不写**任何计数。
    """
    config = settings or get_settings()

    if not config.semantic_enabled:
        return SemanticOutcome(provider=None, reason="semantic_disabled")

    units = build_text_units(spans, stats=ChunkStats())

    # 上下限在**打分之前**判：省掉一次注定的网关往返（spec §4.4 的 MIN_UNITS /
    # MAX_UNITS）。`SemanticProvider` 里还有一份同样的判定，那是**第二道闸** ——
    # 它管的是「打包时看到的 unit 数与这里不同」的那类实现缺陷（见补白 B2）。
    if len(units) < config.semantic_min_units:
        return SemanticOutcome(provider=None, reason="semantic_skipped_small")
    if len(units) > config.semantic_max_units:
        return SemanticOutcome(provider=None, reason="semantic_skipped_large")

    outcome = await score_units(
        units,
        scorer=EmbeddingScorer(
            EmbeddingConfig(
                base_url=config.semantic_base_url.rstrip("/"),
                model=config.semantic_model,
                api_key=config.semantic_api_key,
                timeout=config.semantic_timeout,
                batch_size=config.semantic_batch_size,
                total_timeout=config.semantic_total_timeout,
                tenant_id=tenant_id,
                kb_id=kb_id,
                doc_id=doc_id,
                scene=_EMBED_SCENE,
            )
        ),
    )
    if outcome.scores is None:
        return SemanticOutcome(provider=None, reason=outcome.reason)

    # ⚠️ **每篇文档新建一个 `SemanticProvider` 实例，绝不跨文档复用**。
    # 理由（T3 实施者实测 + T3 评审 Important 2）：`discarded` / `reason` 是**可变属性**，
    # 它们的契约是「描述刚刚那一次调用」—— 跨文档复用一个实例，上一次的失败标记会
    # 污染下一次的计数（把一次**成功**记成降级，正是 spec §4.5 要防的「数字对不上现象」）。
    # T3 已在 `boundaries()` 开头加了逐调用重置，**这条不变式现在是加固而非唯一防线**；
    # 但它仍然承重：重置只管 `boundaries()` 这一次调用，不管「谁在什么时候读这两个字段」。
    # 别图省事把实例提到模块级。
    return SemanticOutcome(
        provider=SemanticProvider(
            outcome.scores,
            percentile=config.semantic_percentile,
            max_units=config.semantic_max_units,
        ),
        reason=None,
    )


def union_with_structural(
    provider: BoundaryProvider | None,
) -> BoundaryProvider | None:
    """把语义 provider **并上**结构档，产出可直接喂 `build_chunks` 的那一个。

    返回 `None` 表示「没有语义档」—— 此时 `pack_text_spans` 会自己取
    `StructuralProvider()`，**行为与乙阶段之前逐值相同**，这正是
    「`SEMANTIC_ENABLED=false` 退回两档」的兑现方式（并集见补白 B5）。
    """
    if provider is None:
        return None
    return UnionProvider(StructuralProvider(), provider)


def record_semantic_counters(stats: ChunkStats, outcome: SemanticOutcome) -> None:
    """把 outcome 落成 `stats` 上的**一个**分类计数。在 `build_chunks` 之后调。

    两条来源合流在这里：① `reason` 由前置步给出（没开 / 太小 / 太大 / 打分失败）；
    ② `SemanticProvider.discarded` 由**打包那一刻**的判定给出（第二道闸）。
    两个都为空 = 语义档真的生效了，一个计数都不记。
    """
    reason = outcome.reason
    if reason is None:
        provider = outcome.provider
        if provider is not None:
            # 🔧 **属性查不到也必须响亮**（2026-09-27 补，整支评审 §三）。
            # 原先写的是 `getattr(provider, "discarded", False)` —— 默认值让「将来
            # provider 换型 / 属性改名」**安静地不记任何计数**：语义档在降级，
            # 而九项计数全 0，与「语义档真的生效了」在数据上不可区分。
            # 与下面那道「映射表查不到」的闸是**同族**（都防「降级信号被静默丢弃」），
            # 故口径也一致：查不到就抛。
            if not hasattr(provider, "discarded"):
                raise AssertionError(
                    f"{type(provider).__name__} 没有 `discarded` 属性 —— "
                    "`record_semantic_counters` 靠它判定「打包那一刻」有没有降级，"
                    "查不到就会**静默不记任何计数**（九项全 0，与「生效了」不可区分）。"
                )
            if provider.discarded:
                # 🔧 **查不到就必须响亮**（2026-09-27 补，T5 实施者自陈缺口）。
                # 用裸 `.get()` 的话，将来 `SemanticProvider` 多出一个 `reason` 而这张表没跟上时，
                # 会**静默不记也不报错** —— 正是上面那条「漏一档就是一处静默的降级信号丢失」。
                # 用例 `test_每一条_provider_降级原因都有对应计数` 钉的是**表的当前内容**，
                # 钉不住「provider 将来新增」这一类，故这里再加一道**运行时**的闸。
                mapped = _PROVIDER_REASONS.get(provider.reason)
                if mapped is None:
                    raise AssertionError(
                        f"`SemanticProvider.reason` 给出了 {provider.reason!r}，"
                        "但 `_PROVIDER_REASONS` 里没有对应计数 —— 这会让一次降级被**静默丢弃**。"
                        "请补映射表（并在 `ChunkStats` 上加对应字段）。"
                    )
                reason = mapped

    if reason is None:
        return
    if reason not in SEMANTIC_COUNTERS:
        # 实现缺陷（映射表漏了一档），不是业务情形 —— 响亮失败，绝不静默丢信号。
        raise AssertionError(
            f"未知的语义档降级原因 {reason!r}：它既不在 SEMANTIC_COUNTERS 里，"
            f"也不在 _PROVIDER_REASONS 的值域里"
        )
    setattr(stats, reason, getattr(stats, reason) + 1)
    logger.info("semantic_degraded", reason=reason)
