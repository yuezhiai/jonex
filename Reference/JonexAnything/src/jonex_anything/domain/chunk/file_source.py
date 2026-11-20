"""`file_source` 锚点串的产出侧与**读取侧**（spec §5.8 / §5.4 / D20）。

本模块同时是锚点串的**读取侧**：键名表 `_KEY_TO_PARAM` 是唯一权威映射
（写回通道要「读出现有锚点 → 合并补丁 → 重建」，见 `parse_file_source` /
`render_file_source` / `patch_file_source`），它把锚点串的键名对到
`build_file_source` 的形参名。

**键名约定先读** `docs/file-source-anchor-keys.md`：读取方是显式字段表，
未知键被静默忽略 —— 写错键名不会报错，只会永远读不回来。

**上限是 240 字节，不是 240 字符**：这条此前只存在于旧切片层
（`stages.py:1293` 的 `_FILE_SOURCE_MAX_CHARS`），权威的 `build_file_source`
没有任何长度限制。它的动机是 LightRAG 把 `file_source` 当文件名、撞 Linux 的
**255 字节**上限 → `[Errno 36] File name too long` → 删除失败 → reparse 不收敛。
约束单位既然是字节，计量就必须是字节：`table_cols` 里一个汉字 3 字节，按
`len()` 数字符会放过 317 字节的串（`chars=239 bytes=317`）—— **旧实现的按字符
口径是潜伏缺陷**，它拦不住自己想拦的那个失败。本项目按 `len(s.encode("utf-8"))`
计量，240 留 15 字节余量。LightRAG 退场后应复核这条是否还需要。

**四级降级链**（有损，顺序固定）：

1. 榨 `table_cols` 的值（先按值截断，榨干则整段丢弃）
2. 丢 `cell_start=` / `cell_end=` 段
3. 丢 `pspans=` 段
4. 丢 `trace=`，再丢 `file=`（这两段是平台侧元数据，本项目缺省不写）

必填段 `kb=` / `doc=` / `tenant=` / `chunk=` **任何一级都不丢**。四级跑完**仍**超限时，
串**原样返回**并置 `degraded=True` —— `(str, bool)` 的形状表达不了「降级了但还是超」，
所以对**病态的超长调用方标识**（超长 `doc_id` / 无锚点可丢时超长的 `table_sig` 等）
不保证 ≤ 240 字节；这类输入的后果由调用方自担（`degraded=True` 是唯一的信号）。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from jonex_anything.kernel.errors import FileSourceParseError, ValidationError

MAX_BYTES = 240             # Linux 文件名上限 255 字节的 240 投影（留 15 字节余量）
_TABLE_COLS_MAX = 60        # 列名段值的字符封顶（与旧实现同口径）


def _nbytes(s: str) -> int:
    """约束量的单位是**字节**（Linux 文件名上限），故全程按 UTF-8 字节计量。"""
    return len(s.encode("utf-8"))


def _fmt(v: object) -> str:
    return f"{v:.3f}" if isinstance(v, float) else str(v)


def _sanitize_cols(cols: str) -> str:
    """列名值不能带段分隔符 `|`，且封顶 60 字符（与旧实现同口径）。"""
    return cols.replace("|", " ")[:_TABLE_COLS_MAX]


def build_file_source(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    chunk_index: int,
    # 字符偏移：**必须**写缩写键名
    cstart: int | None = None,
    cend: int | None = None,
    # 位置锚点
    page: int | None = None,
    page_end: int | None = None,
    pspans: str | None = None,
    tstart: float | None = None,
    tend: float | None = None,
    image_idx: int | None = None,
    aext: str | None = None,
    # 表格锚点
    table_idx: int | None = None,
    table_sig: str | None = None,
    table_cols: str | None = None,
    row_start: int | None = None,
    row_end: int | None = None,
    cell_start: int | None = None,
    cell_end: int | None = None,
    # 类型
    ctype: str | None = None,
    # 平台侧元数据（本项目拿不到，缺省不写）
    storage_key: str | None = None,
    trace_id: str | None = None,
) -> tuple[str, bool]:
    """拼锚点串。返回 `(串, 是否触发了降级)`。"""
    anchors: list[str] = []
    if cstart is not None and cend is not None:
        anchors.append(f"cstart={cstart}")
        anchors.append(f"cend={cend}")
    if page is not None:
        anchors.append(f"page={page}")
    if page_end is not None:
        anchors.append(f"page_end={page_end}")
    if pspans:
        anchors.append(f"pspans={pspans}")
    if tstart is not None:
        anchors.append(f"tstart={_fmt(tstart)}")
    if tend is not None:
        anchors.append(f"tend={_fmt(tend)}")
    if image_idx is not None:
        anchors.append(f"image_idx={image_idx}")
    if aext:
        anchors.append(f"aext={aext}")
    if table_idx is not None:
        anchors.append(f"table_idx={table_idx}")
    if table_sig:
        anchors.append(f"table_sig={table_sig}")
    cols_value = _sanitize_cols(table_cols) if table_cols else None
    if cols_value:
        anchors.append(f"table_cols={cols_value}")
    if row_start is not None and row_end is not None:
        anchors.append(f"row_start={row_start}")
        anchors.append(f"row_end={row_end}")
    # cell_* 段可丢（降级 2），下面按前缀过滤即可
    if cell_start is not None and cell_end is not None:
        anchors.append(f"cell_start={cell_start}")
        anchors.append(f"cell_end={cell_end}")
    if ctype:
        anchors.append(f"ctype={ctype}")

    def render(parts: list[str], *, with_trace: bool = True, with_file: bool = True) -> str:
        """`file=` 与 `trace=` 可被降级 4 摘掉，故头部与尾部也在渲染时拼。"""
        head = f"kb={kb_id}|doc={doc_id}|tenant={tenant_id}"
        if with_file and storage_key is not None:
            head += f"|file={storage_key}"
        head += f"|chunk={chunk_index}"
        tail = f"|trace={trace_id}" if with_trace and trace_id is not None else ""
        return "|".join([head, *parts]) + tail

    full = render(anchors)
    if _nbytes(full) <= MAX_BYTES:
        return full, False

    # 降级 1：榨 table_cols（按**值**长度算 keep，不能按段全长 —— 段里还有键名）。
    # keep 以**字符**计，但砍掉的字节数 ≥ 砍掉的字符数，故 overflow 按字节算仍保证 ≤ 上限。
    for idx, part in enumerate(anchors):
        if part.startswith("table_cols="):
            value = part[len("table_cols=") :]
            overflow = _nbytes(full) - MAX_BYTES
            keep = max(0, len(value) - overflow - 1)
            if keep == 0:
                anchors.pop(idx)
            else:
                anchors[idx] = f"table_cols={value[:keep]}"
            full = render(anchors)
            break

    if _nbytes(full) <= MAX_BYTES:
        return full, True

    # 降级 2：丢 cell_*
    anchors = [a for a in anchors if not a.startswith(("cell_start=", "cell_end="))]
    full = render(anchors)
    if _nbytes(full) <= MAX_BYTES:
        return full, True

    # 降级 3：丢 pspans
    anchors = [a for a in anchors if not a.startswith("pspans=")]
    full = render(anchors)
    if _nbytes(full) <= MAX_BYTES:
        return full, True

    # 降级 4：丢平台侧可选段 —— 先 trace=，再 file=
    full = render(anchors, with_trace=False)
    if _nbytes(full) <= MAX_BYTES:
        return full, True
    full = render(anchors, with_trace=False, with_file=False)
    if _nbytes(full) <= MAX_BYTES:
        return full, True

    # 四级跑完仍超限：原样返回（不截断、不抛），degraded=True 是唯一信号
    return full, True


# ── 反向解析（spec §5.4）：写回通道要「读出现有锚点 → 合并补丁 → 重建」 ──

# 锚点串的键名 → build_file_source 的形参名。
# ⚠ 这是**唯一权威映射**：`kb=` / `doc=` / `tenant=` / `chunk=` 四个必填段，
# 以及 `file=` / `trace=` 两个可选段，在两侧的名字都不一样（历史命名），
# 写错一个不会报错 —— 读取方是显式字段表，未知键被静默忽略。
_KEY_TO_PARAM: dict[str, str] = {
    "kb": "kb_id",
    "doc": "doc_id",
    "tenant": "tenant_id",
    "chunk": "chunk_index",
    "file": "storage_key",
    "trace": "trace_id",
    "cstart": "cstart",
    "cend": "cend",
    "page": "page",
    "page_end": "page_end",
    "pspans": "pspans",
    "tstart": "tstart",
    "tend": "tend",
    "image_idx": "image_idx",
    "aext": "aext",
    "table_idx": "table_idx",
    "table_sig": "table_sig",
    "table_cols": "table_cols",
    "row_start": "row_start",
    "row_end": "row_end",
    "cell_start": "cell_start",
    "cell_end": "cell_end",
    "ctype": "ctype",
}

_INT_PARAMS = frozenset({
    "chunk_index", "cstart", "cend", "page", "page_end",
    "image_idx", "table_idx", "row_start", "row_end", "cell_start", "cell_end",
})
_FLOAT_PARAMS = frozenset({"tstart", "tend"})
_REQUIRED_PARAMS = frozenset({"tenant_id", "kb_id", "doc_id", "chunk_index"})


@dataclass(frozen=True)
class FileSourceParts:
    """锚点串解出来的两半：认识的形参 + 不认识的键。

    `parse_file_source` 对未知键**直接抛错**（见其 docstring），故解析回来的
    实例 `unknown` 恒为空；这个字段保留是因为它是本模块的公开接口形状，且
    `render_file_source` 要能对**手工构造**的实例拒绝「带着不认识的键去重建」。
    """

    params: dict[str, object]
    unknown: dict[str, str]


def _coerce(param: str, value: str) -> object:
    if param in _INT_PARAMS:
        try:
            return int(value)
        except ValueError as exc:
            raise FileSourceParseError(
                f"锚点 {param} 不是整数：{value!r}", detail={"param": param}
            ) from exc
    if param in _FLOAT_PARAMS:
        try:
            return float(value)
        except ValueError as exc:
            raise FileSourceParseError(
                f"锚点 {param} 不是浮点数：{value!r}", detail={"param": param}
            ) from exc
    return value


def parse_file_source(raw: str) -> FileSourceParts:
    """把锚点串解回 `build_file_source` 的形参。

    **未知键抛错而不是丢弃**：丢弃意味着别人写进去的锚点会被我们一次写回就地抹掉，
    且不留任何痕迹。宁可让调用方看到「有人写了我不认识的键」，也不要静默改写。

    **所有「串本身不对」的抛点都是 `FileSourceParseError`**（未知键 / 无等号段 /
    缺必填段 / 类型不对）：这些是**外部数据不可控**，写回通道对它们软处理
    （跳过 + 计数 + 告警）。补丁键名写错是调用方代码 bug，走普通 `ValidationError`。
    """
    params: dict[str, object] = {}
    unknown: dict[str, str] = {}
    for segment in raw.split("|"):
        key, sep, value = segment.partition("=")
        if not sep or not key:
            raise FileSourceParseError(
                "锚点串存在无键名或无等号的段", detail={"segment": segment}
            )
        param = _KEY_TO_PARAM.get(key)
        if param is None:
            raise FileSourceParseError(
                f"锚点串含不认识的键：{key!r}（拒绝静默丢弃）",
                detail={"key": key, "value": value, "known_keys": sorted(_KEY_TO_PARAM)},
            )
        params[param] = _coerce(param, value)

    missing = sorted(_REQUIRED_PARAMS - params.keys())
    if missing:
        raise FileSourceParseError("锚点串缺少必填段", detail={"missing": missing})
    return FileSourceParts(params=params, unknown=unknown)


def render_file_source(parts: FileSourceParts) -> tuple[str, bool]:
    """把解析结果重新渲染回锚点串（**重走 `build_file_source`**，故 240 字节降级链必然生效）。"""
    if parts.unknown:
        raise ValidationError(
            "锚点串含未知键，拒绝重建（重建会静默丢掉它们）",
            detail={"unknown_keys": sorted(parts.unknown)},
        )
    return build_file_source(**parts.params)  # type: ignore[arg-type]


def patch_file_source(raw: str, patch: Mapping[str, object]) -> tuple[str, bool]:
    """读 → 合并补丁 → 重建。`patch` 用**锚点侧键名**（如 `aext`、`page`）。

    两类失败**语义不同、类型也不同**（写回通道只软处理前一类）：
    补丁键未知 ⇒ 普通 `ValidationError`（调用方代码 bug，必须冒出去）；
    锚点串解不开 ⇒ `FileSourceParseError`（外部数据问题，可跳过 + 计数）。
    故未知补丁键的检查必须发生在 `parse_file_source` **之前**，顺序不能反。
    """
    mapped: dict[str, object] = {}
    for key, value in patch.items():
        param = _KEY_TO_PARAM.get(key)
        if param is None:
            raise ValidationError(
                f"补丁键不是已知锚点：{key!r}", detail={"key": key}
            )
        mapped[param] = value
    parts = parse_file_source(raw)
    return render_file_source(
        FileSourceParts(params={**parts.params, **mapped}, unknown=parts.unknown)
    )
