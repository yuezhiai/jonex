"""制品索引回填：把桶里已有的对象补进 `reasoner.artifacts`。

`reasoner.artifacts` 是 2026-10-31 才加的（迁移 025/094），之前的制品没有
索引行。GC 仍然按桶的 last_modified 工作，所以缺行不影响正确性；这里提供
一次性回填，让运维查询与索引清理覆盖存量对象。

用法（在 reasoner 容器内）：

```bash
python -m reasoner.backfill            # 执行
python -m reasoner.backfill --dry-run  # 只看计划
```
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

#: 前缀 → (kind, tbox_hash 在第几段)；不在此表的前缀一律跳过。
PREFIX_KINDS: Tuple[Tuple[str, str, Optional[int]], ...] = (
    ("reasoner/v1/tbox/", "tbox", 3),
    ("reasoner/v1/abox/", "abox", 3),
    ("reasoner/v1/reports/", "report", None),
    ("reasoner/v1/staged/", "staged", None),
)


def classify_key(key: str) -> Optional[Tuple[str, Optional[str]]]:
    """对象键 → (kind, tbox_hash)；不认识的键返回 None。"""
    for prefix, kind, hash_segment in PREFIX_KINDS:
        if not key.startswith(prefix):
            continue
        tbox_hash = None
        if hash_segment is not None:
            parts = key.split("/")
            if len(parts) > hash_segment:
                tbox_hash = parts[hash_segment]
        return kind, tbox_hash
    return None


async def backfill_artifacts(
    store,
    artifacts,
    *,
    dry_run: bool = False,
    limit: int = 100_000,
) -> Dict[str, int]:
    """扫描已知前缀，把未登记的对象写入索引。

    返回 `{created, skipped, planned}`：`planned` 只在 dry-run 时计数，
    `skipped` 是索引里已有的对象。
    """
    existing = {
        row.object_key for row in await artifacts.list_all(limit=limit)
    }
    result = {"created": 0, "skipped": 0, "planned": 0}
    pending: List[Dict[str, object]] = []

    for prefix, _kind, _seg in PREFIX_KINDS:
        for key, _modified in await store.list(prefix):
            classified = classify_key(key)
            if classified is None:
                continue
            kind, tbox_hash = classified
            if key in existing:
                result["skipped"] += 1
                continue
            if dry_run:
                result["planned"] += 1
                continue
            data = await store.get_bytes(key)
            await artifacts.record(
                object_key=key,
                kind=kind,
                tbox_hash=tbox_hash,
                artifact_sha256=hashlib.sha256(data).hexdigest(),
                size_bytes=len(data),
                meta={"backfilled": True},
            )
            result["created"] += 1

    return result


async def _main(dry_run: bool) -> None:
    from .config import (
        ReasonerSettings,
        create_artifact_repository,
        create_store,
    )

    settings = ReasonerSettings()
    result = await backfill_artifacts(
        create_store(settings),
        create_artifact_repository(settings),
        dry_run=dry_run,
    )
    logger.info("artifacts backfill%s: %s", " (dry-run)" if dry_run else "", result)
    print(result)


def main() -> None:  # pragma: no cover - CLI
    parser = argparse.ArgumentParser(description="回填 reasoner.artifacts 索引")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_main(args.dry_run))


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = ["PREFIX_KINDS", "backfill_artifacts", "classify_key"]
