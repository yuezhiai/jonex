"""四张表的 ORM 映射。

DDL 契约见 spec §5。ORM 不是 schema 的唯一真相 —— 由 tests/test_schema.py
对「alembic 迁移后的实际 schema」断言守护。

文件末尾的 `require_column_widths` 是各列宽度的配套校验：宽度定义只在本文件的
`String(n)` 里写一次，校验期直接读它，任何写入通道都不再抄一份字面量。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import JSONB, TIMESTAMP, UUID
from sqlalchemy.orm import Mapped, mapped_column

from jonex_anything.infra.db import Base
from jonex_anything.kernel.errors import ValidationError


class ParsedSpan(Base):
    __tablename__ = "parsed_spans"

    span_id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kb_id: Mapped[str] = mapped_column(String(64), nullable=False)
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False)
    content_index: Mapped[int] = mapped_column(Integer, nullable=False)
    # 不加 CHECK：取值随 MinerU 版本漂移（spec §5.1）
    span_type: Mapped[str] = mapped_column(String(32), nullable=False)
    page_idx: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 缺失即 []，不用 NULL（D8）。DB 层不做 JSON schema 约束，由 service 保证
    bbox: Mapped[list[float]] = mapped_column(
        JSONB, nullable=False, server_default=sa_text("'[]'::jsonb")
    )
    origin: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="top-left"
    )
    time_start: Mapped[Decimal | None] = mapped_column(Numeric(10, 3), nullable=True)
    time_end: Mapped[Decimal | None] = mapped_column(Numeric(10, 3), nullable=True)
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # rev1.3 内容快照三列：P2 从库读 span 切片要用（表格段首行 / list 占位块）。
    # 与 text 同纪律：不建索引、不参与 embedding、不进 prompt、不经 /spans:batch 透出。
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    footnote: Mapped[str | None] = mapped_column(Text, nullable=True)
    list_items: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 甲阶段：MinerU 的标题层级真值（spec D5/I1）。**原值持久化**，不只存布尔 ——
    # 派生 is_heading 是消费侧的事，落库保真才能让将来「按层级裁剪包头」不必重新入库。
    # 与 text 同纪律：不建索引、不参与 embedding、不进 prompt、不经 /spans:batch 透出。
    text_level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reading_order: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "kb_id", "doc_id", "reading_order", name="uq_spans_doc_order"
        ),
        # 唯一性上冗余（span_id 已是 PK），但它是复合 FK 的必要引用目标
        UniqueConstraint(
            "tenant_id", "kb_id", "doc_id", "span_id", name="uq_spans_identity"
        ),
        Index("ix_spans_doc_order", "tenant_id", "kb_id", "doc_id", "reading_order"),
    )


class ParsedChunk(Base):
    __tablename__ = "parsed_chunks"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kb_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chunk_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    reference_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    # 平台的位置锚点串快照（`kb=|doc=|chunk=|cstart=|page=…`）。
    # ⚠ 键名约定与已踩过的坑见 `docs/file-source-anchor-keys.md`。
    file_source: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    # 交付面对账的「投影最后写入时间」（design §4.3）。全替换建新行走 server_default；
    # P3b 富化走 update_chunk_contents 的 UPDATE —— 那里必须**显式**补写这一列
    # （PG 没有 ON UPDATE，漏了就是「内容变了、时间没变」的静默漏报）。
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class ParsedChunkSpan(Base):
    __tablename__ = "parsed_chunk_spans"

    tenant_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    kb_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    chunk_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    span_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False)
    text_start: Mapped[int | None] = mapped_column(Integer, nullable=True)
    text_end: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "kb_id",
            "doc_id",
            "chunk_index",
            "ordinal",
            name="uq_cs_ordinal",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "kb_id", "doc_id", "chunk_index"],
            [
                "parsed_chunks.tenant_id",
                "parsed_chunks.kb_id",
                "parsed_chunks.doc_id",
                "parsed_chunks.chunk_index",
            ],
            name="fk_cs_chunk",
            ondelete="CASCADE",
        ),
        # 必须是复合外键：单列 FK(span_id) 无法约束 tenant/kb/doc scope
        ForeignKeyConstraint(
            ["tenant_id", "kb_id", "doc_id", "span_id"],
            [
                "parsed_spans.tenant_id",
                "parsed_spans.kb_id",
                "parsed_spans.doc_id",
                "parsed_spans.span_id",
            ],
            name="fk_cs_span",
            ondelete="CASCADE",
        ),
        Index("ix_cs_span", "span_id"),
    )


class IngestTask(Base):
    """一次「文件 → 投影」的完整执行（spec §5.6 / D7）。

    **落库而不是放内存**：容器重启后内存态丢失 ⇒ KB 的 30s 对账永远等不到结论 ⇒
    文档卡 PARSING 直到超时巡检判死。落库后「重启」与「跑得慢」在 KB 眼里可区分。

    任务行是**自包含**的：后台任务靠 `file_url` / `preset` 自己取文件与解析，
    不依赖任何内存态（这正是重启后仍能给出确定结论的前提）。
    """

    __tablename__ = "ingest_tasks"

    task_id: Mapped[str] = mapped_column(UUID(as_uuid=False), primary_key=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kb_id: Mapped[str] = mapped_column(String(64), nullable=False)
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False)

    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    file_url: Mapped[str] = mapped_column(Text, nullable=False)
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    preset: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # P3b：per-task 的富化开关（spec §5.12）。与上面两列同类 —— 都是**建行那一次
    # 定下、之后只读**的入参，故放在这里；它不是计数器，别挪到 `*_count` 那一段。
    # **可空是必要的**：`False`（这份文档明确不要富化）与 `None`（跟随全局
    # `JONEX_ANYTHING_MODALITY_ENRICH`）必须可区分 —— 把 None 当 False 会让
    # 没给过的文档在总闸打开时也不富化（静默反向）。
    # ⚠ 不许加 `default=` / `server_default=`：任何一个都会把「没给过」变成
    # 「明确给了 false」，而这两件事在库里的区别正是这一列存在的理由。
    modality_enrich: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # P3b：per-task 的原始解析产物交付开关。jonex_wiki 库的 parse 切 jxa 后，
    # 引擎要把 MinerU `content_list` 落到共享卷（`{KB_INPUT_DIR}/parsed/{doc_id}/`）。
    # 与 `modality_enrich` 同规则：可空 = 「调用方没给」，`None` 与 `False` 行为
    # 相同（不交付），但保留 NULL 才能区分「没表过态」与「明确不要」。
    # ⚠ 同样不许加 `default=` / `server_default=`（会把「没给过」写成「明确 false」）。
    deliver_raw_artifact: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    # P4b：per-task 的产物类型（`content_list` | `content_md` | NULL）。与
    # `deliver_raw_artifact` 的分工：旧调用方只开布尔（True ⇒ content_list），
    # 新调用方（openkb）直接点名格式。**两列都保留**，有效值按
    # 「kind 优先、布尔兜底」合成（见 `service/orchestrator.run_ingest`）。
    # 同样不许加 `default=` / `server_default=`（会把「没给过」写成明确值）。
    deliver_artifact_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)

    # P4b：local 对象存储的源文件绝对路径（共享卷，落在 `KB_INPUT_DIR` 内）。
    # `None` = 走 file_url（预签名 URL）。**非空时优先于 file_url**：编排会把它
    # 复制到临时文件再解析（不能直接用源路径 —— 结尾 `temp_path.unlink()` 会删
    # 掉共享卷上的原文件）。
    local_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    # 平台代次（design §4.4）：**仅溯源**，不承担版本判定（版本判据是 bundle_sha）。
    # 可空 = 「调用方没给」；reparse 回落旧链路不回切 ⇒ 引擎行上它只等于首投时的值。
    content_generation: Mapped[int | None] = mapped_column(Integer, nullable=True)

    error_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    span_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")

    # 解析质量报告（单元一 DQ-A5/C1，**观测档**：只提示、不拦截）。可空 JSONB：
    # `NULL` = **没跑**（旧行 / 质检段失败 / 该路径不产报告）—— 与「跑过且产出了
    # 报告」必须可区分，故**不给 server_default**（同 `modality_enrich`：默认值会把
    # 「没跑」静默改写成别的档）。形状 = `QualityReport.to_dict()`（spec §5.4）。
    # ⚠ MinerU 的 md **全文不在这一列**（百页 PDF 可达 MB 级）：md 走对象存储，
    # 报告里的 `md` 段只有对象键 + 摘要。
    quality_report: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_ingest_tasks_idempotency_key"),
        Index("ix_ingest_tasks_scope", "tenant_id", "kb_id", "doc_id"),
        Index("ix_ingest_tasks_status", "status"),
    )


def require_column_widths(model: type[Base], values: Mapping[str, object]) -> None:
    """按 ORM 列定义拦下超长值（`len()` 数 code point，与 PG `varchar(n)` 同口径）。

    **列宽的唯一定义就是各列的 `String(n)`** —— 这里直接读 `column.type.length`，
    不另抄字面量，所以改列宽时校验自动跟随（反过来说：想放宽校验就必须改列宽）。

    为什么必须拦在**校验期**：这几个值都由客户端直接提供（作用域三列、文档名、
    幂等 key、错误码……）。放任它们走到 flush，冒出来的是 asyncpg 的 `DataError` ——
    调用方看到的是 500 而不是 400，属「错误出口逃出 AppError 契约」那一类。

    `None` 与**非字符串**（计数器、时间戳、列表等）一律跳过；`Text` 列没有宽度上限
    （`type.length is None`），同样跳过。列名写错是调用方代码 bug，抛 `ValidationError`
    而不是让 `KeyError` 冒出去。
    """
    columns = model.__table__.columns
    for name, value in values.items():
        if not isinstance(value, str):
            continue
        column = columns.get(name)
        if column is None:
            raise ValidationError(f"未知列：{name}", detail={"field": name})
        width = getattr(column.type, "length", None)
        if isinstance(width, int) and len(value) > width:
            raise ValidationError(
                f"{name} 超过 {width} 字符",
                detail={"field": name, "length": len(value)},
            )
