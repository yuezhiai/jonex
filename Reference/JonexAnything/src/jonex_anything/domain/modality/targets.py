"""模态目标采集（spec §5.3 / §5.9）。纯函数，无 IO。

**两种寻址**，别混：

| 场景 | 图从哪来 | 靠什么键 |
| --- | --- | --- |
| ingest 内联 | 刚解出来的 zip | `image_idx` → `img_path`（`image_paths_by_ordinal`） |
| 重跑富化 | 平台对象存储 | `image_idx` + `aext` → `build_asset_key` |

两条路的共同起点都是 `collect_targets`：从**已落库的锚点**里读出「哪条 chunk 要改」。
这样做而不是在内存里算，是因为两种场景必须共用同一份判据（spec §5.9）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import structlog

from jonex_anything.domain.chunk.chunker import (
    IMAGE_ASSET_CTYPES,
    image_asset_ordinals,
)
from jonex_anything.domain.chunk.file_source import (
    FileSourceParseError,
    parse_file_source,
)
from jonex_anything.domain.span.models import SpanDraft, SpanRecord
from jonex_anything.storage.repository import ChunkRecord

logger = structlog.get_logger(__name__)

# 模态目标只有这两类（spec D6）。`table` / `code` / `list` / `equation` / 版式四类
# 都不填 content —— 因为 P3a D5 的推送口径是「content 非空的 chunk 才推」，
# 所以「填不填」就是「进不进检索」的开关。
#
# ⚠ 与 `chunker.IMAGE_ASSET_CTYPES` 目前**同集，但语义不同**：那个管「锚点里要不要
# 带 `image_idx`」（寻址），这个管「要不要调 VLM 生成 content」（富化）。今天两者
# 恰好都是「带图的契约类」，但改其中一个时要**有意识地**判断另一个跟不跟 ——
# 只改一个的后果是「能寻到图但不富化」或「富化了但寻不到图」，都不会报错。
MODALITY_CTYPES: frozenset[str] = frozenset({"image", "chart"})


@dataclass(frozen=True)
class ModalityTarget:
    chunk_index: int
    image_idx: int
    ctype: str
    aext: str | None
    # P2 为这行填的**占位正文**。对 `image` / `chart` 行它正是 MinerU 的图注
    # （`image_caption`+`image_footnote` / `chart_caption`+`chart_footnote`，见
    # `extractor._text_of`），作上下文喂给 VLM（P2 §5.7）；
    # 对 `chart` 行实测恒为空串 —— 两者都在 `chart_prompt` / `image_prompt` 里
    # 按「可能没有」处理。
    #
    # ⚠ 它只保证在**未富化**的投影上等于真图注：这一列（`parsed_chunks.content`）
    # 会被富化原地替换成上一轮的 VLM 输出。真图注的权威来源是 **`parsed_spans.text`**
    # （见 `captions_by_ordinal`），**重跑富化必须用那一个**，否则会把旧结论当新读出
    # 结果喂回模型。
    placeholder: str = ""


def _scan_bitmaps(
    spans: Sequence[SpanDraft | SpanRecord], content_list: Sequence[dict]
) -> tuple[dict[int, str], set[int]]:
    """一趟扫出两个答案：`image_idx → img_path`（**有**位图的）与无位图的号集。

    一趟而不是两趟：序数来自 `_image_ordinals`、item 靠 `content_index` 回指，
    两处判据逐字相同。分开各写一遍必然漂移 —— 那正是 2026-09-26 修掉的 chart
    缺陷的形状（`chunker.IMAGE_ASSET_CTYPES` 与 `_image_ordinals` 的 docstring
    都记着这条教训）。两个公开函数是它的两个出口。

    **看不见 item 的项两个答案都不给**（`content_index` 越界 / item 不是 dict）：
    那时「上游有没有位图」的答案是「不知道」，不是「没有」。归进哪一边都会让一个
    计数指向错误的方向。
    """
    ordinal_of_order = _image_ordinals(spans)
    paths: dict[int, str] = {}
    bitmapless: set[int] = set()
    for span in spans:
        if span.span_type not in IMAGE_ASSET_CTYPES:
            continue
        ordinal = ordinal_of_order[span.reading_order]
        if not (0 <= span.content_index < len(content_list)):
            continue
        item = content_list[span.content_index]
        if not isinstance(item, dict):
            continue
        img_path = item.get("img_path")
        if isinstance(img_path, str) and img_path:
            paths[ordinal] = img_path
        else:
            bitmapless.add(ordinal)
    return paths, bitmapless


def image_paths_by_ordinal(
    spans: Sequence[SpanDraft], content_list: Sequence[dict]
) -> dict[int, str]:
    """`image_idx` → `img_path`（zip 内的键）。

    序数空间与 `chunker._contract_drafts` **逐字一致**（同一个函数
    `image_asset_ordinals`）：本文档全部 `image` + `chart` span 按 `reading_order`
    升序 0-based。**不重算、不另立一套** —— 漂移会让图与 chunk 静默错位
    （`tests/test_modality_targets.py` 有一条用例把两者钉在一起）。

    两个「不算进来」的：
    - `table` item **也带 `img_path`**（实测 469 张表格截图），但不在 `image_idx`
      的序数空间里。混进来会让序数整体错位。
    - 没有 `img_path` 的项 **不产出条目** —— 序数照占（它与切片器发的是同一套号），
      只是那个号在结果里留个洞。这类项在 `chart` item 里实测出现过
      （10 个无 `img_path` 的项）。
      ⚠ 这些洞**不是异常**（原生态 Office 解析实测：`chart` 的 `img_path` 是空串，
      上游就没渲染位图）—— 想知道有哪些洞、好与真异常分开计数，用
      `bitmapless_ordinals()`，别拿本函数的键集合取补集（补不齐）。

    `content_index` 在这里被用到 —— 它存在的意义就是**回指产物**
    （`domain/span/models.py` 的字段注释），而 `reading_order` 表达顺序。
    两者在 document 分支当前恒等，但语义不同，别互相替换。
    """
    return _scan_bitmaps(spans, content_list)[0]


def bitmapless_ordinals(
    spans: Sequence[SpanDraft | SpanRecord], content_list: Sequence[dict]
) -> set[int]:
    """**上游明确没有位图**的模态项，它们的 `image_idx` 集合。

    存在的理由：`image_paths_by_ordinal` 的洞有两种成因，**行为一样、含义相反** ——
    ① 上游压根没为这一项产出位图（原生态 Office 解析实测：MinerU 发出 `img_path`
    为空串的 `chart` item，键在、值是 `''`）；② 产物缺了一块（对面少发图 / 被截断）。
    不分开，富化段的 `no_image` 就会把两者混成一个数，而运维拿着它**无从判断要不要查**
    —— `infra/mineru.py` 在解 zip 那一段已经记过同一条纪律。

    所以 ingest 把本集合交给富化段，那些号单独记进 `no_bitmap`（**有意跳过**，
    与 `gated` 同类），`no_image` 从此只表示「该有却没有」。

    ⚠ **重跑路径（`POST /chunks:enrich`）拿不到它**：`parsed_spans` 不存 `img_path`，
    而重跑只读库。那边的无位图目标仍落进 `no_image` —— 这是「重跑判不出来」，
    不是「重跑发现异常」。
    """
    return _scan_bitmaps(spans, content_list)[1]


def _image_ordinals(
    spans: Sequence[SpanDraft | SpanRecord],
) -> dict[int, int]:
    """`reading_order` → `image_idx`。**本模块不再自己算一份** —— 直接调产出侧那个
    唯一实现（`chunker.image_asset_ordinals`）。

    此前这里抄了一遍「只数 `image`」，产出侧也有一遍，两边靠
    `test_序数空间与切片器一致` 兜着；2026-09-26 修的 chart 缺陷正是这种「两处各写
    一遍」的代价（见 `chunker.IMAGE_ASSET_CTYPES`）。收成一个函数之后，「同一套号」
    才是**结构性事实**，不是靠注释维系的约定。

    `SpanDraft` / `SpanRecord` 都能吃：它只用到 `reading_order` / `span_type`。
    """
    return image_asset_ordinals(spans)  # type: ignore[arg-type]


def captions_by_ordinal(
    spans: Sequence[SpanDraft | SpanRecord],
) -> dict[int, str]:
    """`image_idx` → 该图的**真图注**（`span.text` = MinerU 的图注字段，见 `extractor._text_of`）。

    序数空间与 `image_paths_by_ordinal` **同一套**（同走 `_image_ordinals`）：漂移会让
    图注挂到**别的图**上，而 prompt 里多一句别人的图注**不会报错**、只会让模型答非所问。

    它与 `ModalityTarget.placeholder` 的差别就是本函数存在的理由：**占位正文在文档被
    富化过一次之后就不再是图注了**（`parsed_chunks.content` 已被原地替换成上一轮的
    VLM 输出），而 span 上那份永远是真图注。

    两种 span 表示（`SpanDraft` / `SpanRecord`）都只用到 `reading_order` / `span_type` /
    `text` 三个字段，故签名收两者的联合：解析期（draft）与重跑期（record）同一个函数。

    没有文本的 `image` span **不产出条目**（留洞，不是产出空串）：调用方按
    「传了映射就以映射为准」处理 —— 洞就是**这张图没有图注**。
    """
    ordinal_of_order = _image_ordinals(spans)
    out: dict[int, str] = {}
    for span in spans:
        if span.span_type not in IMAGE_ASSET_CTYPES:
            continue
        caption = (span.text or "").strip()
        if caption:
            out[ordinal_of_order[span.reading_order]] = caption
    return out


def collect_targets(records: Sequence[ChunkRecord]) -> list[ModalityTarget]:
    """从投影行里挑出模态目标。**锚点解不开的行跳过并计数，不使整批失败。**

    解不开不算异常：锚点串是**外部数据**（历史版本写的、人手改过库的），
    写回通道对它的软处理口径与此一致（`patch_file_source` 的两类失败）。
    富化是增强不是存档点（spec D11）—— 一行坏锚点不该让整份文档不富化。

    缺 `image_idx` 的 `ctype=image` 行同样跳过：没有它寻不到图，是坏数据。

    **没有 `aext` 的模态行照收**（`aext=None`）：它是「这次上传没成」、「成本闸
    有意筛掉」，还是「**被重建抹掉**」（`/chunks:rebuild` 重生成投影时 `aext` 一并
    消失，见 `service/rebuild.py::rebuild_chunks` 的 docstring），得由调用方各自
    计数（spec §5.9 的重跑入口要分开报），在这里过滤掉会让这些原因再也分不开。
    """
    out: list[ModalityTarget] = []
    skipped = 0
    for record in records:
        try:
            parts = parse_file_source(record.file_source)
        except FileSourceParseError:
            skipped += 1
            continue
        params = parts.params
        if params.get("ctype") not in MODALITY_CTYPES:
            continue
        image_idx = params.get("image_idx")
        if not isinstance(image_idx, int):
            skipped += 1
            continue
        aext = params.get("aext")
        out.append(
            ModalityTarget(
                chunk_index=record.chunk_index,
                image_idx=image_idx,
                ctype=str(params["ctype"]),
                aext=aext if isinstance(aext, str) and aext else None,
                # 占位正文就是**图注**（见 `ModalityTarget.placeholder` 的注释）。
                # 从**库里那一行**读，不在内存里另算 —— 重跑富化时内存里没有 span。
                placeholder=record.content or "",
            )
        )
    if skipped:
        logger.warning("modality_targets_skipped", count=skipped)
    return out
