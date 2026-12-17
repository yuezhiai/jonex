"""统一工具注册表 · B5 回填脚本（幂等，可 --dry-run）。

做两件事（都在 knowledge_base schema 内写，business_domain 只读）：
  1. 历史绑定（只有 tool_source + tool_name）补统一身份：
       · tool_source='platform' → 按 tool_name 找 business_domain.skill_catalog
         → 自动建 kb_tool_refs(tenant, kb, 'business_domain', tool_id)（幂等）→ 写 reference_id
       · tool_source='kb'       → tool_provider='knowledge_base', tool_id=kb_tools.id, reference_id=NULL
  2. compiled schema 的 extraction_skills[*].target：
       · skill='catalog:<name>' 且没有 target → 按名字解析并写入 {provider, tool_id, reference_id?}

解析不到的行输出 unresolved 清单，**保留旧列**（不阻断阶段 C 之前的兼容期）。

用法：
    python -m capabilities.knowledge_base.scripts.backfill_tool_registry --dry-run
    python -m capabilities.knowledge_base.scripts.backfill_tool_registry

说明：这是运维脚本，允许只读 business_domain.skill_catalog（业务代码里已禁止跨 schema 直读，
      回填时 Sidecar 未必可用，且只是读取）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from typing import Any, Optional

from sqlalchemy import text

from jonex_core.common.database import get_db_session


def _parse_target(skill: str, item: dict) -> Optional[dict]:
    if isinstance(item.get("target"), dict) and item["target"].get("tool_id"):
        return None
    name = str(skill or "")[len("catalog:"):]
    return {"tool_name": name}


async def _catalog_lookup(session, tool_name: str) -> Optional[dict]:
    row = (await session.execute(text(
        "SELECT id, scope, owner_id, tool_name FROM business_domain.skill_catalog "
        "WHERE tool_name = :n AND is_deleted = 0 AND status = 'published' LIMIT 1"
    ), {"n": tool_name})).first()
    if row is None:
        return None
    return {"tool_id": row[0], "scope": row[1], "owner_id": row[2], "tool_name": row[3]}


async def _ensure_ref(session, tenant_id: str, kb_id: str, tool_id: str, dry: bool) -> str:
    row = (await session.execute(text(
        "SELECT id FROM knowledge_base.kb_tool_refs "
        "WHERE tenant_id = :t AND knowledge_base_id = :k AND tool_provider = 'business_domain' "
        "  AND tool_id = :i AND is_deleted = 0"
    ), {"t": tenant_id, "k": kb_id, "i": tool_id})).first()
    if row is not None:
        return row[0]
    ref_id = uuid.uuid4().hex
    if not dry:
        await session.execute(text(
            "INSERT INTO knowledge_base.kb_tool_refs "
            "(id, tenant_id, knowledge_base_id, tool_provider, tool_id, params_override, enabled, created_by) "
            "VALUES (:id, :t, :k, 'business_domain', :i, '{}'::jsonb, true, 'backfill')"
        ), {"id": ref_id, "t": tenant_id, "k": kb_id, "i": tool_id})
    return ref_id


async def backfill(dry: bool = False) -> dict:
    report: dict[str, Any] = {
        "bindings_scanned": 0, "bindings_updated": 0, "refs_created": 0,
        "schemas_scanned": 0, "targets_written": 0,
        "unresolved": [],
    }
    async with get_db_session() as session:
        # 阶段 D 起：绑定已无 tool_source/tool_name 旧列，身份必填 —— 不再需要按名字回填绑定。
        # 本脚本现在只负责 compiled schema 的 extraction target 回填（见下）。

        schemas = (await session.execute(text(
            "SELECT id, tenant_id, knowledge_base_id, entity_types FROM knowledge_base.ontology_compiled_schemas"
        ))).all()
        for sid, tenant_id, kb_id, entity_types in schemas:
            report["schemas_scanned"] += 1
            types = entity_types if isinstance(entity_types, list) else []
            changed = False
            for et in types:
                if not isinstance(et, dict):
                    continue
                skills = et.get("extraction_skills") or {}
                if not isinstance(skills, dict):
                    continue
                for group in ("refine", "constrain"):
                    for item in skills.get(group) or []:
                        if not isinstance(item, dict):
                            continue
                        skill = str(item.get("skill") or "")
                        if not skill.startswith("catalog:"):
                            continue
                        if isinstance(item.get("target"), dict) and item["target"].get("tool_id"):
                            continue
                        tool_name = skill[len("catalog:"):]
                        cat = await _catalog_lookup(session, tool_name)
                        if cat is None:
                            report["unresolved"].append({"kind": "schema", "id": sid,
                                                         "reason": f"catalog tool not found: {tool_name}"})
                            continue
                        ref_id = await _ensure_ref(session, tenant_id, kb_id, cat["tool_id"], dry)
                        if not dry:
                            item["target"] = {
                                "provider": "business_domain",
                                "tool_id": cat["tool_id"],
                                "reference_id": ref_id,
                            }
                        changed = True
            if changed:
                report["targets_written"] += 1
                if not dry:
                    await session.execute(text(
                        "UPDATE knowledge_base.ontology_compiled_schemas SET entity_types = CAST(:v AS jsonb) "
                        "WHERE id = :i"
                    ), {"v": json.dumps(types, ensure_ascii=False), "i": sid})
        if not dry:
            await session.commit()
    return report


async def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="统一工具注册表回填")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    args = ap.parse_args(argv)
    rep = await backfill(dry=args.dry_run)
    if args.json:
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    else:
        print(f"bindings scanned={rep['bindings_scanned']} updated={rep['bindings_updated']} "
              f"refs_created={rep['refs_created']}")
        print(f"schemas scanned={rep['schemas_scanned']} targets_written={rep['targets_written']}")
        print(f"unresolved={len(rep['unresolved'])}")
        for u in rep["unresolved"][:20]:
            print("  ", u)
    return 1 if rep["unresolved"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
