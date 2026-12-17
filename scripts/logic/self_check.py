#!/usr/bin/env python3
"""logic 引擎数据一致性自检（开发期 / 回归用）。

它不是灰度发布门禁：本分支尚未合入 dev，没有"存量库迁移"这回事，新库由 migrations/
一次建好、脏数据用 scripts/local-dev/reset_logic_smoke.py 重建。这个脚本做的是另一件
更常做的事 —— **把 R7–R10 依赖的数据不变量变成可复跑的断言**：

    配置与元数据      规则元数据覆盖率、证据资格覆盖、minimum_confidence 是否声明
    来源与版本一致性  已发布规制有无 enabled binding / 不可变 release、
                      active 适用范围版本是否指向当前 published 解析版本、
                      已发布版本有无未裁决冲突
    计划与观测完整性  v2 快照 plan_count 与 plan 行数、计划分类是否确认、观测序号唯一
    裁决与 scope      人工裁决是否都带 scope
    权限与运维        权限分级集合互不相交、每个 scope 是否可回滚、（可选）回放抽样

改完 schema / 解析 / 计划 / 发布逻辑后跑一遍，比人眼翻文档可靠：这套东西最容易静默
坏掉的地方（指针打架、计划行缺失、观测重复）都在这里变成 PASS / WARN / FAIL。

只读：默认全是 SELECT。唯一会写的是 `--replay N`（回放会落一条 kind=replay 的 run，
并调用 reader），必须显式打开。

用法（仓库根目录）::

    DB_HOST=127.0.0.1 python scripts/logic/self_check.py
    DB_HOST=127.0.0.1 python scripts/logic/self_check.py --tenant tenant_jonex_demo
    DB_HOST=127.0.0.1 python scripts/logic/self_check.py --json --out /tmp/self-check.json
    DB_HOST=127.0.0.1 python scripts/logic/self_check.py --replay 3

退出码：0 = 没有 FAIL；1 = 有 FAIL（WARN 不阻断，但要在报告里逐条看）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

import asyncpg

from capabilities.logic_engine.regulation_metadata import applicability_hash

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"


def _dsn() -> dict[str, Any]:
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "user": os.getenv("DB_USERNAME", os.getenv("DB_USER", "jonex")),
        "password": os.getenv("DB_PASSWORD", "change-me"),
        "database": os.getenv("DB_NAME", "jonex"),
    }


def _result(
    step: int, name: str, status: str, criterion: str, *,
    details: Optional[list] = None, counts: Optional[dict] = None,
) -> dict:
    return {
        "step": step,
        "name": name,
        "status": status,
        "criterion": criterion,
        "counts": counts or {},
        "details": (details or [])[:20],
    }


def _tenant_clause(tenant: Optional[str], column: str = "tenant_id") -> tuple[str, list]:
    if tenant:
        return f" AND {column} = $1", [tenant]
    return "", []


def _observation_scope(tenant: Optional[str], alias: str = "o") -> tuple[str, list]:
    """观测表没有 tenant_id：按所属快照收口（别在这里又踩"整表统计"的老坑）。"""
    if tenant:
        return (
            f" AND {alias}.snapshot_id IN ("
            "SELECT s.id FROM logic_engine.logic_review_snapshots s WHERE s.tenant_id = $1)",
            [tenant],
        )
    return "", []


async def _step1(conn: asyncpg.Connection, tenant: Optional[str]) -> list[dict]:
    """内部 tenant + 单 scope：元数据、证据资格、默认置信度。"""
    where, args = _tenant_clause(tenant)
    checks: list[dict] = []

    rows = await conn.fetch(
        f"""
        SELECT id, knowledge_base_id, name, rule_metadata_json
          FROM logic_engine.logic_regulations
         WHERE published {where}
        """, *args,
    )
    missing = [
        {"regulation_id": str(row["id"]), "knowledge_base_id": row["knowledge_base_id"],
         "name": row["name"]}
        for row in rows
        if not (row["rule_metadata_json"] or {})
    ]
    checks.append(_result(
        1, "rule_metadata_coverage", PASS if not missing else WARN,
        "每份已发布规制的 rule_metadata_json 非空（否则技术标签/技术标签基线缺失）",
        details=missing, counts={"published": len(rows), "missing": len(missing)},
    ))

    obs_where, obs_args = _observation_scope(tenant)
    obs = await conn.fetchrow(
        f"""
        SELECT count(*) AS total,
               count(*) FILTER (WHERE o.evidence_json ? 'eligibility') AS with_eligibility
          FROM logic_engine.logic_fact_observations o
         WHERE true {obs_where}
        """, *obs_args,
    )
    total = int(obs["total"] or 0)
    with_e = int(obs["with_eligibility"] or 0)
    checks.append(_result(
        1, "evidence_eligibility_coverage",
        PASS if total == 0 or with_e == total else WARN,
        "观测行的 evidence_json 都带 eligibility（R7 之后写入时就算；历史行会缺）",
        counts={"observations": total, "with_eligibility": with_e,
                "legacy_without": total - with_e},
    ))

    rules = await conn.fetch(
        f"""
        SELECT id, knowledge_base_id, scope, ruleset
          FROM logic_engine.logic_regulations
         WHERE published {where}
        """, *args,
    )
    without_confidence = 0
    total_rules = 0
    for row in rules:
        payload = row["ruleset"] or {}
        if isinstance(payload, str):  # 有的列是 text/json，asyncpg 直接给字符串
            try:
                payload = json.loads(payload or "{}")
            except json.JSONDecodeError:
                payload = {}
        for rule in payload.get("rules") or []:
            total_rules += 1
            if float(rule.get("minimum_confidence") or 0) <= 0:
                without_confidence += 1
    checks.append(_result(
        1, "minimum_confidence_declared",
        PASS if total_rules == 0 or without_confidence < total_rules else WARN,
        "至少有一条规则显式声明 minimum_confidence（全为 0 说明置信度门不生效）",
        counts={"rules": total_rules, "without_confidence": without_confidence},
    ))
    return checks


async def _step2(conn: asyncpg.Connection, tenant: Optional[str]) -> list[dict]:
    """单 scope：binding 回填、resolved release、ApplicabilityRevision 一致性。"""
    where, args = _tenant_clause(tenant)
    checks: list[dict] = []

    rows = await conn.fetch(
        f"""
        SELECT r.tenant_id, r.knowledge_base_id, r.scope, r.id, r.name
          FROM logic_engine.logic_regulations r
          LEFT JOIN logic_engine.logic_rule_source_bindings b
                 ON b.tenant_id = r.tenant_id
                AND b.knowledge_base_id = r.knowledge_base_id
                AND b.scope = r.scope
                AND b.regulation_id = r.id
                AND b.enabled
         WHERE r.published AND b.id IS NULL {where.replace(' AND tenant_id', ' AND r.tenant_id')}
        """, *args,
    )
    checks.append(_result(
        2, "published_has_enabled_binding", PASS if not rows else FAIL,
        "每份已发布规制在它的 scope 上都有一条 enabled binding（缺了解析会直接拒绝）",
        details=[{"tenant_id": row["tenant_id"], "knowledge_base_id": row["knowledge_base_id"],
                  "scope": row["scope"], "regulation_id": str(row["id"]), "name": row["name"]}
                 for row in rows],
        counts={"missing": len(rows)},
    ))

    unreleased = await conn.fetch(
        f"""
        SELECT r.tenant_id, r.knowledge_base_id, r.scope, r.id, r.name
          FROM logic_engine.logic_regulations r
         WHERE r.published {where.replace(' AND tenant_id', ' AND r.tenant_id')}
           AND NOT EXISTS (
                 SELECT 1 FROM logic_engine.logic_regulation_releases rel
                  WHERE rel.regulation_id = r.id
                    AND rel.tenant_id = r.tenant_id
                    AND rel.superseded_by IS NULL
               )
        """, *args,
    )
    checks.append(_result(
        2, "published_regulation_has_release", PASS if not unreleased else FAIL,
        "每份已发布规制都有一条未被替换的不可变 release（R10 收口后不再用可变 payload 兜底）",
        details=[{"tenant_id": row["tenant_id"], "knowledge_base_id": row["knowledge_base_id"],
                  "scope": row["scope"], "regulation_id": str(row["id"]), "name": row["name"]}
                 for row in unreleased],
        counts={"published_without_release": len(unreleased)},
    ))

    release_rows = await conn.fetch(
        f"""
        SELECT r.tenant_id, r.knowledge_base_id, r.scope, r.id,
               r.applicability_json, r.regulation_applicability_hash
          FROM logic_engine.logic_regulation_releases r
         WHERE r.superseded_by IS NULL {where.replace(' AND tenant_id', ' AND r.tenant_id')}
        """, *args,
    )
    drifted = [
        {"tenant_id": row["tenant_id"], "knowledge_base_id": row["knowledge_base_id"],
         "scope": row["scope"], "release_id": str(row["id"])}
        for row in release_rows
        if applicability_hash(row["applicability_json"] or {"mode": "general", "document_category_codes": []})
        != (row["regulation_applicability_hash"] or "")
    ]
    checks.append(_result(
        2, "release_applicability_hash_matches", PASS if not drifted else FAIL,
        "解析版本里冻的适用范围与其 hash 一致（不一致时适用范围快照与复用判断会一起跑偏）",
        details=drifted,
        counts={"releases": len(release_rows), "mismatched": len(drifted)},
    ))

    mismatches = await conn.fetch(
        f"""
        SELECT a.tenant_id, a.knowledge_base_id, a.scope,
               a.resolved_ruleset_release_id, p.id AS published_id
          FROM logic_engine.logic_applicability_revisions a
          LEFT JOIN logic_engine.logic_resolved_ruleset_releases p
                 ON p.tenant_id = a.tenant_id
                AND p.knowledge_base_id = a.knowledge_base_id
                AND p.scope = a.scope
                AND p.status = 'published'
         WHERE a.status = 'active'
           AND (p.id IS NULL OR a.resolved_ruleset_release_id <> p.id)
               {where.replace(' AND tenant_id', ' AND a.tenant_id')}
        """, *args,
    )
    checks.append(_result(
        2, "applicability_revision_matches_release", PASS if not mismatches else FAIL,
        "每个 scope 的 active 适用范围版本指向当前 published 解析版本（两个指针必须一致）",
        details=[dict(row) for row in mismatches],
        counts={"mismatched_scopes": len(mismatches)},
    ))

    conflict_rows = await conn.fetch(
        f"""
        SELECT tenant_id, knowledge_base_id, scope, id,
               jsonb_array_length(coalesce(resolution_manifest->'conflicts', '[]'::jsonb)) AS conflicts,
               jsonb_array_length(coalesce(resolution_manifest->'unresolved', '[]'::jsonb)) AS unresolved
          FROM logic_engine.logic_resolved_ruleset_releases
         WHERE status = 'published' {where}
        """, *args,
    )
    blocked = [
        dict(row) for row in conflict_rows
        if int(row["conflicts"] or 0) + int(row["unresolved"] or 0) > 0
    ]
    checks.append(_result(
        2, "published_release_has_no_unresolved_conflict", PASS if not blocked else FAIL,
        "published 解析版本没有未裁决冲突（有冲突就不该被发布）",
        details=blocked, counts={"published": len(conflict_rows), "blocked": len(blocked)},
    ))
    return checks


async def _step3(conn: asyncpg.Connection, tenant: Optional[str]) -> list[dict]:
    """单 scope：文档分类、DocumentRulePlan、计划完整性。"""
    where, args = _tenant_clause(tenant)
    checks: list[dict] = []

    rows = await conn.fetch(
        f"""
        SELECT s.id, s.tenant_id, s.knowledge_base_id,
               (s.manifest_json->'ruleset'->>'plan_count') AS plan_count,
               (SELECT count(*) FROM logic_engine.logic_document_rule_plans p
                 WHERE p.snapshot_id = s.id) AS plan_rows
          FROM logic_engine.logic_review_snapshots s
         WHERE s.manifest_json->'ruleset' ? 'plan_set_hash' {where.replace(' AND tenant_id', ' AND s.tenant_id')}
        """, *args,
    )
    broken = [
        {"snapshot_id": str(row["id"]), "knowledge_base_id": row["knowledge_base_id"],
         "plan_count": row["plan_count"], "plan_rows": int(row["plan_rows"] or 0)}
        for row in rows
        if row["plan_count"] is not None and int(row["plan_count"]) != int(row["plan_rows"] or 0)
    ]
    checks.append(_result(
        3, "plan_rows_match_manifest", PASS if not broken else FAIL,
        "v2 快照的 plan_count 与 plan 行数一致（对不上就是 snapshot_corrupt）",
        details=broken, counts={"v2_snapshots": len(rows), "broken": len(broken)},
    ))

    class_rows = await conn.fetch(
        f"""
        SELECT coalesce(p.classification_snapshot->>'status', 'missing') AS status, count(*) AS n
          FROM logic_engine.logic_document_rule_plans p
         WHERE true {where}
         GROUP BY 1
        """, *args,
    )
    distribution = {row["status"]: int(row["n"]) for row in class_rows}
    unconfirmed = distribution.get("suggested", 0) + distribution.get("missing", 0)
    checks.append(_result(
        3, "plan_classification_confirmed",
        PASS if unconfirmed == 0 else WARN,
        "计划里的分类都是 confirmed（suggested / missing 会让规则落到 blocked）",
        counts=distribution,
    ))

    obs_where, obs_args = _observation_scope(tenant)
    dup = await conn.fetchrow(
        f"""
        SELECT count(*) AS n FROM (
          SELECT o.snapshot_id, o.document_input_id, o.fact_path, o.observation_ordinal
            FROM logic_engine.logic_fact_observations o
           WHERE true {obs_where}
           GROUP BY 1, 2, 3, 4 HAVING count(*) > 1
        ) t
        """, *obs_args,
    )
    checks.append(_result(
        3, "observation_ordinal_unique", PASS if int(dup["n"] or 0) == 0 else FAIL,
        "同一 (snapshot, input, fact_path, ordinal) 只有一条观测（唯一索引兜底）",
        counts={"duplicate_groups": int(dup["n"] or 0)},
    ))
    return checks


async def _step4(conn: asyncpg.Connection, tenant: Optional[str]) -> list[dict]:
    """multi-scope：各 scope 的来源覆盖、旧裁决迁移。"""
    where, args = _tenant_clause(tenant)
    checks: list[dict] = []

    kbs = await conn.fetch(
        f"""
        SELECT knowledge_base_id, count(DISTINCT scope) AS scope_count,
               string_agg(DISTINCT scope, ',') AS scopes
          FROM logic_engine.logic_rule_source_bindings
         WHERE true {where}
         GROUP BY 1 HAVING count(DISTINCT scope) > 1
        """, *args,
    )
    checks.append(_result(
        4, "multi_scope_kbs_inventory", PASS,
        "列出 multi-scope 知识库（这些库要逐一确认 scope 开关与 shadow 对比）",
        details=[dict(row) for row in kbs], counts={"multi_scope_kbs": len(kbs)},
    ))

    legacy = await conn.fetch(
        f"""
        SELECT tenant_id, knowledge_base_id, rule_id, regulation_id
          FROM logic_engine.logic_rule_selections
         WHERE coalesce(scope, '') = '' {where}
        """, *args,
    )
    checks.append(_result(
        4, "selections_have_scope", PASS if not legacy else WARN,
        "人工裁决都带 scope（空 scope 的历史裁决无法判断属于哪个 scope，需要人工重裁）",
        details=[dict(row) for row in legacy], counts={"unscoped_selections": len(legacy)},
    ))
    return checks


async def _step5(conn: asyncpg.Connection, tenant: Optional[str]) -> list[dict]:
    """生产开启前：权限分级完备性、回滚可用性。"""
    where, args = _tenant_clause(tenant)
    checks: list[dict] = []

    try:
        from capabilities.logic_engine import access_control as ac
        from capabilities.logic_engine.capability import REQUIRED_FIELDS

        actions = set(REQUIRED_FIELDS)
        reads = set(ac.READ_ACTIONS)
        confirms = set(ac.CONFIRM_ACTIONS)
        internal = set(ac.INTERNAL_ACTIONS)
        shared = set(ac.SHARED_ACTIONS)
        overlaps = {
            "read_confirm": sorted(reads & confirms),
            "read_internal": sorted(reads & internal),
            "confirm_internal": sorted(confirms & internal),
            "shared_read": sorted(shared & reads),
        }
        # 只有 read/confirm 必须都是可分派动作：写错名字会让权限等级静默变成 write。
        # internal/shared 允许包含在分派前就处理的动作（ping / capability_info）。
        unknown = sorted((reads | confirms) - actions)
        handled_before_dispatch = sorted((internal | shared) - actions)
        status = PASS if not any(overlaps.values()) and not unknown else FAIL
        checks.append(_result(
            5, "action_permission_classification", status,
            "权限分级集合互不相交，且引用的动作都在动作表里（漏判 = 该动作按 write 处理）",
            details=[{"overlap": key, "actions": value}
                     for key, value in overlaps.items() if value]
            + [{"unknown_read_action": item} for item in unknown]
            + [{"handled_before_dispatch": item} for item in handled_before_dispatch],
            counts={"actions": len(actions),
                    "read": len(reads & actions), "confirm": len(confirms & actions),
                    "internal": len(internal & actions),
                    "shared": len(shared & actions),
                    "write_default": len(actions - reads - confirms - internal - shared)},
        ))
    except Exception as exc:  # noqa: BLE001 - 静态检查失败要显式报出来
        checks.append(_result(
            5, "action_permission_classification", WARN,
            "权限分级集合互不相交，且引用的动作都在动作表里",
            details=[{"error": str(exc)[:200]}],
        ))

    releases = await conn.fetch(
        f"""
        SELECT tenant_id, knowledge_base_id, scope, count(*) AS releases
          FROM logic_engine.logic_resolved_ruleset_releases
         WHERE true {where}
         GROUP BY 1, 2, 3
        """, *args,
    )
    only_one = [dict(row) for row in releases if int(row["releases"] or 0) < 2]
    checks.append(_result(
        5, "rollback_target_available", PASS if not only_one else WARN,
        "每个 scope 至少有两个解析版本（否则回滚无处可回）",
        details=only_one, counts={"scopes": len(releases), "single_release_scopes": len(only_one)},
    ))
    return checks


async def _replay_drill(tenant: Optional[str], limit: int) -> dict:
    """回放演练：抽最近的 review run 复算，必须 match。会写一条 kind=replay 的 run。"""
    from sqlalchemy import text

    from jonex_core.common.database import get_db_session

    async with get_db_session() as session:
        params: dict[str, Any] = {"limit": limit}
        clause = ""
        if tenant:
            clause = " AND tenant_id = :tenant"
            params["tenant"] = tenant
        rows = (await session.execute(
            text(
                "SELECT id, tenant_id FROM logic_engine.logic_review_runs "
                "WHERE kind = 'review'" + clause +
                " ORDER BY created_at DESC LIMIT :limit"
            ),
            params,
        )).all()

    from capabilities.logic_engine.services.replay_service import ReviewReplayService

    service = ReviewReplayService()
    results = []
    for run_id, run_tenant in rows:
        try:
            outcome = await service.replay(str(run_tenant), str(run_id))
            results.append({"run_id": str(run_id), "match": bool(outcome.get("match")),
                            "reproducibility": outcome.get("replay_reproducibility")})
        except Exception as exc:  # noqa: BLE001
            results.append({"run_id": str(run_id), "error": str(getattr(exc, "message", exc))[:200]})
    failed = [item for item in results if item.get("match") is not True]
    return _result(
        5, "replay_drill", PASS if not failed else FAIL,
        "抽样的历史审查回放结果与原结论一致",
        details=failed, counts={"sampled": len(results), "mismatched": len(failed)},
    )


async def _collect(tenant: Optional[str], replay: int) -> list[dict]:
    conn = await asyncpg.connect(**_dsn())
    try:
        checks: list[dict] = []
        checks.extend(await _step1(conn, tenant))
        checks.extend(await _step2(conn, tenant))
        checks.extend(await _step3(conn, tenant))
        checks.extend(await _step4(conn, tenant))
        checks.extend(await _step5(conn, tenant))
    finally:
        await conn.close()
    if replay > 0:
        checks.append(await _replay_drill(tenant, replay))
    return checks


GROUP_TITLES = {
    1: "配置与元数据",
    2: "来源与版本一致性",
    3: "计划与观测完整性",
    4: "裁决与 scope",
    5: "权限与运维",
}


def _summary(checks: list[dict]) -> str:
    lines = []
    for step in sorted({item["step"] for item in checks}):
        lines.append(f"\n== {GROUP_TITLES.get(step, str(step))} ==")
        for item in (entry for entry in checks if entry["step"] == step):
            counts = ", ".join(f"{key}={value}" for key, value in item["counts"].items())
            lines.append(f"  [{item['status']}] {item['name']}  ({counts})")
            lines.append(f"         判据: {item['criterion']}")
            for detail in item["details"]:
                lines.append(f"         明细: {json.dumps(detail, ensure_ascii=False, default=str)[:200]}")
    failed = [item for item in checks if item["status"] == FAIL]
    warned = [item for item in checks if item["status"] == WARN]
    lines.append("")
    lines.append(f"合计: {len(checks)} 项检查，FAIL {len(failed)}，WARN {len(warned)}")
    return "\n".join(lines)


async def _run(tenant: Optional[str], as_json: bool, out_path: Optional[str], replay: int) -> int:
    checks = await _collect(tenant, replay)

    if out_path:
        Path(out_path).write_text(
            json.dumps(checks, ensure_ascii=False, indent=2, default=str), encoding="utf-8",
        )
        print(f"报告已写入 {out_path}", file=sys.stderr)

    if as_json:
        print(json.dumps(checks, ensure_ascii=False, indent=2, default=str))
    else:
        print(_summary(checks))

    return 1 if any(item["status"] == FAIL for item in checks) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="logic 引擎数据一致性自检（只读）")
    parser.add_argument("--tenant", default=None, help="只检查某个租户")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")
    parser.add_argument("--out", default=None, help="把 JSON 报告写入指定文件")
    parser.add_argument(
        "--replay", type=int, default=0,
        help="回放演练抽样条数（会调用 reader 并写入 kind=replay 的 run，默认 0 = 不做）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.tenant, args.json, args.out, args.replay))


if __name__ == "__main__":
    raise SystemExit(main())
