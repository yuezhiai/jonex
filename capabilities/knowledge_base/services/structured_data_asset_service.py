# -*- coding: utf-8 -*-
"""[jonex] 阶段一：受管文件表格 → semantic 发布（平台 PostgreSQL）。

最小闭环：

```text
原文件 → TableReader（verified）
  → 转换预览（spec / 样例 / 质量告警，不写库）
  → 人工确认发布
  → shadow 建表 + 批量写入 + 校验
  → 同事务 active / __prev 原子重命名
  → 发布记录（active 指针）
```

硬边界（方案 §5.4 / §9.3）：

- semantic 统一写入平台 PostgreSQL 的独立 schema：
  `kb_sem_<tenant_hash8>_<kb_hash8>`；不写外部业务库；
- 每个资产只有 active + `__prev` 两版物理表；批次历史留元数据，不做任意版本路由；
- 发布前必须通过：`verified`、行数/列数上限、数值列单位、行数一致；
- 失败保持旧 active 不变；回滚通过同一套原子重命名完成；
- semantic 表发布后禁止人工修改（重建必须走本服务）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import asdict
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from sqlalchemy import delete, select, text, update

from jonex_core.capability.atomic.rag.table_query import parse_decimal
from jonex_core.capability.atomic.rag.table_reader import (
    FIDELITY_VERIFIED,
    TableDocument,
    extract_units,
    read_html_table_documents,
    read_table_documents_from_bytes,
)
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.object_storage import (
    get_object_storage,
    get_object_storage_for,
)
from jonex_core.common.tenant import require_tenant

from .semantic_table_reader import (
    read_semantic_xls_documents,
    read_semantic_xlsx_documents,
)

from ..models.structured_data_asset import (
    KbDataIngestionRun,
    KbDataTransformationVersion,
    KbSemanticPublication,
)
from ..repository.data_source_repository import KnowledgeDataSourceRepository
from ..repository.document_repository import KnowledgeDocumentRepository
from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_schema_repository import OntologySchemaRepository
from ..repository.structured_data_asset_repository import (
    KbDataIngestionRunRepository,
    KbDataTransformationVersionRepository,
    KbSemanticPublicationRepository,
)
from .table_publish_transform import (
    CONVERTIBLE_REASONS,
    PublishTableError,
    prepare_publish_document,
    suggest_transpose,
)

logger = logging.getLogger(__name__)

SPEC_VERSION = 1
PARSE_ARTIFACT_VERSION = 1
TABLE_ARTIFACT_VERSION = 7   # v7：datetime 文本列识别为日期覆盖（YYYY-MM-DD HH:MM:SS）
                             # v5：表头左侧横向合并空区纳入区域
                             # v4：自动逆透视保留日期列
ASSET_TYPE = "file_table"
#: 一期发布是同步 API，容量按方案 §11.1 的硬上限执行；超过 10 万行的
#: 表需要走 Task Center 异步流水线（尚未接入），当前直接拒绝并提示。
#: 默认值可在部署环境覆盖；非法值退回默认，避免一个坏环境变量拖垮服务启动。
def _env_limit(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


MAX_PUBLISH_ROWS = _env_limit("SEMANTIC_PUBLISH_MAX_ROWS", 100_000)
MAX_ASYNC_PUBLISH_ROWS = _env_limit(
    "SEMANTIC_PUBLISH_MAX_ASYNC_ROWS", 5_000_000,
)
MAX_PUBLISH_COLUMNS = _env_limit("SEMANTIC_PUBLISH_MAX_COLUMNS", 500)
MAX_PUBLISH_CELLS = _env_limit("SEMANTIC_PUBLISH_MAX_CELLS", 5_000_000)
MAX_SOURCE_BYTES = _env_limit(
    "SEMANTIC_PUBLISH_MAX_SOURCE_BYTES", 50 * 1024 * 1024,
)
MAX_SOURCE_SHEETS = _env_limit("SEMANTIC_PUBLISH_MAX_SHEETS", 20)
MAX_SOURCE_TABLES = _env_limit("SEMANTIC_PUBLISH_MAX_TABLES", 50)
PUBLISH_LEASE_SECONDS = _env_limit("SEMANTIC_PUBLISH_LEASE_SECONDS", 25200)
#: 自动发布允许先做受控转换的结构原因。容量类原因无法靠转换修复，
#: 必须留在待处理；unsafe / 表头不可恢复等也不在 convertible 集合里。
AUTO_PUBLISH_CONVERTIBLE = frozenset(CONVERTIBLE_REASONS) - {
    "col_limit", "row_limit", "cell_limit",
}
INSERT_BATCH_SIZE = 500
_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


class PublishValidationError(Exception):
    def __init__(self, stage: str, message: str,
                 details: Optional[dict] = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.message = message
        self.details = details or {}


def _hash8(value: str) -> str:
    return hashlib.sha1(str(value or "").encode("utf-8")).hexdigest()[:8]


def semantic_schema_name(tenant_id: str, knowledge_base_id: str) -> str:
    return f"kb_sem_{_hash8(tenant_id)}_{_hash8(knowledge_base_id)}"


def _raise_if_long_step_cancelled(execution_id: str) -> None:
    """停止/删除通知通过进程内取消表协作取消长步骤（含尚未建 run 的调用）。"""
    from .task_runner_service import is_long_step_cancelled

    if is_long_step_cancelled(execution_id):
        raise RuntimeError("任务已停止，发布已取消")


def semantic_table_name(
    document_id: str, table_index: int, sheet_index: int = 0,
) -> str:
    """物理表名。单 sheet 保持旧名；多 sheet 加 `_s{sheet_index}` 防撞。"""
    prefix = f"t_{str(document_id or '')[:8]}"
    if int(sheet_index or 0) > 0:
        return f"{prefix}_s{int(sheet_index)}_{int(table_index)}"
    return f"{prefix}_{int(table_index)}"


def document_sheet_index(document: TableDocument) -> int:
    try:
        return int((document.origin or {}).get("sheet_index") or 0)
    except (TypeError, ValueError):
        return 0


def document_asset_id(document_id: str, document: TableDocument) -> str:
    """资产身份：首个 sheet 保持旧格式；其它 sheet 带上 sheet 序号。"""
    sheet_index = document_sheet_index(document)
    if sheet_index > 0:
        return f"{document_id}:s{sheet_index}:{document.table_index}"
    return f"{document_id}:{document.table_index}"


def semantic_display_name(spec: dict) -> str:
    """文件表格的展示名：`文件名 / Sheet`（同 Sheet 多表时加「表N」）。

    物理表名仍是 `t_<doc8>_<idx>`（SQL 安全、稳定、全局唯一）；展示名只用于
    UI / 编译 Schema 的 display_name，不参与 SQL 标识符。
    """
    source = spec.get("source") if isinstance(spec.get("source"), dict) else {}
    file_name = str(source.get("file_name") or "").strip()
    sheet = str(source.get("sheet") or "").strip()
    try:
        table_index = int(source.get("table_index") or 0)
    except (TypeError, ValueError):
        table_index = 0
    parts = [part for part in (file_name, sheet) if part]
    label = " / ".join(parts)
    if label and table_index > 0:
        label = f"{label} · 表{table_index + 1}"
    return label or str((spec.get("table") or {}).get("name") or "")


def _apply_semantic_display_name(entities: list, spec: dict) -> list:
    """给本次发布的编译实体补上可读 display_name / description。"""
    label = semantic_display_name(spec)
    if not label:
        return entities
    table = spec.get("table") if isinstance(spec.get("table"), dict) else {}
    target = f"{table.get('schema')}.{table.get('name')}"
    raw_name = str(table.get("name") or "")
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        object_id = str(entity.get("source_object_id") or "")
        name = str(entity.get("name") or "")
        if (
            object_id == target
            or (raw_name and object_id.endswith(f".{raw_name}"))
            or (raw_name and name.casefold() == raw_name.casefold())
        ):
            entity["display_name"] = label
            if not entity.get("description"):
                entity["description"] = f"来自 {label}"
    return entities


def _apply_display_names(entities: list, labels: dict[str, str]) -> list:
    """按 `schema.table` 给全部文件表格实体补可读 display_name。

    每次重编译都从 active 发布 spec 重放，避免「发布新表后，旧表展示名
    退回 t_...」。
    """
    if not labels:
        return entities
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        object_id = str(entity.get("source_object_id") or "")
        label = labels.get(object_id)
        if not label and object_id:
            short = object_id.rsplit(".", 1)[-1]
            label = next(
                (value for key, value in labels.items()
                 if key.rsplit(".", 1)[-1] == short),
                None,
            )
        if not label:
            continue
        entity["display_name"] = label
        if not entity.get("description"):
            entity["description"] = f"来自 {label}"
        elif label not in entity["description"]:
            # 文件名进描述：问题点名源文件（“b2”“b4.xlsx”）时，选表靠这个词面
            # 路由到对应表；只加一次（描述里已有文件名就不重复）。
            entity["description"] = f"{label} / 说明：{entity['description']}"
    return entities


_DATE_VALUE = re.compile(
    r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})"
    r"(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$"
)


def _table_date_coverage(document: TableDocument) -> dict | None:
    """表内全部日期值（`YYYY-MM-DD` 或带时间的 datetime 文本）的 min/max 日期。

    覆盖范围必须进发布 spec（而不是只写在描述里）：选表/问数要拿它做确定性
    校验（问题期间起点早于数据覆盖起点 → 直接拒答），模型也据此知道数据边界。
    只认整列都是日期/datetime 的列，避免把「2026-01-01~2026-11-24」这类范围
    文本或年份列当成日期；datetime 列按**日期部分**计覆盖（时间不参与）。
    """
    dates: list[str] = []
    date_columns: list[str] = []
    for index in range(len(document.headers)):
        values = [
            str(row[index]).strip()
            for row in document.rows
            if index < len(row) and str(row[index] or "").strip()
        ]
        matched: list[str] = []
        for value in values:
            match = _DATE_VALUE.match(value)
            if not match:
                matched = []
                break
            year, month, day = match.groups()
            matched.append(f"{int(year):04d}-{int(month):02d}-{int(day):02d}")
        if matched:
            dates.extend(matched)
            date_columns.append(f"c{index}")
    if not dates:
        return None
    return {
        "from": min(dates),
        "to": max(dates),
        # 日期列名（spec 列名 `cN`）：运行时用它判断 SQL 里哪些谓词是日期谓词，
        # 做「截至某日却用 <=」与「LIKE '%11月%' 对 ISO 列」的确定性校验。
        "columns": date_columns,
    }


def _apply_semantic_coverage(entities: list, spec: dict) -> list:
    """把发布 spec 的日期覆盖写到对应编译实体（`coverage: {from, to}`）。

    与 `_apply_semantic_display_name` 同一套实体匹配口径（source_object_id 全名 /
    以表名结尾 / 实体名等于表名）。
    """
    table = spec.get("table") if isinstance(spec.get("table"), dict) else {}
    coverage = table.get("coverage")
    if not isinstance(coverage, dict) or not coverage.get("from"):
        return entities
    target = f"{table.get('schema')}.{table.get('name')}"
    raw_name = str(table.get("name") or "")
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        object_id = str(entity.get("source_object_id") or "")
        name = str(entity.get("name") or "")
        if (
            object_id == target
            or (raw_name and object_id.endswith(f".{raw_name}"))
            or (raw_name and name.casefold() == raw_name.casefold())
        ):
            entity["coverage"] = {
                "from": str(coverage.get("from") or ""),
                "to": str(coverage.get("to") or ""),
                **({"columns": list(coverage["columns"])}
                   if isinstance(coverage.get("columns"), list) else {}),
            }
    return entities


def _apply_coverage_map(entities: list, coverages: dict[str, dict]) -> list:
    """按 `schema.table -> {from, to}` 给**全部**实体回填日期覆盖。

    每次发布只带当前表那一条 spec；其余表来自 catalog，必须从所有 active
    发布的 spec 汇总后一起回填（与 `_apply_display_names` 同一套做法），
    否则上一次发布注入的 coverage 会被这次重编译冲掉。
    """
    if not coverages:
        return entities
    for entity in entities:
        if not isinstance(entity, dict):
            continue
        object_id = str(entity.get("source_object_id") or "")
        coverage = coverages.get(object_id)
        if not coverage:
            short = object_id.rsplit(".", 1)[-1]
            coverage = next(
                (value for key, value in coverages.items()
                 if key.rsplit(".", 1)[-1] == short),
                None,
            )
        if not isinstance(coverage, dict) or not coverage.get("from"):
            continue
        entity["coverage"] = {
            "from": str(coverage.get("from") or ""),
            "to": str(coverage.get("to") or ""),
            **({"columns": list(coverage["columns"])}
               if isinstance(coverage.get("columns"), list) else {}),
        }
    return entities


def parse_artifact_key(
    tenant_id: str,
    knowledge_base_id: str,
    document_id: str,
    table_index: int,
    source_hash: str,
) -> str:
    """冻结解析产物的对象键（与文档键同前缀，便于按文档批量清理）。"""
    prefix = os.getenv("COS_KEY_PREFIX", "jonex").strip("/")
    return (
        f"{prefix}/kb/{tenant_id}/{knowledge_base_id}/{document_id}"
        f"/semantic/parse/table_{int(table_index)}_{str(source_hash or '')[:12]}.json"
    )


def table_artifact_key(
    tenant_id: str, knowledge_base_id: str, document_id: str,
) -> str:
    """表格解析缓存的对象键；发布任务第一步用它复用 TableDocument。"""
    prefix = os.getenv("COS_KEY_PREFIX", "jonex").strip("/")
    return (
        f"{prefix}/kb/{tenant_id}/{knowledge_base_id}/{document_id}"
        "/semantic/table_documents.json"
    )


def _cache_storage():
    """缓存读写走按后端缓存的实例，避免每次 get_object_storage 都做同步自检。"""
    return get_object_storage_for(
        os.getenv("OBJECT_STORAGE_BACKEND", "local"),
    )


def table_artifact_local_path(document_id: str) -> str:
    """共享卷上的表格缓存路径（KB 与 atomic-rag 同挂载，优先本地读）。"""
    root = (
        os.getenv("KB_INPUT_DIR")
        or os.getenv("RAG_INPUTS_DIR")
        or "/app/inputs"
    )
    return os.path.join(
        root, "parsed", str(document_id or ""), "table_documents.json",
    )


def serialize_table_documents(documents: list[TableDocument]) -> list[dict]:
    return [asdict(document) for document in documents]


def deserialize_table_documents(raw) -> list[TableDocument]:
    documents: list[TableDocument] = []
    for item in raw or []:
        if not isinstance(item, dict):
            continue
        documents.append(TableDocument(
            source=str(item.get("source") or "xlsx"),
            sheet_name=str(item.get("sheet_name") or ""),
            table_index=int(item.get("table_index") or 0),
            headers=[str(v) for v in item.get("headers") or []],
            rows=[[str(v) for v in row] for row in item.get("rows") or []],
            header_levels=int(item.get("header_levels") or 1),
            merged_cells=list(item.get("merged_cells") or []),
            origin=dict(item.get("origin") or {}),
            units=list(item.get("units") or []),
            fidelity=str(item.get("fidelity") or "degraded"),
            reasons=list(item.get("reasons") or []),
            stats=dict(item.get("stats") or {}),
        ))
    return documents


def build_parse_artifact(document: TableDocument, spec: dict) -> dict:
    """TableDocument + spec 的确定性快照（raw 层重放载体）。

    只存渲染后的字符串行与结构元数据，不建单元格事实表；同一输入重复生成
    字节级一致（`sort_keys=True` 序列化），便于按哈希校验重放结果。
    """
    return {
        "artifact_version": PARSE_ARTIFACT_VERSION,
        "spec": spec,
        "document": {
            "headers": list(document.headers),
            "rows": [list(row) for row in document.rows],
            "header_levels": int(document.header_levels or 0),
            "merged_cells": list(document.merged_cells or []),
            "units": list(document.units or []),
            "stats": dict(document.stats or {}),
            "fidelity": document.fidelity,
            "reasons": list(document.reasons or []),
        },
    }


def _source_hash(data: bytes, fallback: str = "") -> str:
    return hashlib.md5(data).hexdigest() if data else (fallback or "")


async def refresh_semantic_schema(
    tenant_id: str, knowledge_base_id: str,
) -> bool:
    """发布/回滚/删除后重建该 KB 语义源的 catalog 与编译 Schema。

    物理表切换与 compiled schema 不在同一个数据库会话里，无法真正做到
    同事务；这里在切换提交后立即重建，失败只记录日志、不把已完成的
    物理切换回滚。调用方把返回值作为 `catalog_ready` 暴露给前端。
    """
    semantic_id = ""
    try:
        async with get_db_session() as session:
            sources = await KnowledgeDataSourceRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
        semantic_id = next(
            (str(source.id) for source in sources
             if (getattr(source, "config_json", None) or {}).get("semantic_store")),
            "",
        )
        if not semantic_id:
            return False
        from .data_source_service import DataSourceService
        from .ontology_compiler import OntologyCompiler

        await DataSourceService().generate_schema(
            tenant_id, semantic_id, OntologyCompiler(),
        )
        return True
    except Exception as exc:  # noqa: BLE001 — catalog 是增益项，不回滚物理表
        logger.warning(
            "semantic catalog/schema refresh failed (kb=%s ds=%s): %s",
            knowledge_base_id, semantic_id, exc,
        )
        return False


def table_signature(headers: list[str]) -> str:
    return hashlib.md5("|".join(headers).encode("utf-8")).hexdigest()[:8]


def _semantic_catalog_table(spec: dict) -> dict:
    """把 semantic spec 还原成 schema 生成器需要的单表 catalog 项。"""
    columns = [{
        "name": "_row_no",
        "type": "bigint",
        "nullable": False,
        "is_pk": True,
        "comment": "行号",
    }]
    for column in spec.get("columns") or []:
        dtype = "double precision" if column.get("type") == "numeric" else "text"
        comment = str(column.get("source_name") or column.get("name") or "")
        if column.get("unit"):
            comment = f"{comment} | unit={column['unit']}"
        columns.append({
            "name": str(column["name"]),
            "type": dtype,
            "nullable": bool(column.get("nullable", True)),
            "is_pk": False,
            "comment": comment,
        })
    table = spec.get("table") or {}
    return {
        "name": str(table.get("name") or ""),
        "schema": str(table.get("schema") or "public"),
        "comment": str(table.get("description") or ""),
        "columns": columns,
        "primary_key": ["_row_no"],
        "foreign_keys": [],
    }


def _column_values(document: TableDocument, index: int) -> list[str]:
    return [
        str(row[index]) for row in document.rows
        if index < len(row) and str(row[index]).strip()
    ]


def _looks_numeric(value: str) -> bool:
    return parse_decimal(value) is not None


def column_type(document: TableDocument, index: int) -> str:
    values = _column_values(document, index)
    if values and sum(1 for value in values if _looks_numeric(value)) >= max(
        2, len(values) // 2
    ):
        return "numeric"
    return "text"


def _header_unit(header: str) -> str:
    """只认列头里**明确标注**的单位（括号 / 冒号 / 百分号）。

    不能直接用 `extract_units`：它会把「餐次」里的「次」当成单位。
    """
    text = str(header or "").strip()
    if not text:
        return ""
    match = re.search(r"[（(]\s*([^（）()]{1,8})\s*[）)]", text)
    if match:
        return match.group(1).strip()
    match = re.search(r"(?:单位|金额|单价)\s*[:：]\s*([^\s，,;；]+)", text)
    if match:
        return match.group(1).strip()
    for symbol in ("%", "‰"):
        if symbol in text:
            return symbol
    return ""


def column_unit(
    header: str, document: TableDocument, index: int,
) -> str:
    """只认**列级**来源（列头明确标注 / 数值列样本值）。

    表级唯一单位（标题「单位：万元」）不在这里套用：一张表可能同时有金额列
    和百分比列，把表级单位套到每个数值列会把利润率标成「万元」。表级 fallback
    只在 ``build_semantic_spec`` 里、且**所有数值列都没有列级单位**时统一使用。
    文本列不推样本单位：菜品名里的「米」会被当成单位。
    """
    header_unit = _header_unit(header)
    if header_unit:
        return header_unit
    if column_type(document, index) != "numeric":
        return ""
    sample_units = extract_units(_column_values(document, index)[:50])
    if sample_units:
        return sample_units[0]
    return ""


def build_semantic_spec(
    document: TableDocument,
    *,
    tenant_id: str,
    knowledge_base_id: str,
    document_id: str,
    file_name: str,
    source_hash: str,
    column_overrides: Optional[dict[int, dict]] = None,
    suppressed_unit_indexes: Optional[set[int]] = None,
    transformations: Optional[dict] = None,
    description: str = "",
    max_rows: Optional[int] = None,
) -> dict:
    """纯函数：TableDocument → 发布 spec（含质量告警/阻断项）。

    `column_overrides` 来自转换预览（显示名 / 单位 / 类型 / 角色）；
    `suppressed_unit_indexes` 是「表头单位不可直接采用」的列（同比、占比
    等比例列），必须由人工在预览里确认单位，否则按缺单位阻断。
    """
    schema = semantic_schema_name(tenant_id, knowledge_base_id)
    sheet_index = document_sheet_index(document)
    table_name = semantic_table_name(
        document_id, document.table_index, sheet_index,
    )
    overrides = column_overrides or {}
    suppressed = suppressed_unit_indexes or set()
    unit_defaults: dict[int, str] = {}
    if transformations:
        for item in transformations.get("columns") or []:
            if not isinstance(item, dict):
                continue
            try:
                unit_defaults[int(item.get("index"))] = str(
                    item.get("suggested_unit") or "")
            except (TypeError, ValueError):
                continue
    columns: list[dict] = []
    warnings: list[dict] = []
    blocking: list[dict] = []
    seen_headers: set[str] = set()
    for index, header in enumerate(document.headers):
        override = overrides.get(index) or {}
        role = str(override.get("role") or "").strip()
        if role == "ignore":
            continue
        name = f"c{index}"
        source_name = str(override.get("name") or header or "")
        dtype = str(override.get("type") or column_type(document, index))
        if "unit" in override:
            unit = str(override.get("unit") or "")
        elif index in suppressed:
            # 同比/占比列的「万元」只是指标组的单位，不是变化量的单位；
            # 未确认前不猜，交给预览里的单位确认。
            unit = ""
        elif (
            unit_defaults.get(index)
            and column_type(document, index) == "numeric"
        ):
            # 转换后列名里可能同时含「人均」「万元」等词，裸提取会把「人」
            # 当单位；转换元数据里的建议值已按括号单位优先计算。
            # 只对数值列采纳：文本列（餐次/菜品）的「次/米」不是单位。
            unit = unit_defaults[index]
        else:
            unit = column_unit(str(header or ""), document, index)
        values = _column_values(document, index)
        if source_name in seen_headers:
            warnings.append({"code": "duplicate_header", "column": source_name})
        seen_headers.add(source_name)
        if not values:
            warnings.append({"code": "empty_column", "column": source_name})
        columns.append({
            "name": name,
            "source_index": index,
            "source_name": source_name,
            "type": dtype,
            "unit": unit,
            "role": role or ("metric" if dtype == "numeric" else "dimension"),
            "nullable": any(
                index >= len(row) or not str(row[index]).strip()
                for row in document.rows
            ),
        })

    # 表级唯一单位只在**所有数值列都没有列级单位**时统一套用；部分列有单位
    # 说明表内存在不同量纲，不能把表级单位套到无单位列（典型：金额 + 利润率）。
    numeric_positions = [
        position for position, column in enumerate(columns)
        if column["type"] == "numeric"
    ]
    has_explicit_unit = any(columns[position]["unit"] for position in numeric_positions)
    table_unit = (
        (document.units or [""])[0]
        if len(document.units or []) == 1 and not has_explicit_unit
        else ""
    )
    if table_unit:
        for position in numeric_positions:
            if not columns[position]["unit"]:
                columns[position]["unit"] = table_unit
    for position in numeric_positions:
        if not columns[position]["unit"]:
            # 单位缺失只告警、不阻断（2026-12-01 产品口径）：发布继续，
            # 结果列的单位留空；预览/转换编辑器仍会提示补全。
            warnings.append({
                "code": "unit_missing",
                "column": columns[position]["source_name"],
                "message": "数值列缺少单位，建议在转换预览中补充",
            })

    row_count = len(document.rows)
    row_limit = int(max_rows or MAX_PUBLISH_ROWS)
    if row_count == 0:
        blocking.append({"code": "no_rows", "message": "表格没有数据行"})
    if row_count > row_limit:
        blocking.append({
            "code": "row_limit",
            "message": f"行数 {row_count} 超过发布上限 {row_limit}",
        })
    if len(columns) == 0:
        blocking.append({"code": "no_columns", "message": "表格没有列"})
    if len(columns) > MAX_PUBLISH_COLUMNS:
        blocking.append({
            "code": "column_limit",
            "message": f"列数 {len(columns)} 超过发布上限 {MAX_PUBLISH_COLUMNS}",
        })
    cell_count = row_count * len(columns)
    if cell_count > MAX_PUBLISH_CELLS:
        blocking.append({
            "code": "cell_limit",
            "message": f"单元格数 {cell_count} 超过发布上限 {MAX_PUBLISH_CELLS}",
        })
    date_coverage = _table_date_coverage(document)
    spec = {
        "spec_version": SPEC_VERSION,
        "asset_type": ASSET_TYPE,
        "asset_id": document_asset_id(document_id, document),
        "source": {
            "doc_id": document_id,
            "file_name": file_name,
            "sheet": document.sheet_name,
            "sheet_index": sheet_index,
            "table_index": document.table_index,
            "origin": dict(document.origin or {}),
            "source_hash": source_hash,
            "table_sig": table_signature(document.headers),
            "fidelity": document.fidelity,
        },
        "table": {
            "schema": schema,
            "name": table_name,
            "row_count": row_count,
            "column_count": len(columns),
            # 数据摘要进 spec：解析口径变化（如日期规范化）改了行值但列结构
            # 不变时，spec_hash 也必须变化，否则发布会误判 reused、继续用旧表。
            "data_signature": hashlib.sha256(
                "\x1f".join(
                    "\x1e".join(str(value) for value in row)
                    for row in document.rows
                ).encode("utf-8"),
            ).hexdigest()[:16],
            **({"coverage": date_coverage} if date_coverage else {}),
            **({"description": description} if description else {}),
        },
        "columns": columns,
        "primary_key": ["_row_no"],
        "quality": {"warnings": warnings, "blocking_errors": blocking},
    }
    if transformations:
        spec["transformations"] = transformations
    return spec


def build_spec_hash(spec: dict, source_hash: str) -> str:
    payload = json.dumps(spec, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256((payload + source_hash).encode("utf-8")).hexdigest()[:32]


def _quote_ident(name: str) -> str:
    if not _IDENT_RE.match(name or ""):
        raise InvalidParameterError(message=f"非法标识符: {name}")
    return f'"{name}"'


def _column_ddl(columns: list[dict]) -> str:
    parts = ['"_row_no" bigint PRIMARY KEY']
    for column in columns:
        sql_type = "numeric" if column["type"] == "numeric" else "text"
        parts.append(f'{_quote_ident(column["name"])} {sql_type}')
    return ", ".join(parts)


def _row_params(document: TableDocument, spec: dict, row_no: int, row: list[str]) -> dict:
    params: dict[str, Any] = {"v0": row_no}
    for position, column in enumerate(spec["columns"]):
        source_index = int(column.get("source_index", position))
        raw = row[source_index] if source_index < len(row) else None
        if column["type"] == "numeric":
            params[f"v{position + 1}"] = parse_decimal(raw)
        else:
            params[f"v{position + 1}"] = None if raw is None else str(raw)
    return params


def _preview(document: TableDocument, spec: dict) -> dict:
    return {
        "columns": spec["columns"],
        "sample_rows": [list(row) for row in document.rows[:5]],
        "row_count": len(document.rows),
        "warnings": spec["quality"]["warnings"],
        "blocking_errors": spec["quality"]["blocking_errors"],
    }


class StructuredDataAssetService:
    # ── 来源读取 ──
    async def _load_non_native_tables(
        self,
        *,
        document_id: str,
        file_name: str,
        storage_backend: str,
        storage_key: str,
        content_hash: str,
    ) -> tuple[list[TableDocument], str, bytes]:
        """PDF/Word/PPT/Markdown：优先读解析产物 content.md 里的 HTML 表格。"""
        raw = b""
        artifact = Path(
            os.getenv("KB_INPUT_DIR") or os.getenv("RAG_INPUTS_DIR") or "/app/inputs"
        ) / "parsed" / document_id / "content.md"
        try:
            raw = await asyncio.to_thread(artifact.read_bytes)
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "非原生表格读取解析产物失败: doc=%s err=%s", document_id, exc,
            )
        if not raw and Path(file_name).suffix.lower() in (".md", ".markdown"):
            try:
                raw = await get_object_storage_for(storage_backend).get_bytes(
                    storage_key,
                )
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "Markdown 原文件读取失败: doc=%s err=%s", document_id, exc,
                )
        text = raw.decode("utf-8", errors="ignore") if raw else ""
        documents = read_html_table_documents(text, file_name)
        return documents, _source_hash(raw, content_hash), raw

    async def _load_document(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        *,
        execution_id: str = "",
    ) -> dict:
        """读取文档的原始字节并解析出全部表格（不按表号筛选）。"""
        tenant_id = require_tenant(tenant_id)
        if execution_id:
            _raise_if_long_step_cancelled(execution_id)
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_by_id(
                knowledge_base_id, tenant_id,
            )
            if kb is None:
                raise ResourceNotFoundError(
                    message=f"知识库不存在: {knowledge_base_id}",
                )
            if not bool(getattr(kb, "structured_enabled", False)):
                raise InvalidParameterError(
                    message="该知识库未启用结构化数据支持，不能发布数据资产",
                )
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
            if doc is None or str(getattr(doc, "knowledge_base_id", "")) != str(
                knowledge_base_id
            ):
                raise ResourceNotFoundError(message="文档不存在或不属于该知识库")
            storage_backend = getattr(doc, "storage_backend", "local") or "local"
            storage_key = getattr(doc, "storage_key", "") or ""
            file_name = getattr(doc, "file_name", "") or ""
            file_size = int(getattr(doc, "file_size", 0) or 0)
            content_hash = getattr(doc, "content_hash", "") or ""
            space_id = getattr(kb, "space_id", "") or ""

        if file_size > MAX_SOURCE_BYTES:
            raise InvalidParameterError(
                message=f"源文件超过发布上限 {MAX_SOURCE_BYTES} 字节",
            )
        cache_key = table_artifact_key(
            tenant_id, knowledge_base_id, document_id,
        )
        local_cache = table_artifact_local_path(document_id)
        # 先读共享卷缓存：大数据表优先走本地文件，避免每次发布都访问 COS。
        try:
            local_raw = await asyncio.to_thread(Path(local_cache).read_bytes)
            cached = json.loads(local_raw) if local_raw else None
            if (
                isinstance(cached, dict)
                and int(cached.get("artifact_version") or 0)
                == TABLE_ARTIFACT_VERSION
                and (not content_hash or cached.get("content_hash") == content_hash)
            ):
                cached_documents = deserialize_table_documents(
                    cached.get("documents") or [],
                )
                if cached_documents:
                    return {
                        "tenant_id": tenant_id,
                        "space_id": space_id,
                        "knowledge_base_id": knowledge_base_id,
                        "document_id": document_id,
                        "file_name": file_name,
                        "file_size": file_size,
                        "data": b"",
                        "documents": cached_documents,
                        "source_hash": str(cached.get("source_hash") or ""),
                        "cache_hit": True,
                    }
        except FileNotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "共享卷表格缓存读取失败，回退 COS/原文件: doc=%s err=%s",
                document_id, exc,
            )
        # 再读对象存储缓存：结构化 KB 的发布任务第一步会落这份 JSON，
        # 后续 preview / profile / curate / publish 都不再读原文件。
        try:
            cached_raw = await _cache_storage().get_bytes(cache_key)
            cached = json.loads(cached_raw) if cached_raw else None
            if (
                isinstance(cached, dict)
                and int(cached.get("artifact_version") or 0)
                == TABLE_ARTIFACT_VERSION
                and (not content_hash or cached.get("content_hash") == content_hash)
            ):
                cached_documents = deserialize_table_documents(
                    cached.get("documents") or [],
                )
                if cached_documents:
                    sheet_count = len({
                        str(item.sheet_name or "") for item in cached_documents
                    })
                    if sheet_count > MAX_SOURCE_SHEETS:
                        raise InvalidParameterError(
                            message=(
                                f"文件 Sheet 数 {sheet_count} 超过发布上限 "
                                f"{MAX_SOURCE_SHEETS}"
                            ),
                        )
                    if len(cached_documents) > MAX_SOURCE_TABLES:
                        raise InvalidParameterError(
                            message=(
                                f"文件表格数 {len(cached_documents)} 超过发布上限 "
                                f"{MAX_SOURCE_TABLES}"
                            ),
                        )
                    try:
                        await asyncio.to_thread(
                            Path(local_cache).parent.mkdir,
                            parents=True, exist_ok=True,
                        )
                        await asyncio.to_thread(
                            Path(local_cache).write_bytes, cached_raw,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.info(
                            "共享卷表格缓存回写失败: doc=%s err=%s",
                            document_id, exc,
                        )
                    return {
                        "tenant_id": tenant_id,
                        "space_id": space_id,
                        "knowledge_base_id": knowledge_base_id,
                        "document_id": document_id,
                        "file_name": file_name,
                        "file_size": file_size,
                        "data": b"",
                        "documents": cached_documents,
                        "source_hash": str(cached.get("source_hash") or ""),
                        "cache_hit": True,
                    }
        except Exception as exc:  # noqa: BLE001 — 缓存读取失败回退原文件
            logger.info(
                "表格解析缓存读取失败，回退原文件: doc=%s err=%s",
                document_id, exc,
            )

        suffix = Path(file_name).suffix.lower()
        if suffix in (".pdf", ".docx", ".doc", ".pptx", ".md", ".markdown"):
            documents, source_hash, data = await self._load_non_native_tables(
                document_id=document_id,
                file_name=file_name,
                storage_backend=storage_backend,
                storage_key=storage_key,
                content_hash=content_hash,
            )
        else:
            data = await get_object_storage_for(storage_backend).get_bytes(
                storage_key,
            )
            # xlsx/.xls 语义发布用增强读取（补空表头 / 填充合并单元格 / 展平分组；
            # .xls 先经 xlrd 转成工作簿再复用同一套逻辑）；CSV 与其它格式保持既有逻辑。
            if suffix == ".xlsx":
                documents = read_semantic_xlsx_documents(data, file_name)
            elif suffix == ".xls":
                documents = read_semantic_xls_documents(data, file_name)
            else:
                documents = read_table_documents_from_bytes(data, file_name)
            source_hash = _source_hash(data, content_hash)
        # 落缓存供后续 profile/curate/publish 复用；写失败不阻断发布。
        payload_bytes = json.dumps(
            {
                "artifact_version": TABLE_ARTIFACT_VERSION,
                "document_id": document_id,
                "content_hash": content_hash,
                "source_hash": source_hash,
                "documents": serialize_table_documents(documents),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode("utf-8")
        try:
            await asyncio.to_thread(
                Path(local_cache).parent.mkdir, parents=True, exist_ok=True,
            )
            await asyncio.to_thread(Path(local_cache).write_bytes, payload_bytes)
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "共享卷表格缓存写入失败: doc=%s err=%s", document_id, exc,
            )
        try:
            await _cache_storage().put_bytes(
                cache_key, payload_bytes,
                content_type="application/json",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "表格解析缓存写入失败（不影响发布）: doc=%s err=%s",
                document_id, exc,
            )
        sheet_count = len({
            str(item.sheet_name or "") for item in documents
        })
        if sheet_count > MAX_SOURCE_SHEETS:
            raise InvalidParameterError(
                message=(
                    f"文件 Sheet 数 {sheet_count} 超过发布上限 "
                    f"{MAX_SOURCE_SHEETS}"
                ),
            )
        if len(documents) > MAX_SOURCE_TABLES:
            raise InvalidParameterError(
                message=(
                    f"文件表格数 {len(documents)} 超过发布上限 "
                    f"{MAX_SOURCE_TABLES}"
                ),
            )
        return {
            "tenant_id": tenant_id,
            "space_id": space_id,
            "knowledge_base_id": knowledge_base_id,
            "document_id": document_id,
            "file_name": file_name,
            "file_size": file_size,
            "data": data,
            "documents": documents,
            "source_hash": source_hash,
            "cache_hit": False,
        }

    async def ensure_table_documents(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        *,
        execution_id: str = "",
    ) -> dict:
        """表格解析步骤：命中缓存直接返回，未命中解析并落缓存。"""
        return await self._load_document(
            tenant_id, knowledge_base_id, document_id,
            execution_id=execution_id,
        )

    async def profile_documents(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        *,
        table_index: Optional[int] = None,
        execution_id: str = "",
    ) -> dict:
        """表格画像步骤：只读分类，不建表、不写发布记录。"""
        source = await self.ensure_table_documents(
            tenant_id, knowledge_base_id, document_id,
            execution_id=execution_id,
        )
        documents = [
            item for item in source["documents"]
            if table_index is None or item.table_index == int(table_index)
        ]
        profiles: list[dict] = []
        for document in documents:
            reasons = list(document.reasons or [])
            rows = len(document.rows)
            columns = len(document.headers)
            within_async = (
                rows <= MAX_ASYNC_PUBLISH_ROWS
                and columns <= MAX_PUBLISH_COLUMNS
                and rows * columns <= MAX_PUBLISH_CELLS
            )
            large = (
                rows > MAX_PUBLISH_ROWS
                or rows * columns > MAX_PUBLISH_CELLS
            )
            convertible_reasons = (
                CONVERTIBLE_REASONS
                if large and within_async else AUTO_PUBLISH_CONVERTIBLE
            )
            convertible = (
                document.fidelity != "unsafe"
                and bool(reasons)
                and set(reasons).issubset(convertible_reasons)
            )
            profiles.append({
                "table_index": document.table_index,
                "sheet": document.sheet_name,
                "fidelity": document.fidelity,
                "reasons": reasons,
                "row_count": len(document.rows),
                "column_count": len(document.headers),
                "title_region": not document.rows or "no_data_rows" in reasons,
                "convertible": convertible,
            })
        pending = [
            item for item in profiles
            if not item["title_region"]
            and item["fidelity"] != FIDELITY_VERIFIED
            and not item["convertible"]
        ]
        return {
            "cache_hit": bool(source.get("cache_hit")),
            "table_count": len(profiles),
            "pending_count": len(pending),
            "convertible_count": sum(1 for item in profiles if item["convertible"]),
            "profiles": profiles,
        }

    async def curate_documents(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        *,
        table_index: Optional[int] = None,
        transform: Optional[dict] = None,
        execution_id: str = "",
    ) -> dict:
        """表格转换步骤：只生成并校验 spec，不改 active。"""
        source = await self.ensure_table_documents(
            tenant_id, knowledge_base_id, document_id,
            execution_id=execution_id,
        )
        documents = [
            item for item in source["documents"]
            if table_index is None or item.table_index == int(table_index)
        ]
        table_count = 0
        blocked_count = 0
        spec_hashes: list[str] = []
        for document in documents:
            if not document.rows or "no_data_rows" in (document.reasons or []):
                continue
            table_count += 1
            large = len(document.rows) > MAX_PUBLISH_ROWS
            try:
                prepared, meta, overrides, suppressed = prepare_publish_document(
                    document, transform,
                    **({
                        "max_rows": MAX_ASYNC_PUBLISH_ROWS,
                        "max_cols": MAX_PUBLISH_COLUMNS,
                        "max_cells": MAX_PUBLISH_CELLS,
                    } if large else {}),
                )
            except PublishTableError:
                blocked_count += 1
                continue
            spec = build_semantic_spec(
                prepared,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                file_name=source["file_name"],
                source_hash=source["source_hash"],
                column_overrides=overrides,
                suppressed_unit_indexes=suppressed,
                transformations=meta,
                description=str(meta.get("description") or ""),
                max_rows=MAX_ASYNC_PUBLISH_ROWS if large else None,
            )
            if spec["quality"]["blocking_errors"]:
                blocked_count += 1
                continue
            spec_hashes.append(build_spec_hash(spec, source["source_hash"]))
        return {
            "cache_hit": bool(source.get("cache_hit")),
            "table_count": table_count,
            "blocked_count": blocked_count,
            "spec_hash": spec_hashes[0] if len(spec_hashes) == 1 else "",
        }

    async def _load_source(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        *,
        sheet_index: int = 0,
        execution_id: str = "",
    ) -> dict:
        source = await self._load_document(
            tenant_id, knowledge_base_id, document_id,
            execution_id=execution_id,
        )
        document = next(
            (item for item in source["documents"]
             if item.table_index == int(table_index)
             and document_sheet_index(item) == int(sheet_index)),
            None,
        )
        if document is None:
            raise ResourceNotFoundError(
                message=f"表格索引不存在: {table_index}",
            )
        source["document"] = document
        return source

    async def list_table_regions(
        self, tenant_id: str, knowledge_base_id: str, document_id: str,
    ) -> dict:
        """某文件的 sheet / 表区域清单（发布抽屉的级联下拉数据）。"""
        tenant_id = require_tenant(tenant_id)
        source = await self._load_document(
            tenant_id, knowledge_base_id, document_id,
        )
        sheets: dict[int, dict] = {}
        for document in source.get("documents") or []:
            sheet_index = document_sheet_index(document)
            sheet = sheets.setdefault(sheet_index, {
                "sheet_index": sheet_index,
                "sheet_name": document.sheet_name,
                "tables": [],
            })
            sheet["tables"].append({
                "table_index": document.table_index,
                "row_count": len(document.rows),
                "column_count": len(document.headers),
                "fidelity": document.fidelity,
                "reasons": list(document.reasons or []),
            })
        return {
            "document_id": document_id,
            "file_name": source.get("file_name") or "",
            "sheets": [sheets[key] for key in sorted(sheets)],
        }

    # ── 预览 ──
    async def preview(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        *,
        sheet_index: int = 0,
        transform: Optional[dict] = None,
    ) -> dict:
        source = await self._load_source(
            tenant_id, knowledge_base_id, document_id, table_index,
            sheet_index=sheet_index,
        )
        try:
            document, transform_meta, column_overrides, suppressed = (
                prepare_publish_document(
                    source["document"], transform,
                    max_rows=MAX_ASYNC_PUBLISH_ROWS,
                    max_cols=MAX_PUBLISH_COLUMNS,
                    max_cells=MAX_PUBLISH_CELLS,
                )
            )
        except PublishTableError as exc:
            raise InvalidParameterError(
                message=exc.message,
                details={
                    "reason_code": exc.code,
                    "fidelity": source["document"].fidelity,
                    "reasons": exc.reasons
                    or list(source["document"].reasons or []),
                },
            ) from exc
        logger.info(
            "structured asset preview: doc=%s table=%s transpose=%s applied=%s",
            document_id, table_index,
            bool((transform or {}).get("transpose")),
            (transform_meta or {}).get("applied"),
        )
        spec = build_semantic_spec(
            document,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            file_name=source["file_name"],
            source_hash=source["source_hash"],
            column_overrides=column_overrides,
            suppressed_unit_indexes=suppressed,
            transformations=transform_meta,
            description=str(transform_meta.get("description") or ""),
            max_rows=MAX_ASYNC_PUBLISH_ROWS,
        )
        spec_hash = build_spec_hash(spec, source["source_hash"])
        # 横向布局识别建议：指标在行、实体在列。实体名行要在 `skip_rows` 跳过后
        # 仍作为显式 `column_names` 传入（行索引会随 header_rows 偏移，不能直接
        # 把 document.rows 的行号当 `column_names_row` 用）。
        transpose_suggestion = suggest_transpose(source["document"])
        if transpose_suggestion.get("suggested"):
            try:
                header_rows = int((transform or {}).get("header_rows") or 1)
            except (TypeError, ValueError):
                header_rows = 1
            names_row = transpose_suggestion.pop("column_names_row", None)
            if names_row is not None:
                adjusted = max(0, names_row - max(0, header_rows - 1))
                transpose_suggestion["skip_rows"] = adjusted + 1
        return {
            "ok": True,
            "asset_type": ASSET_TYPE,
            "asset_id": spec["asset_id"],
            "spec": spec,
            "spec_hash": spec_hash,
            "preview": _preview(document, spec),
            "source": spec["source"],
            # 只要有转换元数据就展示编辑器：即使只缺单位（applied 为空），
            # 管理员也需要在预览里逐列确认/修改。
            "transform_required": bool(transform_meta),
            "transform_meta": transform_meta,
            "transform_columns": transform_meta.get("columns") or [],
            # 横向布局识别建议：由人在预览里确认后随 publish 的 transform 提交。
            "transpose_suggestion": transpose_suggestion,
        }

    # ── 发布回归 ──
    async def _run_publish_regression(
        self,
        session,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: str,
        mapping: dict[str, str],
    ) -> dict:
        """在 shadow 表上执行该 semantic 数据源登记的 active verified query。

        回归查询在 savepoint 内执行：单条失败（含超时）只回滚该条，不污染
        后续发布事务；结论交给调用方决定是否阻断切换。
        """
        from ..repository.nl2sql_verified_query_repository import (
            Nl2SqlVerifiedQueryRepository,
        )
        from .nl2sql.publish_regression import run_verified_regression

        rows = await Nl2SqlVerifiedQueryRepository(session).list_active(
            tenant_id, knowledge_base_id, data_source_id,
        )
        queries = [row.to_dict() for row in rows]
        if not queries:
            return {"checked": 0, "passed": 0, "failed": [], "skipped": []}

        async def execute(sql: str):
            async with session.begin_nested():
                result = await session.execute(text(sql))
                return list(result.keys()), [list(row) for row in result.fetchall()]

        return await run_verified_regression(
            queries, execute, mapping=mapping, engine="postgres",
        )

    async def _prepare_compiled_schema(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: str,
        spec: dict,
        spec_hash: str,
    ) -> tuple[list, list, dict]:
        """基于当前 catalog + 本次 spec 预生成 staged 编译 Schema。

        catalog 读的是**旧 active**（shadow 尚未提交），这里把目标表替换成
        本次 spec 描述的新表，再交给 schema 生成器。生成结果只写 staged
        字段；active 要等发布事务里 `activate_staged_compiled_schema` 才切换。
        """
        from . import schema_gen_backend
        from .data_source_service import DataSourceService
        from .ontology_compiler import OntologyCompiler

        catalog = await DataSourceService().read_catalog(
            tenant_id, data_source_id,
        )
        target = str(spec["table"]["name"])
        tables = [
            table for table in catalog.get("tables") or []
            if str(table.get("name") or "") != target
        ]
        tables.append(_semantic_catalog_table(spec))
        catalog = {**catalog, "tables": tables}
        domain_id = str(catalog.get("database") or spec["table"]["schema"])

        backend = schema_gen_backend.resolve_backend()
        if backend == "remote":
            result = await schema_gen_backend.generate_remote(
                schema_gen_backend.require_remote_base(),
                catalog, domain_id, "semantic",
            )
        else:
            result = await schema_gen_backend.generate_local(
                catalog, domain_id, "semantic",
            )
        if not result.get("ok"):
            raise PublishValidationError(
                "compiling",
                f"编译 Schema 预生成失败：{str(result.get('error'))[:300]}",
            )
        compiler = OntologyCompiler()
        entities, relations, prompt_schema = compiler.prepare_generated_schema(
            result.get("entity_types") or [],
            result.get("relation_types") or [],
        )
        # 物理表名是 t_<doc8>_<idx>，给编译实体补可读 display_name，
        # 多源视图 / 概念候选 / 数据资产列表展示文件名与 Sheet。
        entities = _apply_semantic_display_name(entities, spec)
        entities = _apply_display_names(
            entities,
            await self._file_table_display_names(
                tenant_id, knowledge_base_id,
            ),
        )
        # 日期覆盖写进实体：运行时取它做「问题期间 vs 数据覆盖」校验，
        # 也随 SQL payload 的 `table_coverage` 让模型看到数据边界。
        entities = _apply_semantic_coverage(entities, spec)
        entities = _apply_coverage_map(
            entities,
            await self._file_table_coverage(tenant_id, knowledge_base_id),
        )
        prompt_schema = compiler._build_prompt_schema(entities, relations)
        async with get_db_session() as session:
            await OntologySchemaRepository(session).stage_compiled_schema(
                tenant_id, knowledge_base_id, data_source_id,
                spec_hash=spec_hash,
                entity_types=entities,
                relation_types=relations,
            )
        return entities, relations, prompt_schema

    async def _file_table_display_names(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict[str, str]:
        """`schema.table -> 文件名/Sheet`（只读 active 发布 spec）。"""
        labels: dict[str, str] = {}
        async with get_db_session() as session:
            rows = await KbSemanticPublicationRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            version_repo = KbDataTransformationVersionRepository(session)
            for row in rows:
                if str(getattr(row, "source_kind", "") or "file_table") != "file_table":
                    continue
                versions = await version_repo.list_by_asset(
                    tenant_id, knowledge_base_id, str(row.asset_id),
                )
                if not versions:
                    continue
                label = semantic_display_name(dict(versions[0].spec_json or {}))
                if label:
                    labels[f"{row.semantic_schema}.{row.table_name}"] = label
        return labels

    async def _file_table_coverage(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict[str, dict]:
        """`schema.table -> {from, to}`（只读 active 发布 spec 的 table.coverage）。

        与 `_file_table_display_names` 同一读法：每次发布只带当前表的 spec，
        重编译后其余表的 coverage 要靠这里从全部 active 发布里汇总回填。
        """
        coverages: dict[str, dict] = {}
        async with get_db_session() as session:
            rows = await KbSemanticPublicationRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            version_repo = KbDataTransformationVersionRepository(session)
            for row in rows:
                if str(getattr(row, "source_kind", "") or "file_table") != "file_table":
                    continue
                versions = await version_repo.list_by_asset(
                    tenant_id, knowledge_base_id, str(row.asset_id),
                )
                if not versions:
                    continue
                spec = dict(versions[0].spec_json or {})
                table = spec.get("table") if isinstance(spec.get("table"), dict) else {}
                coverage = table.get("coverage")
                if not isinstance(coverage, dict) or not coverage.get("from"):
                    continue
                coverages[f"{row.semantic_schema}.{row.table_name}"] = {
                    "from": str(coverage.get("from") or ""),
                    "to": str(coverage.get("to") or ""),
                    **({"columns": list(coverage["columns"])}
                       if isinstance(coverage.get("columns"), list) else {}),
                }
        return coverages

    async def _submit_async_publish(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        sheet_index: int = 0,
        source: dict,
        document: TableDocument,
        spec: dict,
        spec_hash: str,
        transform: Optional[dict],
        task_id: str = "",
    ) -> dict:
        """超过同步阈值时提交 Task Center 发布任务，立即返回任务号。"""
        from .task_runner_service import (
            submission_accepted,
            submit_semantic_publish_task,
        )

        space_id = str(source.get("space_id") or "")
        if not space_id:
            return {
                "ok": False,
                "reason_code": "space_missing",
                "reason": "知识库没有可用空间，无法提交发布任务",
            }
        asset_id = str(spec["asset_id"])
        table_sig = str(spec["source"]["table_sig"])
        if not task_id:
            digest = hashlib.sha1(
                f"{tenant_id}:{knowledge_base_id}:{document_id}:"
                f"{sheet_index}:{table_index}:{spec_hash}".encode("utf-8")
            ).hexdigest()[:32]
            task_id = f"sem-{digest}"

        async with get_db_session() as session:
            repo = KbDataIngestionRunRepository(session)
            run = await repo.get_by_key(
                tenant_id, knowledge_base_id, asset_id,
                source["source_hash"], table_sig, table_index,
            )
            run_id = run.id if run is not None else ""
            if run is None:
                run = await repo.create(KbDataIngestionRun(
                    id=uuid4().hex,
                    tenant_id=tenant_id,
                    space_id=space_id,
                    knowledge_base_id=knowledge_base_id,
                    document_id=document_id,
                    asset_type=ASSET_TYPE,
                    asset_id=asset_id,
                    source_hash=source["source_hash"],
                    table_sig=table_sig,
                    table_index=table_index,
                    status="pending_dispatch",
                    stage="queued",
                    profile_json=_preview(document, spec),
                    manifest_json={
                        "file_name": source["file_name"],
                        "sheet": document.sheet_name,
                        "sheet_index": sheet_index,
                        "table_index": table_index,
                        "origin": document.origin,
                    },
                    build_spec_hash=spec_hash,
                    task_center_task_id=task_id,
                ))
                run_id = run.id
            else:
                run.status = "pending_dispatch"
                run.stage = "queued"
                run.error_message = None
                run.profile_json = _preview(document, spec)
                run.build_spec_hash = spec_hash
                run.task_center_task_id = task_id

        submitted = await submit_semantic_publish_task(
            tenant_id=tenant_id,
            space_id=space_id,
            task_id=task_id,
            document_id=document_id,
            knowledge_base_id=knowledge_base_id,
            sheet_index=sheet_index,
            table_index=table_index,
            transform=transform,
            expected_spec_hash=spec_hash,
            task_name=source["file_name"],
        )
        if not submission_accepted(submitted):
            async with get_db_session() as session:
                run = await KbDataIngestionRunRepository(session).get_by_id(
                    run_id, tenant_id,
                )
                if run is not None:
                    run.status = "failed"
                    run.stage = "task_submit"
                    run.error_message = str(submitted.disposition)
            return {
                "ok": False,
                "reason_code": "task_submit_failed",
                "reason": "发布任务提交失败，请稍后重试",
                "task_id": task_id,
                "disposition": str(submitted.disposition),
            }
        return {
            "ok": True,
            "async": True,
            "task_id": task_id,
            "status": "pending_dispatch",
            "spec_hash": spec_hash,
            "row_count": len(document.rows),
        }

    # ── 发布 ──
    async def publish(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        *,
        sheet_index: int = 0,
        expected_spec_hash: str = "",
        confirmed: bool = False,
        transform: Optional[dict] = None,
        allow_transform: bool = True,
        allow_async: bool = True,
        allow_large: bool = False,
        execution_id: str = "",
        task_id: str = "",
    ) -> dict:
        """发布入口：先占租户级并发名额，再进入实际发布流程。

        名额用 PostgreSQL 会话级 advisory lock 实现，跨副本也有效；
        锁随 `lock_session` 关闭自动释放。默认并发 1，可用
        `SEMANTIC_PUBLISH_TENANT_CONCURRENCY` 调整。
        """
        tenant_id = require_tenant(tenant_id)
        limit = _env_limit("SEMANTIC_PUBLISH_TENANT_CONCURRENCY", 1)
        async with get_db_session() as lock_session:
            acquired = False
            lock_key = ""
            for slot in range(limit):
                lock_key = f"semantic-publish-tenant:{tenant_id}:{slot}"
                acquired = bool((
                    await lock_session.execute(
                        text("SELECT pg_try_advisory_lock(hashtext(:key))"),
                        {"key": lock_key},
                    )
                ).scalar())
                if acquired:
                    break
            if not acquired:
                return {
                    "ok": False,
                    "reason_code": "publish_busy",
                    "reason": "该租户已有发布任务在执行，请稍后重试",
                    "limit": limit,
                }
            try:
                return await self._publish_impl(
                    tenant_id, knowledge_base_id, document_id, table_index,
                    sheet_index=sheet_index,
                    expected_spec_hash=expected_spec_hash,
                    confirmed=confirmed,
                    transform=transform,
                    allow_transform=allow_transform,
                    allow_async=allow_async,
                    allow_large=allow_large,
                    execution_id=execution_id,
                    task_id=task_id,
                )
            finally:
                # ⚠️ 会话级 advisory lock 不会随 session.close() 释放：
                # SQLAlchemy 把连接放回池里，锁仍挂在物理连接上。必须显式解锁，
                # 否则一次发布就会把这个租户永久卡成 publish_busy。
                try:
                    await lock_session.execute(
                        text("SELECT pg_advisory_unlock(hashtext(:key))"),
                        {"key": lock_key},
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "semantic publish tenant lock release failed: %s", exc,
                    )

    async def _publish_impl(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        *,
        sheet_index: int = 0,
        expected_spec_hash: str = "",
        confirmed: bool = False,
        transform: Optional[dict] = None,
        allow_transform: bool = True,
        allow_async: bool = True,
        allow_large: bool = False,
        execution_id: str = "",
        task_id: str = "",
    ) -> dict:
        if not confirmed:
            raise InvalidParameterError(
                message="发布前必须人工确认转换预览",
            )
        source = await self._load_source(
            tenant_id, knowledge_base_id, document_id, table_index,
            sheet_index=sheet_index,
            execution_id=execution_id,
        )
        large_input = len(source["document"].rows) > MAX_PUBLISH_ROWS
        allow_large_limits = bool(
            allow_large or (allow_async and large_input)
        )
        try:
            document, transform_meta, column_overrides, suppressed = (
                prepare_publish_document(
                    source["document"], transform,
                    allow_transform=allow_transform,
                    **({
                        "max_rows": MAX_ASYNC_PUBLISH_ROWS,
                        "max_cols": MAX_PUBLISH_COLUMNS,
                        "max_cells": MAX_PUBLISH_CELLS,
                    } if allow_large_limits else {}),
                )
            )
        except PublishTableError as exc:
            return {
                "ok": False,
                "reason_code": exc.code,
                "reason": exc.message,
                "details": {
                    "fidelity": source["document"].fidelity,
                    "reasons": exc.reasons
                    or list(source["document"].reasons or []),
                },
            }
        is_large = bool(
            allow_async and len(document.rows) > MAX_PUBLISH_ROWS
        )
        spec = build_semantic_spec(
            document,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            file_name=source["file_name"],
            source_hash=source["source_hash"],
            column_overrides=column_overrides,
            suppressed_unit_indexes=suppressed,
            transformations=transform_meta,
            description=str(transform_meta.get("description") or ""),
            max_rows=(
                MAX_ASYNC_PUBLISH_ROWS
                if (is_large or allow_large) else None
            ),
        )
        spec_hash = build_spec_hash(spec, source["source_hash"])
        if expected_spec_hash and expected_spec_hash != spec_hash:
            return {
                "ok": False,
                "reason_code": "source_changed",
                "reason": "源文件或转换规则已变化，请重新预览后再发布",
                "expected_spec_hash": expected_spec_hash,
                "actual_spec_hash": spec_hash,
            }
        blocking = spec["quality"]["blocking_errors"]
        if blocking:
            return {
                "ok": False,
                "reason_code": "invalid_spec",
                "reason": "转换预览存在阻断项，不能发布",
                "blocking_errors": blocking,
            }
        if is_large:
            return await self._submit_async_publish(
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                table_index=table_index,
                sheet_index=document_sheet_index(document),
                source=source,
                document=document,
                spec=spec,
                spec_hash=spec_hash,
                transform=transform,
                task_id=task_id,
            )

        asset_id = spec["asset_id"]
        table_sig = spec["source"]["table_sig"]
        schema = _quote_ident(spec["table"]["schema"])
        active_name = _quote_ident(spec["table"]["name"])
        prev_name = _quote_ident(f'{spec["table"]["name"]}__prev')
        shadow_raw = (
            f'{spec["table"]["name"]}__shadow_{uuid4().hex[:8]}'
        )
        shadow_name = _quote_ident(shadow_raw)
        run_id = uuid4().hex
        stage = "building"
        execution_id = execution_id or f"manual:{uuid4().hex}"
        lease_until = datetime.now() + timedelta(seconds=PUBLISH_LEASE_SECONDS)

        # 幂等：同 hash 已 active → 直接复用
        async with get_db_session() as session:
            existing = await KbSemanticPublicationRepository(session).get_active(
                tenant_id, knowledge_base_id, asset_id,
            )
            if (
                existing is not None
                and existing.build_spec_hash == spec_hash
                and existing.status == "active"
            ):
                return {
                    "ok": True,
                    "reused": True,
                    "publication": existing.to_dict(),
                    "spec_hash": spec_hash,
                }
            run = await KbDataIngestionRunRepository(session).get_by_key(
                tenant_id, knowledge_base_id, asset_id,
                source["source_hash"], table_sig, table_index,
            )
            if run is None:
                run = await KbDataIngestionRunRepository(session).create(
                    KbDataIngestionRun(
                        id=run_id,
                        tenant_id=tenant_id,
                        space_id=source["space_id"],
                        knowledge_base_id=knowledge_base_id,
                        document_id=document_id,
                        asset_type=ASSET_TYPE,
                        asset_id=asset_id,
                        source_hash=source["source_hash"],
                        table_sig=table_sig,
                        table_index=table_index,
                        status="building",
                        stage="building",
                        profile_json=_preview(document, spec),
                        manifest_json={
                            "file_name": source["file_name"],
                            "sheet": document.sheet_name,
                            "table_index": document.table_index,
                            "origin": document.origin,
                        },
                        build_spec_hash=spec_hash,
                        task_center_task_id=task_id or None,
                        execution_id=execution_id,
                        lease_owner="knowledge_base",
                        lease_expires_at=lease_until,
                        fencing_token=1,
                    )
                )
                expected_fencing = 1
            else:
                run_id = run.id
                run.status = "building"
                run.stage = "building"
                run.error_message = None
                run.profile_json = _preview(document, spec)
                run.build_spec_hash = spec_hash
                run.task_center_task_id = task_id or run.task_center_task_id
                run.execution_id = execution_id
                # 新执行复用同一 run 时清掉上一轮的取消标记，否则重试永远在切表前失败。
                run.cancel_requested = False
                run.lease_owner = "knowledge_base"
                run.lease_expires_at = lease_until
                run.fencing_token = int(run.fencing_token or 0) + 1
                expected_fencing = int(run.fencing_token)

        try:
            # 0. 冻结解析产物（raw 层）：原文件之外的确定性重放载体。
            # 落对象存储失败即阻断发布（方案 §5.1：追溯依赖「原始对象 +
            # 冻结解析产物 + 解析器版本」重放）。
            stage = "freezing"
            artifact_bytes = json.dumps(
                build_parse_artifact(document, spec),
                ensure_ascii=False, sort_keys=True,
            ).encode("utf-8")
            artifact_hash = hashlib.sha256(artifact_bytes).hexdigest()
            artifact_key = parse_artifact_key(
                tenant_id, knowledge_base_id, document_id, table_index,
                source["source_hash"],
            )
            await get_object_storage().put_bytes(
                artifact_key, artifact_bytes,
                content_type="application/json",
            )
            # manifest 单独提交：后续 shadow/回归失败时，产物引用仍可追溯。
            async with get_db_session() as manifest_session:
                run_row = await KbDataIngestionRunRepository(
                    manifest_session
                ).get_by_id(run_id, tenant_id)
                if run_row is not None:
                    run_row.manifest_json = {
                        **(run_row.manifest_json or {}),
                        "parse_artifact": {
                            "key": artifact_key,
                            "sha256": artifact_hash,
                            "artifact_version": PARSE_ARTIFACT_VERSION,
                        },
                    }

            # 1. semantic schema + 只读 reader 角色 + KB 数据源（幂等）。
            # 失败即阻断发布：不退回「用平台写账号跑用户 SQL」。
            from .semantic_data_source_service import (
                ensure_semantic_data_source,
            )

            semantic_source = await ensure_semantic_data_source(
                tenant_id, knowledge_base_id, spec["table"]["schema"],
                space_id=source["space_id"],
            )
            reader_role = _quote_ident(semantic_source["role"])

            # 1.5 预生成 staged 编译 Schema。catalog 读旧 active，目标表按本次
            # spec 替换；active 字段保持不动，等切换事务里一起激活。
            stage = "compiling"
            compiled_entities, compiled_relations, compiled_prompt = (
                await self._prepare_compiled_schema(
                    tenant_id, knowledge_base_id,
                    semantic_source["data_source_id"], spec, spec_hash,
                )
            )

            async with get_db_session() as session:
                # 并发发布按资产串行：两个 worker 同时建 shadow / 重命名 active
                # 会互相踩表；事务级 advisory lock 让后到者等前者提交后再继续。
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"semantic-publish-kb:{tenant_id}:{knowledge_base_id}"},
                )
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"semantic-publish-doc:{tenant_id}:{knowledge_base_id}:{document_id}"},
                )
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                    {"key": f"semantic-publish:{tenant_id}:{knowledge_base_id}:{asset_id}"},
                )
                _raise_if_long_step_cancelled(execution_id)
                # 2. shadow 建表 + 写入
                await session.execute(text(
                    f"CREATE SCHEMA IF NOT EXISTS {schema}"
                ))
                await session.execute(text(
                    f"CREATE TABLE {schema}.{shadow_name} "
                    f"({_column_ddl(spec['columns'])})"
                ))
                # reader 只读本 schema；新表显式授权（默认权限同时兜底）
                await session.execute(text(
                    f"GRANT SELECT ON {schema}.{shadow_name} TO {reader_role}"
                ))
                columns_sql = ", ".join(
                    ["_row_no"] + [c["name"] for c in spec["columns"]]
                )
                placeholders = ", ".join(
                    f":v{i}" for i in range(len(spec["columns"]) + 1)
                )
                insert_sql = text(
                    f"INSERT INTO {schema}.{shadow_name} ({columns_sql}) "
                    f"VALUES ({placeholders})"
                )
                batch: list[dict] = []
                for row_no, row in enumerate(document.rows, start=1):
                    batch.append(_row_params(document, spec, row_no, row))
                    if len(batch) >= INSERT_BATCH_SIZE:
                        await session.execute(insert_sql, batch)
                        batch = []
                if batch:
                    await session.execute(insert_sql, batch)

                # 3. 校验
                stage = "validating"
                count = (
                    await session.execute(text(
                        f"SELECT COUNT(*) FROM {schema}.{shadow_name}"
                    ))
                ).scalar()
                if int(count or 0) != len(document.rows):
                    raise PublishValidationError(
                        "validating",
                        f"shadow 行数 {count} != 源行数 {len(document.rows)}",
                    )
                for column in spec["columns"]:
                    comment = (
                        f"{column['source_name']} | unit={column['unit']}"
                        if column["unit"]
                        else column["source_name"]
                    )
                    escaped = comment.replace("'", "''")
                    await session.execute(text(
                        f"COMMENT ON COLUMN {schema}.{shadow_name}."
                        f"{_quote_ident(column['name'])} IS '{escaped}'"
                    ))
                table_comment = (
                    f"{source['file_name']} / {document.sheet_name} / "
                    f"table_index={document.table_index}"
                )
                if transform_meta.get("description"):
                    table_comment += (
                        f" / 说明：{transform_meta['description']}"
                    )
                table_comment = table_comment.replace("'", "''")
                await session.execute(text(
                    f"COMMENT ON TABLE {schema}.{shadow_name} IS '{table_comment}'"
                ))

                # 3.5 确定性回归（方案 §9.5）：verified query 改写到 shadow 后
                # 执行；失败保持旧 active。超时只约束回归段。
                stage = "regression"
                # verified query 的 SQL 可能不带 schema 前缀（运行时尚且由
                # 生成器统一加前缀，人工登记的不一定），这里把本 KB 的
                # semantic schema 放进 search_path。
                await session.execute(text(
                    "SET LOCAL statement_timeout = '5s'"
                ))
                await session.execute(text(
                    f"SET LOCAL search_path TO {schema}, public"
                ))
                try:
                    regression = await self._run_publish_regression(
                        session,
                        tenant_id=tenant_id,
                        knowledge_base_id=knowledge_base_id,
                        data_source_id=semantic_source["data_source_id"],
                        mapping={spec["table"]["name"]: shadow_raw},
                    )
                finally:
                    await session.execute(text(
                        "SET LOCAL search_path TO DEFAULT"
                    ))
                    await session.execute(text(
                        "SET LOCAL statement_timeout = 0"
                    ))
                if regression["failed"]:
                    raise PublishValidationError(
                        "regression",
                        f"{len(regression['failed'])} 条已验证查询回归失败，"
                        "active 未切换",
                        details={"regression": regression},
                    )

                # 4. active / __prev 原子切换
                stage = "publishing"
                # 发布可能持续数分钟（建 shadow + 写入 + 回归）。切换前
                # 再确认一次库级开关：关闭结构化后，运行中的任务不得
                # 再把新表切成 active。查不到库也按关闭处理（fail closed）。
                enabled = (
                    await session.execute(text(
                        "SELECT structured_enabled "
                        "FROM knowledge_base.knowledge_info "
                        "WHERE id = :kb AND tenant_id = :tenant "
                        "AND is_deleted = 0"
                    ), {"kb": knowledge_base_id, "tenant": tenant_id})
                ).scalar()
                if not bool(enabled):
                    raise PublishValidationError(
                        "publishing",
                        "知识库已关闭结构化数据支持，发布已取消",
                    )
                doc_alive = (
                    await session.execute(text(
                        "SELECT 1 FROM knowledge_base.knowledge_documents "
                        "WHERE id = :doc AND tenant_id = :tenant "
                        "AND is_deleted = 0 LIMIT 1"
                    ), {"doc": document_id, "tenant": tenant_id})
                ).scalar()
                if not doc_alive:
                    raise PublishValidationError(
                        "publishing",
                        "源文档已删除，发布已取消",
                    )
                # fencing：本次执行的 execution_id / fencing_token 必须仍是
                # 批次行上的当前值，且租约未过期。过期 worker 不能覆盖新发布。
                run_check = await KbDataIngestionRunRepository(
                    session
                ).get_by_id(run_id, tenant_id)
                if (
                    run_check is None
                    or str(run_check.execution_id or "") != execution_id
                    or int(run_check.fencing_token or 0) != expected_fencing
                ):
                    raise PublishValidationError(
                        "publishing",
                        "发布租约已被新的执行接管，本次发布已取消",
                    )
                if bool(run_check.cancel_requested):
                    raise PublishValidationError(
                        "publishing",
                        "发布任务已停止，本次发布已取消",
                    )
                _raise_if_long_step_cancelled(execution_id)
                if (
                    run_check.lease_expires_at is not None
                    and run_check.lease_expires_at < datetime.now()
                ):
                    raise PublishValidationError(
                        "publishing",
                        "发布租约已过期，本次发布已取消",
                    )
                await session.execute(text(
                    f"DROP TABLE IF EXISTS {schema}.{prev_name}"
                ))
                exists = (
                    await session.execute(
                        text("SELECT to_regclass(:name)"),
                        {"name": f'{spec["table"]["schema"]}'
                                 f'.{spec["table"]["name"]}'},
                    )
                ).scalar()
                if exists:
                    await session.execute(text(
                        f"ALTER TABLE {schema}.{active_name} "
                        f"RENAME TO {prev_name}"
                    ))
                await session.execute(text(
                    f"ALTER TABLE {schema}.{shadow_name} "
                    f"RENAME TO {active_name}"
                ))

                # 4.5 同一事务内激活 staged 编译 Schema：表与 Schema 要么一起
                # 生效，要么一起回滚。staged 与本次 spec_hash 对不上说明并发
                # 发布改写了它，直接阻断。
                compiled = await OntologySchemaRepository(
                    session
                ).activate_staged_compiled_schema(
                    tenant_id, knowledge_base_id,
                    semantic_source["data_source_id"],
                    spec_hash=spec_hash,
                    prompt_schema=compiled_prompt,
                )
                if compiled is None:
                    raise PublishValidationError(
                        "publishing",
                        "staged 编译 Schema 与本次发布不匹配，active 未切换",
                    )

                # 5. 转换版本 + 发布记录
                version = await KbDataTransformationVersionRepository(
                    session
                ).next_version(tenant_id, knowledge_base_id, asset_id)
                version_row = KbDataTransformationVersion(
                    id=uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    asset_id=asset_id,
                    version=version,
                    spec_json=spec,
                    build_spec_hash=spec_hash,
                    status="active",
                )
                await KbDataTransformationVersionRepository(session).create(
                    version_row
                )
                publication = await KbSemanticPublicationRepository(
                    session
                ).get_active(tenant_id, knowledge_base_id, asset_id)
                if publication is None:
                    publication = KbSemanticPublication(
                        id=uuid4().hex,
                        tenant_id=tenant_id,
                        space_id=source["space_id"],
                        knowledge_base_id=knowledge_base_id,
                        asset_type=ASSET_TYPE,
                        asset_id=asset_id,
                        ingestion_run_id=run_id,
                        transformation_version_id=version_row.id,
                        semantic_schema=spec["table"]["schema"],
                        table_name=spec["table"]["name"],
                        active_version=version,
                        source_hash=source["source_hash"],
                        build_spec_hash=spec_hash,
                        row_count=len(document.rows),
                        column_count=len(spec["columns"]),
                        status="active",
                        published_at=datetime.now(),
                    )
                    await KbSemanticPublicationRepository(session).create(
                        publication
                    )
                else:
                    publication.ingestion_run_id = run_id
                    publication.transformation_version_id = version_row.id
                    publication.semantic_schema = spec["table"]["schema"]
                    publication.table_name = spec["table"]["name"]
                    publication.active_version = version
                    publication.source_hash = source["source_hash"]
                    publication.build_spec_hash = spec_hash
                    publication.row_count = len(document.rows)
                    publication.column_count = len(spec["columns"])
                    publication.status = "active"
                    publication.published_at = datetime.now()

                run = await KbDataIngestionRunRepository(session).get_by_id(
                    run_id, tenant_id,
                )
                if run is not None:
                    run.status = "succeeded"
                    run.stage = "done"
                    run.error_message = None
                    run.lease_expires_at = None
                    run.build_spec_hash = spec_hash
                    run.profile_json = {
                        **(run.profile_json or {}),
                        "description": str(
                            transform_meta.get("description") or ""
                        ),
                    }
                    # 同一资产此前因未转换/转换失败留下的待处理批次，
                    # 发布成功后统一收口，避免扫描再次生成重复待处理记录。
                    await session.execute(
                        update(KbDataIngestionRun).where(
                            KbDataIngestionRun.tenant_id == tenant_id,
                            KbDataIngestionRun.knowledge_base_id == knowledge_base_id,
                            KbDataIngestionRun.asset_id == asset_id,
                            KbDataIngestionRun.id != run_id,
                            KbDataIngestionRun.status.in_(
                                ("pending_review", "failed"),
                            ),
                        ).values(
                            status="succeeded",
                            stage="superseded",
                            error_message=None,
                        )
                    )
                stage = "done"

            # 6. 重建 catalog / 编译 Schema（切换提交后立即执行）。
            # 物理表切换与 compiled schema 不在同一个数据库会话里，无法真正
            # 同事务；失败只记 warning，发布记录仍 active（可由
            # `generate_ds_schema` 重试），不把已切好的物理表回滚掉。
            # 编译 Schema 已在切换事务里激活；缓存和图投影是派生副本，
            # 失败只告警，不回滚已经原子提交的表 + Schema。
            try:
                from .ontology_compiler import OntologyCompiler
                from .ontology_data_projection import project_source_best_effort

                await OntologyCompiler().invalidate_cache(
                    tenant_id, knowledge_base_id,
                    semantic_source["data_source_id"],
                )
                await project_source_best_effort(
                    tenant_id, knowledge_base_id,
                    semantic_source["data_source_id"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "semantic publish cache/projection refresh failed: %s", exc,
                )

            # 语义表发布也是「全部数据源」的变化：开关打开时后台补一次抽象增量。
            try:
                from .abstract_auto_incremental import schedule_auto_incremental

                schedule_auto_incremental(tenant_id, knowledge_base_id)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "调度抽象 schema 自动增量失败（不影响发布）", exc_info=True,
                )
            return {
                "ok": True,
                "reused": False,
                "catalog_ready": True,
                "regression": regression,
                "parse_artifact": {
                    "key": artifact_key,
                    "sha256": artifact_hash,
                    "artifact_version": PARSE_ARTIFACT_VERSION,
                },
                "publication": publication.to_dict(),
                "spec_hash": spec_hash,
            }
        except Exception as exc:  # noqa: BLE001 — 失败保持旧 active
            logger.warning(
                "structured data publish failed (asset=%s stage=%s): %s",
                asset_id, stage, exc,
            )
            try:
                async with get_db_session() as session:
                    run = await KbDataIngestionRunRepository(session).get_by_id(
                        run_id, tenant_id,
                    )
                    if run is not None:
                        run.status = "failed"
                        run.stage = stage
                        run.error_message = str(exc)[:1000]
                        run.lease_expires_at = None
                    await session.execute(text(
                        f"DROP TABLE IF EXISTS {schema}.{shadow_name}"
                    ))
            except Exception as cleanup_exc:  # noqa: BLE001
                logger.warning(
                    "structured data publish cleanup failed: %s", cleanup_exc,
                )
            return {
                "ok": False,
                "reason_code": "publish_failed",
                "stage": stage,
                "reason": f"{type(exc).__name__}: {exc}",
                "details": getattr(exc, "details", None),
            }

    # ── 自动发布（默认开，KB 级可关）──
    async def _record_auto_status(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        document: TableDocument,
        source_hash: str,
        file_name: str,
        space_id: str,
        status: str,
        stage: str,
        error_message: str,
        profile: Optional[dict] = None,
    ) -> None:
        """把自动发布跳过/失败落成一条批次记录，供数据资产页处理。"""
        asset_id = document_asset_id(document_id, document)
        table_sig = table_signature(document.headers)
        manifest = {
            "file_name": file_name,
            "sheet": document.sheet_name,
            "sheet_index": document_sheet_index(document),
            "table_index": document.table_index,
            "document_id": document_id,
            "origin": dict(document.origin or {}),
        }
        default_profile = {
            "fidelity": document.fidelity,
            "reasons": list(document.reasons or []),
            "row_count": len(document.rows),
            "column_count": len(document.headers),
        }
        async with get_db_session() as session:
            repo = KbDataIngestionRunRepository(session)
            run = await repo.get_by_key(
                tenant_id, knowledge_base_id, asset_id,
                source_hash, table_sig, document.table_index,
            )
            if run is None:
                await repo.create(KbDataIngestionRun(
                    id=uuid4().hex,
                    tenant_id=tenant_id,
                    space_id=space_id or None,
                    knowledge_base_id=knowledge_base_id,
                    document_id=document_id,
                    asset_type=ASSET_TYPE,
                    asset_id=asset_id,
                    source_hash=source_hash,
                    table_sig=table_sig,
                    table_index=document.table_index,
                    status=status,
                    stage=stage,
                    error_message=(error_message or "")[:1000],
                    profile_json=profile or default_profile,
                    manifest_json=manifest,
                    build_spec_hash="",
                ))
            else:
                run.status = status
                run.stage = stage
                run.error_message = (error_message or "")[:1000]
                if profile is None:
                    run.profile_json = default_profile
                else:
                    run.profile_json = profile
                run.manifest_json = {
                    **(run.manifest_json or {}), **manifest,
                }

    async def auto_publish_document(
        self, tenant_id: str, knowledge_base_id: str, document_id: str,
        *, execution_id: str = "", task_id: str = "",
        allow_large: bool = False,
    ) -> dict:
        """解析完成后自动发布可信或可机械转换的单表。

        verified 直接发布；degraded 但只要原因全部落在
        `AUTO_PUBLISH_CONVERTIBLE`（合并单元格、行列不齐、二级表头、
        汇总行等）就先走受控转换，转换后的 spec 通过质量门禁才发布。
        容量类原因、unsafe、表头不可恢复等仍留在待处理记录。
        """
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_by_id(
                knowledge_base_id, tenant_id,
            )
            if kb is None or not bool(getattr(kb, "structured_enabled", False)):
                return {"enabled": False, "published": [], "skipped": []}
            if not bool(getattr(kb, "auto_publish_verified_tables", False)):
                return {"enabled": False, "published": [], "skipped": []}
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
            file_name = str(getattr(doc, "file_name", "") or "").lower()

        # 原生表格读原文件；PDF/Word/PPT/Markdown 读解析产物 content.md 的
        # HTML 表格，不重新跑 MinerU。
        if not file_name.endswith((
            ".xlsx", ".xls", ".csv", ".tsv", ".pdf", ".docx", ".doc",
            ".pptx", ".md", ".markdown",
        )):
            return {
                "enabled": True, "published": [],
                "skipped": [{"document_id": document_id,
                             "reason": "unsupported_file"}],
            }
        try:
            source = await self._load_document(
                tenant_id, knowledge_base_id, document_id,
                execution_id=execution_id,
            )
        except Exception as exc:  # noqa: BLE001 — 自动发布失败不阻断文档
            logger.info(
                "自动发布跳过（读取文档失败）: doc=%s err=%s", document_id, exc)
            return {
                "enabled": True, "published": [],
                "skipped": [{"document_id": document_id,
                             "reason": "document_unreadable"}],
            }

        published: list[dict] = []
        skipped: list[dict] = []
        for document in source.get("documents") or []:
            _raise_if_long_step_cancelled(execution_id)
            reasons = list(document.reasons or [])
            convertible_reasons = (
                CONVERTIBLE_REASONS if allow_large else AUTO_PUBLISH_CONVERTIBLE
            )
            convertible = bool(reasons) and set(reasons).issubset(
                convertible_reasons
            )
            # 单行标题/说明区域（no_data_rows）不是可发布表格：
            # 不落待处理记录，否则数据资产会出现「#{idx} 待转换」噪音。
            if not document.rows or "no_data_rows" in reasons:
                skipped.append({
                    "table_index": document.table_index,
                    "reason": "title_region",
                })
                continue
            asset_id = document_asset_id(document_id, document)
            async with get_db_session() as session:
                pending_review = await KbDataIngestionRunRepository(
                    session
                ).has_pending_review(
                    tenant_id, knowledge_base_id, asset_id,
                )
            if pending_review:
                # 已进入人工确认队列的表不允许被自动发布绕过；
                # 管理员确认发布后批次会从 pending_review 收口。
                skipped.append({
                    "table_index": document.table_index,
                    "reason": "awaiting_manual_confirmation",
                })
                continue
            if document.fidelity == "unsafe" or (
                not convertible
                and (document.fidelity != FIDELITY_VERIFIED or reasons)
            ):
                await self._record_auto_status(
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    document_id=document_id,
                    document=document,
                    source_hash=source["source_hash"],
                    file_name=source["file_name"],
                    space_id=source.get("space_id", ""),
                    status="pending_review",
                    stage="auto_publish",
                    error_message="；".join(reasons) or document.fidelity,
                )
                skipped.append({
                    "table_index": document.table_index,
                    "reason": "pending_review",
                    "fidelity": document.fidelity,
                    "reasons": reasons,
                })
                continue
            try:
                result = await self.publish(
                    tenant_id, knowledge_base_id, document_id,
                    document.table_index,
                    sheet_index=document_sheet_index(document),
                    confirmed=True,
                    allow_transform=bool(reasons),
                    allow_async=False,
                    allow_large=allow_large,
                    execution_id=execution_id,
                    task_id=task_id,
                )
            except Exception as exc:  # noqa: BLE001 — 单表失败不影响其它表
                logger.warning(
                    "自动发布单表失败: doc=%s table=%s err=%s",
                    document_id, document.table_index, exc,
                )
                await self._record_auto_status(
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    document_id=document_id,
                    document=document,
                    source_hash=source["source_hash"],
                    file_name=source["file_name"],
                    space_id=source.get("space_id", ""),
                    status="failed",
                    stage="auto_publish_failed",
                    error_message=f"{type(exc).__name__}: {exc}",
                )
                skipped.append({
                    "table_index": document.table_index,
                    "reason": "publish_failed",
                    "message": f"{type(exc).__name__}: {exc}"[:300],
                })
                continue
            if result.get("ok"):
                published.append({
                    "table_index": document.table_index,
                    "reused": bool(result.get("reused")),
                    "publication": result.get("publication"),
                })
            else:
                reason_code = str(
                    result.get("reason_code") or "publish_failed"
                )
                manual_review = reason_code in (
                    "invalid_spec", "unconvertible_table",
                )
                await self._record_auto_status(
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    document_id=document_id,
                    document=document,
                    source_hash=source["source_hash"],
                    file_name=source["file_name"],
                    space_id=source.get("space_id", ""),
                    status="pending_review" if manual_review else "failed",
                    stage="auto_publish" if manual_review else "auto_publish_failed",
                    error_message=str(
                        result.get("reason") or reason_code or ""
                    ),
                )
                skipped.append({
                    "table_index": document.table_index,
                    "reason": reason_code,
                    "details": result.get("details"),
                })
        if published:
            logger.info(
                "自动发布完成: doc=%s published=%d skipped=%d",
                document_id, len(published), len(skipped),
            )
        return {"enabled": True, "published": published, "skipped": skipped}

    async def scan_structured_assets(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict:
        """扫描已就绪的表格文件，补建自动发布/待处理记录。

        用于功能上线前的存量文档，以及自动发布后台任务漏跑的补偿。
        """
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            rows = (await session.execute(text(
                "SELECT id, file_name FROM knowledge_base.knowledge_documents "
                "WHERE tenant_id = :t AND knowledge_base_id = :k "
                "AND is_deleted = 0 AND status = 'ready' "
                "AND (lower(file_name) LIKE '%.xlsx' "
                "     OR lower(file_name) LIKE '%.xls' "
                "     OR lower(file_name) LIKE '%.csv' "
                "     OR lower(file_name) LIKE '%.tsv' "
                "     OR lower(file_name) LIKE '%.pdf' "
                "     OR lower(file_name) LIKE '%.docx' "
                "     OR lower(file_name) LIKE '%.doc' "
                "     OR lower(file_name) LIKE '%.pptx' "
                "     OR lower(file_name) LIKE '%.md' "
                "     OR lower(file_name) LIKE '%.markdown') "
                "ORDER BY created_at DESC LIMIT 50"
            ), {"t": tenant_id, "k": knowledge_base_id})).fetchall()
        results: list[dict] = []
        for row in rows:
            document_id = str(row[0])
            result = await self.auto_publish_document(
                tenant_id, knowledge_base_id, document_id,
            )
            results.append({
                "document_id": document_id,
                "file_name": str(row[1] or ""),
                "published": len(result.get("published") or []),
                "skipped": len(result.get("skipped") or []),
                "enabled": bool(result.get("enabled")),
            })
        return {"checked": len(results), "results": results}

    async def _prepare_rollback_schema(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> Optional[dict]:
        """回滚前预生成上一版编译 Schema 的 staged 数据。"""
        async with get_db_session() as session:
            publication = await KbSemanticPublicationRepository(session).get_active(
                tenant_id, knowledge_base_id, asset_id,
            )
            if publication is None:
                return None
            versions = [
                {
                    "version": int(row.version),
                    "spec_json": dict(row.spec_json or {}),
                    "build_spec_hash": str(row.build_spec_hash or ""),
                }
                for row in await KbDataTransformationVersionRepository(
                    session
                ).list_by_asset(tenant_id, knowledge_base_id, asset_id)
            ]
            sources = await KnowledgeDataSourceRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            data_source_id = next(
                (str(source.id) for source in sources
                 if (getattr(source, "config_json", None) or {}).get("semantic_store")),
                "",
            )
            publication_id = publication.id
            active_version = int(publication.active_version or 1)
        if not data_source_id:
            return None
        previous = next(
            (row for row in versions if row["version"] == active_version - 1),
            None,
        )
        if previous is None:
            previous = next(
                (row for row in versions if row["version"] < active_version),
                None,
            )
        if previous is None or not previous["spec_json"]:
            return None
        spec = dict(previous["spec_json"])
        source_hash = str(
            (spec.get("source") or {}).get("source_hash") or ""
        )
        spec_hash = previous["build_spec_hash"] or build_spec_hash(spec, source_hash)
        _entities, _relations, prompt_schema = await self._prepare_compiled_schema(
            tenant_id, knowledge_base_id, data_source_id, spec, spec_hash,
        )
        return {
            "publication_id": publication_id,
            "active_version": active_version,
            "data_source_id": data_source_id,
            "spec_hash": spec_hash,
            "prompt_schema": prompt_schema,
        }

    # ── 回滚 ──
    async def rollback(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        staged = await self._prepare_rollback_schema(
            tenant_id, knowledge_base_id, asset_id,
        )
        async with get_db_session() as session:
            # 与 publish 同一把锁：回滚不能在另一发布切表的中途重命名。
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"semantic-publish-kb:{tenant_id}:{knowledge_base_id}"},
            )
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"semantic-publish:{tenant_id}:{knowledge_base_id}:{asset_id}"},
            )
            publication = await KbSemanticPublicationRepository(session).get_active(
                tenant_id, knowledge_base_id, asset_id,
            )
            if publication is None:
                return {
                    "ok": False,
                    "reason_code": "not_published",
                    "reason": "该资产没有 active 发布记录",
                }
            schema_raw = publication.semantic_schema
            table_raw = publication.table_name
            schema = _quote_ident(schema_raw)
            active = _quote_ident(table_raw)
            prev = _quote_ident(f"{table_raw}__prev")
            exists = (
                await session.execute(
                    text("SELECT to_regclass(:name)"),
                    {"name": f"{schema_raw}.{table_raw}__prev"},
                )
            ).scalar()
            if not exists:
                return {
                    "ok": False,
                    "reason_code": "no_previous_version",
                    "reason": "没有可回滚的上一版",
                }
            temp = _quote_ident(f"{table_raw}__rollback_{uuid4().hex[:6]}")
            await session.execute(text(
                f"ALTER TABLE {schema}.{active} RENAME TO {temp}"
            ))
            await session.execute(text(
                f"ALTER TABLE {schema}.{prev} RENAME TO {active}"
            ))
            await session.execute(text(
                f"DROP TABLE IF EXISTS {schema}.{temp}"
            ))
            if staged is not None:
                if (
                    publication.id != staged["publication_id"]
                    or int(publication.active_version or 1)
                    != int(staged["active_version"])
                ):
                    raise PublishValidationError(
                        "rollback",
                        "发布记录已变化，请重试回滚",
                    )
                compiled = await OntologySchemaRepository(
                    session
                ).activate_staged_compiled_schema(
                    tenant_id, knowledge_base_id,
                    staged["data_source_id"],
                    spec_hash=staged["spec_hash"],
                    prompt_schema=staged["prompt_schema"],
                )
                if compiled is None:
                    raise PublishValidationError(
                        "rollback",
                        "staged 编译 Schema 与上一版不匹配，回滚已取消",
                    )
            # 发布记录必须跟着物理表一起回退：
            # - build_spec_hash 清空：否则同一 spec 再次发布会被 `reused` 误判，
            #   而实际 active 表已是上一版；
            # - row_count 以回退后的表为准；
            # - active_version 回退一格（下限 1）。
            count = (
                await session.execute(text(
                    f"SELECT COUNT(*) FROM {schema}.{active}"
                ))
            ).scalar()
            publication.build_spec_hash = ""
            publication.row_count = int(count or 0)
            publication.active_version = max(
                1, int(publication.active_version or 1) - 1
            )
            # 不把 status 改成 rolled_back：唯一索引按 (tenant, kb, asset_id)
            # 收口，改状态只会让下一次发布撞唯一约束；物理表已回退，记录
            # 仍代表「该资产有一个 active 表」。
            result = {
                "ok": True,
                "rolled_back": True,
                "publication": publication.to_dict(),
            }

        # 物理表与编译 Schema 已同事务切换；没有预生成 staged 时退回旧刷新路径。
        if staged is not None:
            try:
                from .ontology_compiler import OntologyCompiler
                from .ontology_data_projection import project_source_best_effort

                await OntologyCompiler().invalidate_cache(
                    tenant_id, knowledge_base_id, staged["data_source_id"],
                )
                await project_source_best_effort(
                    tenant_id, knowledge_base_id, staged["data_source_id"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "semantic rollback cache/projection refresh failed: %s", exc,
                )
            result["catalog_ready"] = True
        else:
            result["catalog_ready"] = await refresh_semantic_schema(
                tenant_id, knowledge_base_id,
            )
        return result

    # ── 查询 ──
    async def list_publications(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        items: list[dict] = []
        async with get_db_session() as session:
            rows = await KbSemanticPublicationRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            run_repo = KbDataIngestionRunRepository(session)
            version_repo = KbDataTransformationVersionRepository(session)
            for row in rows:
                data = row.to_dict()
                versions = await version_repo.list_by_asset(
                    tenant_id, knowledge_base_id, str(row.asset_id),
                )
                spec: dict = {}
                if versions:
                    spec = dict(versions[0].spec_json or {})
                    transformation = dict(spec.get("transformations") or {})
                    columns = []
                    for position, column in enumerate(spec.get("columns") or []):
                        if not isinstance(column, dict):
                            continue
                        columns.append({
                            "index": int(column.get("source_index", position)),
                            "name": column.get("source_name")
                            or column.get("name") or "",
                            "unit": column.get("unit") or "",
                            "type": column.get("type") or "text",
                            "role": column.get("role") or "",
                        })
                    data["transform"] = {
                        "header_rows": transformation.get("header_rows"),
                        "preface_rows": transformation.get("preface_rows"),
                        "description": (
                            (spec.get("table") or {}).get("description")
                            or transformation.get("description") or ""
                        ),
                        "exclude_summary_rows": transformation.get(
                            "exclude_summary_rows", True),
                        # 已发布版本的转置参数：编辑转换时原样回传，才能还原
                        # 横表转置（只靠 applied 里的 transpose:N 无法还原）。
                        "transpose": transformation.get("transpose") or None,
                        "columns": columns,
                    }
                # 物理表名 t_... 只用于 SQL；列表展示文件名 / Sheet。
                data["display_name"] = (
                    semantic_display_name(spec) if spec else str(row.table_name)
                )
                run = None
                if row.ingestion_run_id:
                    try:
                        run = await run_repo.get_by_id(
                            row.ingestion_run_id, tenant_id,
                        )
                    except Exception:  # noqa: BLE001 — 来源信息是增益项
                        run = None
                manifest = dict(getattr(run, "manifest_json", None) or {})
                profile = dict(getattr(run, "profile_json", None) or {})
                data["description"] = str(profile.get("description") or "")
                document_id = (
                    str(getattr(run, "document_id", "") or "")
                    or str(row.asset_id).split(":", 1)[0]
                )
                table_index = manifest.get("table_index")
                if table_index is None:
                    tail = str(row.asset_id).rsplit(":", 1)
                    table_index = int(tail[1]) if len(tail) == 2 and tail[1].isdigit() else 0
                data["source"] = {
                    "document_id": document_id,
                    "file_name": str(manifest.get("file_name") or ""),
                    "sheet": str(manifest.get("sheet") or ""),
                    "sheet_index": int(manifest.get("sheet_index") or 0),
                    "table_index": int(table_index or 0),
                }
                items.append(data)

            published_assets = {str(row.asset_id) for row in rows}
            pending: list[dict] = []
            seen: set[str] = set()
            for run in await run_repo.list_by_kb(
                tenant_id, knowledge_base_id, limit=200,
            ):
                status = str(getattr(run, "status", "") or "")
                in_progress = status in (
                    "pending_dispatch", "building", "validating", "publishing",
                )
                if not in_progress and status not in ("pending_review", "failed"):
                    continue
                asset_id = str(getattr(run, "asset_id", "") or "")
                if not asset_id or asset_id in published_assets or asset_id in seen:
                    continue
                seen.add(asset_id)
                data = run.to_dict()
                manifest = dict(data.get("manifest") or {})
                profile = dict(data.get("profile") or {})
                tail = asset_id.rsplit(":", 1)
                data["source"] = {
                    "document_id": str(
                        getattr(run, "document_id", "") or manifest.get("document_id")
                        or tail[0]
                    ),
                    "file_name": str(manifest.get("file_name") or ""),
                    "sheet": str(manifest.get("sheet") or ""),
                    "sheet_index": int(manifest.get("sheet_index") or 0),
                    "table_index": int(
                        manifest.get("table_index")
                        or (tail[-1] if tail[-1].isdigit() else 0)
                    ),
                }
                data["reasons"] = (
                    [] if in_progress else list(profile.get("reasons") or [])
                )
                data["description"] = str(profile.get("description") or "")
                data["publish_in_progress"] = bool(in_progress)
                data["task_id"] = str(
                    getattr(run, "task_center_task_id", "") or ""
                )
                pending.append(data)
        return {"items": items, "pending": pending}


async def _cleanup_document_publications_in_session(
    session, tenant_id: str, knowledge_base_id: str, document_id: str,
) -> list[dict]:
    """在调用方事务内清理某文档的 semantic 发布（与删文档同事务，失败一起回滚）。"""
    from ..models.structured_data_asset import (
        KbDataIngestionRun,
        KbDataTransformationVersion,
        KbSemanticPublication,
    )

    prefix = f"{document_id}:"
    # 与发布切换共用文档级互斥：先拿锁再读目标，避免删除清理扫描后才冒出的
    # 新发布记录成为孤儿。
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
        {"key": f"semantic-publish-doc:{tenant_id}:{knowledge_base_id}:{document_id}"},
    )
    publications = await KbSemanticPublicationRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    targets = [
        row for row in publications
        if str(getattr(row, "asset_id", "") or "").startswith(prefix)
    ]
    asset_ids = {str(row.asset_id) for row in targets}
    for model in (KbDataTransformationVersion, KbDataIngestionRun):
        rows = (await session.execute(
            select(model.asset_id).where(
                model.tenant_id == tenant_id,
                model.knowledge_base_id == knowledge_base_id,
                model.asset_id.like(f"{prefix}%"),
            ).distinct()
        )).scalars().all()
        asset_ids.update(str(value) for value in rows if value)
    # 与发布切换共用同一把资产级锁：删除清理与发布不能同时改同一张语义表。
    for asset_id in sorted(asset_ids):
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
            {"key": f"semantic-publish:{tenant_id}:{knowledge_base_id}:{asset_id}"},
        )
    for row in targets:
        schema = _quote_ident(str(row.semantic_schema))
        table = _quote_ident(str(row.table_name))
        await session.execute(text(f"DROP TABLE IF EXISTS {schema}.{table}"))
        await session.execute(text(
            f"DROP TABLE IF EXISTS {schema}.{_quote_ident(str(row.table_name) + '__prev')}"
        ))
        await session.execute(
            delete(KbDataTransformationVersion).where(
                KbDataTransformationVersion.tenant_id == tenant_id,
                KbDataTransformationVersion.knowledge_base_id == knowledge_base_id,
                KbDataTransformationVersion.asset_id == row.asset_id,
            )
        )
        await session.execute(
            delete(KbDataIngestionRun).where(
                KbDataIngestionRun.tenant_id == tenant_id,
                KbDataIngestionRun.knowledge_base_id == knowledge_base_id,
                KbDataIngestionRun.asset_id == row.asset_id,
            )
        )
        await session.execute(
            delete(KbSemanticPublication).where(
                KbSemanticPublication.tenant_id == tenant_id,
                KbSemanticPublication.knowledge_base_id == knowledge_base_id,
                KbSemanticPublication.id == row.id,
            )
        )
    # 待处理/失败的自动发布记录也要随文档删除，否则数据资产页会留下
    # 一个点进去「文档不存在」的僵尸行。
    for model in (KbDataTransformationVersion, KbDataIngestionRun):
        await session.execute(
            delete(model).where(
                model.tenant_id == tenant_id,
                model.knowledge_base_id == knowledge_base_id,
                model.asset_id.like(f"{prefix}%"),
            )
        )
    return [
        {
            "asset_id": row.asset_id,
            "schema": row.semantic_schema,
            "table": row.table_name,
        }
        for row in targets
    ]


async def cleanup_document_publications(
    tenant_id: str, knowledge_base_id: str, document_id: str, *,
    session=None, refresh_schema: bool = True,
) -> dict:
    """文档删除时清理它的 semantic 发布（表 + 版本 + 批次 + 记录）。

    不清理的话，删掉的文档仍在语义源里可查，重复上传同一文件还会出现
    两张同名语义表，自动选表直接歧义。物理删表后重建该源编译 schema。

    `session` 传入时在调用方事务内执行（删文档与清理同成同败，不再吞异常留孤儿）；
    不传时自己开事务并负责提交后的 schema 刷新。
    """
    tenant_id = require_tenant(tenant_id)
    if session is not None:
        removed = await _cleanup_document_publications_in_session(
            session, tenant_id, knowledge_base_id, document_id,
        )
        return {"removed": removed}

    async with get_db_session() as own_session:
        removed = await _cleanup_document_publications_in_session(
            own_session, tenant_id, knowledge_base_id, document_id,
        )
    if removed and refresh_schema:
        # 表已删，重生成该语义源的编译 schema（best-effort：catalog 失败不影响删除）。
        await refresh_semantic_schema(tenant_id, knowledge_base_id)
    logger.info(
        "删除文档时清理 semantic 发布: doc=%s kb=%s removed=%d",
        document_id, knowledge_base_id, len(removed),
    )
    return {"removed": removed}


async def _auto_publish_task(
    tenant_id: str, knowledge_base_id: str, document_id: str,
) -> None:
    """解析收口后提交 Task Center 自动发布任务。

    自动发布不再用进程内 fire-and-forget：任务中心负责租约、重试和取消。
    开关关闭 / 非原生表格文件直接跳过，不产生任务噪音。
    """
    from .task_runner_service import (
        submission_accepted,
        submit_semantic_publish_task,
    )

    try:
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_by_id(
                knowledge_base_id, tenant_id,
            )
            if kb is None or not bool(getattr(kb, "structured_enabled", False)):
                return
            if not bool(getattr(kb, "auto_publish_verified_tables", False)):
                return
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
            file_name = str(getattr(doc, "file_name", "") or "")
            space_id = str(getattr(kb, "space_id", "") or "")
        if not file_name.lower().endswith((
            ".xlsx", ".xls", ".csv", ".tsv", ".pdf", ".docx", ".doc",
            ".pptx", ".md", ".markdown",
        )):
            return
        if not space_id:
            logger.warning(
                "自动发布跳过：知识库没有空间 kb=%s doc=%s",
                knowledge_base_id, document_id,
            )
            return
        submitted = await submit_semantic_publish_task(
            tenant_id=tenant_id,
            space_id=space_id,
            task_id=f"sem-auto-{uuid4().hex}",
            document_id=document_id,
            knowledge_base_id=knowledge_base_id,
            task_name=file_name,
        )
        if not submission_accepted(submitted):
            logger.warning(
                "自动发布任务提交未受理: doc=%s disposition=%s",
                document_id, submitted.disposition,
            )
    except Exception:  # noqa: BLE001 — 自动发布是后台增益，绝不回传文档链路
        logger.warning(
            "自动发布后台任务失败: doc=%s", document_id, exc_info=True,
        )


def schedule_auto_publish_document(
    tenant_id: str, knowledge_base_id: str, document_id: str,
) -> None:
    """解析收口后提交自动发布任务（best-effort，不阻塞看门狗）。"""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:  # pragma: no cover — 无事件循环时只能放弃
        return
    loop.create_task(_auto_publish_task(
        tenant_id, knowledge_base_id, document_id,
    ))


__all__ = [
    "ASSET_TYPE",
    "PublishValidationError",
    "StructuredDataAssetService",
    "cleanup_document_publications",
    "schedule_auto_publish_document",
    "build_semantic_spec",
    "build_spec_hash",
    "column_type",
    "column_unit",
    "build_parse_artifact",
    "parse_artifact_key",
    "refresh_semantic_schema",
    "semantic_schema_name",
    "semantic_table_name",
    "table_signature",
]
