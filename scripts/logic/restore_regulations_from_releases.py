#!/usr/bin/env python3
"""按不可变 release 重建被误删的已发布规制（灾后恢复）。

背景：`scripts/local-dev/reset_logic_smoke.py` 的按租户清理早期没有覆盖
`logic_regulation_releases`，而某个集成用例又把租户写成了演示租户，结果
`logic_regulations` 被清空、release 变成孤儿。release 是不可变的规则正本，
仍然持有 `ruleset_payload`，据此可以重建规制行并把来源 binding 补回去。

行为：
- 只处理「release 存在、但 `logic_regulations` 里没有对应行」的 regulation_id；
- 每个 regulation_id 取**最新的一版**（`released_at` 最大；同等时取 release_version 大的）；
- 名字优先取 `source_manifest` 里的 `name`（抽取/导入时写进去的），否则用
  `恢复自 release <前 8 位>`；
- 重建后的规制置为 `published=true / status=published`，并写一条 enabled 的
  `logic_rule_source_bindings`（幂等：已存在则不改）；
- 默认只打印计划（dry-run），加 `--apply` 才落库。

用法（仓库根目录）::

    DB_HOST=127.0.0.1 python scripts/logic/restore_regulations_from_releases.py
    DB_HOST=127.0.0.1 python scripts/logic/restore_regulations_from_releases.py --apply
    DB_HOST=127.0.0.1 python scripts/logic/restore_regulations_from_releases.py --apply --tenant tenant_jonex_demo
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from typing import Any

import asyncpg


def _dsn() -> dict[str, Any]:
    return {
        "host": os.getenv("DB_HOST", "127.0.0.1"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "user": os.getenv("DB_USERNAME", os.getenv("DB_USER", "jonex")),
        "password": os.getenv("DB_PASSWORD", "change-me"),
        "database": os.getenv("DB_NAME", "jonex"),
    }


LATEST_RELEASE_SQL = """
SELECT DISTINCT ON (rel.tenant_id, rel.regulation_id)
       rel.id                    AS release_id,
       rel.tenant_id,
       rel.knowledge_base_id,
       rel.scope,
       rel.regulation_id,
       rel.release_version,
       rel.ruleset_payload,
       rel.ruleset_hash,
       rel.source_manifest,
       rel.released_at
  FROM logic_engine.logic_regulation_releases rel
 WHERE ($1::text IS NULL OR rel.tenant_id = $1)
   AND NOT EXISTS (
         SELECT 1 FROM logic_engine.logic_regulations r WHERE r.id = rel.regulation_id
   )
   -- 默认只恢复"知识库仍然存在"的规制：测试用例造出来的 kb_iso_* 之类
   -- 已经没有知识库了，恢复它们只会把垃圾数据塞回演示租户。
   AND ($2::boolean OR EXISTS (
         SELECT 1 FROM knowledge_base.knowledge_info k
          WHERE k.id = rel.knowledge_base_id
       ))
 ORDER BY rel.tenant_id, rel.regulation_id, rel.released_at DESC NULLS LAST, rel.release_version DESC
"""


def _name_from_manifest(manifest: Any, regulation_id: str) -> str:
    try:
        items = manifest if isinstance(manifest, list) else json.loads(manifest or "[]")
    except (TypeError, ValueError):
        items = []
    for item in items:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            return str(item["name"]).strip()
    return f"恢复自 release {regulation_id[:8]}"


def _binding_id(tenant_id: str, knowledge_base_id: str, scope: str, regulation_id: str) -> str:
    raw = f"{tenant_id}:{knowledge_base_id}:{scope}:{regulation_id}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


async def _run(tenant: str | None, apply: bool, include_orphan_kb: bool) -> int:
    conn = await asyncpg.connect(**_dsn())
    try:
        rows = await conn.fetch(LATEST_RELEASE_SQL, tenant, include_orphan_kb)
        if not rows:
            print("没有需要恢复的规制（release 与规制行一一对应）")
            return 0

        print(f"待恢复 {len(rows)} 条已发布规制：")
        for row in rows:
            scope = row["scope"] or ""
            name = _name_from_manifest(row["source_manifest"], row["regulation_id"])
            print(
                f"  - {row['regulation_id']} [{row['tenant_id']}/{row['knowledge_base_id']}/{scope}] "
                f"release v{row['release_version']} → {name}"
            )

        if not apply:
            print("\n(dry-run) 加 --apply 才写入")
            return 0

        async with conn.transaction():
            for row in rows:
                scope = row["scope"] or ""
                name = _name_from_manifest(row["source_manifest"], row["regulation_id"])
                await conn.execute(
                    """
                    INSERT INTO logic_engine.logic_regulations
                        (id, tenant_id, knowledge_base_id, name, scope, status, published,
                         ruleset, ruleset_hash, rule_source_manifest)
                    VALUES ($1, $2, $3, $4, $5, 'published', true, $6::jsonb, $7, $8::jsonb)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    row["regulation_id"],
                    row["tenant_id"],
                    row["knowledge_base_id"],
                    name,
                    scope,
                    # asyncpg 把 jsonb 读成 str：**不要再 json.dumps 一次**，
                    # 否则会存成 JSON 字符串（jsonb_typeof=string），规则读不出来。
                    row["ruleset_payload"] or "{}",
                    row["ruleset_hash"] or "",
                    row["source_manifest"] or "[]",
                )
                await conn.execute(
                    """
                    INSERT INTO logic_engine.logic_rule_source_bindings
                        (id, tenant_id, knowledge_base_id, scope, regulation_id,
                         regulation_release_id, enabled, activated_by)
                    VALUES ($1, $2, $3, $4, $5, $6, true, 'restore')
                    ON CONFLICT (tenant_id, knowledge_base_id, scope, regulation_id) DO NOTHING
                    """,
                    _binding_id(row["tenant_id"], row["knowledge_base_id"], scope, row["regulation_id"]),
                    row["tenant_id"],
                    row["knowledge_base_id"],
                    scope,
                    row["regulation_id"],
                    row["release_id"],
                )
        print(f"\n已恢复 {len(rows)} 条规制，并补齐来源 binding")
        return 0
    finally:
        await conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="按不可变 release 重建被误删的已发布规制")
    parser.add_argument("--tenant", default=None, help="只处理指定租户")
    parser.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    parser.add_argument(
        "--include-orphan-kb",
        action="store_true",
        help="连知识库已不存在的规制一起恢复（默认只恢复真实知识库下的）",
    )
    args = parser.parse_args()
    return asyncio.run(_run(args.tenant, args.apply, args.include_orphan_kb))


if __name__ == "__main__":
    raise SystemExit(main())
