#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""虚拟语义发布的纯规则：schema/表/列/Join 归一、catalog 过滤、SQL 契约校验。

本模块**不连库、不写库**，便于单测把「哪些对象能进入候选与 allowlist」钉死。
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Iterable

from .nl2sql.table_ref import is_same_table, table_ref

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_MAX_LIMIT = 1_000_000

COLUMN_META_KEYS = ("display_name", "unit", "precision", "dimension", "description")


class PublicationRuleError(ValueError):
    """发布规则不满足（服务层转成 1001）。"""


def require_identifier(value: Any, label: str) -> str:
    text = str(value or "").strip()
    if not _IDENT_RE.match(text):
        raise PublicationRuleError(
            f"{label} 只允许字母、数字、下划线和美元符号，且必须以字母或下划线开头"
        )
    return text


_SYSTEM_SCHEMAS = frozenset({"pg_catalog", "information_schema"})


def normalize_schema_name(value: Any) -> str:
    # 显式 schema 是硬要求：空值不允许回退 public。
    name = require_identifier(value, "semantic schema")
    lowered = name.lower()
    if lowered in _SYSTEM_SCHEMAS or lowered.startswith("pg_"):
        raise PublicationRuleError("不允许把 PostgreSQL 系统 schema 发布为语义源")
    return name


def normalize_limits(raw: dict | None) -> dict[str, int]:
    from ..models.virtual_semantic_publication import DEFAULT_LIMITS, LIMIT_RANGES

    source = raw if isinstance(raw, dict) else {}
    out: dict[str, int] = {}
    for key, default in DEFAULT_LIMITS.items():
        value = source.get(key, default)
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise PublicationRuleError(f"限额 {key} 必须是整数") from exc
        low, high = LIMIT_RANGES[key]
        if number < low or number > high:
            raise PublicationRuleError(
                f"限额 {key} 必须在 {low}..{high} 之间（当前 {number}）"
            )
        out[key] = number
    return out


def _table_name(table: dict) -> str:
    return str(table.get("name") or "").strip()


def _table_schema(table: dict, default_schema: str) -> str:
    return str(table.get("schema") or default_schema).strip()


def _qualified(schema: str, name: str) -> str:
    return f"{schema}.{name}"


def _resolve_requested_table(
    requested: str, tables: list[dict], schema: str,
) -> dict | None:
    ref = table_ref(requested)
    if len(ref) > 1 and ".".join(ref[:-1]) != schema.lower():
        return None
    for table in tables:
        if _table_schema(table, schema) == schema and is_same_table(
            requested, _table_name(table),
        ):
            return table
    return None


def normalize_column_contract(
    contract: dict | None,
    tables: list[dict],
    schema: str,
    default_schema: str,
) -> dict[str, list[dict]]:
    """把入参列契约归一成 `schema.table -> [列元数据]`，并校验列真实存在。"""
    incoming = contract if isinstance(contract, dict) else {}
    by_table: dict[str, list[dict]] = {}
    for table in tables:
        name = _table_name(table)
        # 键同时接受短名和 `schema.table` 全名：发布链路内部用全名，
        # 旧客户端/旧测试用短名。此前这里只拼了 schema 名，导致传全名时
        # 找不到契约、静默退回「整表全部列」（黑名单会因此失效）。
        full = _qualified(_table_schema(table, default_schema), name)
        columns = [c for c in (table.get("columns") or []) if isinstance(c, dict)]
        key_present = full in incoming or name in incoming
        raw = incoming.get(full) if full in incoming else incoming.get(name)
        raw = raw or []
        if isinstance(raw, dict):
            entries = [
                {"name": key, **(value if isinstance(value, dict) else {})}
                for key, value in raw.items()
            ]
        elif isinstance(raw, list):
            entries = []
            for item in raw:
                if isinstance(item, str):
                    entries.append({"name": item})
                elif isinstance(item, dict):
                    entries.append(dict(item))
        else:
            entries = []
        requested = [
            str(item.get("name") or "").strip()
            for item in entries if str(item.get("name") or "").strip()
        ]
        if key_present and not requested:
            raise PublicationRuleError(f"表 {full} 至少选择一列")
        available = {str(c.get("name") or ""): c for c in columns}
        if requested:
            unknown = [c for c in requested if c not in available]
            if unknown:
                raise PublicationRuleError(
                    f"表 {full} 的列不在 catalog 中：{', '.join(unknown)}"
                )
            chosen = requested
        else:
            chosen = list(available)
        meta_by_name = {
            str(item.get("name") or "").strip(): {
                key: item.get(key) for key in COLUMN_META_KEYS
                if item.get(key) not in (None, "")
            }
            for item in entries
            if str(item.get("name") or "").strip()
        }
        out: list[dict] = []
        for column_name in chosen:
            column = available[column_name]
            meta = {"name": column_name, **meta_by_name.get(column_name, {})}
            if not meta.get("display_name"):
                meta["display_name"] = str(column.get("comment") or "")[:120]
            out.append(meta)
        by_table[_qualified(schema, name)] = out
    return by_table


def normalize_contract_exclusions(
    raw: dict | None, tables: list[dict], schema: str,
) -> dict:
    """归一「黑名单」：人只维护排除项，其余全部纳入。

    形状 `{"tables": ["schema.table"], "columns": {"schema.table": ["col"]}}`。
    引用已不存在的表/列（源 schema 变了）直接丢弃 —— 黑名单不该因为源删表
    而让下一次发布失败。
    """
    source = raw if isinstance(raw, dict) else {}
    by_full = {
        _qualified(schema, _table_name(table)): table
        for table in tables
    }

    denied_tables: list[str] = []
    for item in _as_list(source.get("tables")):
        text = str(item or "").strip()
        if not text:
            continue
        table = _resolve_requested_table(text, tables, schema)
        if table is None:
            continue
        full = _qualified(schema, _table_name(table))
        if full not in denied_tables:
            denied_tables.append(full)

    denied_columns: dict[str, list[str]] = {}
    raw_columns = source.get("columns")
    if isinstance(raw_columns, dict):
        for key, values in raw_columns.items():
            table = _resolve_requested_table(str(key or ""), tables, schema)
            if table is None:
                continue
            full = _qualified(schema, _table_name(table))
            available = {
                str(column.get("name") or "")
                for column in (table.get("columns") or [])
                if isinstance(column, dict)
            }
            names: list[str] = []
            for value in _as_list(values):
                name = str(value or "").strip()
                if name and name in available and name not in names:
                    names.append(name)
            if names:
                denied_columns[full] = names
    return {"tables": denied_tables, "columns": denied_columns}


def catalog_contract_snapshot(
    tables: list[dict], schema: str, selected: dict[str, list[str]],
) -> dict:
    """把本次**实际发布**的表/列（含类型）存成快照，供下次发布做 diff。"""
    by_full = {
        _qualified(schema, _table_name(table)): table
        for table in tables
    }
    out: dict[str, dict] = {}
    for full, names in selected.items():
        table = by_full.get(full)
        if table is None:
            continue
        types = {
            str(column.get("name") or ""): str(column.get("type") or "")
            for column in (table.get("columns") or [])
            if isinstance(column, dict)
        }
        out[full] = {
            "columns": {
                name: types.get(name, "")
                for name in names
                if name in types
            },
        }
    return {"tables": out}


def diff_contract_snapshot(previous: dict | None, current: dict) -> dict:
    """对比上一版发布契约与当前契约，只产出人需要审的那几类变化。"""
    prev_tables = (previous or {}).get("tables")
    prev_tables = prev_tables if isinstance(prev_tables, dict) else {}
    curr_tables = (current or {}).get("tables")
    curr_tables = curr_tables if isinstance(curr_tables, dict) else {}

    added_tables = sorted(set(curr_tables) - set(prev_tables))
    removed_tables = sorted(set(prev_tables) - set(curr_tables))
    added_columns: list[dict] = []
    removed_columns: list[dict] = []
    type_changed: list[dict] = []
    for full in sorted(set(prev_tables) & set(curr_tables)):
        prev_cols = (prev_tables.get(full) or {}).get("columns")
        curr_cols = (curr_tables.get(full) or {}).get("columns")
        prev_cols = prev_cols if isinstance(prev_cols, dict) else {}
        curr_cols = curr_cols if isinstance(curr_cols, dict) else {}
        for name in sorted(set(curr_cols) - set(prev_cols)):
            added_columns.append({
                "table": full, "column": name, "type": curr_cols[name],
            })
        for name in sorted(set(prev_cols) - set(curr_cols)):
            removed_columns.append({"table": full, "column": name})
        for name in sorted(set(prev_cols) & set(curr_cols)):
            before = str(prev_cols.get(name) or "")
            after = str(curr_cols.get(name) or "")
            if before and after and before != after:
                type_changed.append({
                    "table": full, "column": name,
                    "from": before, "to": after,
                })
    return {
        "has_previous": bool(prev_tables),
        "added_tables": added_tables,
        "removed_tables": removed_tables,
        "added_columns": added_columns,
        "removed_columns": removed_columns,
        "type_changed_columns": type_changed,
        "has_changes": bool(
            added_tables or removed_tables or added_columns
            or removed_columns or type_changed
        ),
    }


def resolve_publish_contract(
    tables: list[dict],
    *,
    schema: str,
    table_allowlist: Iterable[str] | None = None,
    contract_exclusions: dict | None = None,
    column_contract: dict | None = None,
) -> dict:
    """把「黑名单」或旧的「白名单」解析成一次发布所需的完整契约。

    新默认（黑名单）：`contract_exclusions` 里只放要排除的表/列，其余全部纳入；
    契约内部仍展开成全量 `table_allowlist` + 逐列 `column_contract`，查询侧不感知。
    旧请求（只带 `table_allowlist` / `column_contract`）保持原语义，并反推出
    等价的黑名单一起落库，下一次预览就能按「只维护例外」继续。
    """
    by_full = {
        _qualified(schema, _table_name(table)): table
        for table in tables
    }
    all_tables = list(by_full)
    if not all_tables:
        raise PublicationRuleError(f"schema {schema} 下没有可发布的表")

    normalized_meta = normalize_column_contract(
        column_contract, tables, schema, schema,
    )

    use_exclusions = contract_exclusions is not None
    if use_exclusions:
        exclusions = normalize_contract_exclusions(
            contract_exclusions, tables, schema,
        )
        allowed_tables = [
            full for full in all_tables
            if full not in set(exclusions["tables"])
        ]
        selected: dict[str, list[str]] = {}
        for full in allowed_tables:
            denied = set(exclusions["columns"].get(full) or [])
            selected[full] = [
                str(column.get("name") or "")
                for column in (by_full[full].get("columns") or [])
                if isinstance(column, dict)
                and str(column.get("name") or "") not in denied
            ]
    else:
        requested = [str(item or "").strip() for item in (table_allowlist or [])]
        requested = [item for item in requested if item]
        if requested:
            allowed_tables = []
            seen: set[str] = set()
            for item in requested:
                table = _resolve_requested_table(item, tables, schema)
                if table is None:
                    raise PublicationRuleError(
                        f"表不在 catalog 的 {schema} 中：{item}"
                    )
                full = _qualified(schema, _table_name(table))
                if full not in seen:
                    seen.add(full)
                    allowed_tables.append(full)
        else:
            # 新默认：不传白名单 = 整 schema 全量发布。
            allowed_tables = list(all_tables)
        selected = {}
        for full in allowed_tables:
            entries = normalized_meta.get(full) or []
            selected[full] = [
                str(item.get("name") or "") for item in entries
                if str(item.get("name") or "")
            ]
        exclusions = {
            "tables": [full for full in all_tables if full not in set(allowed_tables)],
            "columns": {
                full: [
                    str(column.get("name") or "")
                    for column in (by_full[full].get("columns") or [])
                    if isinstance(column, dict)
                    and str(column.get("name") or "")
                    not in set(selected.get(full) or [])
                ]
                for full in allowed_tables
            },
        }
        exclusions["columns"] = {
            full: names for full, names in exclusions["columns"].items() if names
        }

    if not allowed_tables:
        raise PublicationRuleError("至少选择一张允许访问的表")

    meta_by_table: dict[str, dict[str, dict]] = {}
    if isinstance(column_contract, dict):
        for key, values in column_contract.items():
            table = _resolve_requested_table(str(key or ""), tables, schema)
            if table is None:
                continue
            full = _qualified(schema, _table_name(table))
            entries = values if isinstance(values, list) else []
            if isinstance(values, dict):
                entries = [
                    {"name": name, **(value if isinstance(value, dict) else {})}
                    for name, value in values.items()
                ]
            meta_by_table[full] = {
                str(item.get("name") or ""): {
                    key: item.get(key) for key in COLUMN_META_KEYS
                    if item.get(key) not in (None, "")
                }
                for item in entries if isinstance(item, dict)
                and str(item.get("name") or "")
            }

    contract_input: dict[str, list[dict]] = {}
    for full in allowed_tables:
        metas = meta_by_table.get(full) or {}
        contract_input[full] = [
            {"name": name, **metas.get(name, {})}
            for name in selected.get(full) or []
        ]
    snapshot = catalog_contract_snapshot(tables, schema, selected)
    return {
        "table_allowlist": allowed_tables,
        "column_contract": contract_input,
        "exclusions": exclusions,
        "snapshot": snapshot,
    }


def _as_list(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, (tuple, set)):
        return list(value)
    return []


def _column_comment(column: dict, meta: dict | None) -> str | None:
    base = str(column.get("comment") or "").strip()
    if not meta:
        return base or None
    extra = []
    if meta.get("unit"):
        extra.append(f"单位：{meta['unit']}")
    if meta.get("precision") not in (None, ""):
        extra.append(f"精度：{meta['precision']}")
    if meta.get("dimension"):
        extra.append(f"维度：{meta['dimension']}")
    if extra:
        return "；".join([part for part in (base, *extra) if part])
    return base or None


def filter_catalog(
    catalog: dict,
    *,
    schema: str,
    table_allowlist: Iterable[str],
    column_contract: dict | None = None,
) -> tuple[dict, dict[str, list[dict]], list[str]]:
    """按发布契约裁 catalog。

    Returns:
        `(filtered_catalog, normalized_contract, qualified_tables)`
    """
    schema = normalize_schema_name(schema)
    tables = [
        table for table in (catalog.get("tables") or [])
        if isinstance(table, dict)
    ]
    requested = [str(item or "").strip() for item in table_allowlist or []]
    requested = [item for item in requested if item]
    if not requested:
        raise PublicationRuleError("至少选择一张允许访问的表")

    allowed_tables: list[dict] = []
    qualified_names: list[str] = []
    seen: set[str] = set()
    for item in requested:
        table = _resolve_requested_table(item, tables, schema)
        if table is None:
            raise PublicationRuleError(f"表不在 catalog 的 {schema} 中：{item}")
        name = _table_name(table)
        full = _qualified(schema, name)
        if full in seen:
            continue
        seen.add(full)
        allowed_tables.append(table)
        qualified_names.append(full)
    if not allowed_tables:
        raise PublicationRuleError("至少选择一张允许访问的表")

    contract = normalize_column_contract(
        column_contract, allowed_tables, schema, schema,
    )
    allowed_short = {
        str(table.get("name") or ""): full
        for table, full in zip(allowed_tables, qualified_names)
    }
    filtered_tables: list[dict] = []
    for table, full in zip(allowed_tables, qualified_names):
        columns = [
            column for column in (table.get("columns") or [])
            if isinstance(column, dict)
            and str(column.get("name") or "") in {
                item["name"] for item in contract.get(full, [])
            }
        ]
        meta_by_name = {
            item["name"]: item for item in contract.get(full, [])
        }
        out_columns = []
        for column in columns:
            item = dict(column)
            item["comment"] = _column_comment(
                column, meta_by_name.get(str(column.get("name") or "")))
            out_columns.append(item)
        primary_key = [
            key for key in (table.get("primary_key") or [])
            if any(str(c.get("name") or "") == str(key) for c in out_columns)
        ]
        foreign_keys = []
        for fk in table.get("foreign_keys") or []:
            if not isinstance(fk, dict):
                continue
            ref_table = str(fk.get("ref_table") or "").strip()
            ref_full = allowed_short.get(ref_table)
            if ref_full is None:
                continue
            column = str(fk.get("column") or "").strip()
            ref_column = str(fk.get("ref_column") or "").strip()
            if column not in {
                str(c.get("name") or "") for c in out_columns
            }:
                continue
            ref_columns = {
                str(c.get("name") or "")
                for t in allowed_tables
                if _table_name(t) == ref_table
                for c in (t.get("columns") or [])
            }
            if ref_column not in ref_columns:
                continue
            foreign_keys.append({
                "column": column,
                "ref_table": ref_table,
                "ref_column": ref_column,
            })
        filtered_tables.append({
            "name": table.get("name"),
            "schema": schema,
            "comment": table.get("comment"),
            "primary_key": primary_key,
            "foreign_keys": foreign_keys,
            "columns": out_columns,
        })

    filtered = {
        "engine": catalog.get("engine"),
        "database": catalog.get("database"),
        "tables": filtered_tables,
    }
    filtered["stats"] = {
        "tables": len(filtered_tables),
        "columns": sum(len(t.get("columns") or []) for t in filtered_tables),
        "tables_with_comment": sum(1 for t in filtered_tables if t.get("comment")),
        "columns_with_comment": sum(
            1 for t in filtered_tables for c in (t.get("columns") or [])
            if c.get("comment")
        ),
        "declared_fks": sum(len(t.get("foreign_keys") or []) for t in filtered_tables),
    }
    return filtered, contract, qualified_names


def catalog_hash(catalog: dict) -> str:
    payload = json.dumps(catalog, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_join_allowlist(
    entries: Iterable[dict],
    *,
    schema: str,
    tables: list[dict],
    contract: dict[str, list[dict]],
) -> list[dict]:
    """校验 Join 只引用已发布表/列，并统一存为 `schema.table` 全名。"""
    published = {str(item.get("name") or "") for item in tables}
    out: list[dict] = []
    seen: set[tuple] = set()
    for entry in entries or []:
        if not isinstance(entry, dict):
            raise PublicationRuleError("Join 条目必须是对象")
        left = str(entry.get("left_table") or "").strip()
        right = str(entry.get("right_table") or "").strip()
        left_column = str(entry.get("left_column") or "").strip()
        right_column = str(entry.get("right_column") or "").strip()
        if not all((left, right, left_column, right_column)):
            raise PublicationRuleError(
                "Join 条目必须包含 left_table/left_column/right_table/right_column"
            )
        left_name = next(
            (name for name in published if is_same_table(left, name)), "")
        right_name = next(
            (name for name in published if is_same_table(right, name)), "")
        if not left_name or not right_name:
            raise PublicationRuleError(
                f"Join 引用了未发布的表：{left} / {right}"
            )
        left_columns = {item["name"] for item in contract.get(
            _qualified(schema, left_name), [])}
        right_columns = {item["name"] for item in contract.get(
            _qualified(schema, right_name), [])}
        if left_column not in left_columns:
            raise PublicationRuleError(
                f"Join 左列不在已发布列中：{left}.{left_column}"
            )
        if right_column not in right_columns:
            raise PublicationRuleError(
                f"Join 右列不在已发布列中：{right}.{right_column}"
            )
        key = (
            _qualified(schema, left_name), left_column,
            _qualified(schema, right_name), right_column,
        )
        reverse = (key[2], key[3], key[0], key[1])
        if key in seen or reverse in seen:
            continue
        seen.add(key)
        out.append({
            "left_table": key[0],
            "left_column": key[1],
            "right_table": key[2],
            "right_column": key[3],
        })
    return out


def _join_pair_allowed(
    left: str, right: str, join_allowlist: Iterable[dict],
) -> bool:
    for entry in join_allowlist or []:
        a = str(entry.get("left_table") or "")
        b = str(entry.get("right_table") or "")
        if (
            (is_same_table(left, a) and is_same_table(right, b))
            or (is_same_table(left, b) and is_same_table(right, a))
        ):
            return True
    return False


def _render_ref(name: str) -> str:
    return ".".join(table_ref(name))


def validate_sql_against_publication(
    sql: str,
    *,
    engine: str,
    allowed_tables: Iterable[str],
    join_allowlist: Iterable[dict] = (),
    column_allowlist: dict[str, Iterable[str]] | None = None,
    max_tables: int = 5,
    max_joins: int = 3,
) -> tuple[bool, str]:
    """检查一条已过通用 guard 的 SQL 是否落在虚拟发布契约内。

    通用 guard 负责只读/单语句/白名单；这里补四件事：
    - 显式 Join 的两端必须都在 `join_allowlist`；
    - 同时出现的表数 / Join 数不超过发布限额；
    - 多表查询必须有显式 Join（逗号连接一律拒绝，避免无法审计的隐式笛卡尔积）；
    - 显式列引用必须属于该表的已发布列，`SELECT *` 一律拒绝。
    """
    allowed = [str(t) for t in allowed_tables or () if str(t or "").strip()]
    if not allowed:
        return False, "发布契约没有允许的表"
    try:
        import sqlglot
        from sqlglot import exp
    except Exception:  # noqa: BLE001
        return False, "SQL 解析组件不可用"
    dialect = {"postgres": "postgres", "mysql": "mysql",
               "sqlserver": "tsql", "clickhouse": "clickhouse"}.get(engine)
    try:
        tree = sqlglot.parse_one(sql or "", read=dialect)
    except Exception:  # noqa: BLE001
        return False, "SQL 解析失败，无法确认 Join 是否在发布契约内"
    if tree is None:
        return False, "SQL 解析失败，无法确认 Join 是否在发布契约内"

    cte_names = {
        str(cte.alias_or_name).lower()
        for cte in tree.find_all(exp.CTE)
        if cte.alias_or_name
    }
    table_names: list[str] = []
    for table in tree.find_all(exp.Table):
        name = (table.name or "").strip()
        if not name:
            continue
        parts = [str(p).strip() for p in table.parts if str(p or "").strip()]
        qualified = len(parts) > 1
        if not qualified and name.lower() in cte_names:
            continue
        full = _render_ref(".".join(parts)) or name
        if not any(is_same_table(full, item) for item in allowed):
            return False, f"表不在发布契约内：{full}"
        table_names.append(full)
    if len(table_names) > max_tables:
        return False, f"单次查询最多 {max_tables} 张表（当前 {len(table_names)}）"

    joins = list(tree.find_all(exp.Join))
    if len(joins) > max_joins:
        return False, f"单次查询最多 {max_joins} 个 Join（当前 {len(joins)}）"
    if len(table_names) > 1 and not joins:
        return False, "多表查询必须使用显式 JOIN，逗号连接不在发布契约内"
    for join in joins:
        # sqlglot 把逗号连接也解析成 Join（字符串以逗号开头、没有 ON）。
        # 这种隐式连接无法按 Join 契约审计，整条拒绝。
        if str(join).lstrip().startswith(","):
            return False, "多表查询必须使用显式 JOIN，逗号连接不在发布契约内"
        if join.args.get("on") is None and join.args.get("using") is None:
            return False, "Join 必须带 ON/USING 条件，笛卡尔连接不在发布契约内"

    # CTE 别名 → 它内部实际引用的物理表。CTE / 派生表被外层 Join 时，契约
    # 要按**底层物理表**判（否则 `WITH x AS (SELECT ... FROM secrets) SELECT ...
    # FROM x JOIN customers` 会绕过 Join allowlist）。
    cte_tables: dict[str, list[str]] = {}
    for cte in tree.find_all(exp.CTE):
        alias = str(cte.alias_or_name or "").lower()
        if not alias:
            continue
        refs: list[str] = []
        for table in cte.this.find_all(exp.Table):
            name = (table.name or "").strip()
            if not name:
                continue
            parts = [
                str(p).strip() for p in table.parts if str(p or "").strip()
            ]
            if len(parts) == 1 and name.lower() in cte_names:
                continue
            refs.append(_render_ref(".".join(parts)) or name)
        cte_tables[alias] = list(dict.fromkeys(refs))

    def _resolve_tables(node) -> list[str]:
        if node is None:
            return []
        if isinstance(node, exp.Table):
            name = (node.name or "").strip()
            parts = [str(p).strip() for p in node.parts if str(p or "").strip()]
            if len(parts) == 1 and name.lower() in cte_tables:
                return list(cte_tables[name.lower()])
            if not name:
                return []
            return [_render_ref(".".join(parts)) or name]
        if isinstance(node, (exp.Subquery, exp.Paren, exp.Lateral)):
            out: list[str] = []
            for table in node.find_all(exp.Table):
                name = (table.name or "").strip()
                if not name:
                    continue
                parts = [
                    str(p).strip() for p in table.parts if str(p or "").strip()
                ]
                if len(parts) == 1 and name.lower() in cte_tables:
                    out.extend(cte_tables[name.lower()])
                else:
                    out.append(_render_ref(".".join(parts)) or name)
            return list(dict.fromkeys(out))
        return []

    # 逐个 SELECT 把 FROM 表与每个 JOIN 表连成边；每条边都必须在允许清单里。
    # 按 SELECT 分段（而不是全树只找第一个 FROM）：CTE / 子查询内部的 Join
    # 同样要校验，且不会与外层的表错误串成一条边。
    for select in tree.find_all(exp.Select):
        from_node = select.args.get("from_") or select.args.get("from")
        sequence: list[str] = _resolve_tables(
            from_node.this if from_node is not None else None)
        for join in select.args.get("joins") or []:
            current_tables = _resolve_tables(join.this)
            if not current_tables:
                continue
            for current in current_tables:
                for previous in sequence:
                    if not _join_pair_allowed(previous, current, join_allowlist):
                        return False, (
                            f"Join 不在发布契约内：{previous} ↔ {current}"
                        )
            sequence.extend(current_tables)

    # 字段契约：显式列引用必须在该表的已发布列里。`SELECT *` / `o.*` 会
    # 绕过列契约，一律拒绝（COUNT(*) 这类聚合里的 Star 不受影响）。
    if column_allowlist is not None:
        allowed_columns: dict[str, set[str]] = {}
        for table, columns in column_allowlist.items():
            allowed_columns[str(table)] = {
                str(column) for column in columns or () if str(column or "").strip()
            }

        def _columns_for(table_name: str) -> set[str]:
            for allowed_table, columns in allowed_columns.items():
                if is_same_table(table_name, allowed_table):
                    return columns
            return set()

        aliases = {
            str(alias.alias or "").lower()
            for alias in tree.find_all(exp.Alias)
            if alias.alias
        }
        alias_tables: dict[str, str] = {}
        physical_tables: list[str] = []
        for table in tree.find_all(exp.Table):
            name = (table.name or "").strip()
            if not name:
                continue
            parts = [str(p).strip() for p in table.parts if str(p or "").strip()]
            if len(parts) == 1 and name.lower() in cte_names:
                continue
            full = _render_ref(".".join(parts)) or name
            physical_tables.append(full)
            alias = str(table.alias_or_name or name).lower()
            alias_tables[alias] = full
            alias_tables[full.lower()] = full
        physical_tables = list(dict.fromkeys(physical_tables))

        for star in tree.find_all(exp.Star):
            parent = star.parent
            if parent is not None and isinstance(
                parent, (exp.Count, exp.Anonymous, exp.Func)
            ):
                continue
            return False, "虚拟发布源不支持 SELECT *，请显式列出已发布字段"
        for column in tree.find_all(exp.Column):
            name = str(column.name or "").strip()
            if name == "*":
                return False, "虚拟发布源不支持 SELECT *，请显式列出已发布字段"
            if not name:
                continue
            owner = str(getattr(column, "table", "") or "").strip().lower()
            # 无表限定的名字可能来自 CTE / 派生表 / ORDER BY 别名；这些
            # 输出列无法直接映射到物理表，交给内层 SELECT 的列校验。
            if not owner and name.lower() in aliases:
                continue
            if owner:
                target = alias_tables.get(owner)
                # CTE / 派生表别名不在 alias_tables 里：列由内层 SELECT 校验。
                if not target:
                    continue
                targets = [target]
            elif len(physical_tables) == 1:
                targets = physical_tables
            elif physical_tables:
                targets = physical_tables
            else:
                continue
            if any(name in _columns_for(target) for target in targets):
                continue
            return False, f"字段不在发布契约内：{name}"
    return True, ""


__all__ = [
    "COLUMN_META_KEYS",
    "PublicationRuleError",
    "catalog_contract_snapshot",
    "catalog_hash",
    "diff_contract_snapshot",
    "filter_catalog",
    "normalize_column_contract",
    "normalize_contract_exclusions",
    "normalize_join_allowlist",
    "normalize_limits",
    "normalize_schema_name",
    "require_identifier",
    "resolve_publish_contract",
    "validate_sql_against_publication",
]
