"""源侧指标（spec §5.2.2 六项 + `image_text_ratio`，观测档）—— 单元一 Task 6。

**为什么要有这批尺子**：既有指标全是「切块质量」—— 分子分母都取自 MinerU **已经吐出来**
的 items ⇒ **MinerU 根本没解析出来的东西不在分母里** ⇒ 测不出「该让用户上传清晰版」
那个信号。七条源侧维度把尺子架在解析产物本身上：页产出率抓「末尾丢页」、
`image_text_ratio` 抓「整篇没识别出来」（扫描件 OCR 失败时全图无字，且不依赖页数）、
`images_without_caption` 直接量化 `_first_clean` 双世代兜底失效
（实测 doc_005 的 266 个 image + 40 个 chart 文本全空）。

三条家法（同 `domain/quality/models.py`，写错就是历史事故的重演）：

1. **空样本 `value` 记 `None` 不是 0**（`{}` 是 falsy，判 `is None` 不判真值）。
   两处**刻意**的例外 —— 都是**计数**而非比率，`0` 有确定含义（测得「一个也没有」）：
   `span_type_counts.value`（span 总数）与 `empty_pages.value`（空页数）。
2. **不适用 ⇒ 键缺失**：`media_kind != "document"` 时三条页类维度**不出现在返回字典里**。
   三态因此扩成四档：`None` = 没跑 / `{}` = 跑过零 / 值 / **键缺失 = 不适用**。
3. **纯函数**：无 IO、无 DB、无网络。

页数口径：分母**只**来自 `middle_json["pdf_info"]` 的 `len(...)`；拿不到 ⇒ 报 `None`，
**绝不回落 `max(page_idx) + 1`** —— 那个数只看得到**有内容**的页，末尾连续空页在
`content_list` 里根本不存在，回落等于把「没测」伪装成「测了且正常」。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from jonex_anything.domain.chunk.text_packer import TEXT_PATH_TYPES
from jonex_anything.domain.quality.metrics import _percentile
from jonex_anything.domain.quality.models import Metric
from jonex_anything.domain.span.models import MediaKind, SpanDraft

#: 图类 span：`image_text_ratio` 的分子、`images_without_caption` 的总体。
#: `chart` 与 `image` 在 MinerU 里是**同一种失败**（有图无字）—— 分开算会把同一份
#: 扫描件裂成两条各说一半的信号。
_IMAGE_LIKE_TYPES = frozenset({"image", "chart"})

#: `_IMAGE_LIKE_TYPES` 的**跨模块公开名**：`thresholds._page_yield_zero_fires`（"全是图"
#: 守卫）读的就是这个。同包内也不许 `from ... import _私有名` —— 私有名是模块的内部
#: 实现细节，跨模块使用者一律走这个别名（一份真源，改名时这边当场 `NameError`、
#: 不用靠人记「那行 import 要跟着改」）。
IMAGE_LIKE_TYPES = _IMAGE_LIKE_TYPES

# 乱码字符集（spec §5.2.2「U+FFFD / 私用区 / 控制字符」）—— **写死成常量**，别散在代码里：
#
# - `_REPLACEMENT_CHAR`：U+FFFD REPLACEMENT CHARACTER（解码器替它不认识的字节放进去的）
# - `_PRIVATE_USE_RANGE`：BMP 私用区 U+E000–U+F8FF（字体私有映射的产物，正文里出现即乱码）
# - 控制字符：C0（U+0000–U+001F）+ DEL（U+007F）+ C1（U+0080–U+009F）——三者同属 Unicode
#   Cc 类。**行 / 列分隔（`\t` `\n` `\r`）除外**：它们是文本结构不是乱码（表格行就是
#   `\n` 连接的，见 `extractor._clean_str` 的 list 分支），计进去每张表都成「乱码」。
_REPLACEMENT_CHAR = "\ufffd"
_PRIVATE_USE_RANGE = (0xE000, 0xF8FF)
_BAD_CHAR_CLASSES = ("replacement", "private_use", "control")
_LAYOUT_WHITESPACE = frozenset("\t\n\r")


def _bad_char_class(ch: str) -> str | None:
    """坏字符的类别（不塌缩的逐类计数用）；不是坏字符 ⇒ `None`（字符集见上方常量）。"""
    if ch == _REPLACEMENT_CHAR:
        return "replacement"
    code = ord(ch)
    if _PRIVATE_USE_RANGE[0] <= code <= _PRIVATE_USE_RANGE[1]:
        return "private_use"
    if code <= 0x1F or 0x7F <= code <= 0x9F:
        return None if ch in _LAYOUT_WHITESPACE else "control"
    return None


def _pages_total(middle_json: Mapping[str, object] | None) -> int | None:
    """真页数 = `len(middle_json["pdf_info"])`；拿不到 ⇒ `None`（理由见模块头）。"""
    if not isinstance(middle_json, Mapping):
        return None
    pdf_info = middle_json.get("pdf_info")
    if not isinstance(pdf_info, list):
        return None          # 缺键 / `None` / 不是按页的 list —— 与「没有」同一档：没测
    return len(pdf_info)


def _page_metrics(
    drafts: Sequence[SpanDraft], middle_json: Mapping[str, object] | None
) -> dict[str, Metric]:
    """三条页类维度（`page_yield` / `chars_per_page` / `empty_pages`）。

    只对**文档**模态调用 —— av / audio 没有页这个概念，调用方直接不产这三条
    （**键缺失**，不拿 `value=None` 冒充「不适用」）。

    页数拿不到（`middle_json` 缺失 / 没有 `pdf_info` / `pdf_info` 不是按页的 list，
    含空 list 即 `pages_total == 0`）⇒ 三条全报「没测」：`value=None`、`checked` /
    `total` 记 0，三个分位与空页证据列表同为 `None`（不是 0 / 不是 `[]` —— 那两个
    都会被读成「测过了」）。
    """
    pages_total = _pages_total(middle_json)
    if not pages_total:
        return {
            "page_yield": Metric(value=None, checked=0, total=0),
            "chars_per_page": Metric(
                value=None, checked=0, total=0,
                extra={"p10": None, "p50": None, "p90": None},
            ),
            "empty_pages": Metric(value=None, checked=0, total=0, extra={"pages": None}),
        }

    pages = set(range(pages_total))
    # 分子与页范围**取交**：越界的 `page_idx`（畸形 item）不能把比率顶过 1.0；
    # `page_idx is None` 的 span 是「没有页」的（非文档模态恒如此），一并落在这里。
    pages_with_text = {d.page_idx for d in drafts if d.text} & pages
    # 每页字符数：**一切类型**的文本（含表格 / 图注 —— 表格里认出来的字也是字），
    # 页外的 `page_idx` 丢弃（分子分母同尺度）。
    per_page_chars = dict.fromkeys(range(pages_total), 0)
    for d in drafts:
        if d.page_idx in pages:
            per_page_chars[d.page_idx] += len(d.text or "")
    chars = list(per_page_chars.values())
    empty = sorted(pages - pages_with_text)
    return {
        "page_yield": Metric(
            value=len(pages_with_text) / pages_total,
            checked=len(pages_with_text),
            total=pages_total,
        ),
        "chars_per_page": Metric(
            value=sum(chars) / pages_total,
            checked=sum(1 for c in chars if c),
            total=pages_total,
            # 分位是**按页**的分布（含 0 字符的空页）—— 否则「大部分页是空的」
            # 在分位上不可见。口径复用 `metrics._percentile`（同一公式，不另抄一份）。
            extra={
                "p10": _percentile(chars, 0.1),
                "p50": _percentile(chars, 0.5),
                "p90": _percentile(chars, 0.9),
            },
        ),
        "empty_pages": Metric(
            # 空页数（**不是**列表）：`0` 因此有确定含义（测得「没有空页」），
            # `None` 只在页数拿不到时出现。页码列表是**证据**，进 `extra["pages"]`。
            value=float(len(empty)),
            checked=len(pages_with_text),
            total=pages_total,
            extra={"pages": empty},
        ),
    }


def source_metrics(
    drafts: Sequence[SpanDraft],
    *,
    middle_json: Mapping[str, object] | None,
    media_kind: MediaKind,
) -> dict[str, Metric]:
    """七条源侧维度。返回值**必须是 `dict[str, Metric]`**（`QualityReport.source` 的类型；
    组装处 Task 8 逐项调 `Metric.to_dict()`）—— 混进裸 dict / 裸 list 会在组装处炸。

    维度、形状与口径（`value` 一律是该维度的**头号标量** —— 消费侧按它排序 / 设阈，
    不必知道 `extra` 的键名）：

    | 维度 | `value` | `checked` / `total` | `extra` |
    |---|---|---|---|
    | `page_yield` | 有内容页数 / 总页数 | 有内容页数 / 总页数 | — |
    | `chars_per_page` | 总字符 / 总页数（均值） | 有字符页数 / 总页数 | `p10` `p50` `p90` |
    | `span_type_counts` | span 总数 | 非空文本 span 数 / span 总数 | 逐类型计数 |
    | `image_text_ratio` | 图类 span 数 / 文本路径 span 数 | 文本路径 span 数 / span 总数 | — |
    | `mojibake_rate` | 坏字符数 / 文本路径总字符数 | 文本路径 span 数 / span 总数 | 逐类计数 |
    | `images_without_caption` | 空文本图类数 / 图类总数 | 图类总数 / 图类总数 | — |
    | `empty_pages` | 空页数 | 有内容页数 / 总页数 | `pages`：排序页码列表 |

    ⚠ 三处**刻意**的形状，别「优化」掉：

    - `span_type_counts.value` 与它的 `total` **同值**（都是 span 总数）：`value` 是这条
      维度的头号标量，设阈 / 排序的消费侧因此不必知道 `extra` 的键名、也不必特判形状。
    - `empty_pages.value` 是**空页数**而不是页码列表：列表是**证据**，进 `extra["pages"]`；
      这样 `value = 0` 有确定含义（测得「没有空页」）、`value is None` 只在页数拿不到时
      出现 —— 三态契约因此完好（若 `value` 是列表，`[]` 既是「没有空页」又是「没测」）。
    - **`chars_per_page` 与 `mojibake_rate` 的字符口径不同**：前者数一切类型的文本
      （问「这页有多少字」，表格里认出来的字也是字），后者只算文本路径
      （问「正文乱没乱」）。两者各量各的，别顺手统一。

    `media_kind != "document"` ⇒ **三条页类维度键缺失**（不是 `value=None`：`None` 已被
    「没测 / 分母为 0」占用，再表达「这条链路根本没有页」是把两个含义压进同一个信号）；
    其余四条照常产出，分母为 0 的自然走 `value=None`。
    """
    out: dict[str, Metric] = {}
    if media_kind == "document":
        out.update(_page_metrics(drafts, middle_json))

    total_spans = len(drafts)
    text_path = [d for d in drafts if d.span_type in TEXT_PATH_TYPES]
    image_like = [d for d in drafts if d.span_type in _IMAGE_LIKE_TYPES]

    out["span_type_counts"] = Metric(
        value=float(total_spans),
        checked=sum(1 for d in drafts if d.text),
        total=total_spans,
        # 分类不塌缩：每个 `span_type` 一个键（不是只报一个总数）。
        # ⚠ 类型名是**客户端可控**的（`extractor` 侧 `str(item.get("type") or "unknown")`）：
        # 某个 item 的 type 若恰好叫 `value` / `checked` / `total`，摊平时会**盖掉**那三个
        # 标量键（`extra` 可覆盖前三键是 `Metric.to_dict()` 的既定语义）。MinerU 的类型
        # 词表里没有这三个词，故按裁定保持「逐类型一个键」的形状，不前缀化、不改名。
        extra=dict(Counter(d.span_type for d in drafts)),
    )

    out["image_text_ratio"] = Metric(
        # 扫描件 OCR 失败时全图无字 ⇒ 这是「整体没识别出来」最直接的信号，且不依赖页数。
        value=(len(image_like) / len(text_path)) if text_path else None,
        checked=len(text_path),
        total=total_spans,
    )

    classes: dict[str, int] = dict.fromkeys(_BAD_CHAR_CLASSES, 0)
    text_chars = 0
    for d in text_path:
        for ch in d.text or "":
            text_chars += 1
            cls = _bad_char_class(ch)
            if cls is not None:
                classes[cls] += 1
    out["mojibake_rate"] = Metric(
        # 分母只算**文本路径**的字符：表格 / 图注里的坏字符不算「正文乱码」。
        value=(sum(classes.values()) / text_chars) if text_chars else None,
        checked=len(text_path),
        total=total_spans,
        extra=classes,
    )

    out["images_without_caption"] = Metric(
        # 样本量 = 图类总数（不是 span 总数）：这条只问「有图的那些」。
        value=(sum(1 for d in image_like if not d.text) / len(image_like))
        if image_like
        else None,
        checked=len(image_like),
        total=len(image_like),
    )
    return out
