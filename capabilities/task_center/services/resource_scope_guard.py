#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""执行前校验所有步骤目标资源都落在任务所属空间（H9）。

只对当前能解析的目标做校验：任务入参和常量在这里解析；上游节点产出要到运行时
才知道，跳过并在运行方 handler 按 `execution.space_id` 再做第二道校验。
"""

from typing import Any, Dict, Iterable, Optional, Tuple

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.i18n import translate

from ..repository.kb_document_repository import (
    document_scope,
    knowledge_base_scope,
    managed_batch_scope,
)
from .expressions import MISSING, ExpressionError, parse_binding, resolver_from_sources

_DOC_FIELDS = ("document", "document_id")
_KB_FIELDS = ("knowledge_id", "knowledge_base_id")
_BATCH_FIELDS = ("batch_id",)


def _iter_ids(value: Any, *, kind: str) -> Iterable[str]:
    """目标字段值可能是字符串、文件对象或列表，统一抽成非空 ID。"""
    if value is MISSING or value is None:
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_ids(item, kind=kind)
        return
    if isinstance(value, dict):
        keys = (
            ("document_id", "id")
            if kind == "document"
            else ("knowledge_id", "knowledge_base_id", "id")
        )
        for key in keys:
            raw = value.get(key)
            if raw:
                text = str(raw).strip()
                if text:
                    yield text
        return
    if isinstance(value, (str, int)):
        text = str(value).strip()
        if text:
            yield text


def _resource_error(key: str, **params: Any) -> InvalidParameterError:
    fallback = {
        "err.task_center.task.resource_space_mismatch": (
            f"任务目标资源属于空间 {params.get('resource_space_id')}，"
            f"与任务所在空间 {params.get('task_space_id')} 不一致"
        ),
        "err.task_center.task.resource_not_found": (
            f"任务目标资源不存在：{params.get('resource_type')} "
            f"{params.get('resource_id')}"
        ),
        "err.task_center.task.resource_relation_mismatch": (
            f"任务目标资源 {params.get('resource_id')} 与同一步声明的 "
            f"{params.get('expected_parent')} 不一致"
        ),
    }.get(key, "任务目标资源校验失败")
    return InvalidParameterError(
        message=translate(key, params=params, fallback=fallback),
        details={"reason": key, **params},
    )


async def validate_step_target_scope(
    session: Any,
    tenant_id: str,
    task_space_id: str,
    config: Dict[str, Any],
    inputs: Optional[Dict[str, Any]],
) -> None:
    """校验配置里所有能解析的步骤目标资源，均属于任务空间。"""
    if not isinstance(config, dict):
        return
    steps = config.get("steps")
    if not isinstance(steps, list):
        return
    resolver = resolver_from_sources(inputs if isinstance(inputs, dict) else {}, {})
    kb_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    doc_cache: Dict[str, Optional[Dict[str, Any]]] = {}
    batch_cache: Dict[str, Optional[Dict[str, Any]]] = {}

    async def _kb_scope(kb_id: str) -> Optional[Dict[str, Any]]:
        if kb_id not in kb_cache:
            kb_cache[kb_id] = await knowledge_base_scope(session, tenant_id, kb_id)
        return kb_cache[kb_id]

    async def _doc_scope(doc_id: str) -> Optional[Dict[str, Any]]:
        if doc_id not in doc_cache:
            doc_cache[doc_id] = await document_scope(session, tenant_id, doc_id)
        return doc_cache[doc_id]

    async def _batch_scope(batch_id: str) -> Optional[Dict[str, Any]]:
        if batch_id not in batch_cache:
            batch_cache[batch_id] = await managed_batch_scope(
                session, tenant_id, batch_id
            )
        return batch_cache[batch_id]

    for step in steps:
        if not isinstance(step, dict):
            continue
        bind = step.get("bind_inputs")
        if not isinstance(bind, dict):
            continue
        node_id = str(step.get("node_id") or step.get("step_code") or "?")
        resolved: Dict[str, Any] = {}
        for field_name, raw in bind.items():
            if field_name not in _DOC_FIELDS + _KB_FIELDS + _BATCH_FIELDS:
                continue
            try:
                binding = parse_binding(field_name, raw)
            except ExpressionError as exc:
                raise InvalidParameterError(
                    message=translate(
                        "err.task_center.task.resource_expression_invalid",
                        params={"node_id": node_id, "field": field_name},
                        fallback=f"节点 {node_id} 的 {field_name} 引用写法不合法：{exc}",
                    ),
                    details={
                        "reason": "err.task_center.task.resource_expression_invalid",
                        "node_id": node_id,
                        "field": field_name,
                        "error": str(exc),
                    },
                ) from exc
            value = binding.resolve(
                resolver, sort_key=lambda _ref: 0, merge_as_list=False
            )
            if value is not MISSING and value is not None:
                resolved[field_name] = value

        kb_ids = [
            kb_id
            for field_name in _KB_FIELDS
            for kb_id in _iter_ids(resolved.get(field_name), kind="knowledge")
        ]
        doc_ids = [
            doc_id
            for field_name in _DOC_FIELDS
            for doc_id in _iter_ids(resolved.get(field_name), kind="document")
        ]
        batch_ids = [
            batch_id
            for field_name in _BATCH_FIELDS
            for batch_id in _iter_ids(resolved.get(field_name), kind="batch")
        ]

        for kb_id in dict.fromkeys(kb_ids):
            kb = await _kb_scope(kb_id)
            if kb is None or kb["is_deleted"]:
                raise _resource_error(
                    "err.task_center.task.resource_not_found",
                    node_id=node_id,
                    resource_type="knowledge_base",
                    resource_id=kb_id,
                )
            if str(kb["space_id"] or "") != task_space_id:
                raise _resource_error(
                    "err.task_center.task.resource_space_mismatch",
                    node_id=node_id,
                    resource_type="knowledge_base",
                    resource_id=kb_id,
                    resource_space_id=kb["space_id"] or "",
                    task_space_id=task_space_id,
                )

        for doc_id in dict.fromkeys(doc_ids):
            doc = await _doc_scope(doc_id)
            if doc is None or doc["is_deleted"]:
                raise _resource_error(
                    "err.task_center.task.resource_not_found",
                    node_id=node_id,
                    resource_type="document",
                    resource_id=doc_id,
                )
            if kb_ids and doc["knowledge_base_id"] != kb_ids[0]:
                raise _resource_error(
                    "err.task_center.task.resource_relation_mismatch",
                    node_id=node_id,
                    resource_id=doc_id,
                    expected_parent=kb_ids[0],
                    actual_parent=doc["knowledge_base_id"],
                )
            space_id = str(doc["kb_space_id"] or "")
            if not space_id:
                raise _resource_error(
                    "err.task_center.task.resource_not_found",
                    node_id=node_id,
                    resource_type="knowledge_base",
                    resource_id=doc["knowledge_base_id"],
                )
            if space_id != task_space_id:
                raise _resource_error(
                    "err.task_center.task.resource_space_mismatch",
                    node_id=node_id,
                    resource_type="document",
                    resource_id=doc_id,
                    resource_space_id=space_id,
                    task_space_id=task_space_id,
                )

        for batch_id in dict.fromkeys(batch_ids):
            batch = await _batch_scope(batch_id)
            if batch is None or batch["is_deleted"]:
                raise _resource_error(
                    "err.task_center.task.resource_not_found",
                    node_id=node_id,
                    resource_type="managed_batch",
                    resource_id=batch_id,
                )
            if kb_ids and batch["knowledge_base_id"] != kb_ids[0]:
                raise _resource_error(
                    "err.task_center.task.resource_relation_mismatch",
                    node_id=node_id,
                    resource_id=batch_id,
                    expected_parent=kb_ids[0],
                    actual_parent=batch["knowledge_base_id"],
                )
            batch_space = str(batch["space_id"] or "")
            kb_space = str(batch["kb_space_id"] or "")
            if batch_space and batch_space != task_space_id:
                raise _resource_error(
                    "err.task_center.task.resource_space_mismatch",
                    node_id=node_id,
                    resource_type="managed_batch",
                    resource_id=batch_id,
                    resource_space_id=batch_space,
                    task_space_id=task_space_id,
                )
            if not kb_space:
                raise _resource_error(
                    "err.task_center.task.resource_not_found",
                    node_id=node_id,
                    resource_type="knowledge_base",
                    resource_id=batch["knowledge_base_id"],
                )
            if kb_space != task_space_id:
                raise _resource_error(
                    "err.task_center.task.resource_space_mismatch",
                    node_id=node_id,
                    resource_type="managed_batch",
                    resource_id=batch_id,
                    resource_space_id=kb_space,
                    task_space_id=task_space_id,
                )


async def derive_auto_concurrency_scopes(
    session: Any,
    tenant_id: str,
    config: Dict[str, Any],
    inputs: Optional[Dict[str, Any]],
) -> list:
    """按编排步骤与知识库类型推导默认的运行时互斥范围。

    统一在 `TaskService.fire` 调用：jonex_wiki 的整库编译按 `knowledge_id` 串行；
    其他库默认不限制。查询知识库类型失败时降级为不限制，不阻断任务创建。
    """
    if not isinstance(config, dict):
        return []
    steps = config.get("steps")
    if not isinstance(steps, list) or not any(
        isinstance(step, dict) and step.get("step_code") == "compile"
        for step in steps
    ):
        return []
    resolver = resolver_from_sources(inputs if isinstance(inputs, dict) else {}, {})
    kb_ids: set[str] = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        bind = step.get("bind_inputs")
        if not isinstance(bind, dict):
            continue
        for field_name in _KB_FIELDS:
            raw = bind.get(field_name)
            if raw is None:
                continue
            try:
                binding = parse_binding(field_name, raw)
            except ExpressionError:
                continue
            value = binding.resolve(
                resolver, sort_key=lambda _ref: 0, merge_as_list=False
            )
            if value is not MISSING and value is not None:
                kb_ids.update(_iter_ids(value, kind="knowledge"))
    for kb_id in kb_ids:
        try:
            # 旁路查询放在保存点里，失败只降级为不限制，不把主事务打成 aborted。
            if hasattr(session, "begin_nested"):
                async with session.begin_nested():
                    scope = await knowledge_base_scope(session, tenant_id, kb_id)
            else:  # 单测里的轻量替身没有保存点
                scope = await knowledge_base_scope(session, tenant_id, kb_id)
        except Exception:  # noqa: BLE001 —— 推导失败不阻断执行
            continue
        if (
            scope is not None
            and not scope.get("is_deleted")
            and str(scope.get("kb_type") or "") == "jonex_wiki"
        ):
            return [{"step_code": "compile", "key_inputs": ["knowledge_id"]}]
    return []
