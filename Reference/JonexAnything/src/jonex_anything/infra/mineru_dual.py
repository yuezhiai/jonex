"""表格双路解析（xlsx 原生解析分支提案 v1，spec 2026-10-04 §2.1 / §5）。

**内容走原生直读；坐标与 PDF 由渲染腿单独供给。** 本模块负责两件事：

1. `plan_sheet_legs`（纯函数）：按「后缀 × 模式」定形两条腿 —— 旗标分区（见下）是
   最容易记反的一处，两向都静默/半静默：
   - `convert_office_to_pdf=true` 对 **xlsx/xlsm 是「转换」**（原生腿绝不能带，
     实测带上后对面按渲染路跑：96 条目）；对 **.xls 是「放行」**（原生腿**必须带**，
     不带对面 400：legacy Office 需要 convert_office_to_pdf=true）。
   - 渲染腿只发 `profile=office-to-pdf`、不发旗标。
2. `parse_sheet`（Task 5）：并行两腿 → `domain/sheet/align` 指纹合并 → 合并件与
   `converted_pdf` 交编排层。任一腿失败 = 整体失败（与现状「渲染失败 = 任务失败」同档，
   不静默降级——内容权威那一腿也丢了的话，产物根本不该被当成成功）。
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass
from pathlib import Path

import structlog

from jonex_anything.domain.sheet.align import align_table_boxes
from jonex_anything.domain.span.models import MediaKind
from jonex_anything.infra.mineru import (
    OFFICE_TO_PDF_PROFILE,
    ParseLeg,
    ParseResult,
    parse_leg,
)
from jonex_anything.kernel.errors import ExternalServiceError

logger = structlog.get_logger(__name__)

_SHEET_SUFFIXES = frozenset({".xlsx", ".xlsm", ".xls"})
_LEGACY_SHEET_SUFFIXES = frozenset({".xls"})


@dataclass(frozen=True)
class SheetPlan:
    native: ParseLeg
    render: ParseLeg | None


def plan_sheet_legs(
    file_name: str, *, mode: str, fit_xlsx_width: bool = True
) -> SheetPlan | None:
    """给表格文件定形两条腿；**返回 `None` = 本次不由双路接管**。

    两种 `None` 的成因（调用方一律回落现行单腿 `parse_file`，不在这里区分）：
    - 非表格后缀：doc/ppt 暂不动（spec §2.1 的验收面之外）；
    - `render_only` 回退档：回退的核心价值就是**与历史逐字节同路**（preset 翻译、
      单腿提交都在 `parse_file` 里，这里不许另造一条近似路径）。
    """
    suffix = Path(file_name or "").suffix.lower()
    if suffix not in _SHEET_SUFFIXES or mode == "render_only":
        return None
    native = ParseLeg(
        label="native",
        profile=None,
        convert_office=suffix in _LEGACY_SHEET_SUFFIXES,
        fit_xlsx_width=False,
    )
    if mode == "native_only":
        return SheetPlan(native=native, render=None)
    if mode == "dual":
        render = ParseLeg(
            label="render",
            profile=OFFICE_TO_PDF_PROFILE,
            convert_office=False,
            fit_xlsx_width=fit_xlsx_width if suffix == ".xlsx" else False,
        )
        return SheetPlan(native=native, render=render)
    raise ValueError(f"未知的表格解析模式：{mode!r}")


async def parse_sheet(
    path: Path,
    *,
    plan: SheetPlan,
    media_kind: MediaKind,
    base_url: str,
    timeout: float,
    poll_interval: float,
    backend: str = "",
    api_key: str = "",
) -> ParseResult:
    """并行两腿 → 合并件（原生内容 + 渲染坐标）→ `converted_pdf` 交编排层。

    - **并行提交**：`asyncio.gather(..., return_exceptions=True)`；原生腿内容权威、
      渲染腿出坐标/PDF，总时延 ≈ 渲染腿。
    - **任一腿失败 = 整体失败**：先抛原生腿的（内容权威优先），与现状
      「渲染失败 = 任务失败」同档 —— 不静默降级成一个「内容或坐标缺一半」的产物。
    - **合并**：`align_table_boxes`（内容权威是原生腿，坐标回填见 `domain/sheet/align`）；
      计数经 `sheet_align` 日志上报（spec §3 的 bbox 回填尺）。
    - **images 取原生腿**：原生 office 解析本就产 `image` items（`img_path`），
      渲染腿的图与本产出无关（对齐也从不引用它们）。
    - **converted_pdf 取渲染腿**：`_decode_zip` 解出的 `_converted/{stem}.pdf`；
      native_only 下恒 None（编排层的预览段据此跳过）。
    - **md / middle_json 取原生腿**：两腿都会拿到（`_SUBMIT_FLAGS` 是全局恒发集合），
      但**原生腿是内容权威** —— 渲染腿是它的 PDF 渲染、页数口径不同源，
      Task 6 的页数指标（`len(pdf_info)`）只认原生腿。漏透传的后果是**静默**的
      （xlsx 双路的证据 md 恒跳过落盘、页数恒 None），故有用例钉住。
    """
    if not base_url.strip():
        # 与 `parse_leg` 同一句话，但在这里先拦：不让两腿各自带着坏 base_url 去炸
        raise ExternalServiceError(
            "JONEX_ANYTHING_MINERU_BASE_URL 未配置 —— 无法解析",
            detail={"field": "mineru_base_url"},
        )

    legs = [plan.native] + ([plan.render] if plan.render is not None else [])
    results = await asyncio.gather(
        *(
            parse_leg(path, leg=leg, media_kind=media_kind, base_url=base_url,
                      timeout=timeout, poll_interval=poll_interval, backend=backend,
                      api_key=api_key)
            for leg in legs
        ),
        return_exceptions=True,
    )
    for result in results:                 # 按腿序（原生在前）先抛第一颗异常
        if isinstance(result, BaseException):
            raise result
    native_result = results[0]
    render_result = results[1] if plan.render is not None else None

    merged, counts = align_table_boxes(
        native_result.content_list,
        render_result.content_list if render_result is not None else None,
    )
    logger.info("sheet_align", file=path.name, **asdict(counts))
    return ParseResult(
        content_list=merged,
        media_kind=media_kind,
        images=native_result.images,
        converted_pdf=(render_result.converted_pdf if render_result is not None else None),
        # md / middle_json 认**原生腿**（内容权威、页数口径也与它同源）——
        # 见 docstring 的合并规则；丢了这两行是静默故障（Task 3 Step 0）。
        md=native_result.md,
        middle_json=native_result.middle_json,
    )
