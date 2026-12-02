#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""任务锁：任务中心并发控制的第一道闸（§7.2 ①）。

`state_version` 是最后一道防线，这里这把 Redis 锁是**第一道** ——
**对任务的任何更新，先拿这把锁**。

## 粒度与做法

**粒度：按任务** —— 一把锁盖住「这条任务的全部数据」（`tasks` / `task_attempts` /
`subtasks` / `subtask_attempts` 四张表里属于它的行）。**锁在「任务」这一层、不在「子任务」层**：
改一个子任务常常连带要动 `tasks` 快照（转 `running` / 收尾），分两把锁反而要处理锁顺序、
容易死锁。代价是同一条任务上的更新串行化，但一条任务的更新本来就不频繁。

| 环节 | 做法 |
|------|------|
| key | `task_center:lock:task:{task_id}` |
| 获取 | `SET key <token> NX PX <lease>` —— `NX` 保证只有一个能拿到；`PX` 过期是为了防「持锁进程崩了导致死锁」 |
| token | 每次获取生成一个随机 UUID，**存在本地、不共享** |
| 释放 | **必须先比对 token 再删**（Lua）—— 防「A 的锁超时自动过期、B 拿到了，A 干完回来把 B 的锁删了」 |

## 租期：默认 watchdog 自动续期（2026-12-02）

`task_lock(..., lease_time=-1)`（默认）是 Redisson `tryLock(waitTime, -1)` 的语义：
拿到锁后起一个后台 watchdog，每 **1/3 租期**（默认 30 秒 / 3 = 10 秒）用
「比对 token + `PEXPIRE`」续一次。只要临界区还在跑、进程还活着，锁不会因为一次慢
操作过期；进程崩了 watchdog 随之停止，锁在基础租期后自然释放。
`lease_time>0` 则固定租期、不续期，行为与从前一致。

`wait_time` 是「拿不到锁最多等多久」（秒）；不传时沿用 `patient` 的两档窗口。

⚠️ **自动续期只解决「活没干完锁先过期」，不改变「锁不跨出站」那条纪律**：持锁做
网络 IO 仍会把用户 stop / retry / delete 和整轮调度堵住；handler 卡死时 watchdog
还会一直续，锁也就一直不放。已知的唯一例外是超时巡检的「先收口再重派」——它必须
持锁到运行方确认收口，该路径有独立的超时预算。

上面这套 `CacheUtil.acquire_lock` / `CacheUtil.release_lock` 已经实现好了（UUID token +
`set(nx=True, px=...)` + Lua 比对删除），本模块只是**在它外面套一层任务中心的口径**：
key 前缀、重试窗口、以及拿不到锁时该抛什么。

## 拿不到锁怎么处置（**按调用方分三类**，§7.2 ① 的「这一点很关键」）

`task_lock()` 先做**短重试**（`TASK_CENTER_LOCK_RETRY`，默认 3 次 × 50ms），
仍拿不到就抛 `TaskLockBusy`，**由调用方按自己的类别处置**：

- **调度循环里「跳过也没关系」的那几趟**（派活抢占 `_dispatch_one`、消化上报
  `_report_one`、超时巡检、防僵尸）→ 捕获后**本轮跳过**（下一轮还会扫到，天然可重来）。
  这是默认口径，**不传 `patient`**；
- **调度循环里「跳过会丢东西」的那一趟**（派活收尾 `_finalize_one`：出站调用已经正常
  返回、运行方很可能已经收下这一步）→ 传 `patient=True` **有心等**（有界窗口
  ≈3.15 秒，见下）；窗口内仍拿不到**只记一条 warning、不往调用方抛** —— 子任务留在
  `running`，等运行方上报正常推进，真没动静由超时巡检按 `timeout_seconds` 兜底（§7.4）；
- **调用方主动发起的写操作**（`retry_task` / `retry_subtask` / `retry_subtasks` /
  `stop_task` / `stop_subtask` / `delete_task` 这**六个** —— 人或运维点出来的）→
  **绝不能跳过**：传 `patient=True`，
  **继续等锁**（同一个窗口：`TASK_CENTER_LOCK_WAIT`，默认 30 次 × 100ms）；
  仍拿不到就**抛 `TaskLockBusy`**（= 3007，天然可重试），由 service 层翻成
  `success=false` + 可重试的错误码，让**调用方自己重试**。

> **为什么「绝不能跳过」**：跳过 = 调用方以为成了、事却没做 ——
> 重试 / 删除 / 停止丢了页面却显示成功。**不能静默丢弃。**
>
> ⚠️ **`patient=True` 是「有心等」，不是「等到底」**：它是 `1 + 3×50ms + 30×100ms
> ≈ 3.15 秒` 的**有界窗口**，窗口内等不到照样抛 `TaskLockBusy`（怎么处置看上面三类）。

`TaskLockBusy` 继承 `RateLimitExceededError`（`code=3007`）：文档把「拿不到锁」写死映射到它
（语义正是「暂时挤不进去、稍后重发」），这样调用方拿到的 `code` 天然落在
`TASK_CENTER_RETRYABLE_CODES` 里。

## 不拿锁的三类操作（别漏也别多，§7.2 ①）

- **`report_status` 上报**：同步那一半**只校验报文 + 入队**（不拿锁、不写库），
  真正的裁决与落库在**后台循环消化那一趟**（`_report_one`）里拿锁做 —— 所以
  `report_status` **自己永远不碰这把锁**。它从前是拿的（等不到就回可重试码、让运行方
  自己重发），改成入队之后就不拿了；
- **`fire` / `trig.fire` 落库**：**新任务还没有 `task_id`，没有可锁的对象** ——
  靠「先建 `tasks` 拿到 `id`、再在同一事务里建另外三张表」保证原子性；
- **`cron` 触发抢占**：抢的是「这条触发器这次归谁触发」，**触发器不是任务** ——
  用 `task_triggers.state_version` 的 CAS 就够（§7.5 ⓪）。

`task.delete` 整条流程**是要拿锁的**（假删那一步要写库，拿不到锁就回可重试码、
不跳过），只是它调运行方 `remove_task` **那一下不持锁**。

## 锁的持有范围：跨不跨出站调用（**写死，否则「短事务」这个前提不成立**）

有些更新**中间要调运行方**（网络调用，可能几百毫秒到几秒）：`execute` 派活、
`remove_task` 删整个任务。**规则：锁只护「读—改—写」这段数据库操作，不跨出站调用拿。**

1. **调运行方之前**：拿锁 → 把要写的东西（如把子任务抢占成 `running`、回填 `execution_id`）
   写进库 → **释放锁**；
2. **调运行方之后**：**重新拿锁**（如果还要写库，比如 `execute` 明确失败要把子任务置 `failed`）
   → 写完 → 释放。

**为什么不能跨**：网络调用耗时不可控；就算 watchdog 不让锁过期，持锁做网络 IO 也会把
整条任务的更新、用户的 stop / retry / delete 和整轮调度堵住，handler 卡死时锁还会一直不放。
**代价与兜底**：两次拿锁之间别的副本可能插进来 —— 但 `state_version` 的 CAS 是最后一道防线：
第二次拿锁后仍带 `WHERE state_version = :原值`，值变了就重读再来、**不会写脏**。

> 用法上就体现为：`async with task_lock(task_id): ...` 里**不要 await 出站调用**，
> 出站调用挪到 `async with` 块**外面**。
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from redis.exceptions import RedisError

from jonex_core.common.cache import CacheUtil
from jonex_core.common.config import get_config
from jonex_core.common.exceptions import CacheError, RateLimitExceededError

logger = logging.getLogger(__name__)

# 锁的键前缀：带业务前缀，避免跟别的模块撞（§7.2 ①）
LOCK_KEY_PREFIX = "task_center:lock:task:"

#: 定义锁前缀（2026-11-18 加，需求 12）：编排保存 / 发布 / 停用 / 删除按定义串行。
DEFINITION_LOCK_KEY_PREFIX = "task_center:lock:definition:"


def definition_lock_key(definition_id: str) -> str:
    """`task_center:lock:definition:{definition_id}`（需求 12/13/14）。"""
    return f"{DEFINITION_LOCK_KEY_PREFIX}{definition_id}"


def lock_key(task_id: str) -> str:
    """`task_center:lock:task:{task_id}`（§7.2 ①）。"""
    return f"{LOCK_KEY_PREFIX}{task_id}"


class TaskLockBusy(RateLimitExceededError):
    """重试窗口内一直没拿到任务锁。

    继承 `RateLimitExceededError`（`code=3007`）是**文档写死的映射**
    （§4.0：「拿不到锁」→ `RateLimitExceededError`），
    这样它天然落在「可重试」那一类里，调用方拿 `code` 就能判该不该重发。
    """

    default_message = "任务正在被处理，请稍后重试"


async def _try_acquire(task_id: str, lease_ms: Optional[int] = None) -> str:
    """抢一次锁。返回 token；返回 `""` = 这一轮没抢到（被别人持有）。

    `lease_ms` 是这一次的租期；不传用 `TASK_CENTER_LOCK_TIMEOUT`（默认 30 秒）。

    **Redis 故障不在这里吞掉**：文档要求「内部异常按实际类型给」——
    Redis → `CacheError`（4xxx、可重试）。`CacheUtil` 的重试装饰器最终抛的是裸的
    `RedisError`，这里补上这一层翻译，免得裸异常漏到调用方那边、连「可不可重试」都判不出来。
    """
    try:
        return await CacheUtil.acquire_lock(
            lock_key(task_id),
            lease_ms or get_config().TASK_CENTER_LOCK_TIMEOUT,
        )
    except (RedisError, ConnectionError, TimeoutError, OSError) as exc:
        raise CacheError(f"任务锁获取失败（Redis 不可用）：{exc}") from exc


async def acquire_task_lock(
    task_id: str,
    *,
    patient: bool = False,
    wait_time: Optional[float] = None,
    lease_ms: Optional[int] = None,
) -> str:
    """按文档的重试窗口抢任务锁。返回 token；**返回 `""` = 没抢到**。

    `wait_time`（秒）是 Redisson `tryLock(waitTime, …)` 里的 waitTime：显式指定
    「拿不到锁最多等多久」，给了就**不再走 `patient` 的两档窗口**；`0` = 只试一次。
    不传时保持原行为：
    `patient=False`（跳过也没关系的那几趟，见模块 docstring 第一类）：首次 + 最多
    `TASK_CENTER_LOCK_RETRY` 次重试，每次间隔 `TASK_CENTER_LOCK_RETRY_INTERVAL`
    （默认 3 次 × 50ms）；
    `patient=True`（有心等的调用方：用户主动写操作 + 派活收尾）：上面没抢到**不是结束** ——
    再拉长窗口等 `TASK_CENTER_LOCK_WAIT` 次 × `TASK_CENTER_LOCK_WAIT_INTERVAL`
    （默认 30 次 × 100ms），仍拿不到才算没抢到。

    `lease_ms` 只决定这一次 `SET` 的租期，**不在这里起 watchdog** —— 自动续期由
    `task_lock(lease_time=-1)` 负责。一般不用直接调它，用 `task_lock()`（保证释放）。
    """
    config = get_config()

    if wait_time is not None:
        if wait_time <= 0:
            return await _try_acquire(task_id, lease_ms)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_time
        interval = config.TASK_CENTER_LOCK_WAIT_INTERVAL
        while True:
            token = await _try_acquire(task_id, lease_ms)
            if token:
                return token
            remaining = deadline - loop.time()
            if remaining <= 0:
                return ""
            await asyncio.sleep(min(interval, remaining))

    token = await _try_acquire(task_id, lease_ms)
    if token:
        return token

    for _ in range(max(0, config.TASK_CENTER_LOCK_RETRY)):
        await asyncio.sleep(config.TASK_CENTER_LOCK_RETRY_INTERVAL)
        token = await _try_acquire(task_id, lease_ms)
        if token:
            return token

    if not patient:
        return ""

    # 「有心等」的调用方：不在这里收工，继续等（拉长窗口）
    logger.warning(
        "[TaskCenter] 任务 %s 的锁短重试后仍未拿到，拉长窗口继续等（patient）", task_id
    )
    for _ in range(max(0, config.TASK_CENTER_LOCK_WAIT)):
        await asyncio.sleep(config.TASK_CENTER_LOCK_WAIT_INTERVAL)
        token = await _try_acquire(task_id, lease_ms)
        if token:
            return token
    return ""


async def release_task_lock(task_id: str, lock_id: str) -> bool:
    """释放任务锁（Lua 比对 token 再删）；`lock_id` 对不上时返回 `False`、不删。

    **释放失败不在调用方抛异常**：锁会靠租期自然过期，而「释放失败」这件事本身不该
    盖掉块内正在抛的业务异常（在 `finally` 里再抛一个，原始异常就丢了）。
    token 对不上（锁已过期/被别的副本持有）时补一条 warning —— 这是临界区可能已经
    失去独占的信号，不能像从前那样静默（2026-12-02）。
    """
    try:
        released = await CacheUtil.release_lock(lock_key(task_id), lock_id)
    except (RedisError, ConnectionError, TimeoutError, OSError) as exc:
        logger.warning("[TaskCenter] 任务 %s 的锁释放失败（会等租期自然过期）：%s", task_id, exc)
        return False
    if not released:
        logger.warning(
            "[TaskCenter] 任务 %s 的锁释放时 token 已对不上"
            "（可能已过期/被别的副本持有）；临界区写入请以 state_version CAS 为准",
            task_id,
        )
    return released


async def _renew_task_lock(task_id: str, lock_id: str, lease_ms: int) -> None:
    """watchdog：每 1/3 租期续一次；token 对不上就停（2026-12-02）。

    进程崩溃时这个任务随之消失，锁在基础租期后自然释放；handler 卡死但事件循环
    还在跑时会一直续期（Redisson 同口径），这是 `lease_time=-1` 的已知取舍。
    预期外的异常只记 ERROR 并停止续期，不让一个后台任务静默死掉（2026-12-02）。
    """
    interval = max(0.1, (lease_ms / 1000.0) / 3.0)
    while True:
        await asyncio.sleep(interval)
        try:
            renewed = await CacheUtil.extend_lock(
                lock_key(task_id), lock_id, lease_ms
            )
        except (RedisError, ConnectionError, TimeoutError, OSError) as exc:
            logger.warning(
                "[TaskCenter] 任务 %s 的锁续期失败（下一轮再试）：%s", task_id, exc
            )
            continue
        except Exception as exc:  # noqa: BLE001 —— 兜底，别让续期任务静默死掉
            logger.exception(
                "[TaskCenter] 任务 %s 的锁续期任务异常退出（停止续期）: %s",
                task_id, exc,
            )
            return
        if not renewed:
            logger.warning(
                "[TaskCenter] 任务 %s 的锁续期时 token 已对不上"
                "（锁已过期/被别的副本持有），停止续期",
                task_id,
            )
            return


async def _acquire_definition_lock(definition_id: str) -> str:
    try:
        return await CacheUtil.acquire_lock(
            definition_lock_key(definition_id), get_config().TASK_CENTER_LOCK_TIMEOUT
        )
    except (RedisError, ConnectionError, TimeoutError, OSError) as exc:
        raise CacheError(f"定义锁获取失败（Redis 不可用）：{exc}") from exc


@asynccontextmanager
async def definition_lock(
    definition_id: str, *, patient: bool = True
) -> AsyncIterator[None]:
    """定义锁的上下文管理器（编排保存 / 发布 / 停用 / 删除共用）。

    **默认 `patient=True`**：这些动作都是人点出来的、绝不能静默跳过 —— 拿不到锁就抛
    `TaskLockBusy`（3007，可重试），让调用方自己重来。窗口与任务锁同一个
    `TASK_CENTER_LOCK_*` 配置。

    ⚠️ 锁只护「读—改—写」这段数据库操作；不要在块内 `await` 出站调用
    （与任务锁同一条纪律，见模块 docstring）。
    """
    lock_id = await acquire_definition_lock(definition_id, patient=patient)
    if not lock_id:
        raise TaskLockBusy(f"任务定义 {definition_id} 正在被修改，没拿到锁")
    try:
        yield
    finally:
        await release_definition_lock(definition_id, lock_id)


async def acquire_definition_lock(definition_id: str, *, patient: bool = True) -> str:
    """抢定义锁；`patient` 的窗口语义与 `acquire_task_lock` 完全一致。"""
    config = get_config()
    token = await _acquire_definition_lock(definition_id)
    if token:
        return token
    for _ in range(max(0, config.TASK_CENTER_LOCK_RETRY)):
        await asyncio.sleep(config.TASK_CENTER_LOCK_RETRY_INTERVAL)
        token = await _acquire_definition_lock(definition_id)
        if token:
            return token
    if not patient:
        return ""
    for _ in range(max(0, config.TASK_CENTER_LOCK_WAIT)):
        await asyncio.sleep(config.TASK_CENTER_LOCK_WAIT_INTERVAL)
        token = await _acquire_definition_lock(definition_id)
        if token:
            return token
    return ""


async def release_definition_lock(definition_id: str, lock_id: str) -> bool:
    try:
        return await CacheUtil.release_lock(definition_lock_key(definition_id), lock_id)
    except (RedisError, ConnectionError, TimeoutError, OSError) as exc:
        logger.warning(
            "[TaskCenter] 定义 %s 的锁释放失败（会等 PX 自然过期）：%s",
            definition_id,
            exc,
        )
        return False


@asynccontextmanager
async def task_lock(
    task_id: str,
    *,
    patient: bool = False,
    wait_time: Optional[float] = None,
    lease_time: float = -1,
) -> AsyncIterator[None]:
    """任务锁的上下文管理器。没抢到就抛 `TaskLockBusy`（调用方按类别处置）。

    ```python
    # 调度循环类：抢不到 → 本轮跳过
    try:
        async with task_lock(subtask.task_id):
            ...  # 只做「读—改—写」，这段里不要 await 出站调用
    except TaskLockBusy:
        continue

    # 调用方主动发起的写操作：抢不到 → 回可重试码（patient 会多等一轮长窗口）
    async with task_lock(task_id, patient=True):
        ...

    # Redisson tryLock(waitTime, -1) 的同义写法：最多等 3 秒，拿到后 watchdog 自动续期
    async with task_lock(task_id, wait_time=3.0, lease_time=-1):
        ...
    ```

    `lease_time`：
    - `-1`（默认）：基础租期由 `TASK_CENTER_LOCK_TIMEOUT` 决定，后台 watchdog 每
      1/3 租期自动续期；
    - `>0`：固定租期（秒），不续期；
    - 其他值抛 `ValueError`。
    """
    if lease_time == -1:
        lease_ms = get_config().TASK_CENTER_LOCK_TIMEOUT
    elif lease_time > 0:
        lease_ms = max(1, int(lease_time * 1000))
    else:
        raise ValueError("lease_time 只接受 -1（自动续期）或正数秒")

    lock_id = await acquire_task_lock(
        task_id, patient=patient, wait_time=wait_time, lease_ms=lease_ms
    )
    if not lock_id:
        raise TaskLockBusy(f"任务 {task_id} 正在被处理，没拿到锁")

    renew_task: Optional[asyncio.Task] = None
    if lease_time == -1:
        renew_task = asyncio.create_task(
            _renew_task_lock(task_id, lock_id, lease_ms),
            name=f"task-lock-renew:{task_id}",
        )
    try:
        yield
    finally:
        if renew_task is not None:
            renew_task.cancel()
            try:
                await renew_task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 —— 续期异常不能盖过业务异常、更不能跳过释放
                logger.error(
                    "[TaskCenter] 任务 %s 的锁续期任务异常退出（仍释放锁）: %s",
                    task_id, exc, exc_info=True,
                )
        # **无论如何都要释放**：续期任务正常结束/被取消/异常退出，都不能跳过这一步；
        # 否则锁只能等基础租约自然过期，期间同一任务的写操作全被 3007 挡住。
        await release_task_lock(task_id, lock_id)


__all__ = [
    "DEFINITION_LOCK_KEY_PREFIX",
    "LOCK_KEY_PREFIX",
    "TaskLockBusy",
    "acquire_definition_lock",
    "acquire_task_lock",
    "definition_lock",
    "definition_lock_key",
    "lock_key",
    "release_definition_lock",
    "release_task_lock",
    "task_lock",
]
