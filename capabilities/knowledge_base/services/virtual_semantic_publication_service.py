#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""虚拟语义发布：外部 PostgreSQL 的只读语义契约预览、发布、归档。"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceNotFoundError,
    UpstreamServiceError,
)
from jonex_core.common.ontology_llm import infer_virtual_publication_columns
from jonex_core.common.tenant import require_tenant

from ..models.data_source import KnowledgeDataSource
from ..models.virtual_semantic_publication import (
    DEFAULT_LIMITS,
    KbVirtualSemanticPublication,
)
from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_schema_repository import OntologySchemaRepository
from ..repository.virtual_semantic_publication_repository import (
    VirtualSemanticPublicationRepository,
)
from . import schema_gen_backend
from .data_source_service import DataSourceService
from .relation_merge import merge_declared_fks
from .schema_source import normalize_engine
from .virtual_publication_rules import (
    PublicationRuleError,
    catalog_contract_snapshot,
    catalog_hash,
    diff_contract_snapshot,
    filter_catalog,
    normalize_contract_exclusions,
    normalize_join_allowlist,
    normalize_limits,
    normalize_schema_name,
    resolve_publish_contract,
    validate_sql_against_publication,
)

logger = logging.getLogger(__name__)

#: 一期只支持 PostgreSQL；其他方言保留在后续阶段。
VIRTUAL_PUBLICATION_ENGINES = frozenset({"postgres"})


def _invalid(message: str) -> InvalidParameterError:
    return InvalidParameterError(message=message)


def _sql_literal(value: str) -> str:
    """已验证标识符的单引号字面量（权限函数的名字参数是 text）。"""
    return "'" + value.replace("'", "''") + "'"


def _sql_ident(value: str) -> str:
    """已验证标识符的双引号形式（表/列名，只允许简单标识符）。"""
    return '"' + value.replace('"', '""') + '"'


def _sql_qualified(value: str) -> str:
    return ".".join(_sql_ident(part) for part in value.split(".") if part)


class VirtualSemanticPublicationService:
    def __init__(self, *, compiler=None) -> None:
        self._ds = DataSourceService()
        self._compiler = compiler

    # ── 读 ──
    async def list_publications(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = VirtualSemanticPublicationRepository(session)
            if data_source_id:
                rows = await repo.list_by_data_source(
                    tenant_id, knowledge_base_id, data_source_id)
            else:
                rows = await repo.list_by_kb(tenant_id, knowledge_base_id)
        # 契约快照（contract_meta.catalog）只用于发布前 diff，列表不背这份大对象。
        items = []
        for row in rows:
            payload = row.to_dict()
            payload.pop("contract_meta", None)
            items.append(payload)
        return {"items": items, "total": len(rows)}

    async def get_publication(
        self, tenant_id: str, publication_id: str, knowledge_base_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            row = await VirtualSemanticPublicationRepository(session).get_required(
                publication_id, tenant_id,
            )
        if knowledge_base_id and row.knowledge_base_id != knowledge_base_id:
            raise ResourceNotFoundError(message=f"发布记录不存在: {publication_id}")
        return row.to_dict()

    async def get_active(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> Optional[dict]:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            row = await VirtualSemanticPublicationRepository(session).get_active(
                tenant_id, knowledge_base_id, data_source_id,
            )
        return row.to_dict() if row is not None else None

    # ── 预览 ──
    async def preview(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        payload: dict,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        schema_name = self._schema_name(payload.get("schema_name"))
        ds = await self._load_database_source(
            tenant_id, knowledge_base_id, data_source_id,
        )
        catalog = await self._ds.read_schema_catalog(
            tenant_id, data_source_id, schema_name,
        )
        tables = []
        for table in catalog.get("tables") or []:
            if not isinstance(table, dict):
                continue
            tables.append({
                "name": table.get("name"),
                "schema": table.get("schema") or schema_name,
                "comment": table.get("comment"),
                "primary_key": table.get("primary_key") or [],
                "foreign_keys": table.get("foreign_keys") or [],
                "columns": [
                    {
                        "name": column.get("name"),
                        "type": column.get("type"),
                        "nullable": column.get("nullable"),
                        "comment": column.get("comment"),
                        "is_pk": column.get("is_pk"),
                    }
                    for column in (table.get("columns") or [])
                    if isinstance(column, dict)
                ],
            })
        target = await self._ds.query_config(tenant_id, data_source_id)
        reader_role = str(target[1].get("user") or "") if target else ""
        suggested_joins = []
        for table in tables:
            for fk in table.get("foreign_keys") or []:
                if not isinstance(fk, dict):
                    continue
                suggested_joins.append({
                    "left_table": table.get("name"),
                    "left_column": fk.get("column"),
                    "right_table": fk.get("ref_table"),
                    "right_column": fk.get("ref_column"),
                })
        # 「只维护例外 + 只审 diff」：读上一版发布的黑名单与契约快照。
        async with get_db_session() as session:
            previous_row = await VirtualSemanticPublicationRepository(
                session,
            ).get_latest(tenant_id, knowledge_base_id, data_source_id)
        previous = previous_row.to_dict() if previous_row is not None else None
        previous_meta = (
            (previous_row.contract_meta or {}) if previous_row is not None else {}
        )
        if not isinstance(previous_meta, dict):
            previous_meta = {}
        exclusions = normalize_contract_exclusions(
            previous_meta.get("exclusions"), tables, schema_name,
        )
        previous_snapshot = previous_meta.get("catalog")
        if not isinstance(previous_snapshot, dict) or not previous_snapshot:
            previous_snapshot = None
        # 默认契约（黑名单生效后）= 当前 catalog 去掉上一版排除项；
        # 这样「之前被排除的表」不会每次都被误报成新增。
        excluded_tables = set(exclusions.get("tables") or [])
        default_selected: dict[str, list[str]] = {}
        for table in tables:
            full = f"{schema_name}.{table.get('name')}"
            if full in excluded_tables:
                continue
            denied = set((exclusions.get("columns") or {}).get(full) or [])
            default_selected[full] = [
                str(column.get("name") or "")
                for column in (table.get("columns") or [])
                if isinstance(column, dict)
                and str(column.get("name") or "") not in denied
            ]
        current_snapshot = catalog_contract_snapshot(
            tables, schema_name, default_selected,
        )
        diff = (
            diff_contract_snapshot(previous_snapshot, current_snapshot)
            if previous_snapshot is not None else None
        )
        current_hash = catalog_hash(catalog)
        return {
            "data_source_id": data_source_id,
            "knowledge_base_id": knowledge_base_id,
            "engine": catalog.get("engine"),
            "database": catalog.get("database"),
            "schema_name": schema_name,
            "reader_role": reader_role,
            "readonly_ready": bool(reader_role),
            "tables": tables,
            "suggested_joins": suggested_joins,
            "default_limits": dict(DEFAULT_LIMITS),
            "semantic_mode": str(
                (ds.config_json or {}).get("semantic_mode") or ""),
            # 上一版黑名单：前端据此只维护例外（新表默认纳入）。
            "contract_exclusions": exclusions,
            "previous_publication": (
                {
                    "id": previous.get("id"),
                    "version": previous.get("version"),
                    "status": previous.get("status"),
                    "published_at": previous.get("published_at"),
                    "table_allowlist": previous.get("table_allowlist") or [],
                    "column_contract": previous.get("column_contract") or {},
                }
                if previous is not None else None
            ),
            # 源是否变化 + 契约 diff（无上一版时为 null，不展示）。
            "source_changed": bool(
                previous is not None
                and previous.get("source_catalog_hash")
                and previous.get("source_catalog_hash") != current_hash
            ),
            "source_catalog_hash": current_hash,
            "diff": diff,
        }

    # ── 列语义自动推断 ──
    async def infer_columns(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        payload: dict, *, user_id: str = "",
    ) -> dict:
        """为发布契约预填显示名/单位/精度/维度（LLM），人只审低置信度。

        只接受 catalog 里真实存在的表/列；分批调用（8 表 / 120 列一批），
        单批失败不影响其它批，失败原因随 warnings 返回。
        """
        tenant_id = require_tenant(tenant_id)
        schema_name = self._schema_name(payload.get("schema_name"))
        await self._load_database_source(
            tenant_id, knowledge_base_id, data_source_id,
        )
        catalog = await self._ds.read_schema_catalog(
            tenant_id, data_source_id, schema_name,
        )
        by_full = {
            f"{schema_name}.{table.get('name')}": table
            for table in (catalog.get("tables") or [])
            if isinstance(table, dict) and table.get("name")
        }
        requested = [
            str(item or "").strip()
            for item in (payload.get("tables") or [])
            if str(item or "").strip()
        ]
        selected = requested or list(by_full)
        batches: list[list[dict]] = []
        current: list[dict] = []
        current_columns = 0
        for full in selected:
            table = by_full.get(full)
            if table is None:
                continue
            columns = [
                {
                    "name": str(column.get("name") or ""),
                    "type": str(column.get("type") or ""),
                    "comment": str(column.get("comment") or ""),
                }
                for column in (table.get("columns") or [])
                if isinstance(column, dict) and column.get("name")
            ]
            if not columns:
                continue
            if current and (
                len(current) >= 8 or current_columns + len(columns) > 120
            ):
                batches.append(current)
                current, current_columns = [], 0
            current.append({
                "table": full,
                "comment": str(table.get("comment") or ""),
                "columns": columns,
            })
            current_columns += len(columns)
        if current:
            batches.append(current)
        if not batches:
            raise _invalid("没有可推断的表/列")

        inferred: list[dict] = []
        warnings: list[str] = []
        allowed = {
            full: {
                str(column.get("name") or "")
                for column in (table.get("columns") or [])
                if isinstance(column, dict)
            }
            for full, table in by_full.items()
        }
        for batch in batches[:20]:
            try:
                items = await infer_virtual_publication_columns(
                    batch,
                    tenant_id=tenant_id, kb_id=knowledge_base_id,
                    user_id=user_id or None,
                )
            except Exception as exc:  # noqa: BLE001 —— 部分失败不拖垮整次推断
                logger.warning(
                    "虚拟语义列推断批次失败: kb=%s ds=%s err=%s",
                    knowledge_base_id, data_source_id, exc,
                )
                warnings.append(f"部分表推断失败：{str(exc)[:200]}")
                continue
            for item in items:
                table = str(item.get("table") or "").strip()
                column = str(item.get("column") or "").strip()
                if column not in (allowed.get(table) or set()):
                    continue
                confidence = str(item.get("confidence") or "").strip().lower()
                if confidence not in ("high", "medium", "low"):
                    confidence = "low"
                inferred.append({
                    "table": table,
                    "column": column,
                    "display_name": str(item.get("display_name") or "").strip(),
                    "unit": str(item.get("unit") or "").strip(),
                    "precision": str(item.get("precision") or "").strip(),
                    "dimension": str(item.get("dimension") or "").strip(),
                    "confidence": confidence,
                })
        if not inferred:
            raise UpstreamServiceError(
                message="列语义推断失败：LLM 未返回可用的列结果",
            )
        if len(batches) > 20:
            warnings.append(
                f"本次只推断了前 20 批（共 {len(batches)} 批），其余表请分批推断"
            )
        return {"columns": inferred, "warnings": warnings}

    # ── 发布 ──
    async def publish(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        payload: dict, *, user_id: str = "", username: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        schema_name = self._schema_name(payload.get("schema_name"))
        ds = await self._load_database_source(
            tenant_id, knowledge_base_id, data_source_id,
        )
        self._assert_mode_available(ds)

        try:
            limits = normalize_limits(payload.get("limits"))
        except PublicationRuleError as exc:
            raise _invalid(str(exc)) from exc

        target = await self._ds.query_config(tenant_id, data_source_id)
        if target is None:
            raise _invalid("该数据源未登记只读凭据，不能发布虚拟语义")
        source, cfg = target
        if normalize_engine(str(cfg.get("engine") or "")) not in (
            VIRTUAL_PUBLICATION_ENGINES
        ):
            raise _invalid("虚拟语义发布一期只支持 PostgreSQL 数据源")
        reader_role = str(cfg.get("user") or "").strip()
        if not reader_role:
            raise _invalid("只读凭据缺少用户名，不能发布虚拟语义")
        requested_role = str(payload.get("reader_role") or "").strip()
        if requested_role and requested_role != reader_role:
            raise _invalid(
                f"reader_role 与数据源登记的只读账号不一致：{requested_role} / {reader_role}"
            )

        raw_catalog = await self._ds.read_schema_catalog(
            tenant_id, data_source_id, schema_name,
        )
        try:
            # 新默认：黑名单（只维护例外）→ 契约内部展开成全量 allowlist；
            # 旧请求只带 table_allowlist/column_contract 时按原语义解析，
            # 并反推出等价黑名单，下一次预览即可「只维护例外」。
            resolved = resolve_publish_contract(
                raw_catalog.get("tables") or [],
                schema=schema_name,
                table_allowlist=payload.get("table_allowlist"),
                contract_exclusions=payload.get("contract_exclusions"),
                column_contract=payload.get("column_contract"),
            )
            filtered, contract, qualified_tables = filter_catalog(
                raw_catalog,
                schema=schema_name,
                table_allowlist=resolved["table_allowlist"],
                column_contract=resolved["column_contract"],
            )
            join_allowlist = normalize_join_allowlist(
                payload.get("join_allowlist") or [],
                schema=schema_name,
                tables=filtered.get("tables") or [],
                contract=contract,
            )
        except PublicationRuleError as exc:
            raise _invalid(str(exc)) from exc

        await self._validate_reader_privileges(
            source, cfg, schema_name, qualified_tables,
        )
        await self._validate_join_probe(
            source, cfg, schema_name, join_allowlist, limits,
        )

        try:
            result = await schema_gen_backend.generate_local(
                filtered,
                str(filtered.get("database") or ds.name or data_source_id),
                ds.name,
            )
        except InvalidParameterError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _invalid(f"schema 生成失败：{type(exc).__name__}: {exc}") from exc
        if not result.get("ok"):
            raise _invalid(f"schema 生成失败：{str(result.get('error'))[:300]}")
        entity_types = result.get("entity_types") or []
        relation_types, _ = merge_declared_fks(
            entity_types, result.get("relation_types") or [], filtered,
        )
        if not entity_types:
            raise _invalid("过滤后的 catalog 没有生成任何实体，无法发布")

        # 源是否变化看**完整 catalog**：只改黑名单不该被误判成源变更。
        source_hash = catalog_hash(raw_catalog)
        space_id = await self._kb_space_id(tenant_id, knowledge_base_id)
        version = 0
        async with get_db_session() as session:
            repo = VirtualSemanticPublicationRepository(session)
            version = await repo.next_version(
                tenant_id, knowledge_base_id, data_source_id)
            await repo.archive_active(
                tenant_id, knowledge_base_id, data_source_id)
            row = await repo.create(KbVirtualSemanticPublication(
                tenant_id=tenant_id,
                space_id=space_id or None,
                knowledge_base_id=knowledge_base_id,
                data_source_id=data_source_id,
                engine="postgres",
                schema_name=schema_name,
                table_allowlist=qualified_tables,
                column_contract=contract,
                join_allowlist=join_allowlist,
                reader_role=reader_role,
                limits=limits,
                # 黑名单 + 上一版契约快照：下次预览只审 diff，人只维护例外。
                contract_meta={
                    "exclusions": resolved["exclusions"],
                    "catalog": resolved["snapshot"],
                },
                status="active",
                version=version,
                source_catalog_hash=source_hash,
                published_by=str(username or user_id or "")[:128] or None,
                published_at=datetime.now(timezone.utc),
                last_tested_at=datetime.now(timezone.utc),
            ))

            schema_repo = OntologySchemaRepository(session)
            current = await schema_repo.get_compiled_schema(
                tenant_id, knowledge_base_id, data_source_id,
            )
            compiler = self._compiler
            if compiler is None:
                from .ontology_compiler import OntologyCompiler

                compiler = OntologyCompiler()
            normalized_entities = compiler._normalize_entity_types(entity_types)
            normalized_relations = compiler._normalize_relation_types(
                relation_types, normalized_entities)
            prompt_schema = compiler._build_prompt_schema(
                normalized_entities, normalized_relations)
            await schema_repo.upsert_compiled_schema(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                template_domain_id=getattr(current, "template_domain_id", None),
                template_scenario_id=getattr(current, "template_scenario_id", None),
                source_type="virtual_semantic_publish",
                source_version=version,
                source_hash=source_hash,
                entity_types=normalized_entities,
                relation_types=normalized_relations,
                constraints=list(getattr(current, "constraints", None) or []),
                disambiguation=dict(
                    getattr(current, "disambiguation", None)
                    or {"case_insensitive": True, "alias_merge": True}
                ),
                prompt_schema=prompt_schema,
                schema_mode="semantic_publish",
                sync_status="synced",
                expected_version=(
                    int(getattr(current, "schema_version", 0) or 0)
                    if current is not None else None
                ),
                data_source_id=data_source_id,
            )
            # 数据源模式在同一事务里落定：virtual 之后不会再走 managed 路径。
            ds_row = await session.get(KnowledgeDataSource, data_source_id)
            if ds_row is not None and ds_row.tenant_id == tenant_id:
                config = dict(ds_row.config_json or {})
                config["semantic_mode"] = "virtual"
                ds_row.config_json = config
            await session.commit()
            row_payload = row.to_dict()

        # 编译 Schema 是直写仓储的（未经过 compiler.save_compiled_schema），
        # 必须显式失效 Redis 缓存；否则读路径会继续返回上一版（包含本次排除的表），
        # 「全部数据源（只读）」就会一直显示已排除的表。
        try:
            compiler = self._compiler
            if compiler is None:
                from .ontology_compiler import OntologyCompiler

                compiler = OntologyCompiler()
            await compiler.invalidate_cache(
                tenant_id, knowledge_base_id, data_source_id)
        except Exception as exc:  # noqa: BLE001 —— 缓存失效失败不阻断已提交发布
            logger.warning(
                "虚拟语义发布后编译 Schema 缓存失效失败: kb=%s ds=%s err=%s",
                knowledge_base_id, data_source_id, exc,
            )

        try:
            from .ontology_data_projection import project_source_best_effort

            await project_source_best_effort(
                tenant_id, knowledge_base_id, data_source_id)
        except Exception as exc:  # noqa: BLE001 —— 图投影不是发布主产物
            logger.warning("虚拟语义发布后图投影失败（不影响发布）: %s", exc)

        # 源 Schema 变了：如果该 KB 开了「自动增量」，后台补一次抽象概念候选。
        try:
            from .abstract_auto_incremental import schedule_auto_incremental

            schedule_auto_incremental(tenant_id, knowledge_base_id)
        except Exception:  # noqa: BLE001
            logger.warning("调度抽象 schema 自动增量失败（不影响发布）", exc_info=True)

        logger.info(
            "虚拟语义发布完成: kb=%s ds=%s schema=%s tables=%d version=%d",
            knowledge_base_id, data_source_id, schema_name,
            len(qualified_tables), version,
        )
        return {
            **row_payload,
            "published_entities": len(entity_types),
            "published_relations": len(relation_types),
        }

    # ── 归档 ──
    async def archive(
        self, tenant_id: str, publication_id: str, knowledge_base_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = VirtualSemanticPublicationRepository(session)
            row = await repo.get_required(publication_id, tenant_id)
            if knowledge_base_id and row.knowledge_base_id != knowledge_base_id:
                raise ResourceNotFoundError(message=f"发布记录不存在: {publication_id}")
            was_active = str(row.status or "") == "active"
            data_source_id = str(row.data_source_id or "")
            kb_id = str(row.knowledge_base_id or "")
            row.status = "archived"
            await session.flush()
            # 归档不解除 virtual 模式：没有 active 发布时查询应明确不可用，
            # 而不是悄悄回落到未发布对象的旧路径。
            await session.commit()
            payload = row.to_dict()

        # 撤销这次治理对**编译 Schema** 的影响：虚拟发布时编译 Schema 被裁成
        # 契约范围，归档后如果一直保留，多源视图/抽象候选会继续看不到被排除的表。
        # 从完整 catalog 重新生成并保留人工修改（表/列没了才移除），把裁剪掉
        # 的表/列补回来；查询仍然 fail-closed（semantic_mode 仍是 virtual）。
        if was_active and data_source_id:
            try:
                compiler = self._compiler
                if compiler is None:
                    from .ontology_compiler import OntologyCompiler

                    compiler = OntologyCompiler()
                await self._ds.generate_schema(
                    tenant_id, data_source_id, compiler, preserve_manual=True,
                )
            except Exception as exc:  # noqa: BLE001 —— 恢复失败不撤销归档
                logger.warning(
                    "归档后恢复编译 Schema 失败（归档已生效）: kb=%s ds=%s err=%s",
                    kb_id, data_source_id, exc,
                )
        return payload

    # ── 内部 ──
    @staticmethod
    def _schema_name(value: Any) -> str:
        try:
            return normalize_schema_name(value)
        except PublicationRuleError as exc:
            raise _invalid(str(exc)) from exc

    async def _load_database_source(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> KnowledgeDataSource:
        async with get_db_session() as session:
            ds = await session.get(KnowledgeDataSource, data_source_id)
        if (
            ds is None
            or ds.is_deleted
            or ds.tenant_id != tenant_id
            or ds.knowledge_base_id != knowledge_base_id
        ):
            raise ResourceNotFoundError(message=f"数据源不存在: {data_source_id}")
        if ds.access_type != "database":
            raise _invalid(f"数据源类型 {ds.access_type} 不是数据库数据源")
        if normalize_engine(str((ds.config_json or {}).get("engine") or "")) not in (
            VIRTUAL_PUBLICATION_ENGINES
        ):
            # 连接池引用行的引擎在连接上，下面 query_config/catalog 会再判一次；
            # 这里只拦明显非 PostgreSQL 的内联行。
            if not ds.connection_id:
                raise _invalid("虚拟语义发布一期只支持 PostgreSQL 数据源")
        return ds

    @staticmethod
    def _assert_mode_available(ds: KnowledgeDataSource) -> None:
        config = ds.config_json or {}
        if config.get("semantic_store"):
            raise _invalid("该数据源是平台 semantic 存储源，不能发布为虚拟语义源")
        mode = str(config.get("semantic_mode") or "")
        if mode == "managed":
            raise _invalid("该数据源已选择 managed 模式，不能同时发布为 virtual")

    async def _kb_space_id(self, tenant_id: str, knowledge_base_id: str) -> str:
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id,
            )
        return str(getattr(kb, "space_id", "") or "")

    async def _validate_reader_privileges(
        self, source, cfg: dict, schema_name: str,
        qualified_tables: list[str],
    ) -> None:
        """用只读账号本身检查 schema/表权限；不借平台的管理员连接。"""
        schema = _sql_literal(schema_name)
        sql = (
            "SELECT current_user AS role, "
            f"has_schema_privilege(current_user, {schema}, 'USAGE') AS can_use, "
            f"has_schema_privilege(current_user, {schema}, 'CREATE') AS can_create"
        )
        result = await source.run_query(
            cfg, sql, timeout=max(1.0, float(cfg.get("statement_timeout_ms") or 5000) / 1000),
        )
        row = (result.get("rows") or [[None, False, True]])[0]
        role = str(row[0] or "")
        can_use = bool(row[1])
        can_create = bool(row[2])
        expected_role = str(cfg.get("user") or "")
        if expected_role and role != expected_role:
            raise _invalid(
                f"只读账号实际身份与登记不一致：{role} / {expected_role}"
            )
        if not can_use:
            raise _invalid(f"只读账号没有 schema {schema_name} 的 USAGE 权限")
        if can_create:
            raise _invalid(
                f"只读账号拥有 schema {schema_name} 的 CREATE 权限，请收回后再发布"
            )
        for table in qualified_tables:
            literal = _sql_literal(table)
            check = (
                "SELECT "
                f"has_table_privilege(current_user, {literal}, 'SELECT') AS can_select, "
                f"has_table_privilege(current_user, {literal}, 'INSERT') AS can_insert, "
                f"has_table_privilege(current_user, {literal}, 'UPDATE') AS can_update, "
                f"has_table_privilege(current_user, {literal}, 'DELETE') AS can_delete"
            )
            checked = await source.run_query(
                cfg, check,
                timeout=max(1.0, float(cfg.get("statement_timeout_ms") or 5000) / 1000),
            )
            values = (checked.get("rows") or [[False, True, True, True]])[0]
            if not bool(values[0]):
                raise _invalid(f"只读账号没有表 {table} 的 SELECT 权限")
            if any(bool(value) for value in values[1:4]):
                raise _invalid(
                    f"只读账号对表 {table} 仍有写权限，请收回 INSERT/UPDATE/DELETE 后再发布"
                )

    async def _validate_join_probe(
        self, source, cfg: dict, schema_name: str,
        join_allowlist: list[dict], limits: dict,
    ) -> None:
        """每个允许的 Join 实际跑一次 `SELECT ... LIMIT 1`，确认列可执行。"""
        for entry in join_allowlist:
            left = _sql_qualified(entry["left_table"])
            right = _sql_qualified(entry["right_table"])
            left_col = _sql_ident(entry["left_column"])
            right_col = _sql_ident(entry["right_column"])
            sql = (
                f"SELECT 1 FROM {left} AS a JOIN {right} AS b "
                f"ON a.{left_col} = b.{right_col} LIMIT 1"
            )
            try:
                await source.run_query(
                    cfg, sql,
                    timeout=max(1.0, float(limits["statement_timeout_ms"]) / 1000),
                )
            except Exception as exc:  # noqa: BLE001
                raise _invalid(
                    f"Join 探测失败：{entry['left_table']}.{entry['left_column']} ↔ "
                    f"{entry['right_table']}.{entry['right_column']}：{str(exc)[:200]}"
                ) from exc

    @staticmethod
    def validate_query_contract(
        sql: str, *, engine: str, publication: dict,
    ) -> tuple[bool, str]:
        limits = publication.get("limits") or {}
        contract = publication.get("column_contract") or {}
        column_allowlist = {
            str(table): [
                str(item.get("name") or "")
                for item in (items or [])
                if isinstance(item, dict) and str(item.get("name") or "").strip()
            ]
            for table, items in contract.items()
        }
        return validate_sql_against_publication(
            sql,
            engine=engine,
            allowed_tables=publication.get("table_allowlist") or [],
            join_allowlist=publication.get("join_allowlist") or [],
            column_allowlist=column_allowlist or None,
            max_tables=int(limits.get("max_tables") or 5),
            max_joins=int(limits.get("max_joins") or 3),
        )


__all__ = ["VIRTUAL_PUBLICATION_ENGINES", "VirtualSemanticPublicationService"]
