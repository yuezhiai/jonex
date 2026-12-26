"""NL2SQL `guard_sql` 纯函数单测：CTE 词法作用域与 PostgreSQL 系统函数校验。"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest


def _load_guard_module():
    """直接加载纯函数模块 `nl2sql.guard` 及其同包纯函数依赖，不触发重型 service/ORM 初始化。"""
    repo_root = Path(__file__).resolve().parents[2]
    kb_services = repo_root / "capabilities" / "knowledge_base" / "services"
    nl2sql_dir = kb_services / "nl2sql"
    schema_dir = kb_services / "schema_source"

    for pkg_name, pkg_path in (
        ("_jonex_guard_test", repo_root / "capabilities"),
        ("_jonex_guard_test.knowledge_base", kb_services.parent),
        ("_jonex_guard_test.knowledge_base.services", kb_services),
        ("_jonex_guard_test.knowledge_base.services.nl2sql", nl2sql_dir),
    ):
        if pkg_name not in sys.modules:
            pkg = importlib.util.module_from_spec(
                importlib.machinery.ModuleSpec(pkg_name, None, is_package=True)
            )
            pkg.__path__ = [str(pkg_path)]
            sys.modules[pkg_name] = pkg

    for mod_name, file_path in (
        ("_jonex_guard_test.knowledge_base.services.schema_source", schema_dir / "__init__.py"),
        ("_jonex_guard_test.knowledge_base.services.nl2sql.table_ref", nl2sql_dir / "table_ref.py"),
        ("_jonex_guard_test.knowledge_base.services.nl2sql.forbidden", nl2sql_dir / "forbidden.py"),
        ("_jonex_guard_test.knowledge_base.services.nl2sql.guard", nl2sql_dir / "guard.py"),
    ):
        if mod_name not in sys.modules:
            spec = importlib.util.spec_from_file_location(mod_name, file_path)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            if file_path.name == "__init__.py":
                mod.__path__ = [str(file_path.parent)]
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)

    return sys.modules["_jonex_guard_test.knowledge_base.services.nl2sql.guard"]


guard_sql = _load_guard_module().guard_sql


def test_inner_subquery_cte_does_not_mask_outer_table_reference():
    sql = (
        "SELECT u.id FROM users u "
        "JOIN (WITH users AS (SELECT 1 AS id) SELECT * FROM users) sub ON true "
        "JOIN orders o ON true"
    )
    res = guard_sql(sql, engine="postgres", max_rows=50, allowed_tables={"orders"})
    assert res.ok is False
    assert "users" in res.reason


def test_schema_qualified_table_is_not_masked_by_same_name_cte():
    sql = "WITH users AS (SELECT 1 AS id) SELECT * FROM public.users JOIN orders ON true"
    res = guard_sql(sql, engine="postgres", max_rows=50, allowed_tables={"orders"})
    assert res.ok is False
    assert "users" in res.reason


def test_visible_outer_cte_and_nested_subquery_reference_remain_allowed():
    sql = (
        "WITH recent_orders AS (SELECT id FROM orders) "
        "SELECT * FROM (SELECT id FROM recent_orders) sub"
    )
    res = guard_sql(sql, engine="postgres", max_rows=50, allowed_tables={"orders"})
    assert res.ok is True
    assert res.sql.endswith("LIMIT 50")


@pytest.mark.parametrize(
    "expr",
    [
        "query_to_xml('SELECT 1', true, false, '')",
        "table_to_xml('users', true, false, '')",
        "database_to_xml(true, false, '')",
        "set_config('work_mem', '64MB', true)",
        "pg_read_file('PG_VERSION')",
        "pg_ls_dir('.')",
        "pg_terminate_backend(1234)",
        "pg_sleep_for('1 second')",
    ],
)
def test_postgres_system_and_xml_functions_are_rejected(expr: str):
    res = guard_sql(
        f"SELECT {expr} FROM orders",
        engine="postgres",
        max_rows=50,
        allowed_tables={"orders"},
    )
    assert res.ok is False
