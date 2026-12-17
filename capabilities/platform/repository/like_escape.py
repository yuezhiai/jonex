"""关键字模糊查询的 LIKE 通配符转义（平台仓储共用）。

语义约定：用户输入的关键字按**字面子串**匹配，``%`` / ``_`` / ``\\`` 不作为
通配符生效。调用方需把 :func:`contains_pattern` 的结果交给 SQLAlchemy
``ilike(pattern, escape=LIKE_ESCAPE_CHAR)``，两者必须成对使用。
"""

#: ESCAPE 子句使用的转义字符（PostgreSQL 默认也是反斜杠，显式声明避免依赖方言默认值）
LIKE_ESCAPE_CHAR = "\\"


def escape_like(value: str) -> str:
    """转义 LIKE 特殊字符：先转义反斜杠本身，再转义 ``%`` 与 ``_``。"""
    return (
        value.replace(LIKE_ESCAPE_CHAR, LIKE_ESCAPE_CHAR * 2)
        .replace("%", LIKE_ESCAPE_CHAR + "%")
        .replace("_", LIKE_ESCAPE_CHAR + "_")
    )


def contains_pattern(value: str) -> str:
    """构造 ``%<escaped>%`` 子串匹配模式（配合 ``escape=LIKE_ESCAPE_CHAR``）。"""
    return f"%{escape_like(value)}%"
