#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""抽象 Schema「源变化自动增量」调度。

数据源 Schema 变更（生成/重新生成、虚拟语义发布、受管发布）成功后调用
`schedule_auto_incremental`。开关在 `knowledge_info.abstract_auto_incremental`：

- 关闭（默认）：什么都不做；
- 开启：后台跑一次**增量合并**构造：
  - 与「生成概念候选」同一条聚类上下文（`seed=document` + 全部源实体），
    避免只把新表丢给模型导致命名脱离既有概念（如 `common.name`）；
  - 既有概念/属性/关系不删，新表/新列/新关系只追加（`mode=append`）；
  - 结果直接 `active`（`activate=True`）；
  - 内容与当前 active 完全一致时跳过写库（`skip_unchanged`）；
  - 保存历史记为 `source=auto`（系统自动）。

调度是**进程内后台任务**：不阻塞数据源同步响应。多进程并发由构造的
Redis 生成守卫兜底（在飞 → 429，本模块只记日志）。进程重启丢失的任务
不可怕：下一次源变更会再次触发；用户也可以手动「生成概念候选」。
"""
from __future__ import annotations

import asyncio
import logging

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import JonexException

from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_abstract_schema_repository import (
    OntologyAbstractSchemaRepository,
)

logger = logging.getLogger(__name__)

_INFLIGHT: set[tuple[str, str]] = set()
_TASKS: set[asyncio.Task] = set()


def schedule_auto_incremental(tenant_id: str, kb_id: str) -> None:
    """调度一次自动增量（非阻塞）。没有运行中的事件循环时静默跳过。"""
    if not tenant_id or not kb_id:
        return
    key = (tenant_id, kb_id)
    if key in _INFLIGHT:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _INFLIGHT.add(key)
    task = loop.create_task(_run(tenant_id, kb_id))

    def _done(_: asyncio.Task) -> None:
        _TASKS.discard(task)
        _INFLIGHT.discard(key)

    _TASKS.add(task)
    task.add_done_callback(_done)


async def _run(tenant_id: str, kb_id: str) -> None:
    try:
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_required(kb_id, tenant_id)
            if not bool(getattr(kb, "abstract_auto_incremental", False)):
                return
            row = await OntologyAbstractSchemaRepository(session).get_by_kb(
                tenant_id, kb_id,
            )
            # 没有既有 schema 就没有「增量」基线：不自动从零生成并 active。
            if (
                row is None
                or not isinstance(getattr(row, "schema", None), dict)
                or not row.schema.get("entities")
            ):
                return

        # 延迟 import：避免能力启动时的模块环。
        from .abstract_schema_service import AbstractSchemaService

        result = await AbstractSchemaService().construct(
            tenant_id, kb_id, user_id="",
            force=True,
            # 与「生成概念候选」同一聚类上下文：文档本体 + 全部源实体，
            # 让模型能沿用既有概念命名，而不是只看几张新表硬起名字。
            seed="document",
            # 不跑落点 agent：新概念的落点来自聚类/确定性挂接，
            # 不让模型回头改既有概念的落点（只增不删）。
            auto_landings=False,
            mode="append",
            activate=True,
            incremental_only=False,
            skip_unchanged=True,
        )
        logger.info(
            "抽象 schema 自动增量: kb=%s skipped=%s v=%s entities=%s",
            kb_id,
            bool(result.get("skipped")),
            result.get("schema_version"),
            result.get("entities"),
        )
    except JonexException as exc:
        # 在飞守卫（429）等是预期内的并发，不刷错误栈。
        logger.warning("抽象 schema 自动增量跳过: kb=%s code=%s", kb_id, exc.code)
    except Exception as exc:  # noqa: BLE001 —— 后台任务不能抛出到事件循环
        logger.warning("抽象 schema 自动增量失败: kb=%s err=%s", kb_id, exc)


__all__ = ["schedule_auto_incremental"]
