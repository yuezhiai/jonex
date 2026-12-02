"""终态 DDL 解析：`deploy/postgres/migrations/*.sql` 里的 schema 事实。

2026-11-12 起 ``migrations/`` 是生产库终态 dump（不再是增量脚本逐字镜像），
所以「建了什么表 / 列什么类型 / 有哪些索引与约束」只能从这份 DDL 里读出来。
本模块把 DDL 解析成结构化事实，供 ``tests/unit`` 与 ``tests/integration`` 断言。

与 ``gen_terminal_ddl.py`` 同属「操作 migrations 目录」的维护工具，放在 tools/
而不是仓库根；测试侧由 ``pytest.ini`` 的 ``pythonpath`` 加入路径后
``import migration_schema``。

解析口径（够用即可，不是完整的 SQL 解析器）：

* 只认 ``CREATE TABLE`` / ``CREATE [UNIQUE] INDEX`` /
  ``ALTER TABLE ... ADD CONSTRAINT``，以及 ``CREATE TABLE`` 表体内联的
  ``CONSTRAINT`` 行 —— 这些是 pg_dump 的全部产出形式。
* 表名、列名一律去双引号；表名统一小写（``parse_tables`` 的历史口径）。
* 列类型保留 DDL 原文（``character varying(64)`` / ``timestamp with time zone``）
  与 pg_dump 的默认值渲染（``'draft'::character varying``），不做等价归一。
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MIGRATIONS = _REPO_ROOT / "deploy" / "postgres" / "migrations"

CREATE_TABLE_RE = re.compile(
    r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)", re.IGNORECASE
)

# 表体内一条「非列定义」的开头关键字（表级约束）。
_TABLE_CONSTRAINT_KEYWORDS = frozenset(
    {"CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "EXCLUDE", "LIKE"}
)

# 列定义里「类型结束」的关键字。
_TYPE_STOP = frozenset(
    {
        "DEFAULT",
        "NOT",
        "NULL",
        "PRIMARY",
        "UNIQUE",
        "CHECK",
        "REFERENCES",
        "COLLATE",
        "GENERATED",
        "CONSTRAINT",
    }
)

_CREATE_INDEX_RE = re.compile(
    r"CREATE\s+(?P<unique>UNIQUE\s+)?INDEX\s+(?:CONCURRENTLY\s+)?"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?P<name>[\w.\"]+)\s+ON\s+(?P<table>[\w.\"]+)"
    r"(?:\s+USING\s+\w+)?\s*(?=\()",
    re.IGNORECASE,
)

_ALTER_CONSTRAINT_RE = re.compile(
    r"ALTER\s+TABLE\s+(?:ONLY\s+)?(?P<table>[\w.\"]+)\s+ADD\s+CONSTRAINT\s+"
    r"(?P<name>[\w\"]+)\s+(?P<def>[^;]+);",
    re.IGNORECASE,
)

_INLINE_CONSTRAINT_RE = re.compile(
    r"^CONSTRAINT\s+(?P<name>[\w\"]+)\s+(?P<def>.+)$", re.IGNORECASE | re.DOTALL
)


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _files() -> list[Path]:
    return sorted(_MIGRATIONS.glob("*.sql"))


def migration_text() -> str:
    """``migrations/`` 全部 SQL 拼接后的全文（索引语句 / COMMENT 的唯一现存来源）。"""
    return "\n".join(path.read_text(encoding="utf-8") for path in _files())


def _norm(text: str) -> str:
    """把任意一段 DDL 片段压成单行（保留原文大小写）。"""
    return " ".join(text.split())


def _strip_ident(name: str) -> str:
    return name.strip().strip('"').replace('"', "")


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    """按顶层分隔符切分：括号内、单引号内的分隔符不算。"""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_quote = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_quote:
            buf.append(ch)
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":  # 转义的 ''
                    buf.append(text[i + 1])
                    i += 2
                    continue
                in_quote = False
        elif ch == "'":
            in_quote = True
            buf.append(ch)
        elif ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth -= 1
            buf.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _balanced_paren(text: str, start: int) -> tuple[str, int]:
    """``text[start] == '('``，返回括号内的文本与右括号之后的下标。"""
    depth = 0
    in_quote = False
    i = start
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
        elif ch == "'":
            in_quote = True
        elif ch == "(":
            depth += 1
            if depth == 1:
                body_start = i + 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[body_start:i], i + 1
        i += 1
    raise ValueError("括号不配对")


# ---------------------------------------------------------------------------
# 表
# ---------------------------------------------------------------------------


def parse_tables(sql: str) -> set[str]:
    """从任意 SQL 文本里提取 ``CREATE TABLE`` 的表名（小写、去引号）。"""
    return {
        _strip_ident(m.group(1)).lower() for m in CREATE_TABLE_RE.finditer(sql)
    }


def tables() -> set[str]:
    """返回 ``migrations/`` 全部文件建出的表名集合。"""
    found: set[str] = set()
    for path in _files():
        found |= parse_tables(path.read_text(encoding="utf-8"))
    return found


def _table_bodies_in(sql: str) -> dict[str, str]:
    bodies: dict[str, str] = {}
    pattern = re.compile(
        r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s*\(",
        re.IGNORECASE,
    )
    for m in pattern.finditer(sql):
        body, _ = _balanced_paren(sql, m.end() - 1)
        bodies[_strip_ident(m.group(1)).lower()] = body
    return bodies


def table_bodies() -> dict[str, str]:
    """``{表名: CREATE TABLE 括号内的文本}`` —— 表体内联约束从这里按名截取。"""
    bodies: dict[str, str] = {}
    for path in _files():
        bodies.update(_table_bodies_in(path.read_text(encoding="utf-8")))
    return bodies


def _split_type(rest: str) -> tuple[str, str]:
    """把列定义的剩余部分切成 ``(类型, 其余)``。"""
    tokens = rest.split()
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        upper = tok.upper()
        if upper in _TYPE_STOP:
            break
        out.append(tok)
        i += 1
        if upper in ("CHARACTER", "BIT", "DOUBLE"):
            if i < len(tokens) and tokens[i].upper() in ("VARYING", "PRECISION"):
                out.append(tokens[i])
                i += 1
        elif upper in ("TIMESTAMP", "TIME"):
            if i < len(tokens) and tokens[i].upper() in ("WITH", "WITHOUT"):
                out.append(tokens[i])
                i += 1
                if i < len(tokens) and tokens[i].upper() == "TIME":
                    out.append(tokens[i])
                    i += 1
                if i < len(tokens) and tokens[i].upper() == "ZONE":
                    out.append(tokens[i])
                    i += 1
    return " ".join(out), " ".join(tokens[i:])


def _parse_column(entry: str) -> tuple[str, dict]:
    entry = _norm(entry)
    m = re.match(r'"?([\w]+)"?\s+(.*)$', entry, re.DOTALL)
    if not m:
        raise ValueError(f"无法解析列定义：{entry!r}")
    name, rest = m.group(1), m.group(2)
    type_text, remainder = _split_type(rest)

    default = None
    dm = re.search(r"\bDEFAULT\b", remainder)
    if dm:
        tail = remainder[dm.end():].strip()
        nm = re.search(r"\s+NOT\s+NULL\b", tail, re.IGNORECASE)
        default = (tail[: nm.start()] if nm else tail).strip()

    return name, {
        "type": _norm(type_text),
        "not_null": bool(re.search(r"\bNOT\s+NULL\b", remainder, re.IGNORECASE)),
        "default": _norm(default) if default else None,
        # 整条定义（含类型与约束），用于「类型里必须出现 jsonb」这类原文断言
        "raw": _norm(entry),
    }


def columns(table: str) -> dict[str, dict]:
    """``{列名: {"type", "not_null", "default"}}``；表不存在时抛 ``KeyError``。"""
    key = _strip_ident(table).lower()
    body = table_bodies().get(key)
    if body is None:
        raise KeyError(f"终态 DDL 里没有表 {table}")
    result: dict[str, dict] = {}
    for entry in _split_top_level(body):
        entry = entry.strip()
        if not entry:
            continue
        first = entry.split(None, 1)[0].upper()
        if first in _TABLE_CONSTRAINT_KEYWORDS:
            continue
        name, info = _parse_column(entry)
        result[name] = info
    return result


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------


def _all_indexes() -> dict[str, dict]:
    found: dict[str, dict] = {}
    for path in _files():
        sql = path.read_text(encoding="utf-8")
        for m in _CREATE_INDEX_RE.finditer(sql):
            columns_text, after = _balanced_paren(sql, m.end())
            tail = sql[after:]
            semi = tail.find(";")
            tail = tail[: semi if semi >= 0 else len(tail)]
            where_match = re.search(r"\bWHERE\b", tail, re.IGNORECASE)
            where = (
                _norm(tail[where_match.end():]) if where_match else ""
            )
            found[_strip_ident(m.group("name"))] = {
                "table": _strip_ident(m.group("table")).lower(),
                "columns": [_norm(part) for part in _split_top_level(columns_text)],
                "unique": bool(m.group("unique")),
                "where": where,
            }
    return found


def indexes() -> dict[str, dict]:
    """``{索引名: {"table", "columns", "unique", "where"}}``。"""
    return _all_indexes()


def index_for(table: str, name: str) -> dict:
    """取指定表的索引；名字存在但落在别的表上也算失败（防张冠李戴）。"""
    index = _all_indexes().get(name)
    if index is None:
        raise KeyError(f"终态 DDL 里没有索引 {name}")
    if index["table"] != _strip_ident(table).lower():
        raise KeyError(f"索引 {name} 落在 {index['table']}，不是 {table}")
    return index


# ---------------------------------------------------------------------------
# 约束
# ---------------------------------------------------------------------------


def _all_constraints() -> dict[str, dict]:
    found: dict[str, dict] = {}

    for table, body in table_bodies().items():
        for entry in _split_top_level(body):
            entry = entry.strip()
            m = _INLINE_CONSTRAINT_RE.match(entry)
            if m:
                found[_strip_ident(m.group("name"))] = {
                    "table": table,
                    "def": _norm(m.group("def")),
                }

    for path in _files():
        sql = path.read_text(encoding="utf-8")
        for m in _ALTER_CONSTRAINT_RE.finditer(sql):
            found[_strip_ident(m.group("name"))] = {
                "table": _strip_ident(m.group("table")).lower(),
                "def": _norm(m.group("def")),
            }
    return found


def constraints() -> dict[str, dict]:
    """``{约束名: {"table", "def"}}``（表体内联 + ``ALTER TABLE`` 两种形式）。"""
    return _all_constraints()


def check_def(name: str) -> str:
    """约束的定义文本（压成单行）；不存在时抛 ``KeyError``。"""
    constraint = _all_constraints().get(name)
    if constraint is None:
        raise KeyError(f"终态 DDL 里没有约束 {name}")
    return constraint["def"]


def check_values(name: str) -> list[str]:
    """CHECK 约束里出现的单引号字面量，按定义顺序。"""
    return re.findall(r"'([^']*)'", check_def(name))


def enum_values(name: str) -> list[str]:
    """CHECK 约束钉住的枚举取值，按定义顺序；与 ``check_values`` 同实现。"""
    return check_values(name)
