"""三档阈值与判定（单元一 Task 10 · 标定）—— **纯常量 + 纯函数**（无 IO / 无 DB / 无网络）。

**本模块的每一条阈值都必须写得出它的来源**（哪个分布、哪些样本、什么分位）——
说不出来源的不许进代码（Task 10 裁定 B：一个编出来的阈值比一个空缺更糟，
空缺能被看见，编出来的数会被当成有依据的）。本期标定样本 = 57 上 `kb_chain_demo`
的 **24 份真机文档**（跨 ready/failed/纯图/视频/音频/表格），产物与逐维度分布见
`.local-verify/docq-calib/`（不入库）与 Task 10 的标定报告。

## 本期标定出的判据（只有两条，都落在**源侧**）

| 判据 | 档次 | 触发条件 | 来源 |
|---|---|---|---|
| `page_yield_zero` | bad | 文档档 `page_yield == 0.0`（拿到页数、没有一页认出字）**且** 表格 span 数 == 0（表格带表体 ⇒ 内容还在）**且** 图类 span > 0（全是图） | 13 份有页文档：0.0 ×3、其余最低 0.2759；命中的 2 份是纯图档（png/jpg，产物是空 chunk），第 3 份 0.0（xlsx 带表格）被守卫排除 |
| `zero_spans` | bad | `span_type_counts.value == 0`（一个 span 都没产出） | 24 份里 1 份（2 秒无语音空视频，`chapters/segments/slides` 全空 ⇒ 0 span / 0 chunk） |

⚠️ **部署耦合（读 F8 前必须知道）**：`page_yield` 依赖 `middle_json`，而当前部署在
57 的镜像**不认 `return_middle_json`**（Task 10 报告 §0.1）⇒ 在生产现状下
`page_yield` 恒为「没测」（`value=None`）⇒ `page_yield_zero` 一律**不适用**。
**标定出的 2 条判据里，今天真正在跑的只有 `zero_spans` 一条。**

**`suspect` 档本期不可达 —— 这是结构性的**：`judge` 只有三分支
（有命中 ⇒ `bad` / 至少一条评过 ⇒ `ok` / 一条都评不了 ⇒ `None`），**没有任何产出
`suspect` 的代码路径**；且没有任何维度在样本上分得出「中间状态」
（逐维理由见 `UNCALIBRATED`）。要加 `suspect` 档，改的首先是 `judge` 的分支结构
与新样本的标定 —— 光往 `RULES` 里加判据只会得到 `bad`。这是**如实记录的空白**，
不是忘了做。

## 为什么只有源侧两条（**这是本期的关键结论**）

24 份样本里**没有一份是「真正的坏文档」**（没有扫描件、没有烂图 OCR 失败件）：
切块侧 15 条维度全部落在各自的好端（`traceability_rate` 12×1.0、`oversize_ratio`
22×0.0、`body_coverage` ≥0.9739、`content_coverage`（除表格档）≥0.8583 …），
**没有任何一条有坏样本**。两条例外也都查明了来路、都不足以定阈值：

- `sentence_cut_rate` 真机上有判别样本（`n_discriminating` 113/52/8，不再是离线语料的 0），
  但唯一非零观测（586KB txt，0.0105 = 2/191）**两例都是伪影** —— 句子以 `。”` 收尾，
  而终止符集不含右引号 ⇒ 假阳性。修终止符集属另立任务（会动 ① 的历史数字）。
- `mojibake_rate` 唯一非零观测（docx，0.0008 = 1 字）是 `U+F0B7` 私用区**项目符号**
  （Wingdings 项目符号的常见落点），良性。

⇒ **不许**在这两条上定 `bad`（一设就把好文档打成坏档）。

## 判定语义（三态，同 `models.py` 的家法）

- `verdict="ok"` = **至少一条已标定判据真的评过（适用）且全未命中**。
  ⚠ 它**不是**「全维度通过」——本期只标定了两条，其余维度的空白见 `UNCALIBRATED`。
  「**这一份文档到底评过哪几条**」由 `calibrated_rules` 落进载荷（正面陈述，
  消费侧据此渲染「ok（已标定 N 条判据未见命中）」）。
- `verdict="bad"` = 命中至少一条，`reasons` 逐条列出（**分类不塌缩**：一条判据一个名字，
  不许塌成「质量差」）。
- `verdict=None` = **一条已标定判据都不适用**（今天只有 rebuild 路径：源侧输入拿不到
  ⇒ 两条判据都无从评）。与 `ok` 是两回事，别把「没评」读成「评过了」。

`attribution` 由**命中判据所属的侧**决定（源侧差 ⇒ `mineru` / 切块侧差 ⇒ `pipeline` /
两侧都中 ⇒ `both`）；**没有命中 ⇒ `unknown`**（没有要归的因 —— 与 rebuild 的
`unknown`（结构性拿不到输入）同值不同因，枚举里没有中立档，逐条理由见 models.py）。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal

from jonex_anything.domain.quality.models import Attribution, Metric, Verdict
from jonex_anything.domain.quality.source_metrics import IMAGE_LIKE_TYPES

# ── 判据名（**消费侧的词汇表**，一条判据一个名字；分类不塌缩）──────────────────
REASON_PAGE_YIELD_ZERO = "page_yield_zero"
REASON_ZERO_SPANS = "zero_spans"

#: 判据所属的侧 → 归因档。源侧 = 「MinerU 那一侧认没认出来」（含视频链 / ASR 链 ——
#: 本期判据只覆盖源侧，故 `pipeline` / `both` 今天不可达，等切块侧有阈值后用）。
_SIDE_ATTRIBUTION: dict[str, Attribution] = {
    "source": "mineru",
    "pipeline": "pipeline",
}

#: 判据真的在读的维度（**「每个维度要么被判据读、要么在 `UNCALIBRATED` 里」**这条
#: 不变量的机器可查落点 —— 用例逐字读它）。新增判据时同步加进来。
CALIBRATED_DIMS: frozenset[str] = frozenset({"page_yield", "span_type_counts"})

#: **本期未标定的维度**（维度名 → 一句话理由）。这不是装饰：Task 10 的裁定 B 要求
#: 「空缺能被看见」—— 报告里逐条有依据，代码里留一份索引，免得后来人以为「没写
#: 就是没想过」。新增阈值时**同时删掉这里的对应行**（两处就是两把尺子）。
UNCALIBRATED: Mapping[str, str] = {
    # 源侧
    "chars_per_page": "与 page_yield 同界（3 份样本同时为 0，其余最低 120 —— 探针 PDF）⇒ 无独立判定力",
    "image_text_ratio": "无坏样本；且目标形态（整篇没识别出来）下 text_path 为空 ⇒ 值为 None（测不到）",
    "mojibake_rate": "无坏样本；唯一非零观测 0.0008 是 1 个私用区项目符号（良性）",
    "images_without_caption": "好文档 0.51~0.97、纯图档 1.0 ⇒ 区间重叠，好/坏不可分",
    "empty_pages": "与 page_yield 同一信号（页尺度的另一表达）⇒ 未独立标定",
    # 切块侧
    "sentence_cut_rate": "唯一非零观测全是 `。”` 伪影（终止符集不含右引号）⇒ 无坏样本",
    "length_distribution": "22 份 oversize_ratio 全 0.0 ⇒ 无坏样本",
    "body_coverage": "12 份 ∈ [0.9739, 1.0] ⇒ 无坏样本",
    "heading_retention": "6 份 ∈ [0.9938, 1.0] ⇒ 无坏样本（且只在 8/17 文档上可用：其余无 text_level 标注）",
    "topic_mix_rate": "12 份 ≤ 0.0025 ⇒ 无坏样本",
    "traceability_rate": "12 份恒 1.0 ⇒ 无坏样本；且它量的是流水线不变量（不是文档质量）",
    "content_coverage": "无坏样本（最低 0.8583 是 2 页探针 PDF）；表格档的 0.0 是设计形态 ⇒ 判定须以 checked>0 为前提",
    "output_char_ratio": "12 份 ∈ [0.9083, 1.389] ⇒ 无坏样本（低端 0.91 是好文档的探针 PDF）",
}

# —— 阈值常量（**每条都在上方判据表里**）──────────────────────────────────────
#: `page_yield` 的下界。不是分位、是**自然边界**：0 = 一页都没认出字。
#: 分布（13 份有页文档）：0.0 ×3 / 0.2759 / 0.5 / 0.5357 / 0.6667 / 0.6857 /
#: 0.8824 / 0.9969 / 1.0 ×3 —— 坏端与最近的好样本间距 0.2759。
PAGE_YIELD_ZERO = 0.0


def _metric_value(source: Mapping[str, Metric], name: str) -> float | None:
    metric = source.get(name)
    return None if metric is None else metric.value


def _type_count(source: Mapping[str, Metric], span_type: str) -> int:
    """`span_type_counts` 的逐类型计数（**键缺失 ⇒ 0**：没这个类型与 0 个同义）。"""
    metric = source.get("span_type_counts")
    if metric is None:
        return 0
    raw = metric.extra.get(span_type, 0)
    return raw if isinstance(raw, int) else 0


def _page_yield_zero_fires(source: Mapping[str, Metric] | None) -> bool | None:
    """判据 `page_yield_zero`：`None` = 不适用（**别把它读成 False**）。

    不适用有两种：① 源侧输入拿不到（rebuild）；② 这条不是文档档 / 页数拿不到
    （`page_yield` 键缺失 = av/audio；值为 `None` = 没有 `middle_json` 的文本快路径）
    ——`page_yield` 的三态在这里**必须**判 `is None`（`0.0` 是命中、`None` 是没测，
    判真值会把「没测」当成命中，正好把好事读成坏事）。

    两道守卫都是**机制**不是调参（样本各有一份反例撑着），且它们给的是 **`None`（不适用）**
    而不是 `False`（评过未中）—— 「这条判据对这形态不表态」与「评过、没问题」是两回事
    （后者会被读成一份正确的读数）：

    - **表格 span > 0 ⇒ 不适用**：表格按网格重渲染、表体就是内容 ⇒ 有表格的文档
      即便一个字都没「文本」也**有可检索内容**。反例 = xlsx `sample-with-image`
      （`page_yield == 0` 但有表格 ⇒ 判它会误伤）。
    - **图类 span > 0 才命中**：收敛到「全是图、没认出一个字」这一机制
      （扫描件 / 纯图上传是这个形状）；对「文本路径空、也没有图」的未知形态
      同样**不表态**（没有样本、不猜）。
    """
    if source is None:
        return None
    value = _metric_value(source, "page_yield")
    if value is None:                       # 键缺失（av/audio）或页数拿不到（txt/md）
        return None
    if value > PAGE_YIELD_ZERO:
        return False                        # 有页认出了字 ⇒ 评过、未中
    if _type_count(source, "table") > 0:
        return None                         # 表格兜住内容：判据对这形态不表态
    if not any(_type_count(source, t) for t in IMAGE_LIKE_TYPES):
        return None                         # 文本路径空、也没有图：没有样本，不猜
    return True


def _zero_spans_fires(source: Mapping[str, Metric] | None) -> bool | None:
    """判据 `zero_spans`：一个 span 都没产出（**什么都没解析出来**）。

    `span_type_counts.value` 是 span 总数（它与 `total` 同值，见 source_metrics 的
    形状说明），`checked` 另算非空文本数 —— 这里读 `value`（总数）。

    非确定性警示：样本里那份 2 秒空视频**历史任务行记的是 1 span / 1 chunk**、
    本次解析是 0 span（视频链的产出随内容/版本浮动）⇒ 这条判据在 av 档上会
    **时而命中时而落空**，它陈述的是「**这一次**什么都没产出」这个事实。
    """
    if source is None:
        return None
    value = _metric_value(source, "span_type_counts")
    if value is None:                       # 与 0 不是一回事：没测 ≠ 测得零
        return None
    return value == 0.0


@dataclass(frozen=True)
class Rule:
    """一条判据：名字 / 哪一侧 / 触发函数（返回 `True` 命中、`False` 评过未中、`None` 不适用）。

    ⚠️ `fires` 的签名**只吃 `source`** ⇒ 切块侧判据今天**表达不出来**（想说「低
    `body_coverage`」得先改本协议，让 `fires` 能拿到 `chunking`）—— 「切块侧有阈值的
    那天不用改」只对 `judge` 的**调用点形态**成立，对 `Rule` 类型不成立（见 `judge`）。
    """

    reason: str
    side: Literal["source", "pipeline"]
    fires: Callable[[Mapping[str, Metric] | None], bool | None]


#: 判据表。**顺序 = `reasons` 的顺序**（消费侧按元组读，别排序 —— 排序会随名字变）。
RULES: tuple[Rule, ...] = (
    Rule(REASON_PAGE_YIELD_ZERO, "source", _page_yield_zero_fires),
    Rule(REASON_ZERO_SPANS, "source", _zero_spans_fires),
)


@dataclass(frozen=True)
class Judgment:
    """三档判定结果（`verdict` 与 `QualityReport.verdict` 同一域：`None` = 未判定）。

    `calibrated_rules` = 本次**真的评过的判据名**（`fires` 返回 `True`/`False`，
    顺序 = `RULES` 顺序）；**不适用（`None`）的不收**、命中的收 —— 它是「`ok` 到底
    意味着什么」的可渲染依据（进报告载荷，见 `QualityReport.calibrated_rules`）。
    空元组 = **跑了、零条判据被评过**（今天只有 rebuild），**不是** `None`。
    """

    verdict: Verdict | None
    reasons: tuple[str, ...]
    calibrated_rules: tuple[str, ...]
    attribution: Attribution


def _attribution(sides: set[str]) -> Attribution:
    """命中判据的侧集合 → 归因档（没有命中 ⇒ `unknown`，枚举里没有中立档）。"""
    if not sides:
        return "unknown"
    if len(sides) == 1:
        return _SIDE_ATTRIBUTION[next(iter(sides))]
    return "both"


def judge(
    *, source: Mapping[str, Metric] | None, chunking: Mapping[str, Metric]
) -> Judgment:
    """跑判据表 → `(verdict, reasons, attribution)`。**纯函数**。

    `chunking` 本期**没有任何判据用到**（`UNCALIBRATED` 逐条写了为什么）——
    参数留在签名里是让「两侧都比」在结构上成立：`attribution` 的四档映射
    （source ⇒ mineru / pipeline ⇒ pipeline / 两侧 ⇒ both）由判据所属的侧决定。
    ⚠️ 「切块侧有阈值的那天不改」**只对这里的调用点形态成立**（`judge(source=…,
    chunking=…)` 已经在签名里）：`Rule.fires` 的签名只吃 `source` ⇒ 要表达「低
    `body_coverage`」这类切块侧判据**必须改 `Rule` 协议**（让 fires 能拿到
    `chunking`），不是「什么都不用动」。

    `ok` 的判据是「**至少一条判据真的评过**（返回 `True`/`False`）且全未命中」：
    一条都评不了（今天的 rebuild：源侧输入拿不到）⇒ `verdict=None`（未判定）——
    不许拿 `ok` 占位，它是一个主张。**「一共评过哪几条」另有出口**：
    `calibrated_rules`（`verdict="ok"` 本身说不出这一点，消费侧读它才渲染得出
    「ok（已标定 N 条判据未见命中）」）。
    """
    results = [(rule, rule.fires(source)) for rule in RULES]
    fired = [rule for rule, hit in results if hit is True]
    evaluated = [rule for rule, hit in results if hit is not None]
    if fired:
        verdict: Verdict | None = "bad"
    elif evaluated:
        verdict = "ok"
    else:
        verdict = None
    return Judgment(
        verdict=verdict,
        reasons=tuple(rule.reason for rule in fired),
        calibrated_rules=tuple(rule.reason for rule in evaluated),
        attribution=_attribution({rule.side for rule in fired}),
    )
