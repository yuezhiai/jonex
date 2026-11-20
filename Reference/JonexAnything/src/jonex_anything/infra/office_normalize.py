"""`.xlsx` 打印设置归一：宽表转 PDF 后不再按「列」分页（宽表列切修复）。

**背景（2026-10-04 实测）**：office 一律先转 PDF（span 支持所需），LibreOffice 按
**打印分页**排版 —— 没设「按宽度适页」的宽 sheet 会被横向切成多页（每页一截列带）。
MinerU 逐页识别成「多张各自带表头的表」，而横向片段超出其跨页合并能力
（`cross_page_table_merge` 只做**纵向**续页）；下游（span/chunk）只是忠实序列化，
于是「告警等级为 1 的指标」这类按行问题在库里被切成片段、答不出来。

实测（TCE 默认告警阈值基线建议表，28 sheets）：原文件提交部署版 MinerU 得到
96 条目 / 89 表（目标 sheet 被切成 4+2+8 三张列片段）；本模块归一后 30 条目 / 29 表
（一 sheet 一表），目标 sheet 恢复为 **1 张 14 列完整表**、`natgw_failover | … | 1`
落在同一行。

**手法**：zip 级 XML 手术（不重排工作簿、不依赖 openpyxl、其余条目逐字节保留）——
每个 `xl/worksheets/sheetN.xml`：
- 补 `<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>`（已有 sheetPr/pageSetUpPr 时就地补属性）；
- 在 `pageMargins` 之后补/改
  `<pageSetup fitToWidth="1" fitToHeight="0" orientation="landscape" paperSize="8"/>`。
`fitToHeight=0` = 纵向仍正常分页（纵向续页归 MinerU 既有合并管线）。

**v2（2026-10-04 对账尺实测，同 200 DPI）**：`orientation=landscape + paperSize=8(A3)`
把等效页宽从 A4 竖版 595pt 提到 **1191pt**，对 41 行 × 14 列的 VPC 表：等级列空率
**91%→0%**、6 个「等级=1」指标命中 **1/6→5/6**、行匹配 23/40→37/40。成分对照（哪些
有效）：A3+landscape ≫ A3 竖版（空率仍 54%）≈ A4 landscape（等级系统性错位）——
起效的是**等效页宽档位**，故两者成对设置。

**超宽表护栏**：fitToWidth 是无条件等比缩小——超宽表会缩到不可读（新的风险面）。
按列宽估算缩放比（`<cols>` 求和、缺省 8.43 字符折 48pt），低于
`_MIN_SCALE`（0.35 ≈ 字号 <3.5pt）的 sheet **跳过归一**（回落历史行为：可读但列切）
并 WARN（带 sheet 名与估计值）——保证归一化不吃负收益。

**边界**：只处理 `.xlsx`（legacy `.xls` 是二进制、做不了；`.xlsm` 未纳入）；
归一失败 **fail-open** —— WARN + 原字节，预处理缺陷不得阻断解析。
"""
from __future__ import annotations

import io
import re
import zipfile

import structlog

logger = structlog.get_logger(__name__)

_WORKSHEET_RE = re.compile(r"xl/worksheets/sheet\d+\.xml")
_FIT_SHEETPR = '<sheetPr><pageSetUpPr fitToPage="1"/></sheetPr>'
_FIT_PAGESETUP_ATTRS = ('fitToWidth="1" fitToHeight="0" '
                        'orientation="landscape" paperSize="8"')
# 护栏阈值：估算缩放比低于此值（≈ 10pt 字缩到 <3.5pt）→ 该 sheet 跳过归一。
_MIN_SCALE = 0.35
# A3 横版可打印宽（1191pt − 默认 0.7in 边距 ×2 ≈ 1091pt）——与页边距假设同源。
_PRINTABLE_WIDTH_PT = 1091.0
# Excel 列宽（字符）→ pt 的常用折算：px = 宽×7+5（96dpi），pt = px×0.75。
_DEFAULT_COL_CHARS = 8.43


def _sheet_width_pt(xml: str) -> float:
    """估算工作表横向总宽（pt）：<cols> 显式宽度求和、缺省列按 8.43 字符折算。"""
    max_col = 0
    dim = re.search(r'<dimension ref="[A-Z]+1?:?([A-Z]+)\d*"', xml)
    if dim:
        letters = dim.group(1)
    else:
        letters = max((m.group(1) for m in re.finditer(r'<c r="([A-Z]+)\d+"', xml)),
                      key=len, default="") or ""
    for ch in letters:
        max_col = max_col * 26 + (ord(ch) - 64)
    if max_col == 0:
        return 0.0
    widths = {i: _DEFAULT_COL_CHARS for i in range(1, max_col + 1)}
    for cm in re.finditer(r'<col\b[^>]*/>', xml):
        tag = cm.group(0)
        mn = re.search(r'\bmin="(\d+)"', tag)
        mx = re.search(r'\bmax="(\d+)"', tag)
        wd = re.search(r'\bwidth="([0-9.]+)"', tag)
        if not (mn and mx and wd):
            continue
        for i in range(int(mn.group(1)), int(mx.group(1)) + 1):
            if i in widths:
                widths[i] = float(wd.group(1))
    return sum((w * 7 + 5) * 0.75 for w in widths.values())


def _patch_sheet_xml(xml: str) -> str:
    """给单张 worksheet 的 XML 注入按宽度适页设置（幂等）。"""
    # ① sheetPr / pageSetUpPr
    if "<sheetPr" not in xml:
        xml = re.sub(r"(<worksheet\b[^>]*>)", r"\1" + _FIT_SHEETPR, xml, count=1)
    else:
        self_closed = re.search(r"<sheetPr\b[^>]*/>", xml)
        opened = re.search(r"<sheetPr\b[^>]*>(.*?)</sheetPr>", xml, re.S)
        if self_closed:
            attrs = self_closed.group(0)[len("<sheetPr"):-2].rstrip()
            repl = f'<sheetPr{attrs}><pageSetUpPr fitToPage="1"/></sheetPr>'
            xml = xml[: self_closed.start()] + repl + xml[self_closed.end():]
        elif opened:
            inner = opened.group(1)
            if "<pageSetUpPr" in inner:
                if "fitToPage" not in inner:
                    inner = re.sub(r"<pageSetUpPr\b", '<pageSetUpPr fitToPage="1"', inner, count=1)
            else:
                # pageSetUpPr 是 sheetPr 子元素的**最后一个**（schema 顺序），故追加
                inner = inner + '<pageSetUpPr fitToPage="1"/>'
            xml = xml[: opened.start(1)] + inner + xml[opened.end(1):]

    # ② pageSetup：改或补（补在 pageMargins 之后，schema 顺序）。
    # 四项属性先剥后插：旧值不剥会与新值并存成**重复属性**（非法 XML，渲染端行为未定义）。
    def _fix_setup(m: re.Match) -> str:
        tag = m.group(0)
        for attr in ("fitToWidth", "fitToHeight", "orientation", "paperSize"):
            tag = re.sub(rf'\s*{attr}="[^"]*"', "", tag)
        return tag.replace("<pageSetup", f"<pageSetup {_FIT_PAGESETUP_ATTRS}", 1)

    if re.search(r"<pageSetup\b[^>]*/?>", xml):
        xml = re.sub(r"<pageSetup\b[^>]*/?>", _fix_setup, xml, count=1)
    else:
        new_tag = f"<pageSetup {_FIT_PAGESETUP_ATTRS}/>"
        margins = re.search(r"<pageMargins\b[^>]*/>", xml)
        if margins:
            xml = xml[: margins.end()] + new_tag + xml[margins.end():]
        else:
            xml = xml.replace("</worksheet>", new_tag + "</worksheet>", 1)
    return xml


def fit_xlsx_page_setup(data: bytes) -> bytes:
    """重建 zip：worksheet 条目注入「按宽度适页 + A3 横版」，其余条目逐字节保留（含压缩类型）。

    超宽 sheet（估算缩放比 < `_MIN_SCALE`）跳过归一 + WARN；非 zip / 坏 zip 抛异常 ——
    由调用方（`maybe_fit_xlsx`）决定 fail-open。
    """
    zin = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zout:
        for item in zin.infolist():
            payload = zin.read(item.filename)
            if _WORKSHEET_RE.fullmatch(item.filename):
                xml = payload.decode("utf-8")
                width_pt = _sheet_width_pt(xml)
                scale = _PRINTABLE_WIDTH_PT / width_pt if width_pt else 1.0
                if width_pt and scale < _MIN_SCALE:
                    logger.warning("xlsx_fit_width_skipped_ultrawide",
                                   sheet=item.filename, width_pt=round(width_pt),
                                   est_scale=round(scale, 3))
                else:
                    xml = _patch_sheet_xml(xml)
                payload = xml.encode("utf-8")
            zout.writestr(item, payload)      # 保留 ZipInfo（含压缩类型/时间戳）
    return buf.getvalue()


def wants_fit(name: str, enabled: bool) -> bool:
    """本次归一**可能生效**（开关开 + 后缀受本模块支持）——调用点据此决定
    「要不要把整份文件读进内存」（归一必须拿到全量字节做 zip 手术）。

    判据是**唯一**一处：`maybe_fit_xlsx` 内部与 `infra/mineru.py` 的调用点共用；
    两处各写一份后缀判断，漂移的代价是主上传路径要么白读、要么漏归一（两者都静默）。
    ⚠ 「可能生效」≠「实际生效」：坏 zip fail-open、超宽 sheet 被护栏跳过，都会原样返回。
    """
    return enabled and (name or "").lower().endswith(".xlsx")


#: zip-based Office 后缀（legacy `.xls/.doc/.ppt` 是二进制、不适用）。
_OFFICE_ZIP_SUFFIXES = (".xlsx", ".xlsm", ".docx", ".docm", ".pptx", ".pptm")


def wants_zip_normalize(name: str) -> bool:
    """是否是 zip-based Office 文件（`.xlsx/.docx/.pptx` 等）。"""
    return (name or "").lower().endswith(_OFFICE_ZIP_SUFFIXES)


def normalize_zip_entry_names(data: bytes) -> bytes:
    """把 zip 条目名里的 `\` 改成 `/`。

    现场（2026-10-20）：`02_历史维修工单.xlsx` 的 zip 条目名是
    `xl\worksheets\sheet1.xml`，LibreOffice 报 `source file could not be
    loaded`，dual 渲染腿整任务失败；改成 `/` 后同一文件转换成功。
    **没有反斜杠时原样返回同一对象**（不重建、不改变字节）。
    """
    zin = zipfile.ZipFile(io.BytesIO(data))
    if not any("\\" in item.filename for item in zin.infolist()):
        return data
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zout:
        for item in zin.infolist():
            payload = zin.read(item.filename)
            info = zipfile.ZipInfo(
                item.filename.replace("\\", "/"), date_time=item.date_time)
            info.compress_type = item.compress_type
            info.comment = item.comment
            info.extra = item.extra
            info.external_attr = item.external_attr
            info.internal_attr = item.internal_attr
            info.create_system = item.create_system
            zout.writestr(info, payload)
    return buf.getvalue()


def maybe_normalize_zip_names(name: str, data: bytes, *, enabled: bool = True) -> bytes:
    """提交 MinerU 前的 zip 条目名归一；不适用 / 坏输入一律 **fail-open** 原字节。"""
    if not enabled or not wants_zip_normalize(name) or not data:
        return data
    try:
        fixed = normalize_zip_entry_names(data)
    except Exception as exc:  # noqa: BLE001 预处理缺陷不得阻断解析
        logger.warning("office_zip_name_normalize_failed", file=name,
                       error=f"{type(exc).__name__}: {exc}")
        return data
    if fixed is not data:
        logger.info("office_zip_name_normalized", file=name,
                    in_bytes=len(data), out_bytes=len(fixed))
    return fixed


def maybe_fit_xlsx(name: str, data: bytes, *, enabled: bool) -> bytes:
    """提交 MinerU 前对 `.xlsx` 做归一；其余情况原样返回（坏输入 **fail-open**）。"""
    if not wants_fit(name, enabled) or not data:
        return data
    try:
        fitted = fit_xlsx_page_setup(data)
    except Exception as exc:  # noqa: BLE001 预处理缺陷不得阻断解析
        logger.warning("xlsx_fit_width_failed", file=name,
                       error=f"{type(exc).__name__}: {exc}")
        return data
    logger.info("xlsx_fit_width_applied", file=name,
                in_bytes=len(data), out_bytes=len(fitted))
    return fitted
