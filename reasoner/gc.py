"""制品保留期 GC（设计 §6.14）。

规则（保守优先）：

- `reasoner/v1/tbox/` 下 job/cache 制品保留 `artifact_retention_days`；
  但 `knowledge_base.tbox_versions` 仍引用的 `tbox_hash` **永不清理**
  （active / superseded 回滚 / draft / compiling 都算引用）。
- 查不到 KB 版本表时整体跳过 tbox 清理（独立部署不可误删）。
- `reasoner/v1/reports/` 保留 `report_retention_days`；
  `reasoner/v1/staged/` 保留 `staged_retention_hours`。
- 已终态且 `finished_at` 早于报告保留期的 job 行一并清理。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

TBOX_PREFIX = "reasoner/v1/tbox/"
ABOX_PREFIX = "reasoner/v1/abox/"
REPORT_PREFIX = "reasoner/v1/reports/"
STAGED_PREFIX = "reasoner/v1/staged/"


async def collect_garbage(
    store,
    repository,
    settings,
    *,
    now: Optional[datetime] = None,
    protected_hashes=None,
    artifact_repository=None,
) -> Dict[str, Any]:
    """执行一轮 GC；返回删除计数，异常由调用方兜底。

    `artifact_repository` 非空时，删除对象后同步清理 `reasoner.artifacts`
    索引行（索引与桶保持一致）。
    """
    result: Dict[str, Any] = {
        "tbox": 0,
        "abox": 0,
        "reports": 0,
        "staged": 0,
        "jobs": 0,
        "artifacts": 0,
        "tbox_skipped": False,
    }
    deleted_keys: list[str] = []
    if not getattr(settings, "gc_enabled", True):
        return result

    now = now or datetime.now(timezone.utc)
    if protected_hashes is None:
        protected_hashes = await repository.protected_tbox_hashes()
    if protected_hashes is None:
        result["tbox_skipped"] = True
    else:
        cutoff = now - timedelta(
            days=float(settings.artifact_retention_days)
        )
        for key, modified in await store.list(TBOX_PREFIX):
            parts = key.split("/")
            tbox_hash = parts[3] if len(parts) > 3 else ""
            if tbox_hash in protected_hashes:
                continue
            if modified < cutoff:
                await store.delete(key)
                deleted_keys.append(key)
                result["tbox"] += 1

    # ABox Mode A 缓存可重算，按保留期清理即可（不参与 tbox_hash 保护）。
    abox_cutoff = now - timedelta(
        days=float(
            getattr(
                settings,
                "abox_retention_days",
                settings.artifact_retention_days,
            )
        )
    )
    for key, modified in await store.list(ABOX_PREFIX):
        if modified < abox_cutoff:
            await store.delete(key)
            deleted_keys.append(key)
            result["abox"] += 1

    report_cutoff = now - timedelta(
        days=float(settings.report_retention_days)
    )
    for key, modified in await store.list(REPORT_PREFIX):
        if modified < report_cutoff:
            await store.delete(key)
            deleted_keys.append(key)
            result["reports"] += 1

    staged_cutoff = now - timedelta(
        hours=float(settings.staged_retention_hours)
    )
    for key, modified in await store.list(STAGED_PREFIX):
        if modified < staged_cutoff:
            await store.delete(key)
            deleted_keys.append(key)
            result["staged"] += 1

    if artifact_repository is not None and deleted_keys:
        try:
            result["artifacts"] = await artifact_repository.delete(deleted_keys)
        except Exception:  # noqa: BLE001 - 索引清理失败不阻断对象清理
            logger.warning("reasoner GC: 制品索引清理失败", exc_info=True)

    result["jobs"] = await repository.purge_finished_before(report_cutoff)
    if any(
        result[key]
        for key in ("tbox", "abox", "reports", "staged", "jobs", "artifacts")
    ):
        logger.info("reasoner GC: %s", result)
    return result


__all__ = ["collect_garbage"]
