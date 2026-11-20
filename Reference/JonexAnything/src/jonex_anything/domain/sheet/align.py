"""表级对齐（xlsx 原生双路提案 §5）：把渲染腿的 `page_idx`/`bbox` 回填到原生表上。

内容以原生腿为权威（免分页 / 免列切 / 免遮挡），坐标与页号由渲染腿单独供给 ——
两边靠**内容指纹**对上：

- 指纹 = **逐格**元素（R1）：表头行全部非空格 + 其后最多 3 个非空行各取前 2 格，
  每格一个元素（`" ".join(text.split())` 折叠空白），不做整行连接。
  只吃**短标识格**（表头 + 行首列），刻意避开长文本 —— 渲染路会截断长格
  （TCE 语料实测长格保真仅 67%），指纹必须取两边都能逐字对上的列。
- 元素匹配（R2，OCR 容错）：精确相等 → 去空白等值（格内插空格）→ **正向**分词
  包含（渲染路并格：一格吞并多个原生格 ⇒ native 的 tokens ⊆ render 的 tokens；
  反向「render 只捕到多词格的一部分」不记满分）→ `SequenceMatcher` 相似度
  ≥ `_ELEMENT_THRESHOLD`。逐格 + 容错 ⇒ 个别格被 OCR 打坏（语料实测
  阈值→國值 同型）不再一票否决整张表。
- **通用元素过滤**（R4）：同一文件的原生表之间共享的格（表头、单位词）不具辨识力
  —— TCE 语料 26/29 张同表头，不过滤时任意一张都会以 0.86+ 命中别人的渲染件。
  被 ≥2 张原生表**精确**引用的元素从各自指纹里剔除；过短（< 2 字符）与纯数字/
  符号占位格一并剔除（`_usable`）。
- 相似度 = `命中元素数 / |过滤后 native 元素数|`。元素级 ⇒ 行序无关、容忍列切。
  阈值语义与 Task 8 一致：≥ 0.8 命中、[0.5, 0.8) 低置信、< 0.5 未命中。
- 命中（≥ `match_threshold`）：同页多块渲染表 = 同一表的碎片 ⇒ **bbox 并集** +
  回填 PDF 页；碎片各消费一次（防一张渲染表被两张原生表重复认领）。
- **跨页 1:N 不发明假框**（spec §5）：命中块落在不同 PDF 页 ⇒ 不回填、计 `cross_page`。
- 低置信与未命中 ⇒ 不回填、分别计数。两种都**不消费**渲染表 ——
  它可能正是后面某张原生表的 100% 命中件。
- 降级 = **宁缺勿错**：所有原生项 `page_idx` 一律先置 None（不保留 sheet 序号 ——
  同一文档两套页码语义正是静默错位类，spec §4.1），只有命中的表被回填 PDF 页号；
  过滤后指纹为空（如两张完全相同的表，无法判断归属）⇒ 不回填、计 unmatched。

纯函数：无 IO、不写日志、不改入参（返回浅拷贝的新 items）。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from html.parser import HTMLParser

MATCH_THRESHOLD = 0.8
LOW_CONFIDENCE_THRESHOLD = 0.5
_FP_ROWS = 3            # 表头之外最多吃几个非空行
_FP_CELLS = 2           # 每个数据行只取前几格（稳定骨架列）
_MIN_ELEMENT_LEN = 2    # 单字符串（`1`/`甲`/`-`）携带的辨识信息太少
_MIN_FUZZY_LEN = 4      # 4 字符以下不做模糊：短格的「相似」多是子串/删字噪声
# 元素级模糊下限（TCE 标定：0.7 与 0.8 语料同结果，取低容忍 OCR）
_ELEMENT_THRESHOLD = 0.7
# 纯数字/符号占位格（`1`、`45.6`、`12%`、`×`、`~` 之类）：两侧都可能有、不具辨识力
_PLACEHOLDER_RE = re.compile(r"^[\d\s.,%+\-−~～<>≤≥=×xX*/()（）:：%‰]+$")


class _RowParser(HTMLParser):
    """极简行/格收集器：`<tr>` 成行、`<td>/<th>` 成格、格内文本原样拼接。

    **不做 colspan/rowspan 展开**、不还原表格语义 —— 指纹要的是「逐格原文」，
    两侧（原生 HTML 与渲染识别 HTML）越接近逐格文本越稳。故不复用
    `domain/chunk/table_grid.py::parse_table_body`（那个带 span 展开，是切块层的
    私有接口面，跨层复用会把两层演化绑死）。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell = []

    def handle_endtag(self, tag):
        if tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag in ("td", "th") and self._cell is not None:
            if self._row is None:          # 畸形 HTML（td 在 tr 外）：丢弃该格
                self._cell = None
                return
            self._row.append("".join(self._cell))
            self._cell = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _norm(text) -> str:
    return " ".join(str(text or "").split())


def _rows_of(item: dict) -> list[list[str]]:
    html = item.get("table_body")
    if not isinstance(html, str) or "<" not in html:
        return []
    parser = _RowParser()
    try:
        parser.feed(html)
    except Exception:  # noqa: BLE001 —— HTMLParser 对苛刻输入的防御（fp 空 = 不参与）
        return []
    return [[_norm(cell) for cell in row] for row in parser.rows]


def table_fingerprint(item: dict, *, rows: int = _FP_ROWS) -> frozenset[str]:
    """表头行全格 + 其后最多 `rows` 个非空行各取前 `_FP_CELLS` 格（非空），逐格入集。

    表头行全空 / 表体为空或畸形 ⇒ `frozenset()`（= 该表不参与匹配，计 unmatched）。
    """
    parsed = _rows_of(item)
    if not parsed:
        return frozenset()
    out = {cell for cell in parsed[0] if cell}
    if not out:
        return frozenset()
    consumed = 0
    for row in parsed[1:]:
        if consumed >= rows:
            break
        head = [cell for cell in row[:_FP_CELLS] if cell]
        if not head:                       # 全空行跳过、不占名额
            continue
        consumed += 1
        out.update(head)
    return frozenset(out)


def _usable(element: str) -> bool:
    """R4 最低护栏：过短（< 2 字符）/ 纯数字与符号占位格不参与指纹匹配。"""
    return len(element) >= _MIN_ELEMENT_LEN and not _PLACEHOLDER_RE.match(element)


def _element_match(native_el: str, render_el: str) -> bool:
    """R2：精确 → 去空格等值（格内插空格）→ 正向分词包含（并格）→ 长格模糊相似。

    分词包含只认**正向**：render 一格并吞多个 native 格（native 的 tokens 全部
    出现在 render 格中）才算命中。反向「render 只捕到 native 多词格的一部分」
    **不记满分** —— Task 8b 复核实测旧实现把该方向同样判 1.0，等于凭「半格」
    认定整格（如 native `指标 含义` ← render `指标`）；收紧后落回模糊档，
    受 `_MIN_FUZZY_LEN` 与 `_ELEMENT_THRESHOLD` 约束。

    短格（去空格后 < `_MIN_FUZZY_LEN`）一律要求精确或分词级命中 —— 长度归一后的
    相似度在短串上区分不了「同型 OCR 损伤」与「另一个短标识」：xls 语料实测
    `dcos`~`cos` 相似度 0.857，会造成整串过配、把 cos 挤成未命中。宁缺勿错。
    """
    if native_el == render_el:
        return True
    a, b = native_el.replace(" ", ""), render_el.replace(" ", "")
    if a == b:
        return True
    ta, tb = native_el.split(), render_el.split()
    # 仅正向（render 并格吞并 native 格）；反向不记分（Task 8b 复核修正）
    if len(ta) < len(tb) and all(t in tb for t in ta):
        return True
    if min(len(a), len(b)) < _MIN_FUZZY_LEN:
        return False
    return SequenceMatcher(None, native_el, render_el).ratio() >= _ELEMENT_THRESHOLD


# 下面两个判据与 `domain/span/extractor.py` 的私有函数**同口径**（bool 不是 int、
# 长度 4、有限数）——但只有 `_page_idx_of` 是**同名同接口**；bbox 侧那边实为
# `_normalize_bbox`（收 list/tuple、无效返 `[]`，接口不同、判据同）。
# 那两处是模块私有，跨模块 import 私有名会把两层演化绑死；复制而非引用，口径若变
# 两处各自有用例钉住。
def _page_idx_of(item: dict) -> int | None:
    value = item.get("page_idx")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _bbox_of(item: dict) -> list[float] | None:
    value = item.get("bbox")
    if not isinstance(value, list) or len(value) != 4:
        return None
    out: list[float] = []
    for v in value:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        out.append(float(v))
    return out


def _union(boxes: list[list[float]]) -> list[float]:
    return [
        min(b[0] for b in boxes), min(b[1] for b in boxes),
        max(b[2] for b in boxes), max(b[3] for b in boxes),
    ]


@dataclass(frozen=True)
class AlignCounts:
    """回填计数（spec §3 的「bbox 回填尺」上报口径；`dataclasses.asdict` 直接进日志）。"""

    tables: int = 0
    matched: int = 0
    merged_fragments: int = 0
    cross_page: int = 0
    low_confidence: int = 0
    unmatched: int = 0


def _native_element_sets(native_tables: list[dict]) -> list[list[str]]:
    """逐表：逐格指纹 → `_usable` → 剔除被 ≥2 张原生表共享的元素（R4）。

    共享元素在**本文件**内不具辨识力（同表头语料里表头格人人都有），留在集合里
    只会让「像别人的表」也拿高分 —— 过滤后每张表只按自己的身份格计分。
    """
    usable = [
        [e for e in sorted(table_fingerprint(it)) if _usable(e)] for it in native_tables
    ]
    support = Counter(e for els in usable for e in els)
    return [[e for e in els if support[e] == 1] for els in usable]


def align_table_boxes(
    native_items: list[dict],
    render_items: list[dict] | None = None,
    *,
    match_threshold: float = MATCH_THRESHOLD,
    low_threshold: float = LOW_CONFIDENCE_THRESHOLD,
) -> tuple[list[dict], AlignCounts]:
    """原生骨架 + 渲染坐标回填。返回 `(浅拷贝的合并 items, 计数)`。"""
    out = [dict(it) if isinstance(it, dict) else it for it in native_items]
    for item in out:
        if isinstance(item, dict):
            item["page_idx"] = None
            # 坐标只由 align 一个权威写：原生产物今天不带 bbox，但将来若带上
            # sheet 坐标（或别的来源），未命中的项绝不许把「page=None 的残留 bbox」
            # 混进合并件 —— 那是第二套坐标语义。命中的表稍后由本函数重新写入。
            item.pop("bbox", None)

    candidates: list[dict] = []
    for item in render_items or []:
        if not isinstance(item, dict) or item.get("type") != "table":
            continue
        elements = [e for e in sorted(table_fingerprint(item)) if _usable(e)]
        page = _page_idx_of(item)
        bbox = _bbox_of(item)
        if not elements or page is None or bbox is None:
            continue
        candidates.append({"els": elements, "page": page, "bbox": bbox, "used": False})

    native_tables = [
        it for it in out if isinstance(it, dict) and it.get("type") == "table"
    ]
    element_sets = _native_element_sets(native_tables)

    tables = matched = merged = cross_page = low = unmatched = 0
    for item, elements in zip(native_tables, element_sets):
        tables += 1
        if not elements:
            unmatched += 1
            continue
        sims: list[tuple[float, dict]] = []
        for cand in candidates:
            if cand["used"]:
                continue
            hits = sum(
                1 for e in elements if any(_element_match(e, r) for r in cand["els"])
            )
            if hits:
                sims.append((hits / len(elements), cand))
        best = max((s for s, _ in sims), default=0.0)
        if best < low_threshold:
            unmatched += 1
            continue
        if best < match_threshold:
            low += 1                 # 不消费候选：它可能正是后面某张表的全中件
            continue
        hits = [cand for s, cand in sims if s >= match_threshold]
        for cand in hits:            # 贪心消费：一张渲染表只被认领一次
            cand["used"] = True
        if len({cand["page"] for cand in hits}) > 1:
            cross_page += 1          # 跨页 1:N：并集会是假框，不回填
            continue
        item["bbox"] = _union([cand["bbox"] for cand in hits])
        item["page_idx"] = hits[0]["page"]
        matched += 1
        merged += len(hits) - 1

    return out, AlignCounts(
        tables=tables, matched=matched, merged_fragments=merged,
        cross_page=cross_page, low_confidence=low, unmatched=unmatched,
    )
