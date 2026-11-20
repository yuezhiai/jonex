"""纯文本本地快路径（spec 2026-10-07 §2.1）：`.txt` / `.md` / `.markdown` /
`.json` / `.jsonl` 不进 MinerU（后缀集合对齐上一代 Rag-anything 的
`Parser.TEXT_FORMATS` —— 那 5 个后缀上一代都走本地 `parse_text`；`.json` /
`.jsonl` 按**原文纯文本**处理，不做 JSON 解析重排：重排会让 chunk 与源文件字节
脱钩（源区间覆盖账与预览都建立在原文坐标上），而 jsonl 靠行界回落天然保整行记录）。

**为什么必须有这一条**：MinerU 的类型门只放行 pdf + image + office
（`mineru/cli/fast_api.py` 的 `SUPPORTED_UPLOAD_SUFFIXES`），文本没有渲染面、
对面**有意**不声明 —— 照提交就是确定性命中 `HTTP 400 Unsupported file type`。
上一代 Rag-anything 有等价的 `parse_text` 快路径（绕开 MinerU，见
`Reference/Rag-anything/docs/document/text-parse-result.md`：1 text block，
`char 0/655`），本引擎初期未承接；本模块恢复它，**MinerU 侧零改动**。

与「音频走 ASR、不经 MinerU 档位」（`infra/mineru.py` 的 preset 表注释）同构：
非渲染媒体不经渲染服务。

**输出形状**对齐 MinerU 的 `content_list`（下游 `extract_spans` 直接吃）：
每条 `{"type": "text", "text": ..., "page_idx": 0, "bbox": []}`。
`page_idx` 恒 0（0-based 口径，对应载体第 1 页）；`bbox` 恒空 —— 它是渲染腿的
产物，纯文本本来就没有（与 xlsx 单路同档，`extractor` 对缺省 bbox 容错）。

**分段口径**沿用上一代：按空行切段、段内软换行保留；超长段在 `DEFAULT_BUDGET`
（打包器的预算，这里从 `domain.chunk.text_packer` 直接引用，不另写字面量 ——
两份定义一定会分叉）**先退自然边界、退不到才硬切**，且按四级回落：
① 窗口内最后一个句末符（`。！？；`，与 `domain.chunk.sentence` 的中文终止符同集）
→ ② 窗口内最后一个换行 → ③ 窗口内最后一个从句标点（`，、：` 全角；2026-10-07
chunkedrs 对照结论：盲硬切会把 `…重量|约 132 kg…`、`13|kV` 拦腰切开，从句标点
是它们之前最近的边界）→ ④ 硬切（超长单行：日志导出、压缩成一行的 json 等）。
**md 标题结构识别（A1，2026-10-07 裁定）**：`.md` / `.markdown` 走**行扫描** ——
行首 `#` 1–6 级（CommonMark ATX：`#` 后须空白或行尾）的标题行独立成 item 并挂
`text_level`，其余行仍按空行切段。为什么必须在快路径做：标题行与表格/正文**粘连**
（无空行）时按空行切段会把它们并成一个带 `\n` 的 span，打包器的 `is_heading_like`
有换行闸（`text_rules.py`）⇒ 16 个真标题漏 15（真机 `不良率分析_WIKI.md` 证据）；
而挂上真值后打包器整篇关闭正则回落（`text_packer` 的 `usable` / `fallback`），顺带
消掉「非标题短串（`**未产出/在制**…：`）被误收进包头」那半边病。文本**零改写**
（`#` 标记原样保留，包头 cosmetic 剥离不在本轮）。
**md 表格路由进 table 路径（B1，2026-10-07 裁定）**：`.md` / `.markdown` 里的
**GFM 管道表块**（行首 `|` + 次行分隔行 + ≥1 行数据；围栏内的伪表不算）从段落中
拆出，转 `<table><tr><td>…` 独立成 `{"type": "table", "table_body": …}` item ——
与 MinerU 的 `table_body` 同构（紧凑无换行、表头行也用 `<td>`，样例见
`evals/corpus/genesis_pdf.json`），下游全链路复用：`extractor` 的 `table` 分支
（`table_body` → span.text）、`pack_table_spans` 的 caption（A14 起取紧邻上方标题，
见下）/ 表头重发 / 续段标记 / 行原子 / 单元格回退。此前表格只是普通文本 ⇒ 超长表
在行界被切开、不重发表头（真机 `不良率分析_WIKI.md`：chunk#8 裸数据行开头、
表头只在 chunk#7）。判据宁紧勿宽：无外框（`a | b` 形）、缺分隔行、无数据行都落回
普通文本 —— 误识别的代价是有损（内容渲染化）。**围栏（``` / ~~~）同时挡住标题与
表两个识别器**：围栏内是代码文本，不判块级结构（CommonMark 同口径）。

**md 表块 caption 取紧邻上方标题（A14，2026-10-10 裁定，I3）**：表块的上一条
非空行若为标题行，则作 `table_caption`（形状 `[标题原文]`，`#` 标记原样 ——
I7「先不剥」）传给打包器（渲染 `表格明细：【表】<标题>`）；无紧邻不给键（打包器
按缺省渲染，行为与 A14 之前一致）。「紧邻」**只允许空行** —— 中间出现正文 /
围栏代码行即打断；多级标题链取**最近一级**（后一个标题覆盖前一个）；标题行超长
降级为普通文本后同样打断。状态机 = `_parse_markdown_text` 的 `pending_caption`：
标题行设置、表块**一次性消费**后清、打断行清。⚠ 只有 md 快路径给 caption ——
MinerU 侧 `table_caption` 按原样（语料实测全为 `[]` ⇒ 等价缺省）。
**句末符优先于行界**：切在行界会让片尾留下半个句子，打包器把它并进本包时
chunk 就以半句收尾；行界只是「整段没有句末符」（目录 / 词表点线行）时的回落。
切在入包之前的原因是打包器对「整段无法再切」的超大 unit 会原样放行成一个超大
chunk（`oversize_text_chunks` 那条观测），切在这里才封得住。

**先退边界不是锦上添花**（2026-10-07 真机订正）：1260 恰好等于打包器预算，
盲切的切片会**恰好填满**预算 ⇒ 切点 1:1 传导成 chunk 边界，词与目录条目被
拦腰截断（`04583dbe` 真机证据：`:7673` 处 `十八、发行人|最近三年…`、
`:12713` 处把 `Microchip|Technology` 切开，52 个可归因边界里 48 个在行内、
30 个切在词中）。西文句末符（`.!?`）**有意不收**：`.` 的小数 / 缩写 / 点线
目录守卫在 `sentence.py` 里是一段独立逻辑，搬进来要么分叉、要么漏守卫误切；
英文按行界回退已足够（硬换行文本的行界就是词界）。

接缝处的换行隐含由打包器在跨 span 合并时补回（`text_packer` 的 `need_sep`），
本模块切片不含接缝换行；`"".join(pieces)` = 原段落**去掉接缝换行**（除接缝换行
外零丢字，测试 `_断言无缝重建` 钉住）。
"""

from __future__ import annotations

import html
import re
from pathlib import Path

from jonex_anything.domain.chunk.text_packer import DEFAULT_BUDGET
from jonex_anything.kernel.errors import ValidationError

# 口径 = 上一代 Rag-anything 的 `Parser.TEXT_FORMATS`（5 个后缀全部走本地
# `parse_text`、不进 MinerU，`Reference/Rag-anything/raganything/parsers/base.py:51`），
# 平台侧同批把 `text_parse` 档的 `file_types` 扩到同集
# （`deploy/postgres/migrations/006_seed_data.sql` + `update/037_text_parser_file_types.sql`）。
# **两边必须同集**：多出来的后缀会**绕过 MinerU 被本地收下**（形状无人验收），
# 少了的先被平台门 `_resolve_parser_preset` 拒掉（上传都到不了引擎）。
TEXT_FORMATS: frozenset[str] = frozenset(
    {".txt", ".md", ".markdown", ".json", ".jsonl"}
)

# 编码兜底链：`utf-8-sig` 顺手吃掉 BOM（Windows 记事本产物）；`gb18030` 是国标
# 老文件的最后一道网。**没有 latin-1 兜底** —— 它永不失败，会把二进制伪装
# 硬收成一坨乱码正文，比明确报错更坏。
_ENCODINGS: tuple[str, ...] = ("utf-8-sig", "gb18030")

# 超长段的回落切点（优先级从高到低）：句末符（`sentence.py` 的 `_CN_TERMINATORS`
# 同集 —— 切在它认的句末处，切片尾 unit 与打包器的句子边界同源）→ 行界 →
# 从句标点 → 硬切。**句末符优先**：行界只是「窗口内没有句末符」时的回落，
# 切在行界会让片尾留下半个句子（打包器并进本包时 chunk 就以半句收尾）。
# 详见模块头「先退边界」。
_TERMINATORS = "。！？；"

# 从句标点（四级回落的第三轮，2026-10-07 chunkedrs 对照结论；只兜「行界也失败」
# 的段）。**只收全角**：半角 `,` 在数字（`1,234,567` 千分位）与西文列表里是词内
# 字符，切它会把数字拦腰截断；西文长段靠行界兜底（硬换行文本的行界就是词界）。
# `；` 不在此列 —— 它已在句末轮。
_CLAUSE_MARKS = "，、："

# A1（2026-10-07 裁定）：只有这两个后缀做 md 结构识别（标题行挂层级）。
# `.txt` 里 `#` 是普通字符（脚本注释 / 编号），`.json` / `.jsonl` 按原文纯文本
# 处理 —— 都不能把它们行首的 `#` 当标题。
_MD_STRUCTURE_FORMATS: frozenset[str] = frozenset({".md", ".markdown"})

# CommonMark 的 ATX 标题：`#` 1–6 级 + 空白或行尾（`#标题` / `#######` 都不算）。
_MD_HEADING_RE = re.compile(r"^(#{1,6})(?:\s|$)")

# 围栏代码块（B1）：≥3 个反引号或波浪号开栏；闭合要求**同字符**且不短于开栏
# （CommonMark 口径的简化：不查 info string 里的反引号约束）。
_MD_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
_MD_FENCE_CLOSE_RE = re.compile(r"^(`{3,}|~{3,})\s*$")

# 格内转义的管道（`\|`）：切格时不得当分隔符；还原为字面 `|`。
_MD_ESCAPED_PIPE = "\\|"


def is_text_format(file_name: str | None) -> bool:
    """按**后缀**判（大小写不敏感）。分流点只拿得到文件名 —— 分流不按 preset：
    租户自建解析器的 preset 名不在平台词表里，但文件还是 `.txt`，一样不该进 MinerU。"""
    if not file_name:
        return False
    return Path(file_name).suffix.lower() in TEXT_FORMATS


def decode_text(data: bytes) -> str:
    """编码链解码；全败即拒（spec §3 边界：二进制伪装 `.txt` 要**明确失败**）。"""
    for encoding in _ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValidationError(
        "文本文件编码无法识别（utf-8 / gb18030 均解码失败），疑似二进制文件改后缀",
        detail={"encodings": list(_ENCODINGS), "size": len(data)},
    )


def _split_long_paragraph(paragraph: str, limit: int) -> list[str]:
    """超长段切分：**句末符 → 行界 → 从句标点 → 硬切**（四级回落）。

    - 切点取窗口内**最后一个句末符**（`。！？；`）；窗口内没有句末符才退到
      最后一个换行；没有换行再退到最后一个从句标点（`，、：`）；都没有
      （超长单行：日志导出、压缩成一行的 json 等）才按字符数硬切在 `limit`；
    - 句末符 / 从句标点切点**含**该字符（归属前片）；行界切点**不含**换行
      （接缝换行由打包器跨 span 合并时补回，见模块头）；从句轮只会在窗口无
      换行时触发（行界轮先跑），故不需要吞换行；
    - 每片恒 ≤ `limit`；恒非空、零丢字（测试 `_断言无缝重建` 钉住），
      短段（≤ limit）原样单元素返回。
    """
    pieces: list[str] = []
    start, n = 0, len(paragraph)
    while n - start > limit:
        window_end = start + limit
        cut = nxt = -1
        for j in range(window_end - 1, start, -1):      # 一轮：句末符
            if paragraph[j] in _TERMINATORS:
                cut, nxt = j + 1, j + 1
                # 「。\n」：紧随的换行归接缝（下一片不以换行领起）
                while nxt < n and paragraph[nxt] == "\n":
                    nxt += 1
                break
        if cut <= start:
            # 二轮：行界（不吃换行本身）。窗口**含**末位 —— 换行恰在 `window_end`
            # 时按行界切不费预算（片长恰为 limit），漏掉它会滑进硬切分支
            for j in range(window_end, start, -1):
                if paragraph[j] == "\n":
                    cut, nxt = j, j + 1
                    break
        if cut <= start:
            # 三轮：从句标点（含标点归前片）。行界轮已扫过窗口（含 `window_end`），
            # 走到这里说明窗口内必无换行 —— 无需吞换行逻辑
            for j in range(window_end - 1, start, -1):
                if paragraph[j] in _CLAUSE_MARKS:
                    cut = nxt = j + 1
                    break
        if cut <= start:                                # 四轮：硬切（超长单行）
            cut = nxt = window_end
        pieces.append(paragraph[start:cut])
        start = nxt
    tail = paragraph[start:]
    if tail:
        pieces.append(tail)
    return pieces


def _text_item(text: str, *, text_level: int | None = None) -> dict:
    """content_list 的 text item。`text_level` **只在有真值时才写入** —— 无标题的
    md 文档与其它后缀的产出形状与 A1 之前逐键一致（不写 `None` 占位）。"""
    item: dict = {"type": "text", "text": text, "page_idx": 0, "bbox": []}
    if text_level is not None:
        item["text_level"] = text_level
    return item


def _parse_plain_text(text: str, limit: int) -> list[dict]:
    """非 md 后缀的原口径：按空行切段、段内软换行保留；超长段走三级回落。"""
    items: list[dict] = []
    for paragraph in text.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        for piece in _split_long_paragraph(paragraph, limit):
            items.append(_text_item(piece))
    return items


def _is_md_table_row(stripped: str) -> bool:
    """表块的行判据：**行首 `|`**（GFM 无外框的 `a | b` 形表有意不识别 —— 误识别
    的代价是有损，宁紧勿宽，落回普通文本 = 与现状一致）。"""
    return stripped.startswith("|")


def _is_md_table_delim(stripped: str) -> bool:
    """GFM 分隔行：`|` 起头、只含 `|` / `-` / `:` / 空白、且至少一个 `-`
    （`|---|`、`| :-- | ---: |` 合法；`| -x- |` 不是）。"""
    return (
        stripped.startswith("|")
        and "-" in stripped
        and all(ch in "|-: \t" for ch in stripped)
    )


def _md_table_cells(line: str) -> list[str]:
    """`| a | b |` → `["a", "b"]`：去首尾外框、按**未转义**的 `|` 切格、
    `\\|` 还原为字面 `|`、`<br>` 系换行归一为空格（留着标签则响应里两段文本
    直接拼接）、HTML 特殊字符转义（不转义则解析器把格内 `<`/`&` 当标签/实体
    吃掉）。

    两个有意不支持：行内代码里的 `|` 照样切格（GFM 规范：表格切分先于行内
    解析）；`\\\\|`（转义反斜杠 + 分隔符）会被当成转义管道（罕见，不再加一层）。
    """
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|"):
        body = body[:-1]
    cells: list[str] = []
    for raw in re.split(r"(?<!\\)\|", body):
        cell = raw.strip().replace(_MD_ESCAPED_PIPE, "|")
        cell = re.sub(r"<br\s*/?>", " ", cell, flags=re.IGNORECASE)
        cells.append(html.escape(cell, quote=False))
    return cells


def _table_item(block: list[str], *, caption: str | None = None) -> dict:
    """表块（表头行 + 分隔行 + 数据行）→ `table` item。

    分隔行**跳过**（GFM 语法行、不是数据）；表头行也用 `<td>` —— 与 MinerU
    产物同构，`parse_table_body` 的表头推断只按首行内容判、不看标签。

    `caption`（A14）：紧邻上方标题的**原文**（含 `#` 标记），有则给
    `table_caption` 键、形状 `[caption]`（与 MinerU 同构，`_scoped_clean_str`
    按 list 读）；无则**不给键** —— 打包器按缺省渲染 `表格明细：【表】`。
    「紧邻」的判据由调用方承担（`_parse_markdown_text` 的 `pending_caption`
    状态：中间只允许空行），本函数只负责挂键。
    """
    rows = [block[0], *block[2:]]
    html_body = (
        "<table>"
        + "".join(
            "<tr>" + "".join(f"<td>{c}</td>" for c in _md_table_cells(line)) + "</tr>"
            for line in rows
        )
        + "</table>"
    )
    item = {
        "type": "table",
        "table_body": html_body,
        "page_idx": 0,
        "bbox": [],
    }
    if caption:
        item["table_caption"] = [caption]
    return item


def _parse_markdown_text(text: str, limit: int) -> list[dict]:
    """md 轻量结构识别（A1 + B1 + A14）：标题行独立挂 `text_level`、GFM 管道表块转
    `table` item，其余按空行切段。

    标题行与相邻内容的粘连（`### 5.1 …\\n| 产品类型…`，无空行）在行扫描下自然
    解开 —— 这正是真机 15/16 漏判的根因形态；表块判据见 `_is_md_table_delim`。

    **A14（I3）`pending_caption`**：表块取**紧邻上方标题**作 `table_caption`
    （中间只允许空行；多级标题链取最近一级 —— 后一个标题覆盖前一个）。状态机
    三条规则：标题行（≤limit）**设置**为标题原文；表块**一次性消费**后即清；
    中间出现任何非空行（正文 / 围栏代码行）或标题行超长降级为普通文本时**清**。

    **围栏（``` / ~~~）内是代码文本**：不判标题、不判表（CommonMark 同口径；
    `#` 在代码块里是注释、管道行是示例数据，两者都不该改走结构通路）。

    空行判据是 `line == ""`（**不是** `line.strip()` 为空）：`\\n \\n`（空行里带
    空格）在旧实现里不是段边界，这里必须同义，换判据会把段内行拆成新段。
    """
    items: list[dict] = []
    para_lines: list[str] = []
    # A14：紧邻上方标题的原文（含 `#`，I7「先不剥」）。空行不打断（`line == ""`
    # 分支不动它）；其余任何非空行都会打断（见下面各处清除点）。
    pending_caption: str | None = None

    def flush_paragraph() -> None:
        if not para_lines:
            return
        paragraph = "\n".join(para_lines).strip()
        para_lines.clear()
        if not paragraph:
            return
        for piece in _split_long_paragraph(paragraph, limit):
            items.append(_text_item(piece))

    lines = text.split("\n")
    i, n = 0, len(lines)
    fence: tuple[str, int] | None = None

    while i < n:
        line = lines[i]
        if line == "":
            flush_paragraph()
            i += 1
            continue
        stripped = line.strip()

        if fence is not None:
            close = _MD_FENCE_CLOSE_RE.match(stripped)
            if (
                close
                and close.group(1)[0] == fence[0]
                and len(close.group(1)) >= fence[1]
            ):
                fence = None
            para_lines.append(line)
            pending_caption = None      # A14：围栏代码行打断「紧邻标题」
            i += 1
            continue
        opened = _MD_FENCE_RE.match(stripped)
        if opened:
            fence = (opened.group(1)[0], len(opened.group(1)))
            para_lines.append(line)
            pending_caption = None      # A14：同上（开栏行即打断）
            i += 1
            continue

        # GFM 表块：表行 + 次行分隔行 + 至少一行数据（三个条件缺一不识别）。
        # 行首 `|` 与 `#` 互斥，与下面的标题判据无顺序耦合。
        if (
            _is_md_table_row(stripped)
            and i + 2 < n
            and _is_md_table_delim(lines[i + 1].strip())
            and _is_md_table_row(lines[i + 2].strip())
        ):
            flush_paragraph()
            j = i
            block: list[str] = []
            while j < n and _is_md_table_row(lines[j].strip()):
                block.append(lines[j])
                j += 1
            # A14：消费紧邻标题（一次性 —— 清掉，免得续给下一张表）
            items.append(_table_item(block, caption=pending_caption))
            pending_caption = None
            i = j
            continue

        heading = _MD_HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            if len(stripped) <= limit:
                # A14：最近一级标题覆盖前一级（多级链取最近）
                pending_caption = stripped
                items.append(_text_item(stripped, text_level=len(heading.group(1))))
            else:
                # 超长标题行降级为普通文本（走三级回落、不挂层级）：腰斩后不再是
                # 标题，若第一片仍挂层级，打包器会给半截标题发包头。
                # A14：降级后即普通正文 ⇒ 同样打断「紧邻」（也不得作 caption）
                pending_caption = None
                for piece in _split_long_paragraph(stripped, limit):
                    items.append(_text_item(piece))
            i += 1
            continue

        para_lines.append(line)
        pending_caption = None          # A14：正文行打断「紧邻标题」
        i += 1
    flush_paragraph()
    return items


def parse_text_file(path: Path, *, max_item_chars: int = DEFAULT_BUDGET) -> list[dict]:
    """本地解析：读出 → 归一换行 → 分段 → 超长段先退边界、退不到才硬切。

    md 后缀（`.md` / `.markdown`）额外做**轻量结构识别**（A1 + B1）：行首 `#`
    1–6 级标题行独立成 item 并挂 `text_level`；GFM 管道表块转 `table` item
    （`table_body` HTML）；围栏代码块内两者都不识别。其它后缀按纯文本切段。

    空件是**明确失败**（`ValidationError`）：收成「0 chunk 的成功」会让交付面显示
    `SUCCEEDED, chunks=0`，用户看不出是文件空还是解析丢了内容。
    """
    text = decode_text(path.read_bytes())
    # CRLF / CR 统一成 LF 再切段：`\r` 残留会混进 chunk 正文并污染指纹比对
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    if path.suffix.lower() in _MD_STRUCTURE_FORMATS:
        items = _parse_markdown_text(text, max_item_chars)
    else:
        items = _parse_plain_text(text, max_item_chars)

    if not items:
        raise ValidationError(
            "文本内容为空（文件为空或只有空白字符）",
            detail={"file_name": path.name},
        )
    return items
