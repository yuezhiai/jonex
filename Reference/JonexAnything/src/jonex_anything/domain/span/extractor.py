"""content_list → SpanDraft 的纯函数提取器。

无 IO、无 DB、无网络。同一输入恒产出同一输出。
（唯一的副作用是畸形 item 的 warning 日志，不影响返回值。）
shape 归一化在这里做，范围校验归 ingest（见 spec §6.5）。
"""

from __future__ import annotations

from typing import Any

import structlog

from jonex_anything.domain.span.models import MediaKind, SpanDraft
from jonex_anything.domain.text_sanitize import clean_text
from jonex_anything.kernel.errors import ValidationError
from jonex_anything.kernel.numeric import finite

logger = structlog.get_logger(__name__)

_TEXT_PASSTHROUGH_TYPES = frozenset({"text", "page_footnote", "equation"})


def _normalize_bbox(v: Any) -> list[float]:
    """只做 **shape 归一化**，不做范围校验（范围归 ingest，见 spec §6.5）。

    注意函数名带 normalize 是历史包袱 —— 输入已是 0-1000 归一化后的值，
    这里只负责形状与有限性。
    """
    if not isinstance(v, (list, tuple)) or len(v) != 4:
        return []
    out = [finite(x) for x in v]
    if any(x is None for x in out):
        return []
    return [float(x) for x in out]


def _clean_str(v: Any) -> str | None:
    """str → 清洗后非空则原值；list[str] → 清洗后非空项以 \\n 连接；其余 → None。

    清洗（剔 NUL 等控制字符）放在这里而不是入库前：切片器按 span 文本算
    `char_start`/`char_end`，**先删再算**偏移才与入库文本自洽 —— 详见
    `domain/text_sanitize.py` 的模块说明。
    """
    if isinstance(v, str):
        return clean_text(v)
    if isinstance(v, (list, tuple)):
        parts = [
            p for p in (clean_text(x) if isinstance(x, str) else None for x in v) if p
        ]
        return "\n".join(parts) if parts else None
    return None


def _first_clean(item: dict, *keys: str) -> str | None:
    """按序取第一个**非空**的键值 —— 图注键名跨 MinerU 世代兜底用。

    ⚠ 为什么必须兜底（2026-09-26 实测，缺陷正身）：图注键名有两个世代 ——
    老 `mineru_online` 云 API 给 `img_caption` / `img_footnote`
    （`docs/document-reference/image-reference-accuracy-fix-plan.md` 记的就是它，
    旧链路 RAGAnything 也按这个读），而 GPU 上跑的 fork 给的是
    `image_caption` / `image_footnote`（chart 另有一套 `chart_caption` / `chart_footnote`）。
    本模块原实现**只认 `img_caption`** ⇒ 在 fork 上恒取不到 ⇒ `image` span 的 `text`
    恒为 None ⇒ 图注从来没喂进过 VLM（实测 `doc_005` 的 266 个 image span、40 个 chart
    span，`text` 全为空）。旧链路本来就是双键兜底（`chunk_utils.py:43`），这里照做。
    """
    for k in keys:
        v = _clean_str(item.get(k))
        if v:
            return v
    return None


def _text_of(item: dict) -> str | None:
    """按 spec §6.3 的显式优先级取代表性文本。"""
    item_type = item.get("type")
    # `type` 可以是任意 JSON 值（含 list/dict）。必须显式判类型：
    # `item_type in _TEXT_PASSTHROUGH_TYPES` 会对左操作数做哈希，
    # 遇到不可哈希值直接抛 TypeError，使**整个文档**提取失败 ——
    # 违背本模块「单 item 畸形只跳过、不使整批失败」的契约。
    if not isinstance(item_type, str):
        return None
    if item_type in _TEXT_PASSTHROUGH_TYPES:
        return _clean_str(item.get("text"))
    if item_type == "code":
        v = _clean_str(item.get("text"))
        return v if v is not None else _clean_str(item.get("code_body"))
    if item_type == "table":
        return _clean_str(item.get("table_body"))
    if item_type == "image":
        parts = [
            p
            for p in (
                _first_clean(item, "image_caption", "img_caption"),
                _first_clean(item, "image_footnote", "img_footnote"),
            )
            if p is not None
        ]
        return "\n".join(parts) if parts else None
    # `chart` 的图注字段是**自己的**一套（`chart_caption` / `chart_footnote`）——实测键集合
    # `['bbox','chart_caption','chart_footnote','content','img_path','page_idx','type']`。
    # 2026-09-26 补：此前**根本没有 chart 分支**，chart 行的占位正文与喂给 VLM 的 caption
    # 因此恒空 —— chart 富化出来的 content 里没有图注上下文（P2 §5.7 的意图对它从未生效）。
    if item_type == "chart":
        parts = [
            p
            for p in (
                _first_clean(item, "chart_caption"),
                _first_clean(item, "chart_footnote"),
            )
            if p is not None
        ]
        return "\n".join(parts) if parts else None
    return None


def _scoped_clean_str(item: dict, expected_type: str, key: str) -> str | None:
    """只在 `type == expected_type` 时取该字段，否则 None。

    作用域限定是刻意的：其它类型的同类字段已经在 `text` 里（image 的
    `img_caption`、code 的 `code_body`），再存一份是重复。
    """
    if item.get("type") != expected_type:
        return None
    return _clean_str(item.get(key))


def _page_idx_of(item: dict) -> int | None:
    v = item.get("page_idx")
    if isinstance(v, bool) or not isinstance(v, int):
        return None
    return v


def _text_level_of(item: dict) -> int | None:
    """MinerU 的标题层级。**非正整数一律视为「无层级」**。

    与 `_page_idx_of` 同形 —— `isinstance(v, bool) or not isinstance(v, int)` 这个
    写法不是啰嗦：`isinstance(True, int) is True`，只判 `isinstance(v, int)` 会把
    JSON 里的 `"text_level": true` 当成 1 级标题。下界同理：`-1` / `0` 也不是层级。
    """
    v = item.get("text_level")
    if isinstance(v, bool) or not isinstance(v, int) or v < 1:
        return None
    return v


def _extract_document(payload: list) -> list[SpanDraft]:
    drafts: list[SpanDraft] = []
    for i, item in enumerate(payload):
        if not isinstance(item, dict):
            logger.warning("skip_non_dict_item", media_kind="document", content_index=i)
            continue
        drafts.append(
            SpanDraft(
                content_index=i,
                reading_order=i,
                span_type=str(item.get("type") or "unknown"),
                page_idx=_page_idx_of(item),
                bbox=_normalize_bbox(item.get("bbox")),
                time_start=None,
                time_end=None,
                text=_text_of(item),
                caption=_scoped_clean_str(item, "table", "table_caption"),
                footnote=_scoped_clean_str(item, "table", "table_footnote"),
                list_items=_scoped_clean_str(item, "list", "list_items"),
                text_level=_text_level_of(item),
            )
        )
    return drafts


# flatten 顺序固定为 chapters → segments → slides（spec §6.2）
_AV_GROUPS: tuple[tuple[str, str], ...] = (
    ("chapters", "chapter"),
    ("segments", "segment"),
    ("slides", "slide"),
)

# 分组**键**的集合，供调用方判断「payload 里是否还有本提取器没能解释的内容」
# （api/routers/spans.py 的零草稿告警判据）。公开导出而非让调用方另抄一份：
# 判据必须与上面这张 flatten 表**同源**，否则 fork 改了分组名时两边会各说各话。
AV_GROUP_KEYS: frozenset[str] = frozenset(key for key, _ in _AV_GROUPS)

# audio payload（`service/audio.build_audio_payload` 的出口形状）的键集合，
# 供调用方判断「payload 里是否还有本提取器没能解释的内容」
# （api/routers/spans.py 的零草稿告警判据）。公开导出而非让调用方另抄一份：
# 判据必须与本函数的读取面**同源**（同 `AV_GROUP_KEYS` 的理由）。
AUDIO_PAYLOAD_KEYS: frozenset[str] = frozenset(
    {"language", "duration", "summary", "groups"}
)


def _extract_av(payload: dict) -> list[SpanDraft]:
    drafts: list[SpanDraft] = []
    for key, span_type in _AV_GROUPS:
        group = payload.get(key)
        if group is None:
            continue
        if not isinstance(group, list):
            logger.warning("skip_non_list_av_group", media_kind="av", group=key)
            continue
        for i, item in enumerate(group):
            if not isinstance(item, dict):
                logger.warning(
                    "skip_non_dict_item", media_kind="av", group=key, index=i
                )
                continue
            # 连续递增：畸形 item 不占位，故 av 的 reading_order 恒为 [0, N)
            idx = len(drafts)
            drafts.append(
                SpanDraft(
                    content_index=idx,
                    reading_order=idx,
                    span_type=span_type,
                    page_idx=None,
                    bbox=[],
                    time_start=finite(item.get("start")),
                    time_end=finite(item.get("end")),
                    text=_clean_str(item.get("title"))
                    if span_type == "chapter"
                    else _clean_str(item.get("text")),
                    text_level=None,
                )
            )
    return drafts


def _extract_audio(payload: dict) -> list[SpanDraft]:
    """audio payload → spans：至多 1 条前导 `chapter`（全局摘要）+ 每组合 1 条 `segment`。

    - 前导 span：`summary` 为 dict 且 text 非空才产；`entity_type` 非空时追加
      `\\n类型：{entity_type}` 行。时间锚 `0.0 → duration`，duration 非有限 ⇒ 双 None
      （同生同灭）。
    - 组 span：`【组摘要】{s}\\n\\n{t}`（s 空则纯 `{t}`）；`start`/`end` 任一非有限
      ⇒ 双 None。
    - 空/畸形组跳过**不占号**（`content_index`/`reading_order` 稠密，同 `_extract_av`）。
    - `groups` 缺键 / `None` 按空列表处理（= 「没这档内容」，非畸形；畸形判定只针对
      **显式给了但类型错**的值）—— `spans:ingest` 的「改名仍告警」用例依赖这条：
      改名后提取要能跑出 0 span、由 API 层去告警，而不是在提取层先抛。
    """
    groups = payload.get("groups")
    if groups is None:
        groups = []
    elif not isinstance(groups, list):
        raise ValidationError(
            "audio payload 的 groups 必须是 list",
            detail={"actual_type": type(groups).__name__},
        )
    drafts: list[SpanDraft] = []
    summary = payload.get("summary")
    if isinstance(summary, dict):
        text = _clean_str(summary.get("text"))
        if text:
            entity_type = _clean_str(summary.get("entity_type"))
            body = f"【全局摘要】{text}"
            if entity_type:
                body = f"{body}\n类型：{entity_type}"
            duration = finite(payload.get("duration"))
            drafts.append(
                SpanDraft(
                    content_index=0,
                    reading_order=0,
                    span_type="chapter",
                    page_idx=None,
                    bbox=[],
                    time_start=0.0 if duration is not None else None,
                    time_end=duration,
                    text=body,
                    text_level=None,
                )
            )
    # 跳过日志的 `index` 一律 = **组列表内位置**（与 av 分支同义，E5）：`len(drafts)`
    # 是产物侧计数，有前导 chapter 时会指错证据的位置。
    for i, item in enumerate(groups):
        if not isinstance(item, dict):
            logger.warning(
                "skip_non_dict_item", media_kind="audio", group="groups", index=i
            )
            continue
        text = _clean_str(item.get("text"))
        # 纯空白 = 空（`_clean_str` 不 strip；`test_空组文本被跳过不占号` 钉的口径）
        if not text or not text.strip():
            logger.warning(
                "skip_empty_audio_group", media_kind="audio", group="groups", index=i
            )
            continue
        group_summary = _clean_str(item.get("summary"))
        body = f"【组摘要】{group_summary}\n\n{text}" if group_summary else text
        start, end = finite(item.get("start")), finite(item.get("end"))
        if start is None or end is None:
            start = end = None  # 同生同灭（validate_inputs 要求成对）
        idx = len(drafts)
        drafts.append(
            SpanDraft(
                content_index=idx,
                reading_order=idx,
                span_type="segment",
                page_idx=None,
                bbox=[],
                time_start=start,
                time_end=end,
                text=body,
                text_level=None,
            )
        )
    return drafts


def extract_spans(payload: Any, *, media_kind: MediaKind) -> list[SpanDraft]:
    """把解析产物提取成 span 草稿列表。

    `media_kind` 由调用方判定，不由提取器猜（spec §6.2）。
    """
    if media_kind == "document":
        if not isinstance(payload, list):
            raise ValidationError(
                "document payload 必须是 list",
                detail={"actual_type": type(payload).__name__},
            )
        return _extract_document(payload)
    if media_kind == "av":
        if not isinstance(payload, dict):
            raise ValidationError(
                "av payload 必须是 dict（VideoResult）",
                detail={"actual_type": type(payload).__name__},
            )
        return _extract_av(payload)
    if media_kind == "audio":
        if not isinstance(payload, dict):
            raise ValidationError(
                "audio payload 必须是 dict",
                detail={"actual_type": type(payload).__name__},
            )
        return _extract_audio(payload)
    raise ValidationError("未知 media_kind", detail={"media_kind": str(media_kind)})
