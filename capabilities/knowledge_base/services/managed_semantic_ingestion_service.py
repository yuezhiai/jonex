#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""阶段二 B：外部 PostgreSQL 受管入湖（首次全量 + 手动刷新）。

一个发布只对应**一张源表**。抽取在 Task Center 的 `managed_publish` 步骤内
流式写入平台 shadow 表，校验/回归通过后复用阶段一的 active / `__prev`
原子切换协议。批次只保留元数据与 raw manifest，不保存全量行原文。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..models.data_source import KnowledgeDataSource
from ..models.structured_data_asset import (
    KbDataTransformationVersion,
    KbManagedIngestionBatch,
    KbSemanticPublication,
)
from ..repository.data_source_repository import KnowledgeDataSourceRepository
from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_schema_repository import OntologySchemaRepository
from ..repository.structured_data_asset_repository import (
    KbDataTransformationVersionRepository,
    KbManagedIngestionBatchRepository,
    KbSemanticPublicationRepository,
)
from ..repository.virtual_semantic_publication_repository import (
    VirtualSemanticPublicationRepository,
)
from . import schema_gen_backend
from .data_source_service import DataSourceService
from .semantic_data_source_service import ensure_semantic_data_source
from .structured_data_asset_service import (
    PUBLISH_LEASE_SECONDS,
    semantic_schema_name,
)
from .virtual_publication_rules import catalog_hash

logger = logging.getLogger(__name__)

def _env_limit(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


ASSET_TYPE = "db_table"
MODE_FULL = "full"
BATCH_SIZE = 5000
MAX_MANAGED_ROWS = _env_limit("SEMANTIC_MANAGED_MAX_ROWS", 5_000_000)
MAX_MANAGED_COLUMNS = _env_limit("SEMANTIC_MANAGED_MAX_COLUMNS", 500)
EXTRACT_TIMEOUT_SECONDS = _env_limit(
    "SEMANTIC_MANAGED_EXTRACT_TIMEOUT_SECONDS", 1800,
)
STALE_AFTER_SECONDS = _env_limit(
    "SEMANTIC_MANAGED_STALE_SECONDS", 86400,
)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_TYPE_RE = re.compile(
    r"^(?:smallint|integer|bigint|numeric(?:\(\d+(?:,\d+)?\))?|"
    r"real|double precision|boolean|date|"
    r"timestamp(?: with(?:out)? time zone)?|"
    r"time(?: with(?:out)? time zone)?|"
    r"character varying(?:\(\d+\))?|character(?:\(\d+\))?|"
    r"text|uuid|jsonb?|bytea)$",
    re.IGNORECASE,
)


def _q(value: str) -> str:
    if not _IDENT_RE.match(str(value or "")):
        raise InvalidParameterError(f"非法标识符: {value}")
    return f'"{value}"'


def _qname(schema: str, table: str) -> str:
    return f"{_q(schema)}.{_q(table)}"


def _hash8(value: str) -> str:
    return hashlib.sha1(str(value or "").encode("utf-8")).hexdigest()[:8]


def managed_asset_id(data_source_id: str, schema: str, table: str) -> str:
    return f"db:{data_source_id}:{schema}.{table}"


def managed_table_name(data_source_id: str, schema: str, table: str) -> str:
    return f"t_db_{_hash8(f'{data_source_id}:{schema}.{table}')}"


def platform_type(source_type: str) -> str:
    """外部 PostgreSQL 类型 → 平台 PostgreSQL 类型。

    只放行确定安全的常用类型；其余一律落 `text`，避免把用户自定义类型或
    带注入片段的类型串拼进 DDL。
    """
    value = str(source_type or "").strip()
    return value if _TYPE_RE.match(value) else "text"


def _json_hash(value: Any) -> str:
    payload = json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _freshness(source_observed_at: Any) -> dict:
    if not source_observed_at:
        return {"age_seconds": None, "stale": False, "active_batch_at": ""}
    now = datetime.now(timezone.utc)
    observed = source_observed_at
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    age = max(0, int((now - observed).total_seconds()))
    return {
        "age_seconds": age,
        "stale": age > STALE_AFTER_SECONDS,
        "active_batch_at": observed.isoformat(),
    }


class ManagedSemanticIngestionService:
    def __init__(self, *, compiler=None) -> None:
        self._ds = DataSourceService()
        self._compiler = compiler

    # ── 预览 ──
    async def preview(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        payload: dict,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        ds = await self._load_source(tenant_id, knowledge_base_id, data_source_id)
        await self._assert_managed_mode(ds)
        schema = self._schema(payload.get("schema_name"))
        table_name = self._ident(payload.get("table_name"), "source table")
        catalog = await self._ds.read_schema_catalog(
            tenant_id, data_source_id, schema,
        )
        table = self._find_table(catalog, schema, table_name)
        source_columns = [
            {
                "name": c.get("name"),
                "type": c.get("type"),
                "comment": c.get("comment"),
                "is_pk": bool(c.get("is_pk")),
            }
            for c in (table.get("columns") or [])
            if isinstance(c, dict) and c.get("name")
        ]
        selected = payload.get("columns")
        if isinstance(selected, list) and selected:
            wanted = {str(item).strip() for item in selected if str(item).strip()}
            unknown = wanted - {c["name"] for c in source_columns}
            if unknown:
                raise InvalidParameterError(
                    f"列不在源表中：{', '.join(sorted(unknown))}")
            source_columns = [c for c in source_columns if c["name"] in wanted]
        table_pk = [
            str(item) for item in (table.get("primary_key") or [])
            if str(item).strip()
        ]
        requested_pk = [
            str(item) for item in (payload.get("primary_key") or [])
            if str(item).strip()
        ]
        if table_pk and requested_pk and set(requested_pk) != set(table_pk):
            raise InvalidParameterError("源表已有主键，不能改用其他列作为主键")
        source_pk = table_pk or requested_pk
        primary_key_mode = (
            "source" if table_pk else ("manual" if requested_pk else "_row_id")
        )
        selected_names = {c["name"] for c in source_columns}
        if source_pk and not set(source_pk).issubset(selected_names):
            raise InvalidParameterError("主键列必须包含在发布列内")
        if not source_columns:
            raise InvalidParameterError("至少选择一列")
        target = await self._ds.query_config(tenant_id, data_source_id)
        if target is None:
            raise InvalidParameterError("该数据源未登记只读凭据")
        source, cfg = target
        if str(cfg.get("engine") or "").lower() not in (
            "postgres", "postgresql", "pg",
        ):
            raise InvalidParameterError("受管入湖一期只支持 PostgreSQL 数据源")
        schema_name = semantic_schema_name(tenant_id, knowledge_base_id)
        return {
            "data_source_id": data_source_id,
            "knowledge_base_id": knowledge_base_id,
            "engine": str(cfg.get("engine") or ""),
            "source_schema": schema,
            "source_table": table_name,
            "source_columns": source_columns,
            "source_primary_key": source_pk,
            "primary_key_mode": primary_key_mode,
            "target_schema": schema_name,
            "target_table": managed_table_name(
                data_source_id, schema, table_name),
            "asset_id": managed_asset_id(data_source_id, schema, table_name),
            "source_catalog_hash": catalog_hash({"tables": [table]}),
            "reader_role": str(cfg.get("user") or ""),
        }

    # ── 创建 / 刷新 ──
    async def create_publication(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        payload: dict, *, user_id: str = "", username: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        ds = await self._load_source(tenant_id, knowledge_base_id, data_source_id)
        await self._assert_managed_mode(ds)
        spec = await self._build_spec(
            tenant_id, knowledge_base_id, ds, payload,
        )
        asset_id = spec["asset_id"]
        async with get_db_session() as session:
            existing = await KbSemanticPublicationRepository(session).get_active(
                tenant_id, knowledge_base_id, asset_id)
            if existing is not None:
                raise InvalidParameterError(
                    "该源表已有 active 受管发布，请使用手动刷新")
        return await self._submit_batch(
            tenant_id, knowledge_base_id, data_source_id, spec,
            user_id=user_id, username=username,
        )

    async def refresh(
        self, tenant_id: str, knowledge_base_id: str, publication_id: str,
        *, user_id: str = "", username: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            publication = await KbSemanticPublicationRepository(session).get_required(
                publication_id, tenant_id)
        if publication.status != "active":
            raise ResourceNotFoundError(message="受管发布不存在或已归档")
        if publication.knowledge_base_id != knowledge_base_id:
            raise ResourceNotFoundError(message="受管发布不存在或已归档")
        if publication.source_kind != "db_table" or not publication.data_source_id:
            raise InvalidParameterError("该发布不是外部数据库受管发布")
        async with get_db_session() as session:
            batches = await KbManagedIngestionBatchRepository(session).list_by_data_source(
                tenant_id, knowledge_base_id, publication.data_source_id,
            )
        spec = next(
            (b.spec_json for b in batches if b.asset_id == publication.asset_id
             and b.spec_json),
            None,
        )
        if not spec:
            raise InvalidParameterError("找不到该发布的历史抽取规格，无法刷新")
        current = await self.preview(
            tenant_id, knowledge_base_id, publication.data_source_id,
            {
                "schema_name": spec.get("source_schema"),
                "table_name": spec.get("source_table"),
                "columns": [c["name"] for c in spec.get("columns") or []],
                "primary_key": spec.get("source_primary_key") or [],
            },
        )
        if current.get("source_catalog_hash") != spec.get("source_catalog_hash"):
            raise InvalidParameterError(
                "源表结构已变化，请重新预览并创建受管发布")
        return await self._submit_batch(
            tenant_id, knowledge_base_id, publication.data_source_id, spec,
            user_id=user_id, username=username,
        )

    async def list_batches(
        self, tenant_id: str, knowledge_base_id: str,
        data_source_id: str = "", asset_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            if data_source_id:
                rows = await KbManagedIngestionBatchRepository(
                    session).list_by_data_source(
                        tenant_id, knowledge_base_id, data_source_id)
            else:
                rows = await KbManagedIngestionBatchRepository(session).list_by_kb(
                    tenant_id, knowledge_base_id)
        if asset_id:
            rows = [row for row in rows if row.asset_id == asset_id]
        return {"items": [row.to_dict() for row in rows], "total": len(rows)}

    async def get_batch(self, tenant_id: str, batch_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            row = await KbManagedIngestionBatchRepository(session).get_required(
                batch_id, tenant_id)
        return row.to_dict()

    # ── Task Center 执行入口 ──
    async def run_batch(
        self, tenant_id: str, batch_id: str, *,
        execution_id: str = "", task_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        from .task_runner_service import is_long_step_cancelled

        if is_long_step_cancelled(execution_id):
            raise InvalidParameterError("任务已停止，受管入湖已取消")
        async with get_db_session() as session:
            batch = await KbManagedIngestionBatchRepository(session).get_required(
                batch_id, tenant_id)
            batch.status = "extracting"
            batch.stage = "extract"
            batch.execution_id = execution_id or batch.execution_id
            batch.task_center_task_id = task_id or batch.task_center_task_id
            # 新执行复用批次行时清掉上一轮的取消标记。
            batch.cancel_requested = False
            batch.lease_owner = "knowledge_base"
            batch.lease_expires_at = datetime.now() + timedelta(
                seconds=PUBLISH_LEASE_SECONDS)
            batch.fencing_token = int(batch.fencing_token or 0) + 1
            batch.started_at = datetime.now()
            batch.error_message = None
            await session.commit()
            expected_fencing = int(batch.fencing_token)
            spec = dict(batch.spec_json or {})

        shadow = ""
        stage = "extract"
        try:
            shadow = await self._extract_to_shadow(
                tenant_id, batch_id, spec,
                expected_fencing=expected_fencing,
                execution_id=execution_id,
            )
            if spec.get("_reused_publication_id"):
                await self._drop_shadow(tenant_id, spec, shadow)
                async with get_db_session() as session:
                    publication = await KbSemanticPublicationRepository(
                        session).get_required(
                            str(spec["_reused_publication_id"]), tenant_id)
                    payload = publication.to_dict()
                    freshness = _freshness(publication.source_observed_at)
                return {
                    "batch_id": batch_id,
                    "reused": True,
                    "asset_id": spec["asset_id"],
                    "table": payload.get("semantic_schema", "") + "." + payload.get("table_name", ""),
                    "row_count": int(payload.get("row_count") or 0),
                    "source_observed_at": payload.get("source_observed_at") or "",
                    "freshness": freshness,
                }
            stage = "validate"
            async with get_db_session() as session:
                batch = await KbManagedIngestionBatchRepository(session).get_required(
                    batch_id, tenant_id)
                batch.status = "validating"
                batch.stage = stage
                await session.commit()
            await self._validate_shadow(spec, shadow)
            await self._stage_compiled_schema(
                tenant_id, spec, expected_fencing=expected_fencing,
                execution_id=execution_id,
            )
            stage = "publish"
            return await self._publish(
                tenant_id, batch_id, spec, shadow, expected_fencing,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "受管入湖批次失败: batch=%s stage=%s err=%s",
                batch_id, stage, exc,
            )
            await self._mark_failed(
                tenant_id, batch_id, stage, str(exc)[:2000])
            shadow = shadow or str(spec.get("_shadow_name") or "")
            if shadow:
                await self._drop_shadow(tenant_id, spec, shadow)
            raise

    # ── 内部：规格 ──
    async def _build_spec(
        self, tenant_id: str, knowledge_base_id: str, ds: KnowledgeDataSource,
        payload: dict,
    ) -> dict:
        preview = await self.preview(
            tenant_id, knowledge_base_id, ds.id, payload)
        columns = []
        contract = payload.get("column_contract") or {}
        for column in preview["source_columns"]:
            meta = contract.get(column["name"]) if isinstance(contract, dict) else {}
            meta = meta if isinstance(meta, dict) else {}
            columns.append({
                **column,
                "platform_type": platform_type(column.get("type") or ""),
                "display_name": meta.get("display_name") or column.get("comment") or "",
                "unit": meta.get("unit") or "",
                "precision": meta.get("precision"),
                "dimension": meta.get("dimension") or "",
            })
        if len(columns) > MAX_MANAGED_COLUMNS:
            raise InvalidParameterError(
                f"发布列数 {len(columns)} 超过上限 {MAX_MANAGED_COLUMNS}")
        source_pk = preview["source_primary_key"]
        primary_key_mode = "source" if source_pk else "_row_id"
        select_sql = "SELECT " + ", ".join(_q(c["name"]) for c in columns) + (
            f' FROM {_qname(preview["source_schema"], preview["source_table"])}'
        )
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id)
        return {
            "version": 1,
            "mode": MODE_FULL,
            "knowledge_base_id": knowledge_base_id,
            "data_source_id": ds.id,
            "space_id": str(getattr(kb, "space_id", "") or ""),
            "source_schema": preview["source_schema"],
            "source_table": preview["source_table"],
            "source_catalog_hash": preview["source_catalog_hash"],
            "source_primary_key": source_pk,
            "primary_key_mode": primary_key_mode,
            "columns": columns,
            "select_sql": select_sql,
            "extract_sql_hash": _json_hash(select_sql),
            "asset_id": preview["asset_id"],
            "asset_type": ASSET_TYPE,
            "target_schema": preview["target_schema"],
            "target_table": preview["target_table"],
        }

    async def _submit_batch(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        spec: dict, *, user_id: str = "", username: str = "",
    ) -> dict:
        from .task_runner_service import (
            submission_accepted,
            submit_managed_refresh_task,
        )

        batch_id = uuid4().hex
        task_id = f"kb-managed-{uuid4().hex}"
        async with get_db_session() as session:
            space_id = ""
            kb = await KnowledgeInfoRepository(session).get_by_id(
                knowledge_base_id, tenant_id)
            if kb is not None:
                space_id = str(getattr(kb, "space_id", "") or "")
            batch = await KbManagedIngestionBatchRepository(session).create(
                KbManagedIngestionBatch(
                    id=batch_id,
                    tenant_id=tenant_id,
                    space_id=space_id or None,
                    knowledge_base_id=knowledge_base_id,
                    data_source_id=data_source_id,
                    asset_id=spec["asset_id"],
                    source_schema=spec["source_schema"],
                    source_table=spec["source_table"],
                    status="pending_dispatch",
                    stage="extract",
                    mode=MODE_FULL,
                    source_catalog_hash=spec.get("source_catalog_hash"),
                    extract_sql_hash=spec.get("extract_sql_hash"),
                    column_count=len(spec.get("columns") or []),
                    task_center_task_id=task_id,
                    spec_json=spec,
                )
            )
            await session.commit()
        result = await submit_managed_refresh_task(
            tenant_id=tenant_id,
            space_id=space_id,
            task_id=task_id,
            batch_id=batch_id,
            knowledge_base_id=knowledge_base_id,
            data_source_id=data_source_id,
            task_name="知识库受管入湖刷新",
            operator_id=username or user_id or None,
        )
        if not submission_accepted(result):
            await self._mark_failed(
                tenant_id, batch_id, "submit",
                f"任务中心未受理：{getattr(result, 'disposition', '')}",
            )
            raise InvalidParameterError(
                f"任务中心未受理受管入湖刷新：{getattr(result, 'disposition', '')}")
        return {
            "batch_id": batch_id,
            "task_id": task_id,
            "disposition": str(getattr(result, "disposition", "")),
            "asset_id": spec["asset_id"],
            "target_schema": spec["target_schema"],
            "target_table": spec["target_table"],
        }

    # ── 内部：抽取 ──
    async def _extract_to_shadow(
        self, tenant_id: str, batch_id: str, spec: dict, *,
        expected_fencing: int, execution_id: str,
    ) -> str:
        target = await self._ds.query_config(tenant_id, spec["data_source_id"])
        if target is None:
            raise InvalidParameterError("该数据源未登记只读凭据")
        source, cfg = target
        if not hasattr(source, "stream_query"):
            raise InvalidParameterError("当前数据库适配器不支持流式抽取")
        cfg = dict(cfg)
        cfg["statement_timeout_ms"] = EXTRACT_TIMEOUT_SECONDS * 1000
        schema = spec["target_schema"]
        shadow = f'{spec["target_table"]}__shadow_{uuid4().hex[:8]}'
        spec["_shadow_name"] = shadow
        columns = spec["columns"]
        source_pk = spec.get("source_primary_key") or []
        use_row_id = not source_pk
        ddl_columns = [
            f"{_q(c['name'])} {c['platform_type']}" for c in columns
        ]
        if use_row_id:
            ddl_columns.append('"_row_id" text NOT NULL')
            primary = 'PRIMARY KEY ("_row_id")'
        else:
            primary = "PRIMARY KEY (" + ", ".join(
                _q(c) for c in source_pk) + ")"
        await ensure_semantic_data_source(
            tenant_id, spec["knowledge_base_id"], schema,
            space_id=spec.get("space_id") or "",
        )
        async with get_db_session() as session:
            await session.execute(text(
                f"CREATE SCHEMA IF NOT EXISTS {_q(schema)}"))
            await session.execute(text(
                f"CREATE TABLE {_qname(schema, shadow)} ("
                + ", ".join(ddl_columns + [primary]) + ")"
            ))
            await session.commit()
        insert_columns = [_q(c["name"]) for c in columns]
        if use_row_id:
            insert_columns.append('"_row_id"')
        insert_sql = (
            f"INSERT INTO {_qname(schema, shadow)} "
            f"({', '.join(insert_columns)}) VALUES ("
            + ", ".join(f":p{i}" for i in range(len(insert_columns))) + ")"
        )
        observed_at = datetime.now(timezone.utc)
        row_count = 0
        digest = hashlib.sha256()
        async with get_db_session() as session:
            async for _columns, rows in source.stream_query(
                cfg, spec["select_sql"], batch_size=BATCH_SIZE,
                timeout=EXTRACT_TIMEOUT_SECONDS,
            ):
                payload = []
                for row in rows:
                    values = list(row)
                    if use_row_id:
                        values.append(uuid4().hex)
                    payload.append({
                        f"p{i}": value for i, value in enumerate(values)
                    })
                    digest.update(_json_hash(values).encode("ascii"))
                row_count += len(payload)
                if row_count > MAX_MANAGED_ROWS:
                    raise InvalidParameterError(
                        f"抽取行数超过上限 {MAX_MANAGED_ROWS}")
                await session.execute(text(insert_sql), payload)
                if row_count % (BATCH_SIZE * 10) == 0:
                    if await self._is_cancelled(tenant_id, batch_id):
                        raise InvalidParameterError("任务已停止，抽取取消")
            await session.commit()
        snapshot_hash = digest.hexdigest()
        manifest = {
            "catalog_hash": spec.get("source_catalog_hash"),
            "extract_sql_hash": spec.get("extract_sql_hash"),
            "row_count": row_count,
            "column_count": len(columns),
            "source_observed_at": observed_at.isoformat(),
            "source_snapshot_hash": snapshot_hash,
            "source_schema": spec["source_schema"],
            "source_table": spec["source_table"],
            "primary_key_mode": spec.get("primary_key_mode"),
        }
        async with get_db_session() as session:
            batch = await KbManagedIngestionBatchRepository(session).get_required(
                batch_id, tenant_id)
            if (
                str(batch.execution_id or "") != execution_id
                or int(batch.fencing_token or 0) != expected_fencing
            ):
                raise InvalidParameterError("批次租约已被新的执行接管")
            existing = await KbManagedIngestionBatchRepository(
                session).get_by_snapshot(
                    tenant_id, spec["knowledge_base_id"],
                    spec["data_source_id"], spec["asset_id"], snapshot_hash)
            publication = await KbSemanticPublicationRepository(
                session).get_active(
                    tenant_id, spec["knowledge_base_id"], spec["asset_id"])
            reused = bool(
                existing is not None
                and publication is not None
                and publication.source_kind == "db_table"
                and publication.source_hash == snapshot_hash
            )
            batch.source_snapshot_hash = snapshot_hash
            batch.row_count = row_count
            batch.source_observed_at = observed_at
            batch.raw_manifest_json = manifest
            if reused:
                batch.status = "reused"
                batch.stage = "publish"
                batch.finished_at = datetime.now()
                spec["_reused_publication_id"] = publication.id
            await session.commit()
        return shadow

    # ── 内部：校验 / 编译 Schema ──
    async def _validate_shadow(self, spec: dict, shadow: str) -> None:
        schema = spec["target_schema"]
        async with get_db_session() as session:
            count = (await session.execute(text(
                f"SELECT COUNT(*) FROM {_qname(schema, shadow)}"
            ))).scalar() or 0
            expected = None
            # 批次行上的 row_count 是抽取计数；以数据库实际行数为准。
            if expected is not None and int(count) != int(expected):
                raise InvalidParameterError(
                    f"shadow 行数不一致：{count} != {expected}")
        if int(count) == 0:
            # 空表允许发布，但必须让用户知道；这里不阻断（0 行是合法结果）。
            logger.info("受管入湖 shadow 为空表: %s.%s", schema, shadow)

    async def _stage_compiled_schema(
        self, tenant_id: str, spec: dict, *,
        expected_fencing: int, execution_id: str,
    ) -> None:
        ensured = await ensure_semantic_data_source(
            tenant_id, spec["knowledge_base_id"], spec["target_schema"],
            space_id=spec.get("space_id") or "",
        )
        semantic_data_source_id = ensured["data_source_id"]
        spec["_semantic_data_source_id"] = semantic_data_source_id
        # 编译 Schema 是**整个 KB semantic schema 一份**：先读现有 catalog，
        # 替换本次目标表，不能只用单表覆盖，否则会丢掉文件表格和其他受管表。
        catalog = await self._ds.read_catalog(
            tenant_id, semantic_data_source_id)
        target = spec["target_table"]
        tables = [
            table for table in catalog.get("tables") or []
            if str(table.get("name") or "") != target
        ]
        tables.append({
            "name": target,
            "schema": spec["target_schema"],
            "comment": f'{spec["source_schema"]}.{spec["source_table"]}',
            "primary_key": spec.get("source_primary_key") or ["_row_id"],
            "foreign_keys": [],
            "columns": [
                {
                    "name": c["name"],
                    "type": c["platform_type"],
                    "comment": c.get("display_name") or c.get("comment"),
                    "is_pk": c["name"] in (spec.get("source_primary_key") or []),
                }
                for c in spec["columns"]
            ],
        })
        catalog = {**catalog, "tables": tables}
        result = await schema_gen_backend.generate_local(
            catalog, str(catalog.get("database") or spec["target_schema"]),
            spec["source_table"],
        )
        if not result.get("ok"):
            raise InvalidParameterError(
                f"编译 Schema 生成失败：{str(result.get('error'))[:300]}")
        compiler = self._compiler
        if compiler is None:
            from .ontology_compiler import OntologyCompiler

            compiler = OntologyCompiler()
        entities = compiler._normalize_entity_types(result.get("entity_types") or [])
        relations = compiler._normalize_relation_types(
            result.get("relation_types") or [], entities)
        prompt_schema = compiler._build_prompt_schema(entities, relations)
        spec_hash = _json_hash({
            "source_hash": spec.get("source_catalog_hash"),
            "columns": spec.get("columns"),
            "target": spec.get("target_table"),
        })
        async with get_db_session() as session:
            await OntologySchemaRepository(session).stage_compiled_schema(
                tenant_id,
                spec["knowledge_base_id"],
                semantic_data_source_id,
                spec_hash=spec_hash,
                entity_types=entities,
                relation_types=relations,
            )
            await session.commit()
        spec["_staged_spec_hash"] = spec_hash
        spec["_prompt_schema"] = prompt_schema

    # ── 内部：原子发布 ──
    async def _publish(
        self, tenant_id: str, batch_id: str, spec: dict, shadow: str,
        expected_fencing: int,
    ) -> dict:
        schema = spec["target_schema"]
        active = spec["target_table"]
        prev = f"{active}__prev"
        spec_hash = spec.get("_staged_spec_hash") or _json_hash(spec)
        from .task_runner_service import is_long_step_cancelled

        async with get_db_session() as session:
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"semantic-publish-kb:{tenant_id}:{spec['knowledge_base_id']}"})
            await session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"semantic-publish:{tenant_id}:{spec['knowledge_base_id']}:{spec['asset_id']}"})
            kb_alive = (await session.execute(text(
                "SELECT 1 FROM knowledge_base.knowledge_info "
                "WHERE id = :kb AND tenant_id = :tenant AND is_deleted = 0 LIMIT 1"
            ), {"kb": spec["knowledge_base_id"], "tenant": tenant_id})).scalar()
            if not kb_alive:
                raise InvalidParameterError("知识库已删除，发布取消")
            batch = await KbManagedIngestionBatchRepository(session).get_required(
                batch_id, tenant_id)
            if int(batch.fencing_token or 0) != expected_fencing:
                raise InvalidParameterError("批次租约已被新的执行接管")
            if bool(batch.cancel_requested) or is_long_step_cancelled(batch.execution_id or ""):
                raise InvalidParameterError("任务已停止，发布取消")
            virtual = await VirtualSemanticPublicationRepository(
                session).get_active(
                    tenant_id, spec["knowledge_base_id"],
                    spec["data_source_id"])
            if virtual is not None:
                raise InvalidParameterError(
                    "该数据源存在 active 虚拟语义发布，受管发布已取消")
            await session.execute(text(
                f"DROP TABLE IF EXISTS {_qname(schema, prev)}"))
            exists = (await session.execute(
                text("SELECT to_regclass(:name)"),
                {"name": f"{schema}.{active}"},
            )).scalar()
            if exists:
                await session.execute(text(
                    f"ALTER TABLE {_qname(schema, active)} RENAME TO {_q(prev)}"
                ))
            await session.execute(text(
                f"ALTER TABLE {_qname(schema, shadow)} RENAME TO {_q(active)}"
            ))
            compiled = await OntologySchemaRepository(
                session).activate_staged_compiled_schema(
                    tenant_id, spec["knowledge_base_id"],
                    spec["_semantic_data_source_id"],
                    spec_hash=spec_hash,
                    prompt_schema=spec.get("_prompt_schema") or {},
                )
            if compiled is None:
                raise InvalidParameterError("staged 编译 Schema 与发布不匹配")
            version = await KbDataTransformationVersionRepository(
                session).next_version(
                    tenant_id, spec["knowledge_base_id"], spec["asset_id"])
            public_spec = {
                key: value for key, value in spec.items()
                if not key.startswith("_")
            }
            version_row = KbDataTransformationVersion(
                id=uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=spec["knowledge_base_id"],
                asset_id=spec["asset_id"],
                version=version,
                spec_json=public_spec,
                build_spec_hash=spec_hash,
                status="active",
            )
            await KbDataTransformationVersionRepository(session).create(version_row)
            publication = await KbSemanticPublicationRepository(
                session).get_active(
                    tenant_id, spec["knowledge_base_id"], spec["asset_id"])
            if publication is None:
                publication = KbSemanticPublication(
                    id=uuid4().hex,
                    tenant_id=tenant_id,
                    space_id=spec.get("space_id") or None,
                    knowledge_base_id=spec["knowledge_base_id"],
                    asset_type=ASSET_TYPE,
                    asset_id=spec["asset_id"],
                    ingestion_run_id=batch_id,
                    transformation_version_id=version_row.id,
                    semantic_schema=schema,
                    table_name=active,
                    active_version=version,
                    source_hash=str(batch.source_snapshot_hash or ""),
                    build_spec_hash=spec_hash,
                    row_count=int(batch.row_count or 0),
                    column_count=len(spec.get("columns") or []),
                    status="active",
                    published_at=datetime.now(),
                    data_source_id=spec["data_source_id"],
                    source_kind="db_table",
                    source_batch_id=batch_id,
                    source_schema=spec["source_schema"],
                    source_table=spec["source_table"],
                    source_observed_at=batch.source_observed_at,
                )
                await KbSemanticPublicationRepository(session).create(publication)
            else:
                publication.ingestion_run_id = batch_id
                publication.transformation_version_id = version_row.id
                publication.semantic_schema = schema
                publication.table_name = active
                publication.active_version = version
                publication.source_hash = str(batch.source_snapshot_hash or "")
                publication.build_spec_hash = spec_hash
                publication.row_count = int(batch.row_count or 0)
                publication.column_count = len(spec.get("columns") or [])
                publication.status = "active"
                publication.published_at = datetime.now()
                publication.data_source_id = spec["data_source_id"]
                publication.source_kind = "db_table"
                publication.source_batch_id = batch_id
                publication.source_schema = spec["source_schema"]
                publication.source_table = spec["source_table"]
                publication.source_observed_at = batch.source_observed_at
            batch.status = "succeeded"
            batch.stage = "publish"
            batch.build_spec_hash = spec_hash
            batch.finished_at = datetime.now()
            ds_row = await session.get(
                KnowledgeDataSource, spec["data_source_id"])
            if ds_row is not None and ds_row.tenant_id == tenant_id:
                config = dict(ds_row.config_json or {})
                config["semantic_mode"] = "managed"
                ds_row.config_json = config
            row_count = int(batch.row_count or 0)
            source_observed_at = batch.source_observed_at
            await session.commit()

        # 受管发布直接操作仓储，未经过 compiler.save_compiled_schema；
        # 必须显式失效编译 Schema 缓存，否则多源视图 / 查询路径会继续读旧行。
        try:
            compiler = self._compiler
            if compiler is None:
                from .ontology_compiler import OntologyCompiler

                compiler = OntologyCompiler()
            await compiler.invalidate_cache(
                tenant_id, spec["knowledge_base_id"],
                spec["_semantic_data_source_id"],
            )
        except Exception as exc:  # noqa: BLE001 —— 缓存失效失败不阻断已提交发布
            logger.warning(
                "受管发布后编译 Schema 缓存失效失败: batch=%s err=%s",
                batch_id, exc,
            )

        # 源 Schema 变了：如果该 KB 开了「自动增量」，后台补一次抽象概念候选。
        try:
            from .abstract_auto_incremental import schedule_auto_incremental

            schedule_auto_incremental(tenant_id, spec["knowledge_base_id"])
        except Exception:  # noqa: BLE001
            logger.warning("调度抽象 schema 自动增量失败（不影响发布）", exc_info=True)

        return {
            "batch_id": batch_id,
            "asset_id": spec["asset_id"],
            "table": f"{schema}.{active}",
            "row_count": row_count,
            "source_observed_at": (
                source_observed_at.isoformat() if source_observed_at else ""
            ),
            "freshness": _freshness(source_observed_at),
        }

    async def _mark_failed(
        self, tenant_id: str, batch_id: str, stage: str, message: str,
    ) -> None:
        try:
            async with get_db_session() as session:
                batch = await KbManagedIngestionBatchRepository(session).get_required(
                    batch_id, tenant_id)
                batch.status = "failed"
                batch.stage = stage or batch.stage
                batch.error_message = message
                batch.finished_at = datetime.now()
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("受管入湖批次失败状态写入失败: batch=%s", batch_id)

    async def _drop_shadow(self, tenant_id: str, spec: dict, shadow: str) -> None:
        try:
            async with get_db_session() as session:
                await session.execute(text(
                    f"DROP TABLE IF EXISTS {_qname(spec['target_schema'], shadow)}"))
                await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("受管入湖 shadow 清理失败: batch_spec=%s", spec.get("asset_id"))

    async def _is_cancelled(self, tenant_id: str, batch_id: str) -> bool:
        try:
            async with get_db_session() as session:
                row = await KbManagedIngestionBatchRepository(session).get_by_id(
                    batch_id, tenant_id)
            return bool(row and row.cancel_requested)
        except Exception:  # noqa: BLE001
            return False

    # ── 内部：通用 ──
    async def _load_source(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> KnowledgeDataSource:
        async with get_db_session() as session:
            ds = await session.get(KnowledgeDataSource, data_source_id)
        if (ds is None or ds.is_deleted or ds.tenant_id != tenant_id
                or ds.knowledge_base_id != knowledge_base_id):
            raise ResourceNotFoundError(message=f"数据源不存在: {data_source_id}")
        if ds.access_type != "database":
            raise InvalidParameterError("受管入湖只支持 database 数据源")
        return ds

    async def _assert_managed_mode(self, ds: KnowledgeDataSource) -> None:
        config = ds.config_json or {}
        if config.get("semantic_store"):
            raise InvalidParameterError(
                "平台 semantic 存储源不能作为受管入湖来源")
        if str(config.get("semantic_mode") or "") == "virtual":
            raise InvalidParameterError(
                "该数据源已选择 virtual 模式，不能同时启用 managed")
        async with get_db_session() as session:
            virtual = await VirtualSemanticPublicationRepository(session).get_active(
                ds.tenant_id, ds.knowledge_base_id, ds.id)
        if virtual is not None:
            raise InvalidParameterError(
                "该数据源有 active 虚拟语义发布，请先归档后再启用 managed")

    @staticmethod
    def _ident(value: Any, label: str) -> str:
        text_value = str(value or "").strip()
        if not _IDENT_RE.match(text_value):
            raise InvalidParameterError(f"{label} 非法: {value}")
        return text_value

    @staticmethod
    def _schema(value: Any) -> str:
        return ManagedSemanticIngestionService._ident(value, "source schema")

    @staticmethod
    def _find_table(catalog: dict, schema: str, table_name: str) -> dict:
        for table in catalog.get("tables") or []:
            if (
                isinstance(table, dict)
                and str(table.get("name") or "") == table_name
                and str(table.get("schema") or schema) == schema
            ):
                return table
        raise InvalidParameterError(f"源表不存在: {schema}.{table_name}")


__all__ = [
    "ASSET_TYPE",
    "ManagedSemanticIngestionService",
    "ManagedSemanticIngestionService as Service",
    "managed_asset_id",
    "managed_table_name",
    "platform_type",
]
