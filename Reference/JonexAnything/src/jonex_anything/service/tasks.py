"""任务状态机（spec §5.6 / D7）。

**单向、无回退、终态不可改** —— 这三条不是洁癖：KB 的对账循环会并发地读这张表，
状态回退会让它在一次轮询里读到「先 PROJECTING 后 PARSING」，从而把一个正在推进的
任务判成异常。
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.infra.settings import Settings
from jonex_anything.kernel.errors import AppError, ValidationError
from jonex_anything.storage.models import IngestTask, require_column_widths

logger = structlog.get_logger(__name__)

# 单向序：**有序**状态全在这里，值即先后
_PROGRESS_ORDER: dict[str, int] = {
    "PENDING": 0, "PARSING": 1, "PROJECTING": 2, "SUCCEEDED": 3,
}

# 不受单向序约束的「兜底出口」：FAILED 从任何非终态可达，故不进上面那张表。
# 合法状态域由这两张表**派生**（见 `TASK_STATUSES`）—— 于是「往状态域加一个状态、
# 却忘了同步顺序表」在结构上不可能：要么进 `_PROGRESS_ORDER`（自动获得序号与回退
# 校验），要么进 `_UNRANKED_STATUSES`（自动跳过序号比较）。P4 若要加 `CANCELLED`，
# 只有这两条路可走，不存在「合法但无序号」的第三种状态。
_UNRANKED_STATUSES: tuple[str, ...] = ("FAILED",)

# 合法状态域 = 有序 ∪ 无序。**派生**，不手写 —— 手写就会多出一份「只有它自己知道
# 的合法集」，那正是 `_PROGRESS_ORDER[to]` 会抛裸 KeyError 的成因。
TASK_STATUSES: tuple[str, ...] = (*_PROGRESS_ORDER, *_UNRANKED_STATUSES)

# 终态：不可再改写。与「有序 / 无序」是**正交**的两个概念（将来若有既是终态、
# 又不受单向序约束的状态如 CANCELLED，两处都要登记，互不替代）。
TERMINAL_STATUSES: frozenset[str] = frozenset({"SUCCEEDED", "FAILED"})

# 这些**映射列**不允许经 `advance_task(**fields)` 写入。它们不是「比较重要的字段」，
# 而是「写进去就会绕掉某条既有契约」：
#   - `status`：只能经 `to=` 进状态机。`advance_task(to="PARSING", status="SUCCEEDED")`
#     里 `to` 的顺序校验全部通过，最终落库的却是字段直写的终态 —— 一次调用方笔误就能
#     架空「单向不回退」，而那是这个模块存在的全部理由。
#   - `task_id`：主键。行是刚按它查出来的，就地改写只会让内存对象与库里的行对不上。
#   - `idempotency_key`：幂等锚点（D14）。改掉之后同 key 的第二次 `create_task` 再也
#     回读不到这一行，会另建一个任务 →「同 key 永远同一 task」失效。
#   - `created_at`：`list_interrupted_tasks` 的排序键。改写它会让「按创建时间排序」
#     静默失真 —— 顺序错了不会报错，只会让 P4 的恢复顺序莫名变化。
#   - `updated_at`：DB 自己的审计列（`server_default` + `onupdate`），写入方不该插手。
_IMMUTABLE_FIELDS: frozenset[str] = frozenset(
    {"task_id", "status", "idempotency_key", "created_at", "updated_at"}
)


class TerminalTaskError(AppError):
    """终态任务被再次改写。"""

    status_code = 409
    code = "task_terminal"


@dataclass(frozen=True)
class TaskView:
    """给适配器 / 网关闭环用的只读视图。"""

    task_id: str
    status: str
    chunk_count: int
    error_code: str | None
    error_message: str | None
    # P3b：**原样透出**任务行上的值，不在这里做 `resolve` —— 消费方（KB）要能看出
    # 「这份文档明确关了」与「没给过、跟随引擎总闸」的区别，合并掉就再也看不出来。
    # **不给默认值**：`None` 本身是有意义的取值（跟随全局），默认值会让「忘了填」
    # 与「跟随全局」在构造现场长得一模一样。
    modality_enrich: bool | None


def require_task_id(task_id: str) -> None:
    """`task_id` 必须是 UUID。**在它抵达 SQL 之前拦住**。

    列类型是 `UUID(as_uuid=False)`（`storage/models.py:155`）：不拦的话整串会一路走到
    PG，asyncpg 抛 `DataError`，再被适配器的兜底 `except` 拼成
    `f"JonexAnything 内部错误：{exc}"` 回给调用方 —— **500，且 message 里带着整条 SQL
    （含表名、字段名）**。同一个输入既把排查方向指反了（调用方传错被报成服务端故障，
    于是会被重试），又泄露了库结构。

    判 **400 `validation_error`** 而不是 404：这是**格式**错误，与 `task_id 不能为空`
    同类（同 `require_scope` 的口径）；「格式合法但查不到」是另一回事，由调用方
    （适配器）按 None 译成 404。混成 404 会让「调用方拼错了 id」看起来像「任务被删了」。
    """
    try:
        UUID(str(task_id))
    except (ValueError, AttributeError, TypeError):
        # `from None`：底层 `ValueError` 的文案里带着传进来的串，链上去只会让日志更吵
        raise ValidationError("task_id 必须是 UUID", detail={"field": "task_id"}) from None


def require_scope(tenant_id: str, kb_id: str, doc_id: str) -> None:
    """作用域三列一律不许是空串 / 纯空白。

    **公开**：门面（`application.py`）要在**开事务之前**用它 —— 它是「调用方传错了」
    的那一类，越早拒越好。公开的另一个原因是**只留一份规则**：门面此前把这段循环
    逐字抄了一遍，两份迟早会漂移，而漂移的那一份会放行一个空白租户。
    """
    for name, value in (("tenant_id", tenant_id), ("kb_id", kb_id), ("doc_id", doc_id)):
        if not value.strip():
            raise ValidationError(f"{name} 不能为空或纯空白", detail={"field": name})


def _assert_same_scope(
    existing: IngestTask, *, tenant_id: str, kb_id: str, doc_id: str, idempotency_key: str
) -> None:
    """复用既有任务前的作用域闸门。

    **这是跨租户泄露的唯一防线** —— 放过去就是 `return existing`，把别的租户的任务行
    原样交给调用方。两条复用路径（命中既有行 / 竞态后回读）都必须过它。
    """
    if (existing.tenant_id, existing.kb_id, existing.doc_id) != (
        tenant_id,
        kb_id,
        doc_id,
    ):
        raise ValidationError(
            "idempotency_key 已属于另一个作用域",
            detail={"idempotency_key": idempotency_key},
        )


async def ensure_task(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    file_url: str = "",
    file_name: str | None = None,
    preset: str | None = None,
    idempotency_key: str | None = None,
    modality_enrich: bool | None = None,
    deliver_raw_artifact: bool | None = None,
    artifact_kind: str | None = None,
    local_path: str | None = None,
    content_generation: int | None = None,
) -> tuple[IngestTask, bool]:
    """建任务；返回 `(任务行, 是否**新建**)`。`idempotency_key` 非空且已存在时复用既有行（D14）。

    幂等是给「KB 的 insert 响应丢了、调用方重试」这个场景用的：没有它，一次网络
    抖动会让同一份文档跑两遍解析（分钟级）并重复写一遍投影。

    **第二个返回值是入队判据，不是装饰**：调用方（门面 `submit_ingest`）只许在
    `created=True` 时才把 `run_ingest` 丢进后台。复用来的那一行通常**已经在跑** ——
    首跑的第一个事务在毫秒内就提交了 `PARSING`，而取文件 / 解析要几分钟 —— 再入队
    一次的执行流会撞上一连串下面这些，把一条**正在跑**的任务打成 `FAILED`
    且没有数据，而 `FAILED` 是终态、同 key 重试立刻返回，没人清得掉：
    「状态回退」被判 `ValidationError` → `_mark_failed`（`FAILED` 从任何非终态都
    可达，合法）→ 原跑的下一次推进撞 `TerminalTaskError`、投影事务回滚。
    要守的不变量是**只有赢得 `PENDING → PARSING` 的那一次执行才可以写终态**。
    晚一秒以上的重试（也就是幂等键存在的全部理由）走的正是这条路，不是窄竞态。

    `created=False` 只有两条路径：命中既有行、竞态输给对手后回读（赢家已经建了行）。
    其余一律是真新建（含 `idempotency_key=None` —— 没有 key 就没有复用这回事）。

    `modality_enrich`（P3b）只在**真新建**时落库：复用路径返回的是既有行，上面那行
    早就定了。重发带一个不同的值**不报错、也不改写** —— 同 key 指向同一份任务，
    开关属于「这份任务是怎么建的」，不属于每次重发的请求参数。

    `deliver_raw_artifact`（P3b）与 `modality_enrich` **逐字同规则**：只在真新建时
    落库，复用路径不改写。`None` = 调用方没给（不交付，与 `False` 行为相同）。

    `artifact_kind` / `local_path`（P4b）同样**只在真新建时落库**、复用路径不改写。
    `artifact_kind` 是产物类型（`content_list` / `content_md` / `None`），优先级高于
    旧的 `deliver_raw_artifact` 布尔；`local_path` 是 local 存储的共享卷绝对路径，
    **非空时优先于 `file_url`**。两者至少一个来源必须给：`file_url` 与 `local_path`
    都为空 ⇒ `ValidationError`（此前只有 `file_url` 一条来源，故这里覆盖了旧校验）。
    """
    require_scope(tenant_id, kb_id, doc_id)
    has_url = bool(file_url.strip())
    has_local = bool((local_path or "").strip())
    if not has_url and not has_local:
        # P4b：local 存储的文档不带预签名 URL，`file_url` 在库里落空串
        # （列是 NOT NULL）。两者都没有 = 没有任何来源可解析，必须在校验期拒绝。
        raise ValidationError(
            "file_url 与 local_path 至少一个不能为空",
            detail={"file_url": file_url, "local_path": local_path},
        )
    # 列宽（`String(n)`）在**校验期**拦：放到 flush 就是 asyncpg 的 DataError → 500。
    # 宽度从 ORM 读（`storage.models.require_column_widths`），本模块不写死数字。
    # `file_url`/`error_message` 是 `Text`（无上限），天然被跳过。
    # `modality_enrich` **不在这张表里**：它是布尔列，那套校验只作用于字符串列
    # （`if not isinstance(value, str): continue`），放进来只会是一条恒真的假断言。
    require_column_widths(
        IngestTask,
        {
            "tenant_id": tenant_id,
            "kb_id": kb_id,
            "doc_id": doc_id,
            "file_name": file_name,
            "preset": preset,
            "idempotency_key": idempotency_key,
            # `deliver_artifact_kind` 是 `String(16)`；`local_path` 是 Text（无上限，
            # 校验自动跳过）—— 一起传进来只是让「哪些是客户端直接给值的列」一目了然。
            "deliver_artifact_kind": artifact_kind,
            "local_path": local_path,
        },
    )

    if idempotency_key:
        existing = (
            await session.execute(
                select(IngestTask).where(IngestTask.idempotency_key == idempotency_key)
            )
        ).scalar_one_or_none()
        if existing is not None:
            _assert_same_scope(
                existing,
                tenant_id=tenant_id,
                kb_id=kb_id,
                doc_id=doc_id,
                idempotency_key=idempotency_key,
            )
            logger.info("ingest_task_reused", task_id=existing.task_id,
                        idempotency_key=idempotency_key)
            return existing, False

    task = IngestTask(
        task_id=str(uuid4()),
        idempotency_key=idempotency_key,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        status="PENDING",
        file_url=file_url,
        file_name=file_name,
        preset=preset,
        modality_enrich=modality_enrich,
        deliver_raw_artifact=deliver_raw_artifact,
        deliver_artifact_kind=artifact_kind,
        local_path=local_path,
        # 平台代次（design §4.4）：**仅溯源**，不承担版本判定（版本判据是 bundle_sha）。
        # 与 modality_enrich 同规则：**只在真新建时落库**，复用路径不改写。
        content_generation=content_generation,
    )
    if idempotency_key:
        # 竞态：两条并发 create 都错过了上面的 SELECT，输的那条会在 flush 撞唯一键。
        # SAVEPOINT 兜住 —— 回滚到保存点后 session 仍可用，才能回读赢家的行。
        # 语义仍是 D14：同一个 key 永远指向同一个 task。
        try:
            async with session.begin_nested():
                session.add(task)
                await session.flush()
        except IntegrityError:
            existing = (
                await session.execute(
                    select(IngestTask).where(
                        IngestTask.idempotency_key == idempotency_key
                    )
                )
            ).scalar_one_or_none()
            if existing is None:
                raise ValidationError(
                    "idempotency_key 冲突但回读不到（并发建任务）",
                    detail={"idempotency_key": idempotency_key},
                ) from None
            _assert_same_scope(
                existing,
                tenant_id=tenant_id,
                kb_id=kb_id,
                doc_id=doc_id,
                idempotency_key=idempotency_key,
            )
            logger.info("ingest_task_reused_after_race", task_id=existing.task_id,
                        idempotency_key=idempotency_key)
            # 竞态输了：**赢家已经建了行**（也由赢家那一路去入队），这里同样是复用
            return existing, False
    else:
        session.add(task)
        await session.flush()
    logger.info("ingest_task_created", task_id=task.task_id, doc_id=doc_id)
    return task, True


async def create_task(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    file_url: str = "",
    file_name: str | None = None,
    preset: str | None = None,
    idempotency_key: str | None = None,
    modality_enrich: bool | None = None,
    deliver_raw_artifact: bool | None = None,
    artifact_kind: str | None = None,
    local_path: str | None = None,
    content_generation: int | None = None,
) -> IngestTask:
    """建任务，返回任务行。语义与 `ensure_task` 完全一致（薄包装），
    只是把「新建还是复用」那个区别藏掉 —— 需要它（也就是**决定要不要入队**）的
    调用方用 `ensure_task`。
    """
    task, _created = await ensure_task(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        file_url=file_url, file_name=file_name, preset=preset,
        idempotency_key=idempotency_key, modality_enrich=modality_enrich,
        deliver_raw_artifact=deliver_raw_artifact,
        artifact_kind=artifact_kind, local_path=local_path,
        content_generation=content_generation,
    )
    return task


def resolve_modality_enrich(task_value: bool | None, settings: Settings) -> bool:
    """per-task 值优先，`None` 时回落 env 总闸（spec §5.12 / D4）。

    `False` 与「没给」是**两件事**：前者是「这份文档明确不要富化」，
    后者是「跟随全局」。把 `None` 当 `False` 会让没给过的文档在总闸打开时
    也不富化 —— 静默反向。

    **纯函数**（只读两个入参，不碰库、不碰全局单例）：编排层要在一个已经开着的
    事务里做这个判定，而它必须**可单测** —— 判据是「显式值压过总闸」，两个方向
    都要能验（总闸开／关 × 显式 True／False／None）。
    """
    return settings.modality_enrich if task_value is None else task_value


async def get_task(
    session: AsyncSession, *, task_id: str, tenant_id: str
) -> IngestTask | None:
    """按租户取任务；跨租户返回 `None`（不泄露存在性）。

    **对外的取任务一律用它** —— 走适配器的调用方（KB）永远有租户上下文。
    """
    require_task_id(task_id)
    row = (
        await session.execute(
            select(IngestTask).where(
                IngestTask.task_id == task_id, IngestTask.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()
    return row


async def get_task_any_tenant(
    session: AsyncSession, *, task_id: str
) -> IngestTask | None:
    """**不做租户过滤** —— 只给后台编排这一类**手上只有 task_id** 的调用方用。

    ⚠ 后台编排的**认领**（`run_ingest` 的第一步）**不走本函数**：那一步要的是
    「检查 + 推进」对另一个执行流原子，取行走的是 `select(...).with_for_update()`
    行锁（见 `orchestrator.py`）。本函数是无锁读，只回答「这一行长什么样」。

    这里不设租户参数是刻意的：后台任务本来就**没有**租户上下文（它是容器内自发的
    执行流，不是某次请求的延伸），而 `task_id` 本身即凭据（UUID，由平台侧生成、
    只经 `/invoke` 下发）。

    ⚠ **不要把 `get_task` 的 `tenant_id` 改成可选**来复用本函数 —— 那会让对外的
    取任务失去跨租户隔离，而外面那层的调用方**有**租户上下文。
    """
    require_task_id(task_id)
    return (
        await session.execute(select(IngestTask).where(IngestTask.task_id == task_id))
    ).scalar_one_or_none()


async def advance_task(
    session: AsyncSession, *, task_id: str, to: str, **fields: object
) -> None:
    """推进状态。回退 → `ValidationError`；终态再改 → `TerminalTaskError`。

    目标状态与 `**fields`（列名、可写性、列宽）全部**先校验完再动实例** —— 被拒的
    调用不会在实例上留下半截脏值，也不会漏到 flush 才炸成 500。
    """
    if to not in TASK_STATUSES:
        raise ValidationError(f"未知任务状态：{to}", detail={"status": to})

    # 只认映射列。`hasattr(type(task), key)` 会放行任意类属性 —— `metadata=` 能遮蔽
    # `Base.metadata`、`registry=` 能拆掉 mapper，而这道守卫存在的意义正是拦住编排层
    # （Task 7）把字段名拼错。
    valid = set(IngestTask.__table__.columns.keys())
    valid -= _IMMUTABLE_FIELDS
    rejected = sorted(set(fields) - valid)
    if rejected:
        raise ValidationError(
            f"任务字段不可经 **fields 写入（未知列，或不可变列）：{rejected}",
            detail={"fields": rejected},
        )
    # 列宽同上：`error_code`(32) 之类超长同样必须在校验期拦成 400。
    require_column_widths(IngestTask, fields)

    task = (
        await session.execute(select(IngestTask).where(IngestTask.task_id == task_id))
    ).scalar_one_or_none()
    if task is None:
        raise ValidationError("任务不存在", detail={"task_id": task_id})

    if task.status in TERMINAL_STATUSES:
        raise TerminalTaskError(
            f"任务已是终态 {task.status}，不允许再改为 {to}",
            detail={"task_id": task_id, "from": task.status, "to": to},
        )
    # `to` 已在上面按 `TASK_STATUSES` 校验过，而该域由 `_PROGRESS_ORDER` 与
    # `_UNRANKED_STATUSES` **派生** —— 故这里只可能取到：有编号的（进下面比较），
    # 或无序的（被 `to not in _UNRANKED_STATUSES` 短路）。不存在第三种，KeyError 无从谈起。
    current_rank = _PROGRESS_ORDER.get(task.status)
    if current_rank is None:
        # 域外状态（`status` 列没有 CHECK 约束）：人工改库 / 旧版本遗留的脏行会落到
        # 这里。不能让它崩成裸 `KeyError`（逃出 AppError 契约 ⇒ 500）。除「无序出口」
        # 外一律显式拒绝：状态未知时无从判断前进还是回退。
        if to not in _UNRANKED_STATUSES:
            raise ValidationError(
                f"任务当前状态未知：{task.status}",
                detail={"task_id": task_id, "from": task.status, "to": to},
            )
    elif to not in _UNRANKED_STATUSES and _PROGRESS_ORDER[to] <= current_rank:
        raise ValidationError(
            f"任务状态不允许回退：{task.status} → {to}",
            detail={"task_id": task_id, "from": task.status, "to": to},
        )

    task.status = to
    for key, value in fields.items():
        setattr(task, key, value)
    await session.flush()
    logger.info("ingest_task_advanced", task_id=task_id, status=to, **fields)


async def list_interrupted_tasks(session: AsyncSession) -> list[IngestTask]:
    """非终态任务 —— 容器重启后的「僵尸」。P3a 不自动恢复（D12），
    由 KB 的超时巡检判死；P4 的恢复逻辑也从这里取。"""
    rows = (
        await session.execute(
            select(IngestTask)
            .where(IngestTask.status.notin_(tuple(TERMINAL_STATUSES)))
            .order_by(IngestTask.created_at)
        )
    ).scalars().all()
    return list(rows)


def to_view(task: IngestTask) -> TaskView:
    return TaskView(
        task_id=task.task_id,
        status=task.status,
        chunk_count=task.chunk_count,
        error_code=task.error_code,
        error_message=task.error_message,
        modality_enrich=task.modality_enrich,
    )


async def get_latest_task_for_scope(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> IngestTask | None:
    """按作用域取**最新**任务行（交付面的元数据来源，design §4.3）。

    排序键 created_at DESC + task_id DESC（同刻并列时仍确定）。
    **没有任务行是合法状态**（`/spans:ingest` 直灌），返回 None。
    """
    require_scope(tenant_id, kb_id, doc_id)
    return (
        await session.execute(
            select(IngestTask)
            .where(
                IngestTask.tenant_id == tenant_id,
                IngestTask.kb_id == kb_id,
                IngestTask.doc_id == doc_id,
            )
            .order_by(IngestTask.created_at.desc(), IngestTask.task_id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
