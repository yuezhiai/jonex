"""L1 切分质量指标（spec §6.1 的七个 —— D12 修订新增 `content_coverage` / `output_char_ratio`）。

A 侧（旧实现）产出的 chunk 没有 span 引用，故 ③④ 对它是**近似**（用「块 → 包」的
单调指针对映），⑤ 对它是 **N/A**。这些近似在报告里必须显式标注，不能当等价数据用。

**`# [T11 修正]` 标出的是相对计划原文的三处口径修正**（计划给的实现与本文件顶部
声称的、以及 spec §6.1 写的定义对不上，逐条理由见 README「评估台（L1）」）：

1. ①③④ 只对**文本路径**的 chunk 计。表格 / 契约类 chunk 不是「切点落在句子中间」
   的产物（表格切的是行组），也不该有包头 —— §6.1 ③ 的口径明说「被硬边界
   （表格 / 图片 / 公式 / 代码块）切开的块，本来就不该有包头」。
2. ① 除「末字符是句末符」外，还要看**该源块是否被更靠后的 chunk 继续**。块尾天然
   不带句末符时（页码行、`Content-Type: …` 端点行、目录行）末尾不是句末符，但那不是
   「切在句子中间」—— 源块自己就没有句子边界可切。
3. ⑤ 的偏移必须在 **`content`** 空间里对（含包头），不能先 `body_of` 削掉包头再对：
   打包器的偏移就是按 `content` 记的（`text_packer.flush` 的 `body_base`），
   先削包头会让每一个引用都错位一个包头长度。

**`# [T11-R2 诚实性]` 标出的是本轮修复**（度量本身会「空转通过」的四类问题）：

1. **样本量**：没有一条指标再返回裸浮点数 —— 一律 `{"value": …, "checked": …, "total": …}`。
   `value` 只有配上样本量才有意义，故**空样本一律 `value = None`**（不是 1.0 / 0.0
   这类「完美默认值」）：旧实现里 ③ 在「没有可验 chunk」时返回 1.0、④ 返回 0.0，
   于是一份什么都没测的报告与一份全过的报告长得一模一样。① 另报
   `n_discriminating`（真正能判出违规的样本数），④ 的 `n_discriminating` 是
   「确实混了 ≥2 个标题」的 chunk 数。
2. **③④ 的第二列独立真值**：`truth="text_level"`（MinerU 对 `text` item 的原始标注，
   与生产代码无关）。另一列 `truth="regex_rule"` 是**甲阶段 T3 之前**切片器用的判据
   （`is_heading_like` + 噪声闸门）——当年它与切片器同源、故自证、只能当对照；
   **T3 起切片器的判据已切到 `text_level` 真值，该列因此只是一份「旧规则」对照**，
   ⚠️ 它在新切片器上的分数**低不等于退步**（实测 PPTX 语料：regex_rule 0.108 vs
   text_level 0.53）。两列并排报出；不一致由 `truth_summary()` 与 `heading_verdicts()`
   显式报出，**不挑一列当真值**。
   ⚠️ 三个指标函数（`heading_verdicts` / `heading_retention` / `topic_mix_rate`）的
   `truth` **默认值 = `TRUTH_TEXT_LEVEL`**，**不指向对照列** —— 默认值若落在
   `regex_rule`，会把「忘了传参」的调用方静默送进旧规则口径，而那一列本文件自己就
   劝人别拿它判分。本仓调用点一律显式传参，故改默认值不影响任何产物。
3. **⑤ 不只是边界检查**：`traceability_rate()` 除「区间是否落在 `content` 内」外，
   还把 `content[start:end]` 与**对应源块的文本**逐条对照（子串关系；对不上按失配类
   计数，不静默略过），并报**正文覆盖率**（正文里被引用区间覆盖的字符占比）——
   §6.1 ⑤ 的原话是「chunk 每个字符能否映射回 `(span, 偏移)`」，只查边界查不出
   「偏移对但指向错地方」。
4. **包头截断容错**：包头超 8% 预算时按 spec §5.4 写死的形式截断为 `【A / 关于…】`
   并把**完整包头**回退成正文首行。拿截断行去 `split(" / ")` 做精确成员比对，会把
   一个**正确**的长标题报成违规 —— 故截断形态改用 `heading_full`（= 正文首行那份
   完整包头）比对；拿不到 `heading_full` 时按「正确包头的前缀」判（见
   `_head_matches()`）。

另有两条**甲阶段 T5 / D12** 新增的指标 —— `content_coverage`（源侧覆盖率，与
`body_coverage` **方向相反**：那条问「输出的每个字溯源得到吗」，这条问「源内容有没有
丢」）与 `output_char_ratio`（输出膨胀率）。两者的空样本口径**刻意不对称**，别顺手统一：
前者在 `checked == 0` 而源非空时返回 **0.0**（源在、但一个字都没被覆盖 —— `0.0` 是
**告警**端），后者在零 chunk 时返回 **`None`**（对膨胀率而言 `0.0` 会被读成「零膨胀、
没问题」这个**好**端）。`_metric` 不强制 `None`，各按语义定。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

_TERMINATORS = "。！？；.!?"
_HEAD_RE = re.compile(r"^【[^\n]*】\n")
_HEAD_SEP = " / "
_ELLIPSIS = "…"

# [T11 修正 1] 文本路径的 chunk 才谈得上「句中切断 / 包头 / 跨主题」。
# 引擎侧同值常量：`jonex_anything.domain.chunk.text_packer.TEXT_PATH_TYPES`。
_TEXT_KIND = "text"

# 标题口径的两列（[T11-R2 诚实性] 2）：
#   regex_rule —— `is_heading_like` + 噪声闸门，**甲阶段 T3 之前**切片器的判据。
#                 T3 起切片器已改判 `text_level` 真值（整篇无真值才回落正则），
#                 故本列**不再与切片器同源、也不再自证** —— 它只是「旧规则」对照：
#                 拿它当生产判据读，会把「按本期目标改对了」误读成大幅退步。
#                 ⚠️ 2026-10-08：`is_heading_like` 因 sticky 包头污染修复而收紧
#                 （编号分支补换行/句末符两闸、中文冒号入句末符、`<|…|>` 占位符
#                 排除）—— 本列随之变化，与修复前跑出的历史数字不可直接比。
#   text_level —— MinerU 的 `text_level` 原始标注，独立于生产代码（本期真值档）
TRUTH_REGEX_RULE = "regex_rule"
TRUTH_TEXT_LEVEL = "text_level"
TRUTH_MODELS = (TRUTH_REGEX_RULE, TRUTH_TEXT_LEVEL)

try:  # tiktoken 不可用时长度指标降级为只报字符数
    from jonex_anything.domain.chunk.tokenizer import count_tokens
except Exception:  # noqa: BLE001
    def count_tokens(_text: str) -> int | None:   # type: ignore[misc]
        return None

# 公开面（`evals/metrics.py` 是转发层：`import *` 只带 `__all__` 里的名字）——
# 增删公开函数/常量时转发层随之；下划线名（`_metric` 等）刻意不收。
__all__ = [
    "TRUTH_MODELS",
    "TRUTH_REGEX_RULE",
    "TRUTH_TEXT_LEVEL",
    "ChunkView",
    "CorpusItem",
    "body_coverage",
    "body_of",
    "content_coverage",
    "count_tokens",
    "heading_retention",
    "heading_selector",
    "heading_verdicts",
    "length_distribution",
    "output_char_ratio",
    "sentence_cut_rate",
    "topic_mix_rate",
    "traceability_rate",
    "truth_summary",
]


@dataclass(frozen=True)
class CorpusItem:
    """语料里的一块（= 一个 span）。

    `is_regex_heading` 是**旧规则**列（`is_heading_like` + 非噪声）——它是甲阶段 T3
    **之前**切片器的判据，T3 起切片器改判 `text_level` 真值，故本列**不再与切片器同源、
    也不再自证**（`truth="regex_rule"`，只作旧规则对照）；`text_level` 是 MinerU 的
    独立标注列（`None` = 该项没标），③④ 两列并排报。`text_level` **原样透传**
    （不强制转 int）：非整数的标注由 `truth_summary()` 计数报出，不静默丢掉。
    另：`is_heading_like` 于 2026-10-08 sticky 修复中收紧，本列随之 —— 见模块头注。
    """

    reading_order: int
    text: str
    is_regex_heading: bool
    is_table: bool
    text_level: int | str | None = None
    is_text_path: bool = True
    # `is_heading_like` **单独**的结果（不过噪声闸门）：只用来**解释**两列真值的
    # 分歧来源（是「像标题但被 C2/C3 当噪声丢掉」还是「压根不像标题」），不参与判决。
    is_heading_like: bool = False


@dataclass
class ChunkView:
    """统一的评估输入（A 与 B 都归一到这个形状）。

    `kind`：`"text"`（文本路径）/ `"table"`（表格路径）/ `"contract"`（契约类占位行）。
    ①③④ 只对 `"text"` 计（见模块头的 [T11 修正 1]）。
    `block_indexes`：本 chunk **正文**来自哪些源块 —— 与 A 同口径，**不含**只渲染进
    包头的标题块（否则 `_headings_before(min(block_indexes))` 会把 chunk 自己的标题
    排除在「上方标题」之外，③ 恒判错、④ 恒多算一级）。
    `heading_full`：包头被 8% 预算截断时的**完整包头**（打包器把完整包头回退成正文
    首行，故这里等于正文首行）；未截断时为 `None`。见 [T11-R2 诚实性] 4。
    `body_start`：正文在 `content` 里的起始偏移（包头行 + 截断回退行之后）——
    ⑤ 的正文覆盖率按它切正文。

    ⚠️ **两条引用通道，坐标系不同、消费方也不同，别混用**（甲阶段 T5 修复二）：

    - `span_refs` —— **`content` 坐标系**（原点 = 本包包头之后的 `body_base`，**每包
      重置**）。消费方是 ⑤ `traceability_rate`（要 `0 <= start <= end <= len(content)`）
      与 `body_coverage`（区间要夹到 `body_start` / `len(content)`）—— **这两个都读它**。
    - `source_refs` —— **源 span 文本坐标系**（= `SpanRef.source_start` / `source_end`，
      跨包**不**重置）。消费方只有 `content_coverage`。

    合成一个字段会逼接线的人二选一：把 `span_refs` 换成源坐标后，第二包的
    `source_start` 会**大于 `len(content)`** ⇒ ⑤ 一次性报出成百条 `out_of_bounds`
    （被读成「打包器偏移算错了」），同时 `body_coverage` 把那批区间丢进 `s < e` 过滤里
    **静默下沉** —— 两个后果方向相反、互相掩盖。故拆成两个字段。
    """

    content: str
    heading: str | None = None
    block_indexes: tuple[int, ...] = ()
    span_refs: tuple[tuple[int, int | None, int | None], ...] = field(default_factory=tuple)
    source_refs: tuple[tuple[int, int | None, int | None], ...] = field(default_factory=tuple)
    kind: str = _TEXT_KIND
    heading_full: str | None = None
    body_start: int = 0


def _metric(value: float | None, *, checked: int, total: int, **extra: Any) -> dict:
    """指标的统一返回形状：`value` + **样本量**（[T11-R2 诚实性] 1）。

    空样本（`checked == 0`）时 `value` 一律 `None`：报告里必须能一眼看出「没东西可测」，
    不能与「测了且全过」共用同一个数字。
    """
    out: dict[str, Any] = {"value": value, "checked": checked, "total": total}
    out.update(extra)
    return out


def body_of(content: str) -> str:
    return _HEAD_RE.sub("", content, count=1)


def heading_selector(truth: str):
    """标题口径列的选择器。未知列名**报错**，不静默回落到正则判据。"""
    if truth == TRUTH_TEXT_LEVEL:
        return lambda item: item.text_level is not None
    if truth == TRUTH_REGEX_RULE:
        return lambda item: item.is_regex_heading
    raise ValueError(f"未知的标题口径列：{truth!r}（可选 {TRUTH_MODELS}）")


def _percentile(values: list[int], q: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, int(len(ordered) * q))
    return ordered[idx]


def _last_use(chunks: list[ChunkView]) -> dict[int, int]:
    """每个源块被引用到的**最靠后的 chunk 序号**（chunk 顺序 = 阅读顺序）。"""
    out: dict[int, int] = {}
    for i, c in enumerate(chunks):
        for ro in set(c.block_indexes):
            out[ro] = i
    return out


def sentence_cut_rate(chunks: list[ChunkView]) -> dict:
    """① 句中切断率：正文末尾不是句末符、**且该源块被更靠后的 chunk 继续**的比例。

    期望 **0**（不为 0 即 bug）。第二个条件是 [T11 修正 2]：块尾天然不带句末符时
    （页码行 / 端点行 / 目录行）那也不是「切在句子中间」。

    `n_discriminating` 是**真正能判出违规的样本数**（源块被更靠后的 chunk 继续 ——
    否则切点只可能是块边界）：本台三份语料上这个数**极小**（见 README），故 ① 的 0.0
    在这三份语料上是**弱证据**，不是「切点从不出错」的证明。
    """
    last_use = _last_use(chunks)
    total = checked = broken = disc = 0
    for index, c in enumerate(chunks):
        if c.kind != _TEXT_KIND:
            continue
        total += 1
        if not c.block_indexes:
            continue
        body = body_of(c.content).rstrip()
        if not body:
            continue
        checked += 1
        if last_use[max(c.block_indexes)] > index:
            disc += 1
        else:
            continue        # 该块在本 chunk 内用尽 ⇒ 切点是块边界，不是句中断点
        if body[-1] in _TERMINATORS:
            continue
        broken += 1
    return _metric(
        (broken / checked) if checked else None,
        checked=checked, total=total, n_discriminating=disc, n_broken=broken,
    )


def length_distribution(chunks: list[ChunkView], *, max_tokens: int = 1200) -> dict:
    """② 长度分布：字符与 token 的 p50 / p95 / max，以及超限比例。

    `n_chunks` / `n_tokens` 是样本量；`tokenizer_available=False` 时 `tokens_*` 与
    `oversize_ratio` 都是 `None`（没测出 token 不是「长度全部合格」）。
    """
    chars = [len(c.content) for c in chunks]
    tokens = [t for c in chunks if (t := count_tokens(c.content)) is not None]
    oversize = sum(1 for t in tokens if t > max_tokens)
    return {
        "n_chunks": len(chunks),
        "n_tokens": len(tokens),
        "chars_p50": _percentile(chars, 0.5),
        "chars_p95": _percentile(chars, 0.95),
        "chars_max": max(chars, default=0),
        "tokens_p50": _percentile(tokens, 0.5) if tokens else None,
        "tokens_p95": _percentile(tokens, 0.95) if tokens else None,
        "tokens_max": max(tokens) if tokens else None,
        "oversize_ratio": (oversize / len(tokens)) if tokens else None,
        "tokenizer_available": bool(tokens),
    }


def _headings_before(items: list[CorpusItem], index: int, *, truth: str) -> list[str]:
    is_heading = heading_selector(truth)
    out: list[str] = []
    for item in items:
        if item.reading_order >= index:
            break
        if is_heading(item):
            out = (out + [item.text])[-2:]
    return out


def _expected_head(expected: list[str]) -> str:
    """期望的**完整**包头（不带换行）：`【最近一级 / 最近二级】`。"""
    return "【" + _HEAD_SEP.join(expected) + "】"


def _head_matches(c: ChunkView, expected: list[str]) -> bool:
    """包头是否是「上方最近 1-2 个标题」之一。

    [T11-R2 诚实性] 4：包头被 8% 预算截断时（spec §5.4 写死的形态
    `【A / 关于…】`），完整包头回退成正文首行 —— 有 `heading_full` 就**拿完整包头**
    做精确成员比对（截断不丢信息，只是位置变了）；没有时按「正确包头的前缀」判，
    否则一个**正确**的长标题会被 `split(" / ")` 误报成违规。
    """
    raw = c.heading_full or c.heading or ""
    visible = raw.strip("【】")
    if not visible.strip():
        return False
    if visible.endswith(_ELLIPSIS):
        visible = visible[: -len(_ELLIPSIS)]
        return bool(visible.strip()) and _expected_head(expected).startswith(visible)
    return all(part.strip() in expected for part in visible.split(_HEAD_SEP))


def heading_verdicts(
    chunks: list[ChunkView], items: list[CorpusItem], *, truth: str = TRUTH_TEXT_LEVEL
) -> dict[int, bool]:
    """逐 chunk 的 ③ 判决（chunk 序号 → 是否通过），只含**有标题可验**的 chunk。

    报告里两列真值的判决差异按它算（`run.compare` 的 `truth["heading_verdicts"]`）：
    两列不一致时要**说出来**，不能挑一列当真值。
    """
    heading_selector(truth)          # 先验列名：空输入也不能把写错的列名吞掉
    out: dict[int, bool] = {}
    for i, c in enumerate(chunks):
        if c.kind != _TEXT_KIND or not c.block_indexes:
            continue
        expected = _headings_before(items, min(c.block_indexes), truth=truth)
        if not expected:
            continue
        out[i] = _head_matches(c, expected)
    return out


def heading_retention(
    chunks: list[ChunkView], items: list[CorpusItem], *, truth: str = TRUTH_TEXT_LEVEL
) -> dict:
    """③ 标题保留率：**被标题覆盖的** chunk，其包头必须是「上方最近 1-2 个标题」之一。

    口径按 spec §6.1 的澄清：只对「其上方存在标题」的 chunk 计 ——
    文档首个标题之前的内容本来就不该有包头；被硬边界（表格 / 图片 / 公式 / 代码块）
    切开的块同样不该有包头，故 `kind != "text"` 的 chunk 直接不计（[T11 修正 1]）。

    `truth` 决定「标题」取自哪一列（[T11-R2 诚实性] 2）：`regex_rule` 是 T3 之前的
    旧切片器判据（**自 T3 起与切片器不再同源**，只是对照），`text_level` 是独立标注列
    —— **判本期改得对不对看后者**。**空样本 `value = None`**（旧实现返回 1.0，
    把「没东西可测」伪装成满分）。
    """
    verdicts = heading_verdicts(chunks, items, truth=truth)
    checked = len(verdicts)
    ok = sum(1 for v in verdicts.values() if v)
    # 诊断：样本里有几个包头本身就空缺 / 是截断形态 —— 「缺包头」与「包头写错」
    # 是两类不同的失败，混在一个比率里看不出是哪一类。
    n_missing_head = sum(
        1 for i in verdicts if not (chunks[i].heading_full or chunks[i].heading)
    )
    n_truncated_head = sum(1 for i in verdicts if chunks[i].heading_full)
    return _metric(
        (ok / checked) if checked else None,
        checked=checked, total=sum(1 for c in chunks if c.kind == _TEXT_KIND),
        n_ok=ok, n_missing_head=n_missing_head, n_truncated_head=n_truncated_head,
        truth=truth,
    )


def topic_mix_rate(
    chunks: list[ChunkView], items: list[CorpusItem], *, truth: str = TRUTH_TEXT_LEVEL
) -> dict:
    """④ 跨主题混合率：一个 chunk 覆盖的区间里跨了几个标题。**越低越好**。

    [T11 修正 1]：只对文本路径的 chunk 计（§6.1 ④ 说的是「一个 chunk 内的**文本**
    来自几个不同标题之下」）；表格 / 契约类 chunk 不参与平均，否则它们的 0 会稀释口径。

    `n_discriminating` = 覆盖了 ≥2 个标题的 chunk 数（真正「混了主题」的样本）。
    它是 0 时这条指标本轮**没有任何证据**，`value` 的 0.0 只是「没混」的默认读数。
    """
    is_heading = heading_selector(truth)     # 先验列名（空输入也不静默回落）
    heading_orders = sorted(i.reading_order for i in items if is_heading(i))
    total = checked = mixed = 0
    max_count = 0
    counts: list[int] = []
    for c in chunks:
        if c.kind != _TEXT_KIND:
            continue
        total += 1
        if not c.block_indexes:
            continue
        checked += 1
        lo, hi = min(c.block_indexes), max(c.block_indexes)
        n = sum(1 for h in heading_orders if lo <= h <= hi)
        counts.append(n)
        max_count = max(max_count, n)
        if n >= 2:
            mixed += 1
    return _metric(
        (sum(counts) / len(counts)) if counts else None,
        checked=checked, total=total, n_discriminating=mixed, n_max=max_count,
        truth=truth,
    )


def body_coverage(chunks: list[ChunkView]) -> dict:
    """⑤ 的**正文覆盖率**：正文里被引用区间覆盖的字符占比（[T11-R2 诚实性] 3）。

    §6.1 ⑤ 的原话是「chunk 每个字符能否映射回 `(span, 偏移)`」：只查「偏移落在
    `content` 内」查不出「偏移对、但漏掉了一段正文」。分子的区间取**并集**（同一段
    正文被两个引用覆盖不重复计），分母是 `content[body_start:]`（包头不计）。

    合法的不覆盖只有 spec §5.4 列出的**合成文本**：包头括号与分隔符（不在正文里）、
    跨块换行 `\\n`、表格前缀与续段标记。故另报 `uncovered_nonws` —— 非空白字符里
    没被任何引用覆盖的个数，它**不为 0 就是真问题**（正文有字符溯源不到）。

    **范围**：只对文本路径的 chunk 算。表格 / 契约类的引用刻意不带偏移（表格是按
    网格**重渲染**的、契约内容归 P3），它们的覆盖率为 0 是「没有偏移」而非「漏正文」，
    混进平均会把口径说成另一件事；它们的引用数另由 ⑤ 的 `checked / total` 暴露。
    """
    total = checked = 0
    body_chars = covered_chars = uncovered_nonws = 0
    for c in chunks:
        if c.kind != _TEXT_KIND:
            continue
        total += 1
        body_start = c.body_start
        body = c.content[body_start:]
        if not body:
            continue
        # 区间**先夹到正文里**再取并集：越界的引用（偏移算错的那一类）不能靠
        # 「伸到 content 之外」把覆盖率抬到 1 以上 —— 越界本身由 ⑤ 的
        # `out_of_bounds` 分类计数，这里只保证分母分子同尺度。
        intervals = sorted(
            (max(s, body_start), min(e, len(c.content)))
            for order, s, e in c.span_refs
            if s is not None and e is not None and e > body_start
        )
        intervals = [(s, e) for s, e in intervals if s < e]
        if not intervals:
            continue
        checked += 1
        covered = 0
        cursor = body_start
        for start, end in intervals:
            if end <= cursor:
                continue
            start = max(start, cursor)
            covered += end - start
            cursor = end
        body_chars += len(body)
        covered_chars += covered
        uncovered_nonws += sum(
            1
            for i in range(body_start, len(c.content))
            if not _covered_at(intervals, i) and not c.content[i].isspace()
        )
    return _metric(
        (covered_chars / body_chars) if body_chars else None,
        checked=checked, total=total,
        body_chars=body_chars, covered_chars=covered_chars,
        uncovered_chars=body_chars - covered_chars, uncovered_nonws=uncovered_nonws,
    )


def _covered_at(intervals: list[tuple[int, int]], index: int) -> bool:
    return any(start <= index < end for start, end in intervals)


def content_coverage(
    chunks: list[ChunkView], *, source_lengths: Mapping[int, int]
) -> dict:
    """**源侧**覆盖率：源文本里被**至少一个** chunk 引用到的字符占比（甲阶段 T5 / I10）。

    与紧邻上方的 `body_coverage` **方向相反、不可互替**：那条问「输出的每个字溯源得到
    吗」（分子分母都在 `content` 空间），这条问「**源内容有没有丢**」（分子分母都在源
    空间）。PPTX 的病灶恰在源侧：A 侧源 **11237** 字符（spec §2.2 口径 = `span_type ==
    "text"` 的 1282 项）只产出 1063 字符 ⇒ `output_char_ratio` ≈ 0.094；而
    `body_coverage` **在 A 侧是 N/A**（A 不产偏移，`value=None`）。B 侧复算
    （`pptx_1436`，源侧分母改用 `TEXT_PATH_TYPES` 口径 = 1288 项 / **11279** 字符，与
    上句的 11237 恰好差 6 个 `page_footnote`）：`body_coverage` ≈ 0.904、源侧覆盖率
    ≈ 0.970（genesis 0.867）—— 两组数按各自口径都能独立复现，别拿 11237 去核 B 侧。

    ⚠️ **本函数只读 `ChunkView.source_refs`（源坐标）**，**不读** `span_refs` —— 后者是
    `content` 坐标、⑤ `traceability_rate` 与 `body_coverage` 在读的通道，两条**不可互换**
    （见 `ChunkView` 的字段说明）。喂错**不报错**，只给貌似合理的数：实测 B 侧 pptx_1436
    源坐标 **0.970** / content 坐标 **0.243**（genesis 0.867 / 0.359）。
    接线点 = `domain.quality.views.chunk_views`：它**同时产出** `span_refs`
    （content 坐标，⑤ 与 `body_coverage` 在用）与 `source_refs`（源坐标，用
    `s.source_start` / `s.source_end` 填充，本函数在用）。**两条不可互换** ——
    把 `span_refs` 换成源坐标会让 ⑤ 报成百条 `out_of_bounds`、并让 `body_coverage`
    静默下沉（两个后果方向相反、互相掩盖）。

    口径：

    - 分母 `source_chars` = 全部**可切片**源 span 的长度和（`total = len(source_lengths)`）。
    - 分子取**并集**：同一段源被两个 chunk（或同一 chunk 的两条引用）覆盖**只算一次**
      —— 这正是它与「引用条数」类指标的区别，重叠引用不产生虚高。
    - `checked` 按**源 span** 计（与分母同量纲）：只有该 span 产出**非空**的夹取后区间
      才算。「引用了但夹完什么都不剩」与「压根没引用」都是「这段源丢了」，都不进样本量。

    区间**先夹到源长度内**再并集（`body_coverage` 的同口径）：越界引用（偏移算错的那
    一类）不能靠「伸到源之外」把覆盖率抬到 1 以上 —— 越界本身由 ⑤ 的 `out_of_bounds`
    分类计数，这里只保证分子分母同尺度。`source_lengths` 缺键 / 长度为 0 的 span 表示
    「不可切片」（表格 / 契约类的内容归 P3），既不进 `checked`，也不给 `source_chars`
    添字（**仍占 `total` 里一个 span 名额**）。

    ⚠️ `checked == 0` 而 `source_chars > 0` 时 `value` 是 **0.0 而非 `None`**：源在、
    但一个字都没被覆盖，那是真实的**全丢**，报 `None` 反而会把病灶藏起来（该文件「空
    样本 `value = None`」的口径说的是**没东西可测**，这里的源是可测的）。
    """
    # 同一个源 span 可能被多个 chunk 引用 ⇒ 先按 order 归拢，再各自取并集。
    # 读的是 `source_refs`（**源坐标**）—— 不是 `span_refs`，后者的原点在每包包头。
    refs: dict[int, list[tuple[int, int]]] = {}
    for c in chunks:
        for order, start, end in c.source_refs:
            if start is None or end is None or not source_lengths.get(order):
                continue    # 偏移为 None（表格行 / 契约占位行）/ 缺键 / 长度 0 ⇒ 不可切片
            refs.setdefault(order, []).append((start, end))

    total_source = sum(source_lengths.values())
    checked = covered_chars = 0
    for order, raw in refs.items():
        limit = source_lengths[order]
        # 区间**先夹到源长度里**再取并集：越界的引用（偏移算错的那一类）不能靠
        # 「伸到源之外」把覆盖率抬到 1 以上 —— 越界本身由 ⑤ 的 `out_of_bounds`
        # 分类计数，这里只保证分母分子同尺度。
        intervals = sorted((max(0, start), min(limit, end)) for start, end in raw)
        intervals = [(s, e) for s, e in intervals if s < e]
        if not intervals:
            continue
        checked += 1
        cursor = 0
        for start, end in intervals:
            if end <= cursor:
                continue
            start = max(start, cursor)
            covered_chars += end - start
            cursor = end
    return _metric(
        (covered_chars / total_source) if total_source else None,
        checked=checked, total=len(source_lengths),
        source_chars=total_source, covered_chars=covered_chars,
        uncovered_chars=total_source - covered_chars,
    )


def output_char_ratio(
    chunks: list[ChunkView], *, source_lengths: Mapping[int, int]
) -> dict:
    """输出膨胀率：产出字符数 / 源字符数（甲阶段 T5 / D12）。

    与 `content_coverage` 互补、同样**不是** `body_coverage` 的替代：那条看**源侧丢了
    多少**，这条看**产出多花了多少**。分子是 `content` 的**全量**（含包头模板
    `【A / B】\\n`、跨块换行、截断回退行）—— 包头本来就要占下游的上下文预算，不算进去
    等于低估产出。「膨胀」本身不表示好或坏：>1 是模板开销 / 重排版，<1 是源侧丢内容。

    **调用契约：`chunks` 与 `source_lengths` 必须同范围** —— 本函数**不按 `kind` 过滤**，
    分子把传进来的每个 chunk 原样计入。只算文本路径时，两边的非文本部分都要由调用方排除
    （`source_lengths` 只放 `is_text_path` 的 span 时，`chunks` 也必须先滤到
    `kind == "text"`），否则表格 / 契约 chunk 的输出会**只进分子、不进分母**：pptx 上实测
    33712/11279 = **2.99**，而对齐口径是 18348/11279 = 1.63 —— 虚高约 83%，且「pptx 明显
    > PDF」这个预期结论照样成立，报告里看不出来。（`content_coverage` 没有这个洞：非文本
    引用的偏移是 `None`，两边同时排除。）

    没有源长度（`source_chars == 0`）时 `value = None` —— 不拿 0 当分母，也不报 0.0
    冒充「测过了」（该文件的一贯口径）。**零 chunk 同样 `value = None`**：没有任何输出可
    测，**不是**「膨胀 0」—— 对「膨胀率」而言 0.0 恰恰就是模块头点名的那类「完美默认
    值」（读作「零膨胀、没问题」）。另注 `checked == total == len(chunks)` 是构造使然
    （本函数没有「判别性样本」这一档），它只当样本量读，**别当成「全过」的证据**。
    """
    total_source = sum(source_lengths.values())
    total_out = sum(len(c.content) for c in chunks)
    return _metric(
        (total_out / total_source) if (total_source and chunks) else None,
        checked=len(chunks), total=len(chunks),
        source_chars=total_source, output_chars=total_out,
    )


def traceability_rate(chunks: list[ChunkView], items: list[CorpusItem]) -> dict:
    """⑤ 切点可回溯率：每个 span 引用能否在源文本上对上。A 侧为 N/A（返回 `None`）。

    [T11 修正 3]：在 `content` 空间里对（偏移就是按 `content` 记的）。
    偏移为 `None` 的引用（表格行 / 契约类占位行，内容归 P3）不计入 `checked`，
    但计入 `total` —— 「还没有偏移」与「偏移对不上」是两回事，报告里要分得开。

    [T11-R2 诚实性] 3：除边界检查外，**还把 `content[start:end]` 与对应源块的文本
    逐条对照**（应当是源文本的连续子串；对不上按失配类计数并给出例子），
    并附**正文覆盖率**（`body_coverage`）。只查边界的旧口径在「偏移整体错位一个包头
    长度」这类错误上仍能报 1.0（区间照样落在 `content` 内且非空白）。
    """
    total = checked = ok = 0
    source_checked = source_match = 0
    classes: dict[str, int] = {}
    examples: list[dict[str, str | int]] = []
    by_order = {i.reading_order: i.text for i in items}
    for c in chunks:
        for order, start, end in c.span_refs:
            total += 1
            if start is None or end is None:
                continue
            checked += 1
            if not (0 <= start <= end <= len(c.content)) or not c.content[start:end].strip():
                _bump(classes, "out_of_bounds")
                continue
            ok += 1
            slice_text = c.content[start:end]
            source = by_order.get(order)
            if source is None:
                _bump(classes, "source_missing")
                continue
            source_checked += 1
            if slice_text in source:
                source_match += 1
                continue
            kind = _mismatch_class(slice_text, source)
            _bump(classes, kind)
            if len(examples) < 5:
                examples.append(
                    {
                        "reading_order": order,
                        "class": kind,
                        "slice": slice_text[:60],
                        "source": (source or "")[:60],
                    }
                )
    return _metric(
        (ok / checked) if checked else None,
        checked=checked, total=total, n_ok=ok,
        source_match_rate=(source_match / source_checked) if source_checked else None,
        source_checked=source_checked, source_match=source_match,
        mismatch_classes=classes, mismatch_examples=examples,
        body_coverage=body_coverage(chunks),
    )


def _bump(counter: dict[str, int], key: str) -> None:
    counter[key] = counter.get(key, 0) + 1


def _mismatch_class(slice_text: str, source: str) -> str:
    """失配分类（说清「对不上」是哪一类，而不是只报一个失败计数）。

    - `whitespace_differs`：去掉首尾空白后完全相同（只有边界空白被动过）
    - `whitespace_only_differs`：**只**差在空白（换行 ↔ 空格、空白被吞或被加）——
      句子化与打包都会重排块内空白，这一类的切片**指向的是同一段文本**
    - `not_substring`：其余 —— 切片不是源文本的连续子串，**指向了别处**，是真问题
    """
    if slice_text.strip() == source.strip():
        return "whitespace_differs"
    if _squash(slice_text) in _squash(source):
        return "whitespace_only_differs"
    return "not_substring"


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def truth_summary(items: list[CorpusItem], *, examples: int = 3) -> dict:
    """两列标题口径的**分歧**统计（[T11-R2 诚实性] 2 的可见化）。

    两列只在文本路径的项上可能为真（`text_level` 只标在 MinerU 的 `text` item 上，
    旧正则判据也只对带 `text` 的项为真），故分母取 `text_items`。
    `text_level_usable=False` 表示该语料**没有**这列标注 —— 此时 ③④ 的
    `text_level` 列 `value = None`，**不回落**到正则判据（回落等于把对照当独立）。
    """
    text_items = [i for i in items if i.is_text_path and i.text.strip()]
    regex_rule = [i for i in text_items if i.is_regex_heading]
    level = [i for i in text_items if i.text_level is not None]
    regex_rule_only = [i for i in regex_rule if i.text_level is None]
    level_only = [i for i in level if not i.is_regex_heading]
    nonint = sum(
        1 for i in text_items
        if i.text_level is not None and not isinstance(i.text_level, int)
    )
    return {
        "text_items": len(text_items),
        "regex_rule_heading_items": len(regex_rule),
        "text_level_heading_items": len(level),
        "agree": len(regex_rule) - len(regex_rule_only),
        "regex_rule_only": len(regex_rule_only),
        "text_level_only": len(level_only),
        "text_level_usable": bool(level),
        "text_level_note": (
            None
            if level
            else "该语料的 text item 上没有任何 text_level 标注 ⇒ 独立真值列不可用，"
            "③④ 的 text_level 列报 None（不回落正则判据）"
        ),
        "non_integer_text_level_items": nonint,
        "regex_rule_only_examples": [i.text[:40] for i in regex_rule_only[:examples]],
        "text_level_only_examples": [i.text[:40] for i in level_only[:examples]],
        # 分歧的**来源分解**（只说「不一致」不够，要说清是哪一类不一致）：
        # `noise_gate` = 像标题但被 C2/C3 噪声闸门丢掉（旧正则判据当年与切片器同规则，
        # 故这两列在这里必然分道扬镳）；`not_heading_like` = 旧判据压根不认它是标题。
        "text_level_only_by_cause": {
            "noise_gate_c2_c3": sum(1 for i in level_only if i.is_heading_like),
            "not_heading_like": sum(1 for i in level_only if not i.is_heading_like),
        },
    }
