"""解析质量报告的纯数据结构（spec §5.4 定稿）。**无 IO、无 DB、无网络。**

本文件是单元一的形状源：源侧指标（Task 6）、切块侧视图（Task 7）、两条接入路径
（Task 8）都往它里面填；批次 C/D 按它建表与展示。

三条家法（写错就是历史事故的重演）：

1. **空样本 `value` 记 `None`，不是 0**：报告里必须能一眼看出「没东西可测」
   与「测了且全过」—— 它们共用同一个数字是事故的形状
   （`evals/metrics.py` 的 `_metric` docstring 有完整理由）。
2. **三态契约**：`None` = 没跑 / `{}` = 跑过零 / 值。**判 `is None`，不要判真值**
   （`{}` 是 falsy）。
3. **`Metric.to_dict()` 与 `_metric()` 输出同形**：指标函数算出来的 dict 与
   `Metric` 序列化回去的 dict 是**同一份形状**，否则组装处（Task 8）会有两份形状。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, get_args

#: 观测档的三档。**只驱动提示文案、不拦任何东西**；但它是消费侧（平台列 / 前端徽标）
#: 按值开关的枚举，拼错的档在那里就是一个无人认识的字符串 ⇒ 构造即校验。
Verdict = Literal["ok", "suspect", "bad"]

#: 归因四档（坏在谁身上）。同 `Verdict`：「写错就静默」的枚举面 ⇒ 构造即校验。
Attribution = Literal["mineru", "pipeline", "both", "unknown"]

# 取值域**从 Literal 派生**（不从字面量再抄一遍 —— 两处抄写就是两把尺子）。
_VERDICTS: tuple[str, ...] = get_args(Verdict)
_ATTRIBUTIONS: tuple[str, ...] = get_args(Attribution)


def _ensure_enum(value: str, allowed: tuple[str, ...], field_name: str) -> None:
    """「写错就静默」的枚举面统一闸：取值不在域内 ⇒ 当场 `ValueError`。

    `Literal` 只在类型检查器里起作用，而本仓**没有 mypy 闸门**（`pyproject.toml`
    只有可选的 `ruff check`）⇒ 闸门放在构造处（「构造即校验」，同 `SemanticScores`
    拒 NaN 的家法）。拼错的取值不会报错，只会在下游变成「无人认识的字符串」
    （前端徽标空白、平台列读不出档位、归类错到别的桶），指不到根因。
    """
    if value not in allowed:
        raise ValueError(
            f"未知的 {field_name}：{value!r}（可选 {allowed}）—— "
            "它是「写错就静默」的枚举面，拼错的地方不会报错、只会读不出/归错类"
        )


@dataclass(frozen=True)
class Metric:
    """一个维度。**空样本 `value` 记 None，不是 0**（三态契约的同一口径）。

    `checked` / `total` 是**样本量**：报告里必须能一眼看出「没东西可测」
    与「测了且全过」—— 它们共用同一个数字是历史事故的形状。
    """

    value: float | None
    checked: int
    total: int
    extra: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """展开成 `evals/metrics.py` 的 `_metric()` 原始形状：`{value, checked, total, **extra}`。

        **扁平**（`n_ok` 这类诊断量直接在顶层），不是 `{"extra": {...}}` 嵌套 ——
        组装处（Task 8）拿到的「指标函数的 dict」与「`Metric` 序列化回去的 dict」
        必须是同一份形状。键序与覆盖语义与 `_metric` 逐字同构（`extra` 可覆盖前三键）。
        """
        out: dict[str, object] = {
            "value": self.value, "checked": self.checked, "total": self.total,
        }
        out.update(self.extra)
        return out


@dataclass(frozen=True)
class QualityReport:
    """一份解析质量报告。**观测档**：`verdict` 只驱动提示文案，不拦任何东西。

    `stage` **对齐平台既有 `step_code`**（本期恒 `"parse"`），不新造阶段枚举；
    `reasons` 是**分类不塌缩**的标签元组；`suggested_actions` 是**契约不是展示文本**
    —— 每个阶段声明自己支持哪些动作，UI 据此渲染按钮（本期只有 `"reparse"`）。

    三处字段级的三态契约（`None` = 没跑 / 值），各自都有**确定**的成因，别合并：

    - `verdict=None`：**未判定** —— **一条已标定判据都不适用**（阈值与判据表见
      `domain/quality/thresholds.py`；今天只有 rebuild 命中这一档：源侧输入
      结构性拿不到）。反过来说 `"ok"` 是一个**主张**（「按已标定的判据看没问题」），
      而平台列 / 前端徽标是**按值开关**的 ⇒ 拿 `"ok"` 给「没评过」占位，会把一份
      什么都没解析出来的文档显示成**判定通过**。⚠️ `"ok"` **不是**「全维度通过」：
      本期只标定了源侧两条判据，未标定的逐维理由在同模块的 `UNCALIBRATED`。
      ⚠️ 更窄的一层：今天两条判据都是很窄的 `bad` 规则 ⇒ `"ok"` 实际只等于
      「**不是这两种极端形态**」，**不等于「文档质量好」** —— 载荷靠
      `calibrated_rules` 把「到底评过几条」说出来（见下）。
    - `source=None`：**源侧输入根本拿不到**（rebuild 路径从 DB 读 `SpanRecord`，
      没有 `content_list` / `middle_json`）。⚠️ 与「跑过零」（`{}`）不是一回事：
      `{}` 是**测了、一条也没有** —— 塌进同一个信号就是本仓反复记档的那类合并
      （`{}` 是 falsy，判 `is None` 不判真值）。
    - `md=None`：**没有可展示的 md 证据**（这份解析没产 md / 落盘失败 / 平台存储
      不可用）。**只有对象确实在存储里**才给键 —— 报告声称一个取不到的键，前端拿它
      去取就是 404，而报告却写着它存在。

    `calibrated_rules` 与邻近两个字段的分工各一句（**语义不许重叠**）：

    - `source` 是**指标读数**（源侧七维的 `Metric` 字典；`None` = 输入拿不到）——
      「量出了什么数」；`calibrated_rules` 与指标值**无关**，说的是「**哪些尺子上了场**」。
    - `verdict` 是**档位**（好 / 坏 / 未判定）—— 「结论」；`calibrated_rules` 是
      **结论的样本量依据**（`"ok"` 本身读不出「一共评过几条」）—— 「结论覆盖到哪」。
    - 空元组 `()` = **跑了、零条判据被评过**（rebuild / 判据全不适用），**不是**
      `None`（这条字段上根本没有「没跑」这一档：判定过程必跑）—— 与 `reasons=()`
      同口径，`to_dict()` 保留键出 `[]`。用**正面陈述**（评过什么）而不是
      `uncalibrated_dims`（没查什么）：消费侧要渲染的是「ok（已标定 N 条判据
      未见命中）」。
    """

    stage: str                    # 对齐既有 step_code，本期恒 "parse"
    verdict: Verdict | None       # 观测档：只驱动提示文案；None = 未判定（判据全不适用）
    reasons: tuple[str, ...]      # **分类，不塌缩**
    calibrated_rules: tuple[str, ...]  # 本次真的评过的判据名（() = 跑了、零条；无默认值）
    source: dict[str, Metric] | None  # 源侧；None = 结构性拿不到输入（≠ 跑过零 `{}`）
    chunking: dict[str, Metric]   # 切块侧（evals/metrics.py 的同一批函数算出）
    chunk_stats: dict[str, object]  # ChunkStats 现有计数（白拿）
    attribution: Attribution
    suggested_actions: tuple[str, ...]   # **契约不是展示文本**（本期只有 "reparse"）
    md: dict[str, object] | None  # {"key": ..., "digest": ...}；None = 无证据可用

    def __post_init__(self) -> None:
        """构造即校验：报告里三个「写错就静默」的枚举面 —— `stage` / `verdict` / `attribution`。

        它们的共同失效类一样：拼错的取值不报错，只在下游变成「无人认识的字符串」
        （前端徽标空白、平台列读不出档位、归类错到别的桶），指不到根因。
        其中 `verdict` 与 `attribution` 在这里闸住（`Literal` 只在类型检查器里起作用，
        而本仓没有 mypy 闸门）；**`stage` 没有值域闸是刻意的** —— 它的取值域属于平台
        `_NODE_BY_STEP`（`step_code`），在本仓抄一份就是新造阶段词汇（spec §5.4），
        它的闸是「必填 + 调用方显式给」（字段无默认值，同 `modality_enrich` 的先例）。

        `verdict` 的闸**只在非 `None` 时生效**：`None` 是契约内的「未判定」，
        不是待校验的取值 —— 但拼错的档（`"meh"`）照样当场拒。
        """
        if self.verdict is not None:
            _ensure_enum(self.verdict, _VERDICTS, "verdict")
        _ensure_enum(self.attribution, _ATTRIBUTIONS, "attribution")

    def to_dict(self) -> dict[str, object]:
        """JSON 可序列化的整份报告（落库 / 过 API 的形态），键序与 spec §5.4 一致
        （`calibrated_rules` 是 Task 10 评审追加的自描述字段，插在 `reasons` 旁）。

        元组一律展开成数组（`reasons` / `calibrated_rules` / `suggested_actions`），
        `Metric` 逐项展开成扁平指标 dict；`source` / `verdict` / `md` 为 `None` 时
        **保留键**（`null`）—— 丢键会把「没跑」与「跑过零」混成一类（三态契约）。
        `calibrated_rules` 的空元组**保留键**出 `[]`（不是 `null`）：零条判据被评过
        是「跑了」的一档，与 `reasons=()` 同口径。
        """
        return {
            "stage": self.stage,
            "verdict": self.verdict,
            "reasons": list(self.reasons),
            "calibrated_rules": list(self.calibrated_rules),
            "source": (
                None if self.source is None
                else {name: m.to_dict() for name, m in self.source.items()}
            ),
            "chunking": {name: m.to_dict() for name, m in self.chunking.items()},
            "chunk_stats": dict(self.chunk_stats),
            "attribution": self.attribution,
            "suggested_actions": list(self.suggested_actions),
            "md": self.md,
        }
