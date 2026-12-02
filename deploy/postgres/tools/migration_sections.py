"""迁移脚本的「段」定位：按原始文件名把 DDL/DML 文本取回来。

2026-11-12 终态化之后，``migrations/`` 是手写/生成的库终态文件，
历史上按序号拆分的脚本（``006_seed_data.sql`` / ``037_nl2sql_observability.sql`` …）
不再各自成文件，而是**整段并入**到某一份终态文件里，段首用
``-- >>> 并入 <原文件名>`` 标记（如 ``migrations/090_seed_data.sql``）。

``section(name)`` 的口径：

1. ``migrations/<name>`` 本身存在 → 直接返回该路径；
2. 否则在 ``migrations/*.sql`` 里找 ``-- >>> 并入 [<目录>/]<name>`` 标记，
   返回从该行之后到下一个段标记（或文件末尾）之间的文本。

返回值只要求 ``.read_text(encoding=...)``：文件段返回 ``Path``，内嵌段返回
``_Section`` 包装（不再落盘造临时文件）。

另外保留存量库升级路径的两个入口（``test_deploy_migration_mirror.py`` 使用）：

* ``update_units()`` —— ``deploy/postgres/update/`` 的「单元名 → SQL 文本」映射；
* ``BASELINE`` —— 历史合并基线（2026-11-12 已删除），当前指向不存在的路径，
  测试对「文件不存在」的处理是跳过基线段校验。
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = _REPO_ROOT / "deploy" / "postgres" / "migrations"
UPDATES = _REPO_ROOT / "deploy" / "postgres" / "update"

# 历史 91 份增量合并体，2026-11-12 删除；apply.sh 仍按 ``*_baseline.sql`` 后缀匹配。
BASELINE = UPDATES / "000_baseline.sql"

_SECTION_MARKER_RE = re.compile(r"^--\s*>>>\s*并入\s+(?:\w+/)?(?P<name>[\w.]+)\s*$")


class _Section:
    """内存中的一段 SQL：只实现测试用到的 ``read_text``。"""

    def __init__(self, text: str, source: str) -> None:
        self._text = text
        self.source = source

    def read_text(self, encoding: str = "utf-8", errors: str | None = None) -> str:
        return self._text

    def __str__(self) -> str:
        return self._text

    def __repr__(self) -> str:  # pragma: no cover - 仅调试可读性
        return f"<Section {self.source} {len(self._text)} chars>"


def _embedded_section(name: str) -> _Section | None:
    for path in sorted(MIGRATIONS.glob("*.sql")):
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        starts = [
            i
            for i, line in enumerate(lines)
            if (m := _SECTION_MARKER_RE.match(line)) and m.group("name") == name
        ]
        if not starts:
            continue
        start = starts[0] + 1
        end = len(lines)
        for i in range(start, len(lines)):
            if _SECTION_MARKER_RE.match(lines[i]):
                end = i
                break
        return _Section("\n".join(lines[start:end]), f"{path.name}#{name}")
    return None


def section(name: str) -> Path | _Section:
    """按原始文件名取一段迁移文本（见模块文档的查找口径）。"""
    direct = MIGRATIONS / name
    if direct.is_file():
        return direct
    embedded = _embedded_section(Path(name).name)
    if embedded is None:
        raise FileNotFoundError(f"migrations/ 里找不到段 {name}")
    return embedded


def update_units() -> dict[str, str]:
    """返回 ``update/`` 下全部 SQL 执行单元：``{文件名: 文本}``，按文件名排序。"""
    return {
        path.name: path.read_text(encoding="utf-8")
        for path in sorted(UPDATES.glob("*.sql"))
    }
