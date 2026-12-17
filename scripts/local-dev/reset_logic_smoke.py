"""本地逻辑审查冒烟数据清理（只在本地/测试环境用）。

`logic_review_*` 的观测与快照是 append-only（BEFORE DELETE 直接 RAISE），
所以清理必须先临时禁用触发器。本脚本把这件事收敛成一处，避免手敲 SQL 时
「DELETE 被拒 → 后续语句静默不生效 → 残留 capturing job 挡住新 run」。

默认**只删运行数据**（批次 / job / 快照 / 输入 / 账本），保留领域包、规制等配置；
要连配置一起删加 `--include-config`。

用法：

    python scripts/local-dev/reset_logic_smoke.py --tenant tenant_jonex_demo --yes
    python scripts/local-dev/reset_logic_smoke.py --tenant tenant_jonex_demo --include-config --yes
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from sqlalchemy import text  # noqa: E402

from jonex_core.common.database import get_db_session  # noqa: E402

#: append-only 表 → 触发器名（清理前禁用、清理后恢复）
TRIGGERS = {
    "logic_review_snapshots": "logic_review_snapshots_append_only",
    "logic_review_inputs": "logic_review_inputs_append_only",
    "logic_fact_observations": "logic_fact_observations_append_only",
    "logic_rule_evaluations": "logic_rule_evaluations_append_only",
    "logic_fact_decisions": "logic_fact_decisions_append_only",
    # 不可变 release 也有 append-only 触发器；不在这里禁用它，
    # 按租户清理会在 DELETE 上报 "logic_regulation_releases is append-only"。
    "logic_regulation_releases": "logic_regulation_releases_immutable",
}

#: 运行数据表（按依赖顺序删除）。
#:
#: ⚠️ 顺序是有约束的：所有"按快照收口"的表（没有 tenant_id 的那些）必须排在
#: logic_review_snapshots **之前**，否则删除时子查询已经找不到快照，行会漏下来。
RUNTIME_TABLES = (
    "logic_review_assertions",      # J7：断言集
    "logic_fact_decisions",         # J7：人工改判事件
    # R11：规则引擎自有的知识库登记与文件表
    "logic_knowledge_documents",
    "logic_knowledge_info",
    # R10：解析版本与适用范围版本（测试租户每跑一轮就新增几行，不清会一直涨）
    "logic_applicability_revision_events",
    "logic_applicability_revisions",
    "logic_resolved_ruleset_releases",
    # R7：计划行与文档分类都是"这次审查冻结下来的东西"，留着会让下一次用例继承上一次的口径
    "logic_document_rule_plans",
    "logic_document_classifications",
    "logic_fact_observations",
    "logic_rule_evaluations",
    "logic_review_holds",
    "logic_review_inputs",
    "logic_review_snapshots",
    "logic_review_capture_intents",
    "logic_review_retention_events",
    "logic_review_jobs",
    "logic_batches",
)

#: 没有 tenant_id 的运行数据表 → 按所属对象收口到本租户。
#:
#: **禁止"没 tenant_id 就整表删"**：账本是 append-only，删了回不来，而整表删会把别的
#: 租户的审计记录一起清掉（实测：带 --tenant 跑集成测试，把 demo 租户的观测与求值行
#: 全清空了）。收口不了的表（如 retention_events 只有对象键）宁可不删。
_TENANT_SCOPED_DELETE = {
    "logic_fact_observations": (
        "snapshot_id IN (SELECT id FROM logic_engine.logic_review_snapshots "
        "WHERE tenant_id = :tenant)"
    ),
    "logic_rule_evaluations": (
        "snapshot_id IN (SELECT id FROM logic_engine.logic_review_snapshots "
        "WHERE tenant_id = :tenant)"
    ),
    "logic_review_holds": (
        "snapshot_id IN (SELECT id FROM logic_engine.logic_review_snapshots "
        "WHERE tenant_id = :tenant)"
    ),
    "logic_review_capture_intents": (
        "job_id IN (SELECT id FROM logic_engine.logic_review_jobs WHERE tenant_id = :tenant)"
    ),
}

CONFIG_TABLES = (
    # 依赖顺序：binding / 裁决引用了不可变 release（binding 上还有 ON DELETE RESTRICT），
    # release 引用了规制，所以先删 binding、裁决，再删 release，最后才删规制。
    # 少了这两张表时，按租户 purge 会留下孤儿 release（实测：规制删了、release 还在）。
    "logic_rule_source_bindings",
    "logic_rule_selections",
    "logic_regulation_releases",
    "logic_regulation_overrides",
    "logic_regulation_readers",
    "logic_regulations",
    "logic_reader_profiles",
    "logic_schema_extensions",
    "logic_domains",
    "logic_domain_packages",
)


async def _exec(sql: str, params: dict | None = None) -> int:
    """单条语句一个事务：某条失败不会把后续语句一起带进 aborted 事务。"""
    async with get_db_session() as session:
        result = await session.execute(text(sql), params or {})
        rowcount = result.rowcount or 0
        await session.commit()
        return rowcount


async def _tenant_scoped_tables() -> set[str]:
    async with get_db_session() as session:
        rows = await session.execute(text(
            "SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'logic_engine' AND column_name = 'tenant_id'"
        ))
        return {row[0] for row in rows.all()}


async def purge(tenant_id: str = "", include_config: bool = False) -> dict:
    """禁用触发器 → 删运行数据（或连配置）→ 恢复触发器。返回每张表删除行数。"""
    scoped = await _tenant_scoped_tables()
    for table, trigger in TRIGGERS.items():
        await _exec(f"ALTER TABLE logic_engine.{table} DISABLE TRIGGER {trigger}")

    removed: dict[str, int] = {}
    try:
        tables = RUNTIME_TABLES + (CONFIG_TABLES if include_config else ())
        for table in tables:
            # 有 tenant_id → 按租户删；**没有 tenant_id 的表在按租户清理时必须跳过**。
            # 之前是「没 tenant_id 就整表清」，结果带 --tenant 跑一次就把 logic_domain_packages
            # 这类平台共享配置全删了（包没了 → 历史快照再也回放不出来）。
            if tenant_id and table not in scoped:
                condition = _TENANT_SCOPED_DELETE.get(table)
                if condition:
                    removed[table] = await _exec(
                        f"DELETE FROM logic_engine.{table} WHERE {condition}", {"tenant": tenant_id},
                    )
                else:
                    # 平台共享配置（领域包等）与收口不了的表：按租户清理时绝不动
                    removed[table] = 0
                continue
            use_tenant = bool(tenant_id) and table in scoped
            where = " WHERE tenant_id = :tenant" if use_tenant else ""
            params = {"tenant": tenant_id} if use_tenant else None
            removed[table] = await _exec(f"DELETE FROM logic_engine.{table}{where}", params)
    finally:
        for table, trigger in TRIGGERS.items():
            await _exec(f"ALTER TABLE logic_engine.{table} ENABLE TRIGGER {trigger}")
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description="清理逻辑审查冒烟数据（本地/测试环境）")
    parser.add_argument("--tenant", default="", help="只清某个租户；省略表示清全部")
    parser.add_argument("--include-config", action="store_true", help="连领域包/规制等配置一起删")
    parser.add_argument("--yes", action="store_true", help="跳过确认")
    args = parser.parse_args()

    scope = args.tenant or "<全部租户>"
    if not args.yes:
        print(f"将删除 {scope} 的运行数据" + ("以及配置" if args.include_config else ""))
        if input("确认？[y/N] ").strip().lower() not in ("y", "yes"):
            print("已取消")
            return

    removed = asyncio.run(purge(args.tenant, args.include_config))
    total = sum(removed.values())
    for table, count in removed.items():
        if count:
            print(f"  {table}: {count}")
    print(f"完成，共删除 {total} 行")


if __name__ == "__main__":
    main()
