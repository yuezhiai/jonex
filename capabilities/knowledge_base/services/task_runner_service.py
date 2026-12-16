#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""任务中心接入：运行方的 handler（`parse` / `compile`，外加只服务遗留任务的 `ingest`）
+ `remove_task`。

继承 `RunnerBase`，只登记「哪个 `step_code` 干什么」（`handlers()`）与「删任务时清什么」
（`remove_task`）；`execute` 那一套（`step_code` 分流、重派幂等、登记撤销、上下文进出）
由基类兜住，这里一个字都不写。

本模块同时是**发起侧**的唯一出口：`submit_ontology_task()`（§4.2 ②）。上传路径
（`document_service._upload_via_task_center`）与看门狗补交（`task_watch_service`）
共用它 —— 「哪一档算成」（`submission_accepted`）这种最容易判反的判据只能有一份。

## 这一步在整条链上的位置

```text
任务中心派活 execute(execution)
  └─ RunnerBase.execute          认重派（执行登记）→ 绑上下文 → 分流到下面某个 handler
       └─ TaskRunnerService._on_parse / _on_ingest / _on_compile
            ├─ 读接管行、读文档、校验（不合格 → 显式拒）
            ├─ 写接管行「本步开始」        ← 必须在调 atomic-rag 之前
            ├─ 把这一步发给下游            ← 拿到 task_id 就完事，**不等它跑完**
            └─ 回 ApiResponse.ok()          ← 含义是「我收下了」，不是「我干完了」
```

## 四条编排（第一步交给谁干）

**三类库全都经任务中心**（分叉点是 `document_service.upload_document` 里
`kb_type in SUPPORTED_KB_TYPES` 那一处），各自落到一条编排上。四份平台级定义**都是
两步 `parse_1 → compile_1`**：

| 库类型 | 编排定义 | 第一步 `parse` | 第二步 `compile` |
| --- | --- | --- | --- |
| `lightrag`（Ontology） | `definition-file-processing-ontology`（由 `KB_INGEST_BACKEND` 选的那条） | atomic-rag `full`（上传）/ `reparse_strict`（重新解析）—— **解析 + 推切片一趟干完** | atomic-rag `ontology_only`（抽本体） |
| `lightrag` + jxa 开关 | `definition-file-processing-ontology-jonex-anything` | jonex_anything 引擎 `insert`（**一趟干完解析+切块+写 LightRAG**） | 同上 |
| `openkb`（Ontology Wiki） | `definition-file-processing-ontology-wiki` | atomic-rag `parse_only` **或** jxa `insert`（交付 `content.md`；由 `backend` 定） | Wiki 编译（`recompile_openkb`） |
| `jonex_wiki`（Jonex Wiki） | `definition-file-processing-jonex-wiki` | atomic-rag `parse_only` **或** jxa `insert`（均落 `content_list.json`；由 `backend` 定） | Wiki 编译（`recompile_jonex_wiki`） |

只有 `lightrag` 按 `KB_INGEST_BACKEND`（`ingest_backend.resolve_backend`）分两条**编排**；
两类 wiki 库各只有一条任务中心编排。但 `jonex_wiki`（P3b）与 `openkb`（P4b）自
2026-10-17 起，第一步 `parse` 交给谁由同一个开关/库值决定（`rag` → atomic-rag
`parse_only`；`jonex_anything` → jxa `insert` + 交付 `content_list.json` / `content.md`）。选哪条在**提交那一刻定死**、写进文档行的粘性值
（`extra_metadata.ingest_backend`），运行方与看门狗都按它分流（`_prepare_step` 取进
快照）—— 开关事后翻转不影响在途文档。

⚠️ **`rag` 链曾经是三步**（`parse` = `prepare_only` 只解析 → `ingest` = `push_only`
推切片 → `compile`）。那两步拆的是**本来就在同一个引擎调用里**的事（`full` /
`reparse_strict` 本身就含推切片），拆开只为了任务中心多显示一行，而「知识抽取」这个
名字指的又是推切片、不是抽本体。2026-09-29 合回两步（定义原地改，见
`008_task_center.sql` 的预置数据段）。**`ingest` 这个 `step_code` 保留**：改版前
遗留的在途任务子任务已经固化在库里，handler 留着它们才跑得完。


**终态不在这里上报。** 这一步到底成没成，由 `TaskWatchService`（30 秒看门狗）盯着
atomic-rag 的任务状态来判、再由它 `report_terminal`。理由见本模块下面「为什么不在
handler 里上报」。

## 两个按钮：重跑步骤，**不是**新任务

知识库页面上的「重新解析 / 重新编译」也由本模块承接（入口在 `document_service` /
`ontology_service`，出口是 `retry_subtask_for_step` / `retry_subtasks_for_steps`）。它们
**不新建任务、不新建编排**：调的是任务中心现成的「重跑某一步」/「重跑某几步」
（`retry_subtask` / `retry_subtasks`，按 `node_id` 寻址）—— 同一条任务、同一个
`task_id`，把那些步骤原地重置、由它重新派活（§4.2 ③ / ④）。

| 按钮 | 重跑哪几步 | 这次是哪种操作（`tc_intent`） |
| --- | --- | --- |
| 重新编译 | `compile_1`（**单步**，`retry_subtask_for_step`） | 不变（`compile` 步对三种来头语义相同） |
| 重新解析 | `parse_1`（外加 `compile_1`，**当它已终态时**；一次调用交出去，`retry_subtasks_for_steps`） | `reparse` —— lightrag 触发 `_submit_reparse`（`reparse_strict`）；两类 wiki 库都**没有严格重解析那个档**（它们不推切片）：都按 `backend` 走 `parse_only` 或 jxa `insert`（openkb 交付 `content_md`、jonex_wiki 交付 `content_list`），差异只在 `document_service` 那一侧（代次 +1、编译标 `stale`） |

⚠️ **「重新解析」一口气把名单交出去**（不是「只交 `parse_1`、靠连带带出 `compile_1`」），
**但名单里只放已终态的节点**（2026-10-14 修，判据收在 `reparse_step_codes`）：

- 用户按一下按钮期望的就是「解析和本体**一起**重来」，一次提交把这件事**显式**表达出来，
  比「重跑一步、指望它连带」直白；
- 批量口把**先后写进依赖**（第 i 步等第 i-1 步成功），同一个事务里两支都重置 ——
  `compile_1` 不会跟那个正在重建切片的解析步抢跑，中间也没有「上游重置了、下游还没」的
  半成品窗口。逐条论证见 `retry_subtasks_for_steps`；
- ⚠️ 但名单里**不能带上还没跑完的节点**：任务中心对名单里**每一行**都要求「那一步已
  终态」，带上一个 `pending` 的 `compile_1`（= 从未编译过的文档，真机那一档）就是
  **整批被拒** ⇒ 主用例「解析失败后重试」100% 不可用。判据（`pending` 不带 / `running`
  直接拒 / 读不到按保守侧）与逐条论证见 `reparse_step_codes`。

（任务中心的单步重跑从 2026-10-11 起也会**连带下游**了 —— 所以「只交 `parse_1`」现在
也能达到同样效果；这里仍然用批量口，是为了把「这两步是一件事」写死在调用点上，
不依赖下游那一侧的连带规则。）

⚠️ 于是**同一个 `parse` 步背上了两种含义**（上传 → `full` / 重新解析 → `reparse_strict`，
后者的差别是「先删旧切片」）。分流的唯一判据是文档行上的 `tc_intent`，**不是 `step_code`
的字面量** —— 判反了不会报错，只会让一次「重新解析」白跑一遍（`task_intent` 模块
docstring）。

## 三个坑（`runner.py` 的 docstring 里明写过，这里逐条对上）

- **`ApiResponse.ok()` 不传位置参数** —— 签名是 `ok(data=None, message="")`，传个字符串
  会落进 `data`，而派活侧读的是 `success` / `code`，不报错但语义错了（§4.1 ① 要求
  `data: null`）。
- **返回值必须是 `ApiResponse`** —— 裸 dict 会被基类判成「没送达」→ 传送层重发，
  同一个 `execution_id` 最多被调 3 次。
- **异常直接抛** —— 基类会撤销登记再抛；只有**业务上明确要拒**（接管行状态不对、
  文档不存在、`kb_type` 不符）才返回 `ApiResponse.fail(...)`。

## 为什么不在 handler 里上报终态

`RunnerBase.report_success` 的前提是「活已经干完了」。但这一步只是**把任务发给
atomic-rag**，真正干活的是它、跑几十分钟；handler 里等它跑完会占着派活请求不放
（派活侧有 `TASK_CENTER_RUNNER_TIMEOUT` 默认 30 秒的读超时），超时就被判
`DELIVERY_UNKNOWN` → 重发 → 同一个 `execution_id` 被调三次，每次都白等 30 秒。

所以分工是：**handler 负责「发出去」，看门狗负责「盯结果 + 上报」**。
"""

from collections import OrderedDict
import asyncio
from contextlib import suppress
import json
import logging
import os
from pathlib import PurePosixPath
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

from jonex_core.capability.atomic.jonex_anything.client import (
    get_jonex_anything_client,
)
from jonex_core.capability.atomic.rag.client import get_rag_client
from jonex_core.capability.response import ApiResponse
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InternalError, ResourceConflictError
from jonex_core.common.i18n import translate
from jonex_core.common.object_storage import get_object_storage_for
from jonex_core.common.tenant import require_tenant
from jonex_core.task_protocol.errors import TaskRuntimeNotBuiltError
from jonex_core.task_protocol.models import (
    STEP_STATUS_FAILED,
    STEP_STATUS_PENDING_DISPATCH,
    STEP_STATUS_RUNNING,
    STEP_STATUS_SUCCEEDED,
    STEP_STATUS_UNKNOWN,
    ExecutionDispatch,
    ExecutionEnvelope,
    StepStatusQuery,
    TaskSubmission,
)
from jonex_core.task_protocol.results import (
    SubmissionDisposition,
    SubmissionResult,
    SubtaskRetryDisposition,
    SubtaskRetryResult,
)
from jonex_core.task_runtime import (
    RunnerBase,
    build_task_runtime,
    get_task_runtime,
    require_execution_context,
)

from . import ingest_backend, kb_model_config, task_intent
from .engine_chunk_reader import read_all_engine_chunks
from ..models import DocStatus, OntologyStatus
from ..models.task_center import (
    ACTIVE_STATES,
    TaskCenterDocState,
    TaskCenterDocument,
)
from ..repository.document_repository import KnowledgeDocumentRepository
from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.model_setting_repository import KnowledgeModelSettingRepository
from ..repository.structured_data_asset_repository import (
    KbManagedIngestionBatchRepository,
)
from ..repository.processing_task_repository import (
    TASK_STATUS_RUNNING,
    TASK_TYPE_PARSE,
    record_processing_task,
)
from ..repository.search_event_repository import safe_record_asset_status_event
from ..repository.task_center_repository import TaskCenterDocumentRepository

logger = logging.getLogger(__name__)

#: 长步骤（发布 / 表格 / 受管入湖）后台任务的强引用容器。
#: `asyncio.create_task` 只持有弱引用，不保留会在大任务执行中途被 GC 掉。
_LONG_STEP_BACKGROUND_TASKS: set[asyncio.Task] = set()
# 当前进程内长步骤状态副本（有界 LRU）：Redis 不可用时仍能回答真实状态。
_LONG_STEP_LOCAL_STATES: OrderedDict[str, dict] = OrderedDict()
_LONG_STEP_LOCAL_MAX = 1024
# 运行中标记走短 TTL + 后台心跳续期：worker 崩溃后最多 ~TTL 秒不再谎报 running，
# 对账会据此回到接管行/unknown 并收口，而不是挂到步骤硬超时（7 小时）。
_LONG_STEP_RUNNING_TTL = 120
_LONG_STEP_HEARTBEAT_SEC = 30
# 进程内长步骤取消表：按 execution_id 记录 task_stopped/remove_task 到达时的取消请求。
_LONG_STEP_CANCELLED_EXECUTIONS: OrderedDict[str, None] = OrderedDict()
_LONG_STEP_CANCEL_MAX = 4096
# (tenant_id, task_id) -> 当前进程内仍在跑的长步骤 execution_id 集合。
_LONG_STEP_ACTIVE_EXECUTIONS: dict[tuple[str, str], set[str]] = {}


def _remember_long_step_active(tenant_id: str, task_id: str, execution_id: str) -> None:
    if not execution_id:
        return
    _LONG_STEP_ACTIVE_EXECUTIONS.setdefault((tenant_id, task_id), set()).add(execution_id)


def _forget_long_step_active(tenant_id: str, task_id: str, execution_id: str) -> None:
    if not execution_id:
        return
    bucket = _LONG_STEP_ACTIVE_EXECUTIONS.get((tenant_id, task_id))
    if not bucket:
        return
    bucket.discard(execution_id)
    if not bucket:
        _LONG_STEP_ACTIVE_EXECUTIONS.pop((tenant_id, task_id), None)


def mark_long_step_cancelled(
    tenant_id: str, task_id: str, execution_id: Optional[str] = None,
) -> list[str]:
    """记录本进程内该任务/执行的长步骤取消请求，返回被标记的 execution_id。"""
    keys: set[str] = set()
    if execution_id:
        keys.add(execution_id)
    else:
        keys.update(_LONG_STEP_ACTIVE_EXECUTIONS.get((tenant_id, task_id), set()))
    if execution_id:
        _remember_long_step_active(tenant_id, task_id, execution_id)
    marked: list[str] = []
    for key in keys:
        if key in _LONG_STEP_CANCELLED_EXECUTIONS:
            _LONG_STEP_CANCELLED_EXECUTIONS.move_to_end(key)
        else:
            if len(_LONG_STEP_CANCELLED_EXECUTIONS) >= _LONG_STEP_CANCEL_MAX:
                _LONG_STEP_CANCELLED_EXECUTIONS.popitem(last=False)
            _LONG_STEP_CANCELLED_EXECUTIONS[key] = None
        marked.append(key)
    return marked


def is_long_step_cancelled(execution_id: str) -> bool:
    return bool(execution_id) and execution_id in _LONG_STEP_CANCELLED_EXECUTIONS

#: 本运行方认的步骤 —— 与内置清单里的三个 `step_code` 一一对应。
#: **运行方只认这三个字面量**，收到别的一律由基类回失败壳。
#:
#: ⚠️ 现役编排（`definition-file-processing-ontology` 与 jonex_anything 那条）只用
#: `parse` + `compile`；`ingest` 留着**只服务改版前遗留的在途任务**（它们的子任务行
#: 已经固化在 `task_center.subtasks` 里，编排改了两步也拦不住那些行被派活）。
STEP_PARSE = "parse"
STEP_INGEST = "ingest"
STEP_COMPILE = "compile"
STEP_PUBLISH = "publish"
STEP_MANAGED_PUBLISH = "managed_publish"

#: 引用（`output_refs` / `input_refs`）里 `kind` 的**运行方前缀** = 本运行方在
#: `task_center.runner_definitions` 里的 `code`。任务中心是**多运行方**的，`kind` 不带
#: 前缀迟早和别人撞（谁都在切块）—— 协议层那两张枚举表就是按 `{前缀}.{资源}` 编的。
#: 定义在这个模块：看门狗（`task_watch_service`）已经依赖本模块，反过来 import 会成环。
REF_KIND_PREFIX = "knowledge_base"


def _to_engine_input_path(local_path: Optional[str]) -> Optional[str]:
    """把宿主输入根前缀换成引擎容器内的挂载点（仅「宿主 + 容器」混跑需要）。

    `JONEX_ANYTHING_INPUT_ROOT` 为空 = 宿主与容器同路径（全容器部署），原样返回。
    路径不在宿主根内时也原样返回，让引擎自己的越界守卫明确拒绝，而不是在这里
    悄悄拼出一个错误的路径。
    """
    if not local_path:
        return local_path
    engine_root = (os.getenv("JONEX_ANYTHING_INPUT_ROOT") or "").strip()
    host_root = (os.getenv("KB_INPUT_DIR") or "").strip()
    if not engine_root or not host_root:
        return local_path
    try:
        relative = os.path.relpath(local_path, host_root)
    except ValueError:  # Windows 跨盘符
        return local_path
    if relative.startswith(".."):
        return local_path
    return str(PurePosixPath(engine_root) / relative.replace("\\", "/"))


async def load_document_name(tenant_id: str, document_id: str) -> Optional[str]:
    """取这份文档的**文件名**（`input_refs` 的 `document_name` 的来源）。

    为什么不复用看门狗那个 `_doc_facts`：那一处顺带要算 backend / kb_type / 来源方式
    （建任务时确实都要），而这里**只要名字** —— 多算的那几项要么白算、要么再查一次库。
    单行读、不跨事务，也就没有「两次读之间文档被删」的顾虑（这里只读一次）。

    查不到（文档已删）回 `None`，由调用方兜（见 `build_input_refs`：回落成 `document_id`）。

    ⚠️ **读失败一律吞成 `None` + 告警**（写这条注释是为了让它别被"顺手"改成往上抛）：
    名字是**展示用**的，而调用它的两条路都在**上报**里 —— 为了一个展示字段把整条上报
    炸掉，等于让一次本来能收口的终态永远收不了口（任务挂到超时）。同一条口径见
    `_master_already_settled` 那句「探查失败不改行为」。
    """
    try:
        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id
            )
            return getattr(doc, "file_name", None) if doc is not None else None
    except Exception as exc:  # noqa: BLE001 —— 见 docstring：展示字段不阻塞上报
        logger.warning(
            "读文档名失败（input_refs 的名字回落成 document_id）: doc=%s err=%s",
            document_id,
            exc,
        )
        return None


def build_input_refs(
    *,
    knowledge_base_id: str,
    current_step: str,
    document_id: str,
    document_name: Optional[str],
) -> List[Dict[str, Any]]:
    """输入「**从哪儿来**」的引用（§4.2 ① 的 `input_refs`，2026-10-16 加）。

    与 `output_refs` 是**对称的两份**：那份说「这一步的成果去哪儿看」，这份说「这一步吃的
    是什么」。同样**由运行方填**（只有我们知道自己的输入对应哪个页面）、同样只有
    `kind` + `params`、不带地址，`kind` 带运行方前缀。

    按 `current_step` 分派（2026-10-16 用户拍板）：

      · `parse` / 遗留 `ingest` —— **1 条**：那份文档（`{前缀}.document`）；
      · `compile` —— **2 条**：文档 + 切片（`{前缀}.chunks`）。为什么要两条：编译这一步
        既要知道「编的是哪份文档」，也要能直接跳到「它吃的那批切片」；而切片正是上一步
        解析的产物（上一步的 `output_refs` 就是它）。
      · 其它步骤（认不出的）—— 不给入口（与产出那份的收尾口径一致：宁可不显示，
        也不给一个点进去 404 的按钮）。

    ⚠️ **`document_name` 拿不到时回落成 `document_id`**：协议层要求 `params` 的值是
    **非空标量**，占位名（空串 / `None`）会被**当场拒** —— 那等于我们自己把上报搞坏，
    比少显示一个名字严重得多。回落之后前端至少还能显示点什么。

    ⚠️ 放在本模块（而不是看门狗里）是因为**两处都要用**：看门狗的成功/失败上报，以及
    `remove_task` 那条「用户停止、运行方弃单」的失败上报 —— 而看门狗已经依赖本模块，
    公共函数只能待在依赖的**上游**这一侧。
    """
    if current_step not in (STEP_PARSE, STEP_INGEST, STEP_COMPILE):
        return []
    document = {
        "kind": f"{REF_KIND_PREFIX}.document",
        "params": {
            "knowledge_base_id": knowledge_base_id,
            "document_id": document_id,
            "document_name": document_name or document_id,
        },
    }
    if current_step in (STEP_PARSE, STEP_INGEST):
        return [document]
    # `compile`：文档 + 它吃的那批切片（切片 = 上一步解析的产出）。
    return [
        document,
        {
            "kind": f"{REF_KIND_PREFIX}.chunks",
            "params": {
                "knowledge_base_id": knowledge_base_id,
                "document_id": document_id,
            },
        },
    ]

#: 编排里的**节点 id**（`008_task_center.sql` 的预置定义段）—— 「重新解析 / 重新编译」
#: 靠它指认要重跑哪一步。
#:
#: ⚠️ **重跑一步按 `node_id` 寻址、不按 `step_code`**（`retry_subtask` 的契约：
#: 同一个 `step_code` 可以在编排里出现多次，`parse_1` / `parse_2` 都是 `parse`，
#: 能唯一指认一步的只有节点 id）。所以这里必须写死节点名，不能用 `step_code` 去拼。
#:
#: 名字来自平台级预置定义、且是**用户定的**（沿用 `parse`、不新加第四个步骤代号）：
#: 现役编排的节点是 `parse_1 → compile_1`（`ingest_1` 只剩改版前遗留的在途任务在用，
#: 不在 `_NODE_BY_STEP` 里 —— 它没有重跑入口，也不需要有）。断言只写在这一处 ——
#: 与 `008_task_center.sql` 的一致性由
#: `tests/unit/kb_integration/test_kb_task_runner_service.py` 直接从 SQL 文本里核对。
#:
#: ⚠️ 定义被改过（节点改名 / 增删）时，症状是**重跑一步被明确拒绝**（「节点不存在」），
#: 不是静默走错 —— 那正是 `retry_subtask` 按 `node_id` 寻址换来的好处，别把它改成
#: 「找不到就按 step_code 猜一个」。
NODE_PARSE = "parse_1"
NODE_INGEST = "ingest_1"  # 只服务改版前遗留的在途任务：没有重跑入口，故不在下面那张表里
NODE_COMPILE = "compile_1"

#: `step_code` → 节点名。**只列两个按钮用得到的那两步** —— 它们是对外入口
#: （重新解析 / 重新编译），另一步的补跑不存在。用 `dict` 而不是 `if/else`：
#: 漏一个取值会 `KeyError` 当场炸，而不是静默拼出一个不存在的节点名（那会被任务中心
#: 回「节点不存在」，错误信息指不到这里）。
_NODE_BY_STEP: Dict[str, str] = {
    STEP_PARSE: NODE_PARSE,
    STEP_COMPILE: NODE_COMPILE,
}


def node_id_for_step(step_code: str) -> str:
    """`step_code` → 编排里的节点名（`_NODE_BY_STEP` 是唯一事实来源）。"""
    try:
        return _NODE_BY_STEP[step_code]
    except KeyError:
        # 走不到：两个调用点传的都是字面量常量。留这一道是因为静默拼一个错的节点名
        # 会以「任务中心说节点不存在」的形式出现，与本模块毫无关系。
        raise InternalError(
            message=(
                f"步骤 {step_code!r} 没有对应的编排节点"
                f"（可选 {sorted(_NODE_BY_STEP)}）"
            ),
        ) from None

#: `insert` 那条路（`_submit_insert`）里各步对应的 atomic-rag 执行模式：
#: **键是 (步骤, 库类型)** —— 同一个 `parse` 在各类库上档位不同：
#:
#: - (`parse`, `lightrag`)   → `full`：解析 + 多模态 + **推切片**，一趟干完 —— 与接入任务
#:   中心之前的上传是同一个档位。个别切片推失败仍算整体成功（宽容）。
#: - (`parse`, `openkb`)     → `parse_only`：只解析出 `content.md`（**不推切片**、不写
#:   LightRAG），产物落共享卷喂给「知识编译」那一步。`backend=jonex_anything` 时
#:   不走这张表（引擎按 `artifact_kind="content_md"` 交付同一形状的产物）。
#: - (`parse`, `jonex_wiki`) → `parse_only`：同样只解析、不推切片、不写 LightRAG；
#:   **产物形状不同**（MinerU 结构化 `content_list.json`，不是重组过的 markdown）——
#:   这个差别由引擎按随请求下发的 `kb_type` 决定，这里只管档位。同样，`backend=
#:   jonex_anything` 时不走这张表（引擎按 `artifact_kind="content_list"` 交付）。
#: - (`ingest`, `lightrag`)  → `push_only`：只服务**改版前遗留的在途任务**。
#: - `compile` → 三类库都不走 `insert`：lightrag 走本体抽取（`ontology_only`）、
#:   openkb / jonex_wiki 各走自己的 Wiki 编译。
#:
#: ⚠️ **这张表只覆盖「上传」那一次解析**。lightrag 的同一个 `parse` 步在「重新解析」时
#: 发的是 `reparse_strict`（解析 + 删旧切片 + 推新切片，走 `_submit_reparse`）—— 判据是
#: 文档行上的 `tc_intent`。**两类 wiki 库都没有这个分叉**（它们不推切片）：都按
#: `backend` 走 `parse_only` 或 jxa `insert`（openkb 交付 `content_md`、jonex_wiki 交付
#: `content_list`；jonex_anything 链同样没有「严格重解析」档）—— 差异全在
#: `document_service` 那一侧：代次 +1、编译标 `stale`。
_INSERT_MODES: Dict[tuple, str] = {
    (STEP_PARSE, "lightrag"): "full",
    (STEP_PARSE, "openkb"): "parse_only",
    (STEP_PARSE, "jonex_wiki"): "parse_only",
    (STEP_INGEST, "lightrag"): "push_only",
}


def insert_mode_for(step_code: str, kb_type: str) -> str:
    """`(step_code, kb_type)` → atomic-rag 执行模式（`_INSERT_MODES` 是唯一事实来源）。

    取不到就**抛**，不猜一个档位：发错的症状是「切片没推」或「推了不该推的」，
    两者都不报错、只在查询时才浮出来。
    """
    try:
        return _INSERT_MODES[(step_code, kb_type)]
    except KeyError:
        raise InternalError(
            message=(
                f"{kb_type} 库的 {step_code!r} 步没有对应的执行模式"
                f"（可选 {sorted(_INSERT_MODES)}）"
            ),
        ) from None


#: 本运行方认的**库类型**（`kb_type`）。三类库全部接入：
#:   · `lightrag`   —— 页面上的「Ontology」，走 atomic-rag 那条链（或 jxa 那条，看开关）；
#:   · `openkb`     —— 页面上的「Ontology Wiki」，走 wiki 链（`parse_only` + Wiki 编译）；
#:     自 P4b 2026-10-17 起 `parse` 交给谁由 `backend` 定（`parse_only` 或 jxa
#:     `insert` + `content_md` 交付）；
#:   · `jonex_wiki` —— 页面上的「Jonex Wiki」，两步形状与 openkb 相同（parse + Wiki
#:     编译），差别是产物形状（`content_list.json` vs `content.md`）与编译入口 / 巡检
#:     各自一个（见下面那两个定义常量与 `_submit_jonex_wiki_compile`）；自 P3b
#:     2026-10-17 起 `parse` 交给谁同样由 `backend` 定（`parse_only` 或 jxa `insert` +
#:     `content_list` 交付）。
#: 域外的值进来一律显式拒 —— 拒比「按 lightrag 的模式去解析一个本该走 parse_only 的库」
#: 安全（那会把它的产物口径写坏）。
_KB_TYPE_LIGHTRAG = "lightrag"
_KB_TYPE_OPENKB = "openkb"
_KB_TYPE_JONEX_WIKI = "jonex_wiki"
SUPPORTED_KB_TYPES = (_KB_TYPE_LIGHTRAG, _KB_TYPE_OPENKB, _KB_TYPE_JONEX_WIKI)

#: 本链用的平台级编排定义（2026-11-18 起 **4 条合并为 1 条**）。
#:
#: 原来按库类型/引擎分成 4 条（Ontology / Ontology Wiki / Jonex Wiki / jonex_anything），
#: 但它们的编排内容完全相同（`parse_1 → compile_1`）；真正的类型分流在**运行方内部**
#: 按文档行上的 `kb_type` / `ingest_backend` 做（选哪个引擎、编译走哪条入口），
#: 与 `definition_id` 无关。合并后：
#:
#:   · 定义 id：`definition-kb-document-parse-compile`
#:   · 定义名：「知识库文档解析与编译」
#:
#: 上传路径与看门狗补交都只认这一个常量 —— 两处各写一遍的话，改 id 时漏掉的那一处
#: 会表现为「任务建不上」，而错误信息是任务中心那句「找不到编排定义」。
KB_DOCUMENT_DEFINITION_ID = "definition-kb-document-parse-compile"

#: 两个后端取值。**字面量与 `ingest_backend.VALID_BACKENDS` 一致**（那边是权威）。
_BACKEND_RAG = "rag"
_BACKEND_JONEX_ANYTHING = "jonex_anything"


def definition_for_kb_type(kb_type: str, backend: str) -> str:
    """按**库类型**（+ lightrag 的引擎开关）选编排定义 —— 现在只有一条。

    ⚠️ 仍保留 `kb_type` / `backend` 两个参数做**取值校验**：域外取值当场抛，
    不能静默提交到唯一那条定义上（否则一个新的库类型会被错误地「接进任务中心」，
    而运行方根本没有它的 handler）。合法取值全部返回同一份定义 id。
    """
    if kb_type not in SUPPORTED_KB_TYPES:
        raise InternalError(
            message=f"库类型 {kb_type!r} 还没接任务中心（可选 {sorted(SUPPORTED_KB_TYPES)}）",
        )
    definition_for_backend(backend)
    return KB_DOCUMENT_DEFINITION_ID


def definition_for_backend(backend: str) -> str:
    """把开关的取值翻成编排定义 id —— 合并后所有合法取值都指向同一条定义。

    保留这道取值校验：`ingest_backend.resolve_backend` 已经把过关，但看门狗补交
    那一路也调它；多一道兜底只会在配置真正出错时响亮报错，不会改变正确的行为。
    """
    if backend not in (_BACKEND_RAG, _BACKEND_JONEX_ANYTHING):
        # 走不到：`resolve_backend` 已经把取值校验过了。静默落到默认定义的后果要到
        # 「第一步按错的引擎发下游」才看得见 —— 而且是**配置**问题，不是调用方参数问题。
        raise InternalError(
            message=(
                f"KB_INGEST_BACKEND 取值 {backend!r} 没有对应的编排定义"
                f"（可选 {sorted((_BACKEND_RAG, _BACKEND_JONEX_ANYTHING))}）"
            ),
        ) from None
    return KB_DOCUMENT_DEFINITION_ID


#: 文档**来源方式**（`knowledge_documents.data_source_type` 的现役四值）→ **任务来源码**。
#:
#: ⚠️ **右边是协议层写死的枚举**（`jonex_core/task_protocol/models.py` 的
#: `TASK_SOURCES`），运行方不许自创；左边那四个字面量才是本模块自己的词汇
#: （`dtos/data_source.py` 的 `ACCESS_TYPES` 是同一套值）。两边对得上由
#: `tests/unit/kb_integration/test_kb_task_source_mapping.py` 那条「映射值 ∈
#: `TASK_SOURCES`」的用例钉住 —— 改了这里忘了改协议层，任务会一律提交不出去（1001）。
#:
#: **为什么不另存一列来表达来源**：`data_source_type` 是文档行上早就有的真实列
#: （统计已按它分组），四种接入方式与它**一一对应**；再存一份必然漂移。
_TASK_SOURCE_BY_ACCESS_TYPE = {
    "file": "knowledge_base.file.manual_upload",  # 手动上传（含 COS 预签名直传确认）
    "api": "knowledge_base.file.api_pull",  # API 接入：**我方出站**拉第三方 REST
    "api_push": "knowledge_base.file.api_push",  # API 开放：第三方**入站推送**
    "storage": "knowledge_base.file.storage_upload",  # 文件存储直连：MinIO / S3 出站拉
}


def task_source_for_access_type(access_type: Optional[str]) -> str:
    """把「文档来源方式」翻成协议层的「任务来源」码（提交任务时必须带上）。

    **域外取值一律抛**（照 `definition_for_kb_type` / `resolve_backend` 的同一条纪律）：
    静默挑一个默认来源，会把「这条任务到底从哪个入口来的」**记成假的** —— 而这一列
    存在的全部意义就是回答那个问题，记错比记不出来更坏。

    ⚠️ **空值（`None` / 空白）同样抛**：`upload_document` 给所有入库路径都写过
    `data_source_type`（手动上传那条也回落成 `file`），拿不到值说明是**装配错了**，
    不能当成「手动上传」蒙混过去。
    """
    try:
        return _TASK_SOURCE_BY_ACCESS_TYPE[(access_type or "").strip()]
    except KeyError:
        raise InternalError(
            message=(
                f"文档来源方式 {access_type!r} 没有对应的任务来源"
                f"（可选 {sorted(_TASK_SOURCE_BY_ACCESS_TYPE)}）"
            ),
        ) from None


def _ensure_task_runtime() -> None:
    """进程里没有任务运行时的话建一个。

    **为什么是「没有才建」**：`jonex_core.task_runtime.runtime` 的模块 docstring 要求
    「在应用启动入口建好，业务代码里不要随手 build」。但知识库的装配点做不到那一点 ——
    `capabilities/knowledge_base/api/__init__.py` 有一句**模块级**
    `_service = KnowledgeBaseService()`，它导入即执行、早于任何启动钩子，而
    `KnowledgeBaseService` 里就要构造本类（`RunnerBase.__init__` 会**当场**取运行时，
    取不到就抛 `TaskRuntimeNotBuiltError`，这是刻意设计的「早失败」）。

    所以这里退一步：**只补缺、不覆盖**。已经被别人（比如同进程的任务中心）建好就用它的 ——
    运行时是「谁建的不是关键、service_name 只进日志」的门面，复用没有副作用。
    """
    try:
        get_task_runtime()
    except TaskRuntimeNotBuiltError:
        build_task_runtime(service_name="knowledge_base")


def _is_transient_engine_error(exc: BaseException) -> bool:
    """下游引擎的瞬时故障（连接/超时）。

    ⚠️ **它只决定失败原因怎么措辞，不决定抛不抛**：2026-12-01 起下游提交失败一律
    **当场收口**（交还接管行 + 文档/编译状态落失败）。是否重试由任务中心按编排的
    `max_retries` 决定，但**内置知识库编排有意配 0**（见 `090_seed_data.sql` 的
    `version-kb-document-parse-compile-v3`）：提交失败即终局，不做编排级自动重试，
    重试由用户重新解析/重新编译触发。从前这里用来「抛出 → 传送层判 DELIVERY_UNKNOWN
    重发」，但 `RunnerBase.execute` 会先兜住异常，那条路实际不生效，还跳过了失败收尾。
    """
    import httpx

    if isinstance(exc, (httpx.TransportError, ConnectionError, TimeoutError, OSError)):
        return True
    text = str(exc).lower()
    return any(
        key in text
        for key in (
            "connection", "timed out", "timeout", "connection refused",
            "connect error", "temporarily unavailable", "502", "503", "504",
        )
    )


class TaskRunnerService(RunnerBase):
    """运行方：把编排里发过来的每一步转成一次下游调用（atomic-rag / jonex_anything）。"""

    runner_code = "knowledge_base"

    def __init__(self, runtime=None, registry=None) -> None:
        # 装配顺序要紧：`super().__init__` 会立刻取进程单例，所以先补缺。
        _ensure_task_runtime()
        # ⚠️ **`registry` 必须给持久实现**（默认给的是内存实现：重启与多副本都失效 →
        # 重派会重复建下游任务）。真正的兜底是 `KnowledgeBaseCapability.initialize()`
        # 里那句 `registry.persistent` 自检 —— 那里没通过会拒绝启动。
        super().__init__(runtime=runtime, registry=registry)

    # ========================================================
    # §4.1 ① 派活：登记三个步骤
    # ========================================================

    def handlers(self) -> Dict[str, Callable[[ExecutionDispatch], Awaitable[ApiResponse]]]:
        """**每次派活都会调一次**，所以返回字面量 dict、不在里面查库（基类的要求）。

        `ingest` 留着**只服务改版前遗留的在途任务**（现役两条编排都只有 `parse` +
        `compile`）。删掉它的症状不是报错而是**那些遗留任务这一步回失败壳被就地判死**
        —— 它们本来能跑完，只是排在改版之后。
        """
        return {
            STEP_PARSE: self._on_parse,
            STEP_INGEST: self._on_ingest,
            STEP_COMPILE: self._on_compile,
            STEP_PUBLISH: self._on_publish,
            "table_parse": self._on_table_parse,
            "table_profile": self._on_table_profile,
            "table_curate": self._on_table_curate,
            "table_publish": self._on_publish,
            STEP_MANAGED_PUBLISH: self._on_managed_publish,
        }

    async def _on_parse(self, execution: ExecutionDispatch) -> ApiResponse:
        return await self._handle_step(execution, STEP_PARSE)

    async def _on_ingest(self, execution: ExecutionDispatch) -> ApiResponse:
        return await self._handle_step(execution, STEP_INGEST)

    async def _on_compile(self, execution: ExecutionDispatch) -> ApiResponse:
        return await self._handle_step(execution, STEP_COMPILE)

    def _schedule_long_step(self, coro: Awaitable[Any]) -> asyncio.Task:
        """调度长步骤后台任务（强引用住，任务结束自动移除）。"""
        task = asyncio.create_task(coro)
        _LONG_STEP_BACKGROUND_TASKS.add(task)
        task.add_done_callback(_LONG_STEP_BACKGROUND_TASKS.discard)
        return task

    async def _validate_scope_in_session(
        self,
        session: Any,
        tenant_id: str,
        space_id: str,
        *,
        knowledge_base_id: str,
        document_id: Optional[str] = None,
        batch_id: Optional[str] = None,
    ) -> Optional[ApiResponse]:
        """在给定会话里核对目标知识库/文档/批次都属于任务的执行空间。"""
        space_id = str(space_id or "").strip()
        if not space_id:
            return ApiResponse.fail("任务缺少空间信息，拒绝操作知识库资源")
        kb_id = str(knowledge_base_id or "").strip()
        if not kb_id:
            return ApiResponse.fail("任务缺少 knowledge_base_id")
        kb = await KnowledgeInfoRepository(session).get_by_id(kb_id, tenant_id)
        if kb is None:
            return ApiResponse.fail(
                translate(
                    "err.kb.task_center.kb_not_found",
                    params={"knowledge_id": kb_id},
                    fallback=f"知识库 {kb_id} 不存在",
                )
            )
        kb_space = str(getattr(kb, "space_id", None) or "")
        if kb_space != space_id:
            return ApiResponse.fail(
                translate(
                    "err.kb.task_center.target_space_mismatch",
                    params={
                        "resource_type": "knowledge_base",
                        "resource_id": kb_id,
                        "resource_space_id": kb_space,
                        "task_space_id": space_id,
                    },
                    fallback=(
                        f"知识库 {kb_id} 属于空间 {kb_space}，"
                        f"与任务执行空间 {space_id} 不一致"
                    ),
                )
            )
        if document_id:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id
            )
            if doc is None or bool(getattr(doc, "is_deleted", False)):
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.document_not_found",
                        params={"document_id": document_id},
                        fallback=f"文档 {document_id} 不存在或已删除",
                    )
                )
            doc_kb = str(getattr(doc, "knowledge_base_id", "") or "")
            if doc_kb != kb_id:
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.document_kb_mismatch",
                        params={"document_id": document_id, "knowledge_id": kb_id},
                        fallback=f"文档 {document_id} 不属于知识库 {kb_id}",
                    )
                )
        if batch_id:
            batch = await KbManagedIngestionBatchRepository(session).get_by_id(
                batch_id, tenant_id
            )
            if batch is None:
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.batch_not_found",
                        params={"batch_id": batch_id},
                        fallback=f"受管入湖批次 {batch_id} 不存在",
                    )
                )
            batch_kb = str(getattr(batch, "knowledge_base_id", "") or "")
            if batch_kb != kb_id:
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.batch_kb_mismatch",
                        params={"batch_id": batch_id, "knowledge_id": kb_id},
                        fallback=f"批次 {batch_id} 不属于知识库 {kb_id}",
                    )
                )
            batch_space = str(getattr(batch, "space_id", None) or "")
            if batch_space and batch_space != space_id:
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.target_space_mismatch",
                        params={
                            "resource_type": "managed_batch",
                            "resource_id": batch_id,
                            "resource_space_id": batch_space,
                            "task_space_id": space_id,
                        },
                        fallback=(
                            f"受管入湖批次 {batch_id} 属于空间 {batch_space}，"
                            f"与任务执行空间 {space_id} 不一致"
                        ),
                    )
                )
        return None

    async def _validate_target_scope(
        self,
        ctx,
        execution: ExecutionDispatch,
        *,
        knowledge_base_id: str,
        document_id: Optional[str] = None,
        batch_id: Optional[str] = None,
    ) -> Optional[ApiResponse]:
        """运行方 handler 的第二道空间校验：资源空间必须等于 execution.space_id。"""
        tenant_id = require_tenant(ctx.tenant_id)
        space_id = str(
            getattr(execution, "space_id", None)
            or getattr(ctx, "space_id", None)
            or ""
        ).strip()
        async with get_db_session() as session:
            return await self._validate_scope_in_session(
                session,
                tenant_id,
                space_id,
                knowledge_base_id=knowledge_base_id,
                document_id=document_id,
                batch_id=batch_id,
            )

    async def _dispatch_long_step(
        self,
        ctx,
        execution: ExecutionDispatch,
        work: Callable[[], Awaitable[dict]],
        *,
        label: str,
    ) -> ApiResponse:
        """长步骤统一入口：写 running 标记 + 排后台执行 + 立即回 `ok`。

        发布 / 表格 / 受管入湖都要跑几分钟，不能在派活 handler 里同步等完：
        派活读超时只有 `TASK_CENTER_RUNNER_TIMEOUT`（默认 30 秒），超时会被判
        `DELIVERY_UNKNOWN` 重发并拖住调度循环；而对账查询在 120 秒后会来问，
        运行中没有终态缓存 + 没有接管行会答 `UNKNOWN` 被误判失败/重试。
        所以 handler 只做入参校验，真正的执行放到后台协程；完成/失败都在后台写
        Redis 状态并上报终态，`query_step_status` 据此回答 `running`/终态。
        """
        await self._mark_step_running(ctx.execution_id, step=execution.step_code)
        _remember_long_step_active(ctx.tenant_id, execution.task_id, ctx.execution_id)

        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(_LONG_STEP_HEARTBEAT_SEC)
                try:
                    from jonex_core.common.cache import CacheUtil

                    await CacheUtil.set(
                        self._step_report_key(ctx.execution_id),
                        json.dumps(
                            {"status": "running", "step": execution.step_code},
                            ensure_ascii=False,
                        ),
                        expire=_LONG_STEP_RUNNING_TTL,
                    )
                except Exception as exc:  # noqa: BLE001 — 心跳失败仍由短 TTL 兜底
                    logger.warning(
                        "长步骤运行心跳失败 execution=%s err=%s",
                        ctx.execution_id, exc,
                    )

        async def _run() -> None:
            heartbeat_task = asyncio.create_task(_heartbeat())
            try:
                if is_long_step_cancelled(ctx.execution_id):
                    raise RuntimeError(f"{label} 已取消（任务停止/删除）")
                try:
                    outputs = await work()
                except asyncio.CancelledError:
                    message = f"{label} 已取消（服务关闭）"[:1000]
                    logger.warning(
                        "长步骤后台任务被取消: step=%s task=%s execution=%s",
                        execution.step_code, execution.task_id, ctx.execution_id,
                    )
                    try:
                        await self._store_table_step_failure(ctx.execution_id, message)
                    except Exception:  # noqa: BLE001
                        logger.exception("长步骤取消失败态写入出错: execution=%s", ctx.execution_id)
                    try:
                        from jonex_core.task_runtime import TerminalReport, get_task_runtime

                        await get_task_runtime().report_terminal(
                            ctx, TerminalReport.failed(message)
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("长步骤取消失败上报出错: execution=%s", ctx.execution_id)
                    raise
                except Exception as exc:  # noqa: BLE001
                    message = str(exc).strip()[:1000] or f"{label} 执行失败"
                    logger.exception(
                        "长步骤后台执行失败: step=%s task=%s execution=%s",
                        execution.step_code, execution.task_id, ctx.execution_id,
                    )
                    try:
                        await self._report_table_step_failure(ctx, execution, message)
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "长步骤失败上报出错: execution=%s", ctx.execution_id,
                        )
                    return
                try:
                    await self._report_table_step(ctx, execution, outputs)
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "长步骤成功上报出错: execution=%s", ctx.execution_id,
                    )
            finally:
                heartbeat_task.cancel()
                with suppress(BaseException):
                    await heartbeat_task
                _forget_long_step_active(ctx.tenant_id, execution.task_id, ctx.execution_id)

        self._schedule_long_step(_run())
        return ApiResponse.ok()

    async def _on_publish(self, execution: ExecutionDispatch) -> ApiResponse:
        """Task Center 发布步骤：校验后转后台执行，立即回执受理。"""
        ctx = require_execution_context()
        inputs = dict(execution.inputs or {})
        document_id = str(inputs.get("document_id") or "").strip()
        knowledge_base_id = str(inputs.get("knowledge_base_id") or "").strip()
        if not document_id or not knowledge_base_id:
            return ApiResponse.fail(
                "发布任务缺少 document_id / knowledge_base_id",
            )
        try:
            table_index = (
                None
                if inputs.get("table_index") is None
                else int(inputs.get("table_index"))
            )
            sheet_index = int(inputs.get("sheet_index") or 0)
        except (TypeError, ValueError):
            return ApiResponse.fail("发布任务的 table_index / sheet_index 必须是整数")
        rejected = await self._validate_target_scope(
            ctx,
            execution,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
        )
        if rejected is not None:
            return rejected

        async def _work() -> dict:
            from .structured_data_asset_service import StructuredDataAssetService

            service = StructuredDataAssetService()
            if table_index is None:
                result = await service.auto_publish_document(
                    ctx.tenant_id, knowledge_base_id, document_id,
                    execution_id=ctx.execution_id,
                    task_id=execution.task_id,
                    allow_large=True,
                )
                return {
                    "published": len(result.get("published") or []),
                    "skipped": len(result.get("skipped") or []),
                }
            result = await service.publish(
                ctx.tenant_id, knowledge_base_id, document_id,
                table_index,
                sheet_index=sheet_index,
                expected_spec_hash=str(
                    inputs.get("expected_spec_hash") or ""
                ),
                confirmed=True,
                transform=inputs.get("transform"),
                allow_async=False,
                allow_large=True,
                execution_id=ctx.execution_id,
                task_id=execution.task_id,
            )
            if not result.get("ok"):
                raise RuntimeError(
                    str(result.get("reason") or result.get("reason_code")
                        or "语义表发布失败")
                )
            return {"published": 1, "skipped": 0}

        return await self._dispatch_long_step(ctx, execution, _work, label="publish")

    async def _on_managed_publish(self, execution: ExecutionDispatch) -> ApiResponse:
        """外部 PostgreSQL 受管入湖：校验后转后台执行，立即回执受理。"""
        ctx = require_execution_context()
        inputs = dict(execution.inputs or {})
        batch_id = str(inputs.get("batch_id") or "").strip()
        knowledge_base_id = str(inputs.get("knowledge_base_id") or "").strip()
        if not batch_id or not knowledge_base_id:
            return ApiResponse.fail(
                "受管入湖任务缺少 batch_id / knowledge_base_id")
        rejected = await self._validate_target_scope(
            ctx,
            execution,
            knowledge_base_id=knowledge_base_id,
            batch_id=batch_id,
        )
        if rejected is not None:
            return rejected

        async def _work() -> dict:
            from .managed_semantic_ingestion_service import (
                ManagedSemanticIngestionService,
            )

            return await ManagedSemanticIngestionService().run_batch(
                ctx.tenant_id, batch_id,
                execution_id=ctx.execution_id,
                task_id=execution.task_id,
            )

        return await self._dispatch_long_step(
            ctx, execution, _work, label="managed_publish"
        )

    @staticmethod
    def _step_report_key(execution_id: str) -> str:
        return f"kb:task-step-report:{execution_id}"

    @staticmethod
    def _remember_long_step_state(execution_id: str, payload: dict) -> None:
        if execution_id in _LONG_STEP_LOCAL_STATES:
            _LONG_STEP_LOCAL_STATES[execution_id] = payload
            _LONG_STEP_LOCAL_STATES.move_to_end(execution_id)
            return
        if len(_LONG_STEP_LOCAL_STATES) >= _LONG_STEP_LOCAL_MAX:
            _LONG_STEP_LOCAL_STATES.popitem(last=False)
        _LONG_STEP_LOCAL_STATES[execution_id] = payload

    async def _mark_step_running(self, execution_id: str, *, step: str = "") -> None:
        """长步骤一开始就写运行标记，对账查询据此答 `running`（而非 `unknown`）。"""
        self._remember_long_step_state(execution_id, {"status": "running", "step": step})
        try:
            from jonex_core.common.cache import CacheUtil

            await CacheUtil.set(
                self._step_report_key(execution_id),
                json.dumps(
                    {"status": "running", "step": step},
                    ensure_ascii=False,
                ),
                expire=_LONG_STEP_RUNNING_TTL,
            )
        except Exception as exc:  # noqa: BLE001 — 缓存只是观测，不阻断执行
            logger.warning(
                "长步骤运行标记缓存失败 execution=%s err=%s", execution_id, exc,
            )

    async def _store_table_step_report(self, execution_id: str, outputs: dict) -> None:
        """终态上报的本地副本：上报若连续失败，任务中心 query_step_status 仍能拉到。"""
        self._remember_long_step_state(
            execution_id, {"status": "success", "outputs": outputs}
        )
        try:
            from jonex_core.common.cache import CacheUtil

            await CacheUtil.set(
                self._step_report_key(execution_id),
                json.dumps(
                    {"status": "success", "outputs": outputs},
                    ensure_ascii=False,
                ),
                expire=86400,
            )
        except Exception as exc:  # noqa: BLE001 — Redis 只是兜底，不阻断上报
            logger.warning("表格步骤终态缓存失败 execution=%s err=%s", execution_id, exc)

    async def _store_table_step_failure(
        self, execution_id: str, error_message: str,
    ) -> None:
        """失败终态本地副本：对账查询在推式上报丢失时也能拿到失败结论。"""
        self._remember_long_step_state(
            execution_id, {"status": "failed", "error_message": error_message}
        )
        try:
            from jonex_core.common.cache import CacheUtil

            await CacheUtil.set(
                self._step_report_key(execution_id),
                json.dumps(
                    {"status": "failed", "error_message": error_message},
                    ensure_ascii=False,
                ),
                expire=86400,
            )
        except Exception as exc:  # noqa: BLE001 — Redis 只是兜底，不阻断上报
            logger.warning("表格步骤失败终态缓存失败 execution=%s err=%s", execution_id, exc)

    async def _report_table_step(
        self, ctx, execution: ExecutionDispatch, outputs: dict,
    ) -> ApiResponse:
        from jonex_core.task_protocol.results import TerminalSubmitDisposition
        from jonex_core.task_runtime import TerminalReport, get_task_runtime

        await self._store_table_step_report(ctx.execution_id, outputs)
        reported = await get_task_runtime().report_terminal(
            ctx, TerminalReport.success(outputs),
        )
        if reported.disposition is not TerminalSubmitDisposition.DURABLY_ACCEPTED:
            logger.warning(
                "表格发布步骤终态上报未被持久受理: task=%s step=%s execution=%s disposition=%s",
                execution.task_id, execution.step_code, ctx.execution_id,
                reported.disposition,
            )
        return ApiResponse.ok()

    async def _report_table_step_failure(
        self, ctx, execution: ExecutionDispatch, error_message: str,
    ) -> ApiResponse:
        from jonex_core.task_protocol.results import TerminalSubmitDisposition
        from jonex_core.task_runtime import TerminalReport, get_task_runtime

        await self._store_table_step_failure(ctx.execution_id, error_message)
        reported = await get_task_runtime().report_terminal(
            ctx, TerminalReport.failed(error_message),
        )
        if reported.disposition is not TerminalSubmitDisposition.DURABLY_ACCEPTED:
            logger.warning(
                "表格发布步骤失败上报未被持久受理: task=%s step=%s execution=%s disposition=%s",
                execution.task_id, execution.step_code, ctx.execution_id,
                reported.disposition,
            )
        return ApiResponse.ok()

    async def _table_step_inputs(
        self, execution: ExecutionDispatch,
    ) -> tuple[Any, str, str, Optional[int], Optional[dict]] | ApiResponse:
        ctx = require_execution_context()
        inputs = dict(execution.inputs or {})
        document_id = str(inputs.get("document_id") or "").strip()
        knowledge_base_id = str(inputs.get("knowledge_base_id") or "").strip()
        if not document_id or not knowledge_base_id:
            return ApiResponse.fail(
                "表格发布步骤缺少 document_id / knowledge_base_id",
            )
        table_index = inputs.get("table_index")
        if table_index is not None:
            table_index = int(table_index)
        rejected = await self._validate_target_scope(
            ctx,
            execution,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
        )
        if rejected is not None:
            return rejected
        return (
            ctx, document_id, knowledge_base_id, table_index,
            inputs.get("transform"),
        )

    async def _on_table_parse(self, execution: ExecutionDispatch) -> ApiResponse:
        prepared = await self._table_step_inputs(execution)
        if isinstance(prepared, ApiResponse):
            return prepared
        ctx, document_id, kb_id, _table_index, _transform = prepared

        async def _work() -> dict:
            from .structured_data_asset_service import StructuredDataAssetService

            source = await StructuredDataAssetService().ensure_table_documents(
                ctx.tenant_id, kb_id, document_id,
                execution_id=ctx.execution_id,
            )
            return {
                "document_count": len(source.get("documents") or []),
                "cache_hit": bool(source.get("cache_hit")),
                "source_hash": str(source.get("source_hash") or ""),
            }

        return await self._dispatch_long_step(
            ctx, execution, _work, label="table_parse"
        )

    async def _on_table_profile(self, execution: ExecutionDispatch) -> ApiResponse:
        prepared = await self._table_step_inputs(execution)
        if isinstance(prepared, ApiResponse):
            return prepared
        ctx, document_id, kb_id, table_index, _transform = prepared

        async def _work() -> dict:
            from .structured_data_asset_service import StructuredDataAssetService

            result = await StructuredDataAssetService().profile_documents(
                ctx.tenant_id, kb_id, document_id, table_index=table_index,
                execution_id=ctx.execution_id,
            )
            return {
                "table_count": int(result.get("table_count") or 0),
                "pending_count": int(result.get("pending_count") or 0),
                "convertible_count": int(result.get("convertible_count") or 0),
            }

        return await self._dispatch_long_step(
            ctx, execution, _work, label="table_profile"
        )

    async def _on_table_curate(self, execution: ExecutionDispatch) -> ApiResponse:
        prepared = await self._table_step_inputs(execution)
        if isinstance(prepared, ApiResponse):
            return prepared
        ctx, document_id, kb_id, table_index, transform = prepared

        async def _work() -> dict:
            from .structured_data_asset_service import StructuredDataAssetService

            result = await StructuredDataAssetService().curate_documents(
                ctx.tenant_id, kb_id, document_id,
                table_index=table_index, transform=transform,
                execution_id=ctx.execution_id,
            )
            return {
                "table_count": int(result.get("table_count") or 0),
                "blocked_count": int(result.get("blocked_count") or 0),
                "spec_hash": str(result.get("spec_hash") or ""),
            }

        return await self._dispatch_long_step(
            ctx, execution, _work, label="table_curate"
        )

    # ========================================================
    # 三个 handler 的公共骨架
    # ========================================================

    async def _handle_step(
        self, execution: ExecutionDispatch, step_code: str
    ) -> ApiResponse:
        ctx = require_execution_context()
        # 身份只从执行上下文取（它是 `_on_execute` 从派活报文构造、由
        # `acquire_execution` 绑进来的那一份），不从 `data` 里另拼一份。
        tenant_id = require_tenant(ctx.tenant_id)

        # ── 第一段事务：校验 + 记「本步开始」──
        # 单独一段是有意的：① 记账必须在调 atomic-rag **之前**提交（看门狗的计时起点
        # 不能晚于下游任务的存在）；② 不能让一笔事务跨越那个 HTTP 调用、白占连接。
        snapshot = await self._prepare_step(execution, step_code, tenant_id)
        if isinstance(snapshot, ApiResponse):
            return snapshot  # 校验没过，回的是显式拒

        # ── 第二段：发下游（事务已提交，这里不持有任何 DB 连接）──
        try:
            rag_task_id = await self._submit_downstream(step_code, snapshot)
        except Exception as exc:  # noqa: BLE001
            # 下游没送到 → **两边都失败**：
            #   · 知识库这边：当场交还接管行、把失败落到文档/编译状态轴上，并回显式拒；
            #   · 任务中心那边：按 REJECTED 判死，再按编排配置的 `max_retries` 决定重试
            #     （重试由任务中心新开一次运行承担，与运行方无关）。**内置知识库编排
            #     有意配 `max_retries=0`**，所以现役配置下这条路径就是终局：重试＝用户
            #     重新解析/重新编译，不是平台自动重跑。
            #
            # ⚠️ **不再 raise**。从前瞬时故障会抛出、想让传送层判 `DELIVERY_UNKNOWN`
            # 重发，但 `RunnerBase.execute` 的 `except Exception` 会先把它兜成失败壳
            # —— 那条「重发」设计实际不生效，反而跳过了下面的失败收尾，文档卡在
            # `PARSING` 直到看门狗 10 分钟后才解开。现在把重试整个交给任务中心的
            # attempt 机制，失败原因也能完整落到这一步与文档上。
            transient = _is_transient_engine_error(exc)
            error_code = (
                "err.kb.task_center.downstream_unreachable"
                if transient
                else "err.kb.task_center.downstream_submit_failed"
            )
            error_params = {"step": step_code, "error": str(exc)[:500]}
            err_text = translate(
                error_code,
                params=error_params,
                fallback=(
                    f"{step_code} 步骤连接下游引擎失败（瞬时故障）：{exc}"
                    if transient
                    else f"{step_code} 步骤未能提交下游任务：{exc}"
                ),
            )
            if transient:
                logger.warning(
                    "任务中心 %s 步提交下游遇到瞬时故障（按失败收口；内置编排 max_retries=0，不自动重试）: "
                    "doc=%s execution=%s err=%s",
                    step_code, snapshot.document_id, ctx.execution_id, exc,
                )
            else:
                logger.exception(
                    "任务中心 %s 步提交下游失败: doc=%s execution=%s",
                    step_code, snapshot.document_id, ctx.execution_id,
                )
            async with get_db_session() as session:
                # **先 CAS 交还，命中才写文档**：出站可能耗时数十秒，期间新执行
                # 可能已经接手这张卡并重置了文档。旧执行的失败不能把新执行正在
                # 解析的文档标成 FAILED —— 交还落空 = 这张卡已不属于我。
                released = False
                try:
                    released = await TaskCenterDocumentRepository(session).mark_released(
                        snapshot.document_id,
                        # **只拆自己这一单**：出站可能耗时数十秒，期间任务可能被停止、
                        # 用户重试、新一次派活以另一个 execution_id 接手这张卡。
                        # 不比对的话，旧执行的失败会把新执行的接管行一起交还掉。
                        expect_execution_id=ctx.execution_id,
                        error_message=err_text[:2000],
                        # 失败报文（代号 + 参数一并存，读侧按语言渲染）。
                        report={
                            "status": "failed",
                            "error_message": err_text[:2000],
                            "error_code": error_code,
                            "error_params": error_params,
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "任务中心 %s 步失败后交还接管行没成功: doc=%s",
                        step_code, snapshot.document_id, exc_info=True,
                    )
                if released:
                    await self._mark_doc_submit_failed(
                        session,
                        snapshot=snapshot,
                        step_code=step_code,
                        error_code=error_code,
                        error_params=error_params,
                        err_text=err_text,
                    )
            return ApiResponse.fail(
                translate(error_code, params=error_params, fallback=err_text)
            )

        # ── 第三段事务：回写下游任务号 ──
        if (step_code == STEP_COMPILE and snapshot.kb_type == _KB_TYPE_JONEX_WIKI
                and rag_task_id is None):
            # Accepted durably, but no engine task exists until the KB window closes.
            # The watch binds the eventual real task id and reports its real result.
            return ApiResponse.ok()
        async with get_db_session() as session:
            written = await TaskCenterDocumentRepository(session).set_rag_task_id(
                snapshot.document_id,
                execution_id=ctx.execution_id,
                rag_task_id=rag_task_id,
            )
        if not written:
            # 回写落空 = 在发下游那次 HTTP 的宽度里，这一行被 release 了、或换了执行编号
            # （`remove_task` / 看门狗判死 / 另一次执行接手）。仓储的 docstring 明写这时
            # 「那意味着下游任务是个没人认领的产物，调用方应当放弃继续推进这一步，
            # **而不是把它当成成功**」。
            # ⚠️ 必须回**显式拒**、不能回 `ok()`：回 ok 等于告诉基类「这次受理成立了」，
            # 它就不会撤销执行登记 —— 于是 ① 同一个 `execution_id` 的登记被**永久占住**
            # （管理方重派全被 `ALREADY_TAKEN` 挡回、一个字都不做就回成功，那个子任务
            # 一直挂到编排超时）；② 下游那个**真建出来了**的任务没人认领（接管行已
            # released、`list_active` 扫不到它），既不推进也不判死，还白扣配额。
            # **这里不调 `mark_released`**：行可能已经属于另一次执行（state 仍是
            # `managed`、`execution_id` 换成了别人），按 document_id 释放会把别人的活拆掉。
            logger.warning(
                "任务中心 %s 步回写下游任务号落空（接管行已交还或已换执行）: "
                "doc=%s execution=%s rag_task=%s",
                step_code, snapshot.document_id, ctx.execution_id, rag_task_id,
            )
            return ApiResponse.fail(
                translate(
                    "err.kb.task_center.downstream_unclaimed",
                    params={"step": step_code, "rag_task_id": rag_task_id},
                    fallback=(
                        f"{step_code} 步骤的下游任务 {rag_task_id} 无人认领："
                        f"接管记录已交还或已被另一次执行接手"
                    ),
                )
            )
        logger.info(
            "任务中心 %s 步已投递: doc=%s kb=%s execution=%s rag_task=%s",
            step_code, snapshot.document_id, snapshot.knowledge_base_id,
            ctx.execution_id, rag_task_id,
        )
        # **这一步的终态不在这里报**（见模块 docstring）：回 ok 的含义是「我收下了」。
        return ApiResponse.ok()

    async def _rearm_after_console_retry(
        self,
        session: Any,
        *,
        row: Any,
        execution: ExecutionDispatch,
        step_code: str,
        tenant_id: str,
    ) -> Optional[ApiResponse]:
        """任务中心的「**任务重试**」：把已交还的接管行就地重新武装，并按「重新解析」重置文档行。

        ## 为什么要在这里做

        接管行是运行方判断「这一步该不该受理」的**唯一凭据**，而它被**任何一条收口出口**
        写成 `released`（跑完 / 判死 / 用户停止 / 任务被删）。任务中心的「任务重试」
        （`task.console_task_retry`）是**整条任务原地重跑**：它重置自己的子任务、重新派活，
        但**一个字都不碰这张表、也不出站通知运行方**（对比 `stop_task` 会 `_notify_stopped`）。
        于是重跑后的第一枪必然撞上 `released` → 被老口径当场拒（
        `err.kb.task_center.takeover_closed`），任务从 success 变成 failed。

        ⚠️ **不只是「停过的」**：上传成功后接管行本来就是 `released` —— 三类库
        （`lightrag` / `openkb` / `jonex_wiki`）的**任何**文档点它都会这样。两个按钮
        （重新解析 / 重新编译）不受影响：它们走 `rearm_for_rerun` 先武装再请重跑。

        ## 判据为什么够用

        「`released` + 这条 `task_id` 又来派活」= 这条任务又被跑起来了。别的可能：
        · **任务被删**（`remove_task` 也把行写成 `released`）—— 但它不再派活；
        · **用户点停止**（`task_stopped` 同）—— 任务已收成 `failed`，也不再派活。
        所以派活本身就是「这条任务在跑」的证据，不需要再向管理方查一次。

        ## 顺序与事务

        「武装接管行 + 重置文档行」**必须与后面的 `begin_step` 同一次提交**（`session`
        是调用方那一笔事务）：
        · 分开提交的话，中间崩一下会留下「接管行说重跑、文档行还是上一轮的终态」——
          而**上一轮的 `ontology_status=READY` 会让 `compile` 步当场判成功**（假成功）；
        · 更要紧的是 `begin_step` 自带 `state IN 在途` 的 CAS：武装与它之间只要被别人
          插进来，这次派活就没有落点了。

        ## 只做「武装」这一件事 —— **不在这里动文档行**

        后面那几道闸门（派活报文与接管行交叉核对 / 文档还在不在 / 库类型对不对）
        全是主流程**已经有的**，让它们照常跑：它们回绝时会「**先交还再拒**」，
        而那时行已经是 `managed`、正好被交还回去，净效果与「行本来就是 `released`」
        一模一样（文档行一个字没动）。文档行的重置排在**所有这些闸门之后**
        —— 即 `begin_step` 成功之后（见 `_reset_document_after_console_retry`）。
        排在前面的话，任何一条回绝路径都会留下「文档说在重解析、却没有任何人在跑」的
        假状态（接管行在途、文档 `parsing`、任务中心那边那一步却是失败的）。

        返回 `None` = 武装好了、**继续走主流程**（后面还有那几道闸门要过）；
        返回 `ApiResponse` = 明确拒绝（CAS 没抢到）。
        """
        # 抢 CAS 把接管行拿回来。`rearm_for_step` 的条件是 `state='released'` ——
        # 它就是这次处置的**并发安全闸**：抢不到说明这行在「读到写」之间被别处动过
        # （另一次上传接管了它 / 任务被删了 / 又回到在途），按老口径明确拒绝。
        # `clear_handled=True`：上一轮的收口痕迹必须清（见仓储那处的两条理由）。
        armed = await TaskCenterDocumentRepository(session).rearm_for_step(
            row.document_id,
            tenant_id=tenant_id,
            task_id=row.task_id,
            step_code=step_code,
            clear_handled=True,
        )
        if not armed:
            return ApiResponse.fail(
                translate(
                    "err.kb.task_center.takeover_closed",
                    params={"task_id": execution.task_id, "state": "<changed>"},
                    fallback=f"任务 {execution.task_id} 的接管记录已变更，不再受理这一步",
                )
            )
        return None

    async def _reset_document_after_console_retry(
        self,
        session: Any,
        *,
        doc: Any,
        step_code: str,
        kb_type: str,
        task_id: str,
        document_id: str,
    ) -> None:
        """「任务重试」受理之后：按步骤重置文档行。

        - `parse`：与用户点「重新解析」共用 `reset_document_for_rerun`；
        - `compile` + jonex_wiki：用户明确要求重编时把 `compiled` 重置为 `stale`，
          否则 `queue_task_compile` 的「晚到步骤」捷径会把重试变成静默空跑。
          文档整体状态与代次不动（切片仍是上一代）。
        - 其他步骤：文档行一个字不动。

        **调用点排在 `begin_step` 成功之后**（理由见 `_rearm_after_console_retry`
        与那里的调用点注释）—— 到这一步为止，闸门全过了、这次派活真的成立了。
        """
        from .kb_type_service import LLM_WIKI_TYPES

        if step_code == STEP_COMPILE and kb_type == _KB_TYPE_JONEX_WIKI:
            if getattr(doc, "llm_wiki_compile_status", None) == "compiled":
                from .jonex_wiki_service import reset_jonex_wiki_compile_state

                reset_jonex_wiki_compile_state(doc)
                await session.flush()
                logger.warning(
                    "任务重试：compile 步显式重编，已把 compiled 文档重置为 stale: "
                    "doc=%s task=%s",
                    document_id, task_id,
                )
            return

        if step_code != STEP_PARSE:
            # 重跑的第一步**不是** `parse`：文档行一个字不动。
            #
            # 为什么不动：`reset_document_for_rerun` 会**把代次 +1** = 「重新解析」的语义，
            # 而它必须与「第一步会重推切片」配套（引擎按代次 fencing 掉在途的旧结果）。
            # 单独重跑 `compile` 时切片还是上一代推的，代次 +1 会让那份**正在被用的**
            # 切片被判成过期产物 —— 那是静默的数据损坏，比「这步跑不出想要的结果」糟得多。
            # 实际路径上走不到这里（「任务重试」的第一枪永远是 `parse_1`，它跑完会把行交回
            # `managed`，后面的 `compile` 就进不了那道闸）—— 留着是因为**编排定义是数据、
            # 可以被改**，猜不得。
            logger.warning(
                "任务重试：重跑的第一步是 %s（不是 parse）—— 只重新武装接管行、不动文档行: "
                "doc=%s task=%s",
                step_code, document_id, task_id,
            )
            return

        from .document_service import reset_document_for_rerun

        rerun_rollback = reset_document_for_rerun(doc, is_llm_wiki=kb_type in LLM_WIKI_TYPES)

        # 第 3 期：这次 `-> parsing` 的流转留痕（与「重新解析」按钮同一口径，
        # 只是 reason 区分来源）。`reset_document_for_rerun` 是直写属性。
        await safe_record_asset_status_event(
            session, doc.tenant_id,
            asset_id=doc.id,
            status=doc.status,
            previous_status=rerun_rollback.get("status"),
            reason="task_retry",
            kb_id=doc.knowledge_base_id,
        )

        # `tc_intent=reparse` —— 让这一枪 `parse` 发引擎的**严格重解析**
        # （`reparse_strict`：解析 + 删旧切片 + 推新切片），这正是用户要的
        # 「清掉旧的解析数据、重来一次」。
        #
        # ⚠️ **`jonex_anything` 编排要排除**：那个引擎没有 `reparse_strict` 这个口
        # （client 只有 `insert` / `get_task_status`），按 intent 分派的
        # `_submit_reparse` 会当场 raise。口径与 `reparse_document` 一致 ——
        # 两条路（按钮 / 任务重试）现在都是「**进重跑分支、只不置 intent**」
        # （那边见它拆开的那半截条件），避免的是同一件事。
        if ingest_backend.backend_for_document(doc) != _BACKEND_JONEX_ANYTHING:
            doc.extra_metadata = task_intent.with_intent(
                doc.extra_metadata, task_intent.INTENT_REPARSE,
            )

        # 埋点：这是**新代次**的一次解析开工。`reset_document_for_rerun` 是直写属性
        # （不走 `set_status`），所以没有自动埋点 —— 不补的话，收口那次
        # （`set_status(READY)`，仍走仓储的自动埋点）会写一条**没有对应 running 行**
        # 的 success 事件，统计里就多一次「无中生有」的解析。
        await record_processing_task(
            session, doc.tenant_id,
            asset_id=doc.id, task_type=TASK_TYPE_PARSE,
            status=TASK_STATUS_RUNNING, doc_id=doc.id,
            kb_id=doc.knowledge_base_id, content_generation=doc.content_generation,
        )
        await session.flush()
        logger.warning(
            "任务重试：接管行已重新武装 + 文档按「重新解析」重置 "
            "（doc=%s task=%s step=%s 新代次=%s）",
            document_id, task_id, step_code, doc.content_generation,
        )

    async def _mark_doc_submit_failed(
        self,
        session: Any,
        *,
        snapshot: "_StepSnapshot",
        step_code: str,
        error_code: str,
        error_params: Dict[str, Any],
        err_text: str,
    ) -> None:
        """下游提交失败后，把「失败」落到文档对应的状态轴上。

        - `parse`：文档整体置 `FAILED` —— 用户马上看到真实状态，且可以重新解析/删除
          （那两个守卫只拦解析中 / 入库中，卡在 `PARSING` 反而两个出口都走不通）。
        - `compile`：**只标编译失败**，文档本身仍可用：本体库写 `ontology_status=failed`，
          openkb / jonex_wiki 写 `llm_wiki_compile_status=failed`。与看门狗
          `_fail_step(mark_compile_failed=...)` 同一口径。

        写之前做代次 fencing：旧执行的失败不能覆盖新执行重置后的文档（同看门狗）。
        落库失败只告警，绝不拦住交还（交还是用户的解封点）。

        ⚠️ **现役内置编排不做编排级重试**（`max_retries=0`）：这里落下的失败就是终局，
        用户需要手动重新解析/重新编译；不要指望下游异常后平台会自动再跑一遍。
        """
        try:
            repo = KnowledgeDocumentRepository(session)
            doc = await repo.get_by_id(snapshot.document_id, snapshot.tenant_id)
            if doc is None:
                return
            if (
                snapshot.content_generation is not None
                and getattr(doc, "content_generation", None) != snapshot.content_generation
            ):
                logger.info(
                    "下游提交失败跳过文档写回（代次已推进）: doc=%s snap_gen=%s cur_gen=%s",
                    snapshot.document_id,
                    snapshot.content_generation,
                    getattr(doc, "content_generation", None),
                )
                return
            # 代号 + 参数落 `extra_metadata`：知识库前端按当前语言渲染（同看门狗口径）。
            meta = dict(doc.extra_metadata or {})
            meta["error_code"] = error_code
            meta["error_params"] = error_params
            doc.extra_metadata = meta
            if step_code == STEP_COMPILE:
                if snapshot.kb_type in (_KB_TYPE_OPENKB, _KB_TYPE_JONEX_WIKI):
                    doc.llm_wiki_compile_status = "failed"
                    doc.llm_wiki_compile_error = err_text[:1000]
                    await session.flush()
                else:
                    await repo.set_ontology_status(
                        doc, OntologyStatus.FAILED, error=err_text[:1000],
                    )
            else:
                await repo.set_status(
                    doc, DocStatus.FAILED, error_message=err_text[:2000],
                )
        except Exception:  # noqa: BLE001
            logger.warning(
                "任务中心 %s 步失败后落文档状态没成功（不影响交还）: doc=%s",
                step_code,
                snapshot.document_id,
                exc_info=True,
            )

    async def _prepare_step(
        self, execution: ExecutionDispatch, step_code: str, tenant_id: str
    ):
        """校验这次派活、写「本步开始」，返回后续要用的文档快照。

        通过校验时返回 `_StepSnapshot`；**没通过时返回 `ApiResponse`（显式拒）**，
        由调用方原样回给派活侧。用返回值兼做两种含义是刻意的 —— 显式拒与快照都是
        「`_handle_step` 要立刻回给派活侧的东西」，多一条异常通道只会让「拒」和
        「内部错误」在调用点长得一样。
        """
        async with get_db_session() as session:
            tc_repo = TaskCenterDocumentRepository(session)

            # 2026-11-19 第二轮审计：文档已处理完（READY）时被「再执行一次」，
            # 重挂接管行会把 handled_execution_id 清空 → 既不算 retrying 也不算
            # console_retry_reparse → 按 upload 意图再跑一遍 full（不删旧切片），
            # 检索侧出现重复命中。这里记下该形态，走重新解析重置。
            reattached_doc_ready = False

            # ① 按 task_id 定位接管行 —— `task_id` 是这次派活里唯一**由我们自己写下**
            # 的定位键（`document_id` 是从 `inputs` 来的，见下面的交叉核对）。
            row = await tc_repo.read_by_task_id(execution.task_id, tenant_id)
            if row is None:
                # 2026-11-18：**自建任务定义的任务没有预建接管行** —— 首次派活时懒建。
                # 系统定义（知识库上传）仍在 `_upload_via_task_center` 里预建，不受影响。
                # 取值：任务中心派活前已把 file 变量收成文档 ID，所以 `document`
                # 可能是字符串（新契约）或对象（兼容旧写法）。
                inputs = execution.inputs or {}
                doc_ref = inputs.get("document")
                if isinstance(doc_ref, dict):
                    lazy_document_id = str(doc_ref.get("document_id") or "")
                else:
                    lazy_document_id = str(doc_ref or inputs.get("document_id") or "")
                lazy_knowledge_id = str(
                    inputs.get("knowledge_id")
                    or inputs.get("knowledge_base_id")
                    or ""
                )
                if lazy_document_id and lazy_knowledge_id:
                    lazy_doc = await KnowledgeDocumentRepository(session).get_by_id(
                        lazy_document_id, tenant_id
                    )
                    if lazy_doc is not None and not lazy_doc.is_deleted:
                        # 文档必须真的属于传入的知识库（审计发现：不比对会把 A 库的
                        # 文档记到 B 库名下，后续按库分流/清理全部错位）。
                        if lazy_doc.knowledge_base_id != lazy_knowledge_id:
                            return ApiResponse.fail(
                                translate(
                                    "err.kb.task_center.document_kb_mismatch",
                                    params={
                                        "document_id": lazy_document_id,
                                        "knowledge_id": lazy_knowledge_id,
                                    },
                                    fallback=(
                                        f"文档 {lazy_document_id} 不属于知识库 "
                                        f"{lazy_knowledge_id}"
                                    ),
                                )
                            )
                        rejected_scope = await self._validate_scope_in_session(
                            session,
                            tenant_id,
                            execution.space_id,
                            knowledge_base_id=lazy_knowledge_id,
                            document_id=lazy_document_id,
                        )
                        if rejected_scope is not None:
                            return rejected_scope
                        occupied = await tc_repo.read(lazy_document_id, tenant_id)
                        if occupied is not None and occupied.task_id != execution.task_id:
                            # 只有**在途**的旧行才算占用；`released` 是「上一次已交还」，
                            # 同一文档再执行一次应当允许（审计发现：无条件拒会让第二次
                            # 执行必失败，而执行前预检只拦在途 —— 两边判据冲突）。
                            if occupied.state in ACTIVE_STATES:
                                return ApiResponse.fail(
                                    translate(
                                        "err.kb.task_center.document_taken",
                                        params={
                                            "document_id": lazy_document_id,
                                            "task_id": occupied.task_id,
                                        },
                                        fallback=(
                                            f"文档 {lazy_document_id} 已被任务 "
                                            f"{occupied.task_id} 接管，不能同时再处理"
                                        ),
                                    )
                                )
                            row = await tc_repo.reattach_to_task(
                                lazy_document_id,
                                tenant_id=tenant_id,
                                old_task_id=occupied.task_id,
                                new_task_id=execution.task_id,
                                knowledge_base_id=lazy_knowledge_id,
                                space_id=execution.space_id,
                            )
                            # 重挂前文档已经处理完 → 这次 parse 按「重新解析」重置
                            # （代次 +1、清旧切片），否则旧切片与本次 full 叠加。
                            reattached_doc_ready = (
                                step_code == STEP_PARSE
                                and lazy_doc is not None
                                and lazy_doc.status == DocStatus.READY.value
                            )
                            if row is None:
                                return ApiResponse.fail(
                                    translate(
                                        "err.kb.task_center.document_taken",
                                        params={
                                            "document_id": lazy_document_id,
                                            "task_id": occupied.task_id,
                                        },
                                        fallback=(
                                            f"文档 {lazy_document_id} 刚刚被别的任务接管，"
                                            "这次派活没抢到"
                                        ),
                                    )
                                )
                        if occupied is None:
                            row = await tc_repo.create(
                                TaskCenterDocument(
                                    document_id=lazy_document_id,
                                    tenant_id=tenant_id,
                                    knowledge_base_id=lazy_knowledge_id,
                                    space_id=execution.space_id,
                                    task_id=execution.task_id,
                                    state=TaskCenterDocState.MANAGED.value,
                                )
                            )
                        # 无论重挂旧行还是首次懒建新行，只要 READY 文档这次要走
                        # parse，就必须按「重新解析」重置，否则 upload 意图的 full
                        # 解析会在旧切片上再叠一份（不删旧切片）。
                        if (
                            row is not None
                            and step_code == STEP_PARSE
                            and lazy_doc is not None
                            and lazy_doc.status == DocStatus.READY.value
                        ):
                            reattached_doc_ready = True
                        # **upload-only 文档的 PENDING → PARSING**（2026-11-18 审计
                        # critical）：不提升的话，任务被停止/放弃、接管行交还之后，
                        # 没有任何巡检会再扫 PENDING，而删除/重解析/归档三个入口都会
                        # 以「正在解析」拒绝 —— 文档变成永久僵尸。
                        if row is not None and lazy_doc.status == DocStatus.PENDING.value:
                            await KnowledgeDocumentRepository(session).set_status(
                                lazy_doc, DocStatus.PARSING
                            )
                        # wiki 类库不抽本体：与系统上传路径同口径，懒建时直接标
                        # `ontology_status=READY`（否则自建定义处理 wiki 文档后会
                        # 永久停在「待抽取」，审计发现）。
                        if row is not None:
                            from .kb_type_service import LLM_WIKI_TYPES

                            lazy_kb_type = (lazy_doc.extra_metadata or {}).get("kb_type")
                            if lazy_kb_type in LLM_WIKI_TYPES:
                                await KnowledgeDocumentRepository(
                                    session
                                ).set_ontology_status(
                                    lazy_doc, "ready", emit_task=False
                                )
                if row is None:
                    return ApiResponse.fail(
                        translate(
                            "err.kb.task_center.takeover_missing",
                            params={"task_id": execution.task_id},
                            fallback=f"没有找到任务 {execution.task_id} 的知识库接管记录",
                        )
                    )
            row_space = str(getattr(row, "space_id", None) or "")
            execution_space = str(getattr(execution, "space_id", None) or "")
            if row_space and execution_space and row_space != execution_space:
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="派活空间与接管行空间不一致",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.target_space_mismatch",
                        params={
                            "resource_type": "takeover",
                            "resource_id": row.document_id,
                            "resource_space_id": row_space,
                            "task_space_id": execution_space,
                        },
                        fallback=(
                            f"接管行属于空间 {row_space}，"
                            f"与任务执行空间 {execution_space} 不一致"
                        ),
                    )
                )
            rejected_scope = await self._validate_scope_in_session(
                session,
                tenant_id,
                execution_space or row_space,
                knowledge_base_id=str(getattr(row, "knowledge_base_id", "") or ""),
                document_id=str(getattr(row, "document_id", "") or ""),
            )
            if rejected_scope is not None:
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="派活空间与知识库资源空间不一致",
                    only_if_idle=True,
                )
                return rejected_scope
            retrying = row.state not in ACTIVE_STATES
            # **第二种「任务重试」形态**：行仍是 `managed`、`execution_id` 已清空、
            # 但 `handled_execution_id` 有值 —— 上一轮 `parse` 已经成功收口、正等
            # `compile` 派活，此时任务被收成终态、用户点了「任务重试」，任务中心
            # 以新执行重新派 `parse_1`。
            #
            # 不把这一格也算成重跑的话：`begin_step` 直接收下，文档按「上传」意图
            # 再解析一遍 —— 代次不 +1、旧切片不清、`tc_intent` 不是 reparse，
            # 结果就是重复切片/重复向量，且没有任何报错。
            console_retry_reparse = (
                not retrying
                and step_code == STEP_PARSE
                and (
                    # 形态一：上一步已收口、卡已空（等 compile 派活时任务被重试）
                    (
                        not (row.execution_id or "")
                        and bool(getattr(row, "handled_execution_id", None))
                    )
                    # 形态二：卡上还挂着**旧执行**、任务中心却派来了新执行 ——
                    # 说明用户「停止后立刻重试」。旧执行杀不掉，必须把文档按
                    # 重新解析重置（代次 +1、清旧切片），否则两份 full 解析并发。
                    or (
                        row.execution_id
                        and row.execution_id != execution.execution_id
                    )
                )
            )
            if retrying:
                # 已经被交还给既有对账（跑完了 / 判死了 / 用户停了 / 任务被删了）。
                #
                # ⚠️ **这里曾经是一句「这次派活来晚了、拒掉」** —— 那对任务中心的
                # 「**任务重试**」是错的：那条路是**整条任务原地重跑**，而接管行早就
                # 被收口出口写成 `released` 了，于是每次重试的第一枪都被当场拒，
                # 任务从 success 变成 failed（三类库的任何文档都这样）。
                # 现在改成「就地重新武装」，判据与事务边界见 `_rearm_after_console_retry`。
                # **返回非 None 才是真拒绝**（CAS 没抢到）。
                rejected = await self._rearm_after_console_retry(
                    session,
                    row=row,
                    execution=execution,
                    step_code=step_code,
                    tenant_id=tenant_id,
                )
                if rejected is not None:
                    return rejected

            # 已武装且空闲的接管行只属于 armed 的那一步（例如用户刚点「重新解析」
            # 先把行武装成 current_step=parse，随后并发的重编派活先到了）。若这里
            # 直接 begin_step，会把为另一操作准备的接管行改写成 compile，后续文档
            # 重置与补偿 CAS 全乱。回绝且**不动接管行**，让原武装方的补偿可以
            # 干净地交还并回滚文档。
            armed_step = str(getattr(row, "current_step", "") or "")
            if (
                row.state == TaskCenterDocState.MANAGED.value
                and not (getattr(row, "execution_id", None) or "")
                and not (getattr(row, "handled_execution_id", None) or "")
                and armed_step
                and armed_step != step_code
            ):
                logger.warning(
                    "派活步骤与已武装接管行不一致，拒绝本次派活: doc=%s task=%s "
                    "armed_step=%s dispatch_step=%s execution=%s",
                    row.document_id, execution.task_id,
                    armed_step, step_code, execution.execution_id,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.rearm_step_mismatch",
                        params={"armed": armed_step, "step": step_code},
                        fallback=(
                            f"接管记录当前为步骤 {armed_step} 重新武装，"
                            f"不能受理步骤 {step_code} 的派活"
                        ),
                    )
                )

            # ② 交叉核对：派活报文里的 `document_id` 与接管行必须指同一份文档。
            # `inputs` 由任务中心按上一步的 `outputs` 填好（`bind_inputs`），正常路径
            # 必然一致；不一致说明编排定义被改过或接管行被手工动过 —— 拒绝比「照
            # inputs 干」安全，后者会往一个不属于这条任务的文档上写东西。
            # 新契约的键是 `document`（值已经是文档 ID 字符串）；旧契约是 `document_id`。
            raw_claimed = (execution.inputs or {}).get("document_id")
            if not raw_claimed:
                _doc_ref = (execution.inputs or {}).get("document")
                raw_claimed = (
                    _doc_ref.get("document_id")
                    if isinstance(_doc_ref, dict)
                    else _doc_ref
                )
            claimed = str(raw_claimed or "")
            if claimed and claimed != row.document_id:
                # ⚠️ **回绝之前先把接管行交还**（2026-09-30 加，见下面 `doc is None` 那段的
                # 长注释）：不交还的话这份文档会被锁到看门狗那条 30 分钟的兜底才解开，
                # 而任务中心那边**当场**就把这一步判失败了 —— 用户看到「任务失败、文档还在
                # 处理中」且什么都不能做。`only_if_idle=True`：只交还「没人在途」的卡，
                # 避免拆掉另一次派活的活。
                await tc_repo.mark_released(
                    row.document_id,
                    error_message=(
                        f"派活报文里的 document_id（{claimed}）与接管记录不一致"
                    ),
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.document_mismatch",
                        params={"expected": row.document_id, "claimed": claimed},
                        fallback=(
                            f"派活报文里的 document_id（{claimed}）与接管记录"
                            f"（{row.document_id}）不一致"
                        ),
                    )
                )

            # ②b 交叉核对 `knowledge_id`（2026-11-19 审计）：上面只核了文档。
            # 手编定义可以把 compile 的 knowledge_id 绑到另一个库 —— 任务中心照常派活，
            # 而 KB 只按接管行所属库继续跑，派活声明与真实操作对象不一致且无告警。
            # 兼容两套键：新契约 `knowledge_id`，旧契约 `knowledge_base_id`。
            raw_kb = (execution.inputs or {}).get("knowledge_id") or (
                execution.inputs or {}
            ).get("knowledge_base_id")
            claimed_kb = str(raw_kb or "")
            if claimed_kb and claimed_kb != (row.knowledge_base_id or ""):
                await tc_repo.mark_released(
                    row.document_id,
                    error_message=(
                        f"派活报文里的 knowledge_id（{claimed_kb}）与接管记录不一致"
                    ),
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.knowledge_mismatch",
                        params={
                            "expected": row.knowledge_base_id or "",
                            "claimed": claimed_kb,
                        },
                        fallback=(
                            f"派活报文里的 knowledge_id（{claimed_kb}）与接管记录"
                            f"（{row.knowledge_base_id}）不一致"
                        ),
                    )
                )

            repo = KnowledgeDocumentRepository(session)
            doc = await repo.get_by_id(row.document_id, tenant_id)
            if doc is not None and doc.status == DocStatus.ARCHIVED.value:
                # 归档文档别接活：`released` 行在归档后仍可能被任务重试/迟到派活
                # 命中，重置会把 ARCHIVED 写成 PARSING、绕过 restore 流程。
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="知识文档已归档，不再受理派活",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.doc.archived_cannot_parse",
                        fallback="知识文档已归档，请先恢复归档",
                    )
                )
            if doc is not None and doc.status == DocStatus.DELETING.value:
                # **删除中与「不存在」同档**：删除链会先置 DELETING、提交后再清索引、
                # 最后软删，中间有一段不短的窗口。这期间进来派活若被收下，下游会在
                # 索引清理**之后**再推一遍切片 —— 产出孤儿向量，检索还可能命中。
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="知识文档正在删除中，不再受理派活",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.doc.deleting_in_progress",
                        fallback="知识文档正在删除中，不再受理这一步",
                    )
                )
            if doc is None:
                # 文档被删了（软删也算）。拒掉，让子任务终态 failed —— 硬撑下去
                # 只会往一个已经不存在的文档上写状态。
                #
                # ⚠️ **回绝之前先把接管行交还**（2026-09-30 加）。这是一处**一改就能省掉
                # 半小时误锁**的地方 —— 起因：`_prepare_step` 的几个回绝点从前都是
                # 「只回绝、不交还」，于是这张卡留在 `managed`、文档被锁住
                # （不能重新解析 / 删除 / 整库重置），要等看门狗那条
                # `TC_NO_DISPATCH_SEC`（30 分钟）才自动解开；而任务中心那边**当场**就
                # 把这一步判失败了。用户看到的是「任务失败、文档还在处理中」且什么都做不了。
                #
                # 文档都已经不存在了，这张卡是**纯垃圾** —— 交还它是无损的。
                # 仍然带 `only_if_idle=True`：万一另有一次派活正用着这张卡（`execution_id`
                # 非空），那一次自己会收口，不该由这里拆掉。
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="知识文档不存在或已删除",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.doc.not_found",
                        fallback=f"知识文档不存在或已删除: {row.document_id}",
                    )
                )

            from .kb_type_service import get_kb_type

            kb_type = await get_kb_type(tenant_id, row.knowledge_base_id)
            if kb_type not in SUPPORTED_KB_TYPES:
                # 另两类库不从这条链走。走到这里说明接管行与知识库对不上，
                # 继续干会按这条链的模式去解析一个本该走 parse_only 的库。
                #
                # ⚠️ 同样**先交还再回绝**（理由见上面 `doc is None` 那段）：这个库类型
                # 这条链永远接不了，卡留着只会把文档锁到 30 分钟兜底。
                await tc_repo.mark_released(
                    row.document_id,
                    error_message=f"知识库类型 {kb_type} 不参与任务中心的文件处理编排",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.kb_type_mismatch",
                        params={
                            "kb_type": kb_type,
                            "expected": " / ".join(SUPPORTED_KB_TYPES),
                        },
                        fallback=(
                            f"该知识库类型为 {kb_type}，不参与任务中心的文件处理编排"
                            f"（现只服务 {' / '.join(SUPPORTED_KB_TYPES)}）"
                        ),
                    )
                )

            if (kb_type == "jonex_wiki" and step_code == STEP_PARSE
                    and (retrying or console_retry_reparse or reattached_doc_ready)):
                from .wiki_source_changes import ensure_wiki_source_member_mutable

                await ensure_wiki_source_member_mutable(
                    session, tenant_id, row.knowledge_base_id, row.document_id, wait=False)

            # ③ 记「本步开始」。**必须在调 atomic-rag 之前** —— 看门狗以
            #    `step_started_at` 计时，先发下游再写会让计时起点晚于事实。
            #
            # 超时只认编排下发的值（2026-12-14）：任务中心是唯一来源，缺值说明
            # 派活方与运行方的协议版本不一致。此时**明确拒绝派活**（交还接管行），
            # 不能猜一个本地默认值 —— 那会让「统一由任务中心控制」名存实亡。
            step_timeout_seconds = getattr(execution, "timeout_seconds", None)
            if (
                not isinstance(step_timeout_seconds, int)
                or isinstance(step_timeout_seconds, bool)
                or step_timeout_seconds <= 0
            ):
                await tc_repo.mark_released(
                    row.document_id,
                    error_message="派活报文缺少合法的 timeout_seconds",
                    only_if_idle=True,
                )
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.missing_step_timeout",
                        fallback="派活报文缺少合法的 timeout_seconds，无法判定本步超时",
                    )
                )
            started = await tc_repo.begin_step(
                row.document_id,
                tenant_id=tenant_id,
                task_id=execution.task_id,
                step_code=step_code,
                execution_id=execution.execution_id,
                # 三态透传：None = 老运行方没带（看门狗回落 compile 判定）
                last_step=getattr(execution, "is_last_step", None),
                # 编排给的超时（2026-11-27，2026-12-14 起必填）：本步判定与看门狗判死都按它
                step_timeout_seconds=step_timeout_seconds,
            )
            if not started:
                # 从上面读到写之间接管行变了（被删任务 / 被看门狗交还）—— 这次派活
                # 已经没有落点，拒绝比「先干了再说」安全。
                #
                # ⚠️「任务重试」那条路（上面刚武装过）走到这里**理论上不可达**：
                # 那次武装与这次 CAS 在同一笔事务里、条件也重合。真到了这里，
                # 行留在 `managed`、而**文档行一个字都还没动** —— 由看门狗的
                # `TC_NO_DISPATCH_SEC`（30 分钟）兜底交还，不会留下坏数据。
                return ApiResponse.fail(
                    translate(
                        "err.kb.task_center.takeover_closed",
                        params={"task_id": execution.task_id, "state": "<changed>"},
                        fallback=f"任务 {execution.task_id} 的接管记录已变更，不再受理这一步",
                    )
                )

            # ③' 【任务重试】到这里**才**动文档行 —— 与上面那句的顺序是刻意的：
            #     所有闸门都过了、这一步真的受理了，才把文档按「重新解析」重置。
            #     排在任何一条回绝路径之前的话，那份文档会停在
            #     「接管行在途 + 自己 `parsing` + 任务中心那边这一步失败」的假状态，
            #     要等满看门狗的 30 分钟兜底才解开。
            if retrying or console_retry_reparse or reattached_doc_ready:
                await self._reset_document_after_console_retry(
                    session,
                    doc=doc,
                    step_code=step_code,
                    kb_type=kb_type,
                    task_id=row.task_id,
                    document_id=row.document_id,
                )

            # ③'' [jonex] KB 级 VLM 覆盖（P2b）：**派活那一刻**读库，与 `kb_type`
            # 同源、同一段事务。判据全部收在 `kb_model_config.resolve_for_dispatch`：
            #   - 该 scope 对这个库没有意义的（jonex_anything 链的 VLM 走不通）不下发；
            #   - 没有行的库不下发。
            # 于是「没配置」与「这个库用不上」在引擎侧是同一件事 ——
            # 都走引擎自己的默认链，平台不替它决定默认值。
            _model_rows = await KnowledgeModelSettingRepository(session).list_by_kb(
                tenant_id, row.knowledge_base_id
            )
            _vlm_override = kb_model_config.resolve_for_dispatch(
                {r.scope: r.model_name for r in _model_rows},
                kb_type=kb_type,
                ingest_backend=ingest_backend.backend_for_document(doc),
            ).get("parse_multimodal", "")

            # [阶段 0A] 表格入库模式：派活那一刻读库，与 kb_type / VLM 覆盖同源。
            # 读不到库行按 document_safe 处理 —— 这是**安全方向**：宁可少写表格
            # 行级事实，也不拿一个未知开关去污染图谱。
            try:
                _kb_row = await KnowledgeInfoRepository(session).get_by_id(
                    row.knowledge_base_id, tenant_id
                )
                _structured = bool(
                    getattr(_kb_row, "structured_enabled", False)
                )
            except Exception as exc:  # noqa: BLE001 — 读开关失败按安全方向降级
                logger.warning(
                    "派活读取 KB %s 的 structured_enabled 失败"
                    "（按 document_safe 处理）: %s",
                    row.knowledge_base_id, exc,
                )
                _structured = False
            _table_ingestion_mode = (
                "structured" if _structured else "document_safe"
            )

            # ④ 把这一步要用的东西全部拍成快照：事务一关，ORM 对象就 detached 了。
            return _StepSnapshot(
                tenant_id=tenant_id,
                execution_id=execution.execution_id,
                document_id=row.document_id,
                knowledge_base_id=row.knowledge_base_id,
                file_path=doc.file_path or "",
                file_name=doc.file_name or "",
                storage_backend=doc.storage_backend or "local",
                storage_key=doc.storage_key or doc.file_path or "",
                # 图写 fencing 用（P1-E）：上传时由编译出的 schema 落在这列上。
                schema_version=int(getattr(doc, "ontology_target_schema_version", 0) or 0),
                # 这份文档走的是哪条编排（= 第一步交给谁干）。读的是文档行上的**粘性值**
                # —— 上传时与接管行**同一次提交**写下的（见
                # `document_service._upload_via_task_center`）。用粘性值而不是读 env：
                # 开关翻转后在途文档必须继续按它当初提交的那条路走完，这与 P3a 查询侧
                # 「不读 env、只读行」是同一条纪律。
                backend=ingest_backend.backend_for_document(doc),
                # 这份文档属于哪类库（`get_kb_type` 那一查的结果，与闸门同源）。
                # **下游分派靠它**：同一个 `parse` / `compile` 在 lightrag 与两类 wiki
                # 库上是三件各不相同的事（发什么档位、走哪个编译入口）。`backend` 单独
                # 不够：两类 wiki 库自 P3b/P4b 2026-10-17 起都可能落在 `rag` 也可能落在
                # `jonex_anything`（同一个 kb_type 两档），且两类 wiki 库的编译入口也
                # 各不相同。
                kb_type=kb_type,
                # 这次是哪种操作（`upload` / `reparse`）。与上一项同源、同样是文档行上的
                # **粘性值**；⚠️ **分流只准看它、不准看 `step_code`** —— 同一个 `parse`
                # 在上传时只解析、在重新解析时是「解析 + 推切片 + 替换旧的」
                # （`task_intent` 模块 docstring 的那张表）。
                intent=task_intent.intent_for_document(doc),
                # 重新解析那一步要用的两件（`reparse_strict` 的入参，与老路径
                # `reparse_document` 逐参数对齐）：
                #   ① 代次 —— 引擎按它 fencing 掉在途的旧结果，是「整份替换」的凭据；
                #   ② 旧切片清单 —— 替换时要删的那一半（另一半由引擎现查）。
                # 两件都在**这里**读（派活那一刻），不是提交那一刻 —— 中间没有别的写点
                # 动过这两列（`reparse_document` 只写代次、不清 `rag_doc_ids`）。
                content_generation=int(getattr(doc, "content_generation", 0) or 0),
                old_rag_doc_ids=list(doc.rag_doc_ids or []),
                vlm_override=_vlm_override,
                table_ingestion_mode=_table_ingestion_mode,
            )

    # ========================================================
    # 下游调用：三个步骤各发各的
    # ========================================================

    async def _submit_downstream(self, step_code: str, snapshot: "_StepSnapshot") -> Optional[str]:
        """提交下游任务；Jonex Wiki 持久化合批请求后返回 None，其余返回 task_id。

        分派是**四维**的：哪一步 × 哪类库（`snapshot.kb_type`）× 这份文档走哪条编排
        （`snapshot.backend`）× 这次是哪种操作（`snapshot.intent`）。

        - **`kb_type` 必须排在最前面**：两类 wiki 库（`openkb` / `jonex_wiki`）的两步与
          lightrag 是两件完全不同的事 —— `compile` 是 **Wiki 编译**（不抽本体、不写
          Neo4j），`parse` 也只落解析产物、不进 LightRAG。但两类 wiki 库的 `parse` 自
          P3b/P4b（2026-10-17）起都可被 `resolve_backend` 判成 `jonex_anything`（走 jxa
          解析 + 交付；openkb 交付 `content_md`、jonex_wiki 交付 `content_list`），
          所以进分支后还要再看 `backend`。
        - `compile`：lightrag 两条链都是它（都交 atomic-rag 抽本体，「重新编译」重跑
          `compile_1` 会重新进这里、**语义零分叉**）；两类 wiki 库各走自己的 Wiki 编译
          （入口与巡检各一个，见 `_submit_wiki_compile` / `_submit_jonex_wiki_compile`）。
        - 差别全在第一步：`rag` 链的 `parse` 是 atomic-rag 的 `full`（解析 + 推切片一趟）；
          `jonex_anything` 链的 `parse` 是 jonex_anything 引擎的一次 `insert`，所以那条
          编排里**没有 `ingest` 步**。
        - 第三个维度只落在 lightrag 上：`intent == reparse` 时同一个 `parse` 步要发的是
          `reparse_strict`（解析 + 推切片 + 替换旧的）。**两类 wiki 库都没有这个分叉** ——
          它们不推切片，「重新解析」与上传发的是同一条下游（都按 `backend` 走
          `parse_only` 或 jxa `insert`，见上）。

        ── 为什么 `reparse` 分派排在 `backend` 分派**前面** ──

        它只对 `rag` 生效（jonex_anything 引擎没有「严格重解析」这个口，见
        `_submit_reparse`），所以两个分派条件其实互斥、顺序无关；写在前面的理由是让
        「同一个步骤名、两种动作」这件事在代码里一眼可见 —— 排在 `backend` 后面的话，
        读代码的人会以为它属于 `rag` 链的默认分支。
        """
        if step_code == STEP_COMPILE:
            if snapshot.kb_type == _KB_TYPE_OPENKB:
                return await self._submit_wiki_compile(snapshot)
            if snapshot.kb_type == _KB_TYPE_JONEX_WIKI:
                return await self._submit_jonex_wiki_compile(snapshot)
            # [jonex] A18：jxa 链 compile 步先读引擎全量 chunk 随提交携带（平台侧
            # 只做「读全量 + 传参」；灌库/读回校验在任务体，见 spec §4.3/§4.5）。
            # 读空 ⇒ ResourceNotFoundError 显式抛（compile 步拒绝提交，与「提交
            # 失败当场抛」同一纪律）；rag 链不读不传（None）—— 行为与从前逐字一致。
            engine_chunks = None
            if snapshot.backend == _BACKEND_JONEX_ANYTHING:
                engine_chunks = await read_all_engine_chunks(
                    tenant_id=snapshot.tenant_id,
                    knowledge_base_id=snapshot.knowledge_base_id,
                    document_id=snapshot.document_id,
                )
            return await self._submit_ontology_only(snapshot, engine_chunks=engine_chunks)
        if snapshot.kb_type in (_KB_TYPE_OPENKB, _KB_TYPE_JONEX_WIKI):
            # 两类 wiki 库都只有两步链、且两步都不吃 `tc_intent`（它们没有严格重解析
            # 那个档）。
            # [P4b 2026-10-17] 两类库的第一步都可走 jxa，差异只在产物格式：
            # openkb ⇒ `artifact_kind="content_md"`（引擎交付重组过的 `content.md` +
            # `assets/`）；jonex_wiki ⇒ `artifact_kind="content_list"`（引擎交付 MinerU
            # `content_list.json`）。wiki 编译侧读法零改动。
            # [P3b 复审 fix] 显式门 `step_code == STEP_PARSE`：`compile` 已在本块上游
            # 提前返回，而 `ingest` 只存在于改版前遗留任务（`_INSERT_MODES` 里仅
            # lightrag 有该档）。将来若有人给 wiki 编排加 ingest 节点，落回
            # `_submit_insert` 会因取不到执行模式**显式抛错**；缺了这道门，那个步会
            # 再投一次引擎 insert（重复解析 / 重复扣配额），且完全不报错。
            if (step_code == STEP_PARSE
                    and snapshot.backend == _BACKEND_JONEX_ANYTHING):
                kind = ("content_md" if snapshot.kb_type == _KB_TYPE_OPENKB
                        else "content_list")
                return await self._submit_jonex_anything(
                    snapshot, artifact_kind=kind,
                )
            return await self._submit_insert(step_code, snapshot)
        if step_code == STEP_PARSE and snapshot.intent == task_intent.INTENT_REPARSE:
            return await self._submit_reparse(snapshot)
        if snapshot.backend == _BACKEND_JONEX_ANYTHING:
            if step_code != STEP_PARSE:
                # 走不到：两步编排里只有 `parse` 与 `compile`。真出现了说明定义被改过
                # —— 拒绝比「按 prepare_only/push_only 再发一次」安全，后者会在
                # jonex_anything 已经推完切片之后再推一遍（重复向量、重复扣配额）。
                raise RuntimeError(
                    f"{_BACKEND_JONEX_ANYTHING} 编排没有 {step_code} 步"
                    f"（文档 {snapshot.document_id}）"
                )
            return await self._submit_jonex_anything(snapshot)
        return await self._submit_insert(step_code, snapshot)

    async def _submit_jonex_anything(
        self, snapshot: "_StepSnapshot", *,
        deliver_raw_artifact: bool = False,
        artifact_kind: Optional[str] = None,
    ) -> str:
        """`jonex_anything` 链的第一步：把文件交给 jonex_anything 引擎。

        与老路径（`document_service.upload_document` 的 `backend == "jonex_anything"`
        分支）**同源**，差异只有两处，都是刻意的：

        1. **幂等键取 `execution_id`**（`task-execution:{execution_id}`）。老路径取
           `insert:{tenant}:{kb}:{doc}:{gen}`（同一份文档重复上传复用同一个引擎任务），
           而这里要的是「**同一次派活重发**不重复解析」—— 两者防的是不同的重复。
        2. **preset 在这里现算**（老路径在上传时就算好了、顺手传下来）。它必须算：
           `jonex_anything` 是**自己下载并解析**的，不给 preset 它就用不了这个 KB
           按文件类型配好的解析器。

        取文件有两条路（P4b 2026-10-17）：

        - `cos` / `s3`：**预签名 URL** 直给（引擎自己下载，KB 侧不转存）；
        - `local`：没有预签名 URL，改用共享卷上的绝对路径 `fs_path(storage_key)`
          （`local_path`）。引擎把它复制到临时文件再解析（**必须复制** —— 临时文件
          结尾会被 unlink，直接用源路径会删掉共享卷上的文件）。
          `fs_path` 拿不到（非 local 实现 / 取不到路径）时回落到预签名 URL —— 那条路
          对 local 一定签不出来，于是这里显式抛 `InternalError`，而不是把「共享卷
          没挂」伪装成一次成功投递。
        （回落发生在选编排之前，所以这里拿到的 `backend` 一定取得到文件；真拿不到是
        凭据/配置/挂载问题，抛出去比静默继续好。）

        `deliver_raw_artifact`（P3b 2026-10-17）默认 `False` = **不交付**（lightrag 那条
        既有调用点靠它保持行为零变化）；透传时 `False` 翻译成 `None` **不上线**
        （client 的缺省不发纪律：没给 ≠ 明确不要）。

        `artifact_kind`（P4b 2026-10-17）**点名产物格式**，优先于 `deliver_raw_artifact`：
        openkb ⇒ `content_md`；jonex_wiki ⇒ `content_list`。`None` 不上线（lightrag）。
        """
        # 复用上传路径的同一份解析逻辑，不另抄一份「按文件类型选 preset」。
        from .document_service import DocumentService

        preset, _prompt_config_id = await DocumentService._resolve_parser_preset(
            snapshot.tenant_id,
            snapshot.knowledge_base_id,
            snapshot.file_name,
        )
        storage = get_object_storage_for(snapshot.storage_backend)
        # `local` 存储：引擎读共享卷上的绝对路径，不经预签名 URL。
        # 归一与 `resolve_backend` 同口径（历史文档不保证大小写统一）。
        local_path: Optional[str] = None
        if (snapshot.storage_backend or "").strip().lower() == "local":
            fs_path = getattr(storage, "fs_path", None)
            local_path = fs_path(snapshot.storage_key) if fs_path else None
            # 宿主 + 引擎容器混跑（Windows 宿主、Linux 容器）：`fs_path` 给的是宿主
            # 绝对路径（如 `D:\app\inputs\...`），容器里的路径守卫只认它的挂载点
            # （`/app/inputs`）。`JONEX_ANYTHING_INPUT_ROOT` 由部署侧给出容器内挂载点，
            # 这里把宿主前缀换掉；未配置时保持原样（全容器同路径部署不需要）。
            local_path = _to_engine_input_path(local_path)
        file_url = ""
        if not local_path:
            file_url = await storage.presigned_url(
                snapshot.storage_key,
                snapshot.tenant_id,
                # ⚠ 有效期必须覆盖「下载 + 整段解析」，不能沿用预览那处的 300 秒 ——
                # 见 `ingest_backend.PRESIGNED_URL_TTL_SECONDS` 的注释。
                expires=ingest_backend.PRESIGNED_URL_TTL_SECONDS,
            )
            if not file_url:
                raise InternalError(
                    message="对象存储未返回预签名 URL，无法交给 jonex_anything",
                    details={"storage_backend": snapshot.storage_backend},
                )
        result = await get_jonex_anything_client().insert(
            file_url=file_url,
            local_path=local_path,
            tenant_id=snapshot.tenant_id,
            knowledge_base_id=snapshot.knowledge_base_id,
            document_id=snapshot.document_id,
            preset=preset,
            file_name=snapshot.file_name,
            idempotency_key=f"task-execution:{snapshot.execution_id}",
            content_generation=snapshot.content_generation,
            # `None` = 没指定、不上线（client 的缺省不发纪律）。
            artifact_kind=artifact_kind,
            deliver_raw_artifact=True if deliver_raw_artifact else None,
        )
        return _require_task_id(result, STEP_PARSE)

    async def _submit_insert(self, step_code: str, snapshot: "_StepSnapshot") -> str:
        """`insert` 那条路上的各步（现役只有 `parse`），档位见 `_INSERT_MODES` / `insert_mode_for`。

        **lightrag 的 `parse` = `full`**（解析 + 多模态 + 推切片一趟干完，与接入任务中心
        之前的上传同档位）；**两类 wiki 库的 `parse` = `parse_only`**（只解析出产物）。
        `kb_type` 也随快照下发 —— 引擎按它决定产物形状（openkb → 重组过的 `content.md`；
        jonex_wiki → MinerU 结构化 `content_list.json`）。

        **`ingest` 不重复解析 parser preset**：`push_only` 读的是第一步落在共享卷上的
        产物（只有改版前遗留的在途任务会走到这里），preset 在那一步已经用过了；这里再
        去解析一次，万一那个 preset 期间被停用，只会把一个本来能跑完的第二步拒掉。
        """
        preset: Optional[str] = None
        prompt_ids: list = []
        if step_code == STEP_PARSE:
            # 复用上传路径的同一份解析逻辑（`_compute_config_fingerprint` 也是这么
            # 直接调它这个静态方法的），不另抄一份「按文件类型选 preset」。
            from .document_service import DocumentService

            preset, prompt_config_id = await DocumentService._resolve_parser_preset(
                snapshot.tenant_id,
                snapshot.knowledge_base_id,
                snapshot.file_name,
            )
            prompt_ids = [prompt_config_id] if prompt_config_id else []

        # 幂等键取 `execution_id`：任务中心重发时 `execution_id` 不变，而我们对同一个
        # execution_id 只会走到这里一次（执行登记挡在前面）。所以这个键兜的是
        # 「登记写了、下游建了、回执丢了」这一类 —— 那次重发会被登记挡住、根本不进来。
        # 真正让重发安全的仍然是登记，幂等键是第二道。
        result = await get_rag_client().insert(
            file_path=snapshot.file_path,
            tenant_id=snapshot.tenant_id,
            knowledge_base_id=snapshot.knowledge_base_id,
            document_id=snapshot.document_id,
            ontology_schema=None,  # 解析不抽本体：schema 只在 compile 步用
            storage_backend=snapshot.storage_backend,
            storage_key=snapshot.storage_key,
            preset=preset,
            prompt_ids=prompt_ids,
            schema_version=snapshot.schema_version,
            execution_mode=insert_mode_for(step_code, snapshot.kb_type),
            idempotency_key=f"task-execution:{snapshot.execution_id}",
            kb_type=snapshot.kb_type,
            # [jonex] KB 级 VLM 覆盖（空 = 不带这个键，引擎用默认模型）
            kb_vlm_override=snapshot.vlm_override,
            # [阶段 0A] 表格入库模式（空 = 引擎按现状处理）
            table_ingestion_mode=snapshot.table_ingestion_mode,
        )
        return _require_task_id(result, step_code)

    async def _submit_reparse(self, snapshot: "_StepSnapshot") -> str:
        """「重新解析」那一步：把「严格重解析（整份替换）」发给 atomic-rag。

        **与老路径 `document_service.reparse_document` 的 `retry(...)` 逐参数对齐** ——
        这不是巧合，是要求：那条路是长期在跑的权威实现，「重新解析」换了个入口（改由
        任务中心派活）不该顺手把语义也换掉。两边不一致的症状是**用户按同一个按钮、
        得到两种结果**（旧的删不干净 → 重复向量 / 新的没推上去 → 搜不到），
        而那些症状要到查询时才浮出来。

        参数逐条对上，差异只有三处、都是刻意的：

        1. **幂等键取 `execution_id`**（`task-execution:{execution_id}`），老路径取
           `insert:{tenant}:{kb}:{doc}:{gen}`。防的不是同一件事：老路径防「同一份文档
           重复点按钮」，这里防「**同一次派活重发**」。而「重复点按钮」在任务中心这条
           路上天然不可能 —— 一次点击 = 一次「重跑 `parse_1`」，任务中心那边那一步
           没跑完之前根本进不来第二次。真正的 fencing 仍然是 `content_generation`。
        2. **preset 在这里现算**（老路径在按钮那一刻算好、顺手传下来）。必须算：这一步
           是派活时重建的，中间可能隔了几十分钟（看门狗补调 compile 那一段），拿按钮
           那一刻的快照会让一次解析用上过期的解析器配置。
        3. **不带 `ontology_schema`**（老路径带）。抽本体已经归「知识编译」那一步 ——
           它自己取 schema、自己抽。这一步再带上，引擎就会在**解析任务里再抽一遍**
           （`ONTOLOGY_EXTRACT_ENABLED` 打开时），而那份产物**没人接**（这份文档被既有
           对账排除在外，收尾的是看门狗，它不看引擎的本体产物）：白烧一轮 LLM，
           然后编译步再抽一遍。`schema_version` 仍然照传 —— 它是给引擎回传做版本
           fencing 的，与「抽不抽」无关。

        ── 为什么只服务 `rag` ──

        `jonex_anything` 引擎**没有「严格重解析」这个口**（它的 client 只有 `insert` /
        `get_task_status`，见 `jonex_core/capability/atomic/jonex_anything/client.py`）。
        所以「重新解析」这条路对 jxa 编排的文档**在入口处就不走任务中心**
        （`document_service.reparse_document` 的分流门槛里带 `backend == "rag"`），
        落到这里说明有人手工改了文档行的粘性值 —— 拒绝比「按 atomic-rag 的 reparse_strict
        去重解析一份切片归 jxa 管的文档」安全（那会把旧切片删错、留下重复向量）。
        """
        if snapshot.backend != _BACKEND_RAG:
            raise RuntimeError(
                f"编排 {snapshot.backend} 没有「严格重解析」这条下游调用"
                f"（文档 {snapshot.document_id}）"
            )

        from .document_service import DocumentService

        # 与 `_submit_insert` 的 `parse` 分支同一处解析逻辑，不另抄一份。
        preset, prompt_config_id = await DocumentService._resolve_parser_preset(
            snapshot.tenant_id,
            snapshot.knowledge_base_id,
            snapshot.file_name,
        )
        prompt_ids = [prompt_config_id] if prompt_config_id else []

        # ⚠️ **这里不取编译 schema**（`ontology_schema=None`）：抽本体归「知识编译」那一步，
        # 它自己取、自己抽。这一步带上 schema 会让引擎在解析任务里**再抽一遍**
        # （`ONTOLOGY_EXTRACT_ENABLED` 打开时），而那份产物没人接 —— 白烧一轮 LLM。
        # `schema_version` 照传：它给引擎回传做版本 fencing，与「抽不抽」无关。
        result = await get_rag_client().retry(
            file_path=snapshot.file_path,
            tenant_id=snapshot.tenant_id,
            knowledge_base_id=snapshot.knowledge_base_id,
            document_id=snapshot.document_id,
            ontology_schema=None,
            storage_backend=snapshot.storage_backend,
            storage_key=snapshot.storage_key,
            preset=preset,
            prompt_ids=prompt_ids,
            # 严格重解析：解析 + 删旧切片 + 推新切片，一趟做完。
            execution_mode="reparse_strict",
            strict_push=True,
            # 「整份替换」的凭据：代次一变，在途的旧结果全被 fencing 掉。
            content_generation=snapshot.content_generation,
            schema_version=snapshot.schema_version,
            old_rag_doc_ids=snapshot.old_rag_doc_ids,
            idempotency_key=f"task-execution:{snapshot.execution_id}",
            kb_type=_KB_TYPE_LIGHTRAG,
            # [jonex] KB 级 VLM 覆盖：重解析同样吃当前配置（「保存只影响未派活的
            # 步骤」—— 重新解析就是一次新派活）。这一条尤其重要：引擎那边
            # reparse_strict 会先预检这个模型，模型不可用时在删旧数据之前就失败。
            kb_vlm_override=snapshot.vlm_override,
            # [阶段 0A] 表格入库模式（空 = 引擎按现状处理）
            table_ingestion_mode=snapshot.table_ingestion_mode,
        )
        return _require_task_id(result, STEP_PARSE)

    async def _submit_wiki_compile(self, snapshot: "_StepSnapshot") -> str:
        """`compile` 步（**openkb / Ontology Wiki**）：发起 Wiki 编译。

        与 lightrag 那一步（`_submit_ontology_only`，抽本体）**完全是两件事**：openkb
        没有本体，它的「编译」是把上一步落在共享卷上的 `content.md` 交给 OpenKB 编译成
        Wiki。入口是 `KnowledgeCompilerService.recompile_openkb` —— 与用户点「重新编译」
        按钮走的是**同一个方法**，差别只在**谁发起**（这里由任务中心派活驱动）。

        ── 为什么传 `from_task_chain=True` ──

        `recompile_openkb` 开头有一道「文档还在解析/入库中就不让编译」的忙校验，防的是
        **用户手点**时撞上 Miner3U 正在覆盖写 `content.md`。链上这一步不需要它，而且会被
        它**误伤**：看门狗是「先上报、后把文档置 READY」，任务中心消化完上报就派这一步，
        两者之间有一个很窄的窗 —— 那一刻文档行可能还停在 `parsing`，忙校验会把一个其实
        已经解析成功的活当场拒掉。链上这一步只可能在解析步**成功之后**才跑到（先后由
        编排的依赖保证），所以跳过它；`DELETING` 仍然拦（那个是真危险）。

        ── 为什么要回头读一次文档行 ──

        看门狗盯的是 `knowledge_documents.llm_wiki_task_id` **这一列**（编译终态由既有
        30 秒巡检 `patrol_openkb_compile` 按它轮询回写），不是某次调用的返回值 ——
        所以读完那一列才算权威。取不到就**当场拒**：没有任务号就没有「跑完没有」的
        观测点，看门狗会一直等到硬超时。
        """
        from .openkb_service import KnowledgeCompilerService

        await KnowledgeCompilerService().recompile_openkb(
            snapshot.tenant_id,
            snapshot.document_id,
            snapshot.knowledge_base_id,
            source_file_path=snapshot.file_path,
            title=snapshot.file_name,
            from_task_chain=True,
        )

        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                snapshot.document_id, snapshot.tenant_id
            )
        wiki_task_id = (getattr(doc, "llm_wiki_task_id", None) or "") if doc is not None else ""
        if not wiki_task_id:
            # 走不到：`recompile_openkb` 提交失败会抛、成功会写这一列。留这一道是因为
            # 静默放过的话，看门狗会拿着空 id 一直等到硬超时，而原因（提交其实没成）
            # 在那一头完全看不出来。
            raise RuntimeError(
                f"{STEP_COMPILE} 步骤提交后文档 {snapshot.document_id} 上仍无 llm_wiki_task_id"
            )
        return wiki_task_id

    async def _submit_jonex_wiki_compile(self, snapshot: "_StepSnapshot") -> None:
        """Fence one compile request; the KB batch is submitted by the patrol.

        没有下游任务号就返回，是这条链**已经约定好**的形状：`_handle_step` 对
        `jonex_wiki` 的 compile 步在 `rag_task_id is None` 时直接回 `ok()`
        ——「受理成功，真实任务号由看门狗回填」（见那里第三段事务的注释）。所以这里
        **不许自己再报一次成功**：报了就等于把「还在等整库合批」说成「已完成」，
        任务中心显示完成、文档却永远停在「待编译」，正是 2026-12-10 现场那三份文档。
        """
        from .jonex_wiki_service import JonexWikiService

        try:
            await JonexWikiService().queue_task_compile(
                snapshot.tenant_id, snapshot.document_id,
                snapshot.knowledge_base_id, snapshot.execution_id,
            )
        except Exception:  # noqa: BLE001 — 留堆栈后原样抛给 handler 上报
            logger.exception(
                "[jonex] queue_task_compile 失败 doc=%s kb=%s execution=%s",
                snapshot.document_id, snapshot.knowledge_base_id,
                snapshot.execution_id,
            )
            raise

    async def _submit_ontology_only(
        self, snapshot: "_StepSnapshot", *, engine_chunks: Optional[list] = None,
    ) -> str:
        """`compile` 步：发起本体抽取（`ontology_only`）。

        **复用他们既有的 `OntologyService.retry_extract`**，语义一个字不改 —— 它自己会
        写 `ontology_status=EXTRACTING` + 新 `rag_task_id` + `++retry_count`，然后由
        **既有对账的 EXTRACTING 分支**轮询收尾（写 Neo4j → 置 READY）。也就是说
        compile 步不需要任何新的轮询机制，本服务只负责发起。

        传 `strict=True`：那两处「提交失败」的默认处置是「打条 warning、原样返回文档」
        （给用户点按钮那条交互路径用的），那我们就会把一个没发出去的事当成收到了 ——
        必须让失败当场抛出来，由 `_handle_step` 转成显式拒。

        [jonex] A18：`engine_chunks` 由 compile 分支为 jxa 链读取后传入，
        `retry_extract` 一路透传到 atomic-rag 任务体。

        ── 为什么回包里取不到、要回头再读一次文档 ──

        `retry_extract` 成功时返回的是 **`doc.to_dict()`**（文档快照），键是 `rag_task_id`
        不是 `task_id`；而那个 `doc` 是它在**自己的 session 里**取的对象，`set_status`
        写的是不是同一个实例、要不要靠 SQLAlchemy identity map 才看得见新值 —— 这种
        「取决于实现细节」的保证不能拿来当接口用。

        更要紧的是**语义**：真正会被收尾的是 `knowledge_documents.rag_task_id` 这一列
        （既有对账的 EXTRACTING 分支轮询的就是它，见 `reconciliation_service.py` 的
        `_retry_ontology_one`）。看门狗要盯的必须是**那一列的值**，而不是某次调用的
        返回值 —— 所以这里回头把那一列读出来，读完即权威。
        """
        from .ontology_service import OntologyService

        await OntologyService().retry_extract(
            snapshot.tenant_id,
            snapshot.document_id,
            snapshot.knowledge_base_id,
            strict=True,
            engine_chunks=engine_chunks,
        )

        async with get_db_session() as session:
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                snapshot.document_id, snapshot.tenant_id
            )
        rag_task_id = (doc.rag_task_id if doc is not None else None) or ""
        if not rag_task_id:
            # 走不到：`strict=True` 已经把「没拿到 task_id」变成异常了。留这一道是因为
            # 这里要是静默放过，看门狗会拿着空 id 一直等到硬超时，而原因（提交其实没成）
            # 在那一头完全看不出来。
            raise RuntimeError(
                f"{STEP_COMPILE} 步骤提交后文档 {snapshot.document_id} 上仍无 rag_task_id"
            )
        return rag_task_id

    # ========================================================
    # §4.1 ② 删除任务
    # ========================================================

    async def remove_task(
        self, tenant_id: str, space_id: str, task_id: str
    ) -> ApiResponse[None]:
        """按 `task_id` 清掉本运行方侧的残留（§4.1 ②）。

        **本侧的残留是什么**：一张接管行。它记着「这份文档归任务中心管、走到哪一步」。

        ⚠️⚠️ **已知缺口（2026-10-14）：本方法与新的「归属」口径不自洽，任务删除开放前必须先改这里。**

        2026-10-14 起，「归任务中心管」= 接管行存在（`MANAGED_STATES`，**含 `released`**），
        旧对账据此**不许替它发起任何下游工作**。而本方法把行写成 `released` —— 于是任务明明
        没了，文档却仍算「归任务中心管」：旧对账不肯驱动它，**也没有任务能驱动它**，这份文档
        就此搁置（`READY` 的还能检索，`PARSING` 的会由 `reconcile_documents` 收尾到 FAILED）。
        当前任务删除**未对外开放**，所以这个组合暂时到不了；但它是个**真缺口**，不是"以后再说"。

        开放删除之前的正确改法（二选一，届时再定）：
          · **删掉这张接管行** —— 「有卡 = 归任务中心管、卡没了 = 交回旧对账」的不变式最干净；
          · 或**新增一个「彻底交回」态**（不在 `MANAGED_STATES` 里）—— 保留审计痕迹，
            但要新起一个 DDL 迁移改 `state` 列的 COMMENT，并把 `rearm_for_step` 的 CAS 与
            用户按钮的文案逐处审一遍。
        无论选哪个，**上面「三件必须做对的事」里第 2 条的落点都会跟着变**（见该条）。

        ── 三件必须做对的事 ──

        1. **幂等**：删两次、删不存在的、压根没接管过，**都要回成功**。任务中心对这条路
           **也重发**（`task.delete` 出站没够着时最多 3 次、`task_id` 不变），第二次进来
           看见的可能是「上一次其实已经删干净了、只是回执没回来」。回失败会把这显示成
           「删除失败」，而任务中心那边因为这一下失败**一个字段都不改**、用户还得再点一次。
        2. **不动文档状态**。撤销的是任务中心那侧的编排，不是这份文档 —— 文档留在当前
           状态，本来该由既有对账接手。把它置 FAILED 等于让一次**管理侧**的操作把好数据
           打成失败，而且原因与这份文档毫无关系。

           ⚠️ **但 2026-10-14 之后这一条只兑现了一半**：接手的是**收尾**那趟
           （`reconcile_documents` 轮询在途任务、收敛 `PARSING`），**发起**那趟
           （`patrol_parsing_timeout` 重投解析）**不会再碰它** —— 因为这些行是
           `released`、属于 `MANAGED_STATES`，旧对账不许替它发起。`PARSING` 且**没有**
           在途任务号的文档因此会收敛到 FAILED（而不是被重投）。这正是上面那条缺口的
           表现形式，改法见上。
        3. **不取消 atomic-rag 的活**。`RAGClient` 根本没有取消任务的接口（只有
           `delete` / `delete_orphan_chunk` / `delete_batch`），所以在跑的那个任务会跑完 ——
           它的结果由**既有对账**接手：交还之前这里会把接管行上那个在途任务号抄到文档行上
           （`hand_over_in_flight_task_id`，与 `task_stopped` / `_abandon` 同一形状），
           对账据此按老规矩正常轮询这份解析（跑完 → READY、真失败 → FAILED），
           **不会**按「这份文档没有任务号」连判 3 拍把它判死、更不会跑过 SOFT 再插一份解析
           （那是「重复向量」的来路，见 `hand_over_in_flight_task_id` 的 docstring）。

        `tenant_id` 用于限定范围：拿到的接管行必须属于这个租户，跨租户的 `task_id`
        一次都不该被这次调用改到。
        """
        from ..models.task_center import TaskCenterDocState as _State

        # 任务删除对长步骤与用户停止同效：先打取消标记并唤醒进程内取消表。
        await self._mark_structured_cancel_requested(
            tenant_id, task_id, execution_id=None, cancel_local=True,
        )

        async with get_db_session() as session:
            repo = TaskCenterDocumentRepository(session)
            row = await repo.read_by_task_id(task_id, require_tenant(tenant_id))
            if row is None:
                # 没接管过 / 上一次已经清干净了 → 成功 no-op（第 1 条）。
                return ApiResponse.ok()
            if row.state == _State.RELEASED.value:
                # 再写一次同样的值，保持幂等（第 1 条）。不提前 return，是因为
                # 「已 released 的行上还可能留着 error_message」不值得再写一次 ——
                # 但它已经是终态，直接收工更省一次 UPDATE。
                return ApiResponse.ok()
            # ⚠️ 交还前先把在途任务号交给文档行（与 `task_stopped` / `_abandon` 同一形状）：
            # 不交的话，对账会按「这份文档没有任务号」连判 3 拍把它判死（≈90 秒
            # 「RAG 任务确认丢失…请重新上传」），而那份解析其实还在跑、之后还会推切片 ——
            # 一份能用的文档被打成坏的，且 FAILED 不在 patrol 的扫描面里、再也不会被重试。
            await hand_over_in_flight_task_id(
                session,
                document_id=row.document_id,
                tenant_id=row.tenant_id,
                rag_task_id=row.rag_task_id,
                step_code=row.current_step,
            )
            await repo.mark_released(
                row.document_id, error_message="任务已被删除，接管交还给既有对账"
            )
        logger.info(
            "任务中心 remove_task: task=%s doc=%s 接管行已交还", task_id, row.document_id
        )
        return ApiResponse.ok()

    async def _mark_structured_cancel_requested(
        self,
        tenant_id: str,
        task_id: str,
        *,
        execution_id: Optional[str] = None,
        cancel_local: bool = False,
    ) -> None:
        """停止/删除通知的协作取消：DB 取消标记 + 进程内长步骤取消表。"""
        from sqlalchemy import and_, or_, update

        from ..models.structured_data_asset import (
            KbDataIngestionRun,
            KbManagedIngestionBatch,
        )

        if cancel_local:
            mark_long_step_cancelled(
                require_tenant(tenant_id), task_id, execution_id,
            )
        stop_tenant = require_tenant(tenant_id)
        async with get_db_session() as session:
            for model, active_statuses in (
                (KbDataIngestionRun,
                 ("pending_dispatch", "building", "validating", "publishing")),
                (KbManagedIngestionBatch,
                 ("pending_dispatch", "extracting", "validating", "publishing")),
            ):
                conditions = [
                    model.tenant_id == stop_tenant,
                    model.task_center_task_id == task_id,
                    model.status.in_(active_statuses),
                ]
                if execution_id:
                    conditions.append(or_(
                        model.execution_id == execution_id,
                        and_(
                            model.status == "pending_dispatch",
                            or_(model.execution_id.is_(None), model.execution_id == ""),
                        ),
                    ))
                await session.execute(
                    update(model).where(*conditions).values(cancel_requested=True)
                )

    async def task_stopped(
        self,
        tenant_id: str,
        space_id: str,
        task_id: str,
        *,
        reason: Optional[str] = None,
        step: Optional[str] = None,
        execution_id: Optional[str] = None,
    ) -> ApiResponse[None]:
        """管理方**通知**：这条任务被用户停了（§4.1 ③，2026-09-30 加）。

        **我们怎么回应**（2026-12-01 口径修订）—— 分两种形态：

        * **当前步还在跑**（`execution_id` 非空）：**不弃单、不交还**。把接管行标成
          「这一步收口后就交还」（`last_step=True`），让看门狗等它按真实结果收口 ——
          解析跑完照样报成功、文档照样置 READY；编译步那侧由任务中心自己置停。
          **不再替在途步骤报「运行方主动弃单」的失败**：解析不依赖编译，停止只该停
          「还没开始的」步骤（用户 2026-12-01 定的口径）。
          代价：文档在解析结束前仍然锁着（`reparse_document` / `delete_document` 按
          「解析中」拒）—— 这是用户明确接受的取舍。
        * **两步之间**（`execution_id` 为空）：任务中心那侧本来就是 `pending`、已判停，
          这里**直接交还**接管行 —— 那正是解开文档锁的那一步（原 2026-09-30 的初衷：
          否则文档要等 30 分钟兜底/6 小时硬超时才解开）。

        ── 与 `remove_task` 三条相同的纪律（理由逐条见那边）──

        1. **幂等**：任务不存在 / 已经交还过 / 压根没接管过，**都要回成功**。
           ⚠️ 管理方今天**单次发送、不重发**（尽力而为），但运维手工重放、或将来改成带
           重发，都靠这一条兜。
        2. **不动文档状态**：交还的是「任务中心那侧的编排」，不是这份文档 —— 文档留在当前
           状态，下一个 30 秒由既有对账接手（`PARSING` 由 `patrol_parsing_timeout` 兜住、
           `READY` 是稳定态）。置 FAILED 等于让一次**管理侧**的操作把好数据打成失败，
           而原因与这份文档毫无关系。
        3. **不取消 atomic-rag 的活**：`RAGClient` 根本没有取消任务的接口（只有
           `delete` / `delete_orphan_chunk` / `delete_batch`），所以在跑的那个会跑完。

        ⚠️ **别把这条通知当成一定会到**：管理方发失败只记 warning（不让用户的「停止」
        失败），**收不到是可能的** —— 真到不了时，看门狗自己的超时判定与
        `TC_NO_DISPATCH_SEC` 兜底仍然在（只是更慢）。
        """
        from jonex_core.task_runtime import ExecutionContext

        # 发布任务没有 task_center_documents 接管行；停止/超时通知都先把该任务
        # 对应的发布批次标成取消，由发布切 active 前检查并清理 shadow。
        # ⚠️ 必须排在 timeout 的提前返回之前 —— 否则长步骤超时永远看不到取消标记。
        # execution_id 带着时只取消同一次执行，避免迟到的旧执行通知误杀重试后的新执行。
        await self._mark_structured_cancel_requested(
            tenant_id, task_id, execution_id=execution_id, cancel_local=True,
        )

        # ── 平台判超时（2026-11-27）：直接按超时收口，不等那个杀不掉的下游任务 ──
        # ⚠️ **超时这一档必须把结算结果说清楚**（2026-12-02）：任务中心要靠这个回执
        # 决定「开不开新运行」。原来任何异常都吞掉、无条件回 ok，等于把「没收拾干净」
        # 也报成「已收口」—— 平台随后开新运行，旧 compile 还在 compiling，重演
        # 「正在编译」互斥。用户停止（reason=None）保持原口径：尽力而为、回成功。
        if reason == "timeout":
            try:
                from .task_watch_service import TaskWatchService

                outcome = await TaskWatchService().settle_timeout(
                    tenant_id, task_id, step=step, execution_id=execution_id
                )
            except Exception as exc:  # noqa: BLE001 —— 超时这档要如实回失败
                logger.exception(
                    "平台通知超时，运行方收口失败: task=%s step=%s",
                    task_id, step,
                )
                return ApiResponse.fail(message=f"超时收口失败：{exc}"[:2000])
            if outcome in ("settled", "already_released"):
                logger.warning(
                    "平台通知超时，运行方已收口: task=%s outcome=%s step=%s execution=%s",
                    task_id, outcome, step, execution_id,
                )
                return ApiResponse.ok(data={"outcome": outcome})
            logger.warning(
                "平台通知超时，运行方未能收口，不能开新运行: "
                "task=%s outcome=%s step=%s execution=%s",
                task_id, outcome, step, execution_id,
            )
            return ApiResponse.fail(message=f"超时收口未完成：{outcome}")

        from ..models.task_center import TaskCenterDocState as _State

        # ── ① 只读定位（**短事务**）：只取「有没有在途、要上报给谁」这几个**标量** ──
        # ⚠️ 值必须在这一段里就抄出来：事务一关 ORM 行就 detached / expired，出了这个
        #    `async with` 再读 `row.space_id` 这类属性会炸（同 `_StepSnapshot` 的理由）。
        async with get_db_session() as session:
            row = await TaskCenterDocumentRepository(session).read_by_task_id(
                task_id, require_tenant(tenant_id)
            )
            if row is None:
                # 没接管过 / 上一次已经清干净了 → 成功 no-op（第 1 条）。
                return ApiResponse.ok()
            if row.state == _State.RELEASED.value:
                # 已是终态，直接收工（第 1 条）。
                return ApiResponse.ok()
            doc_id = row.document_id
            carrier = ExecutionContext(
                tenant_id=row.tenant_id,
                space_id=row.space_id,
                task_id=row.task_id,
                step_code=row.current_step or "",
                execution_id=row.execution_id or "",
            )

        # ── ② 当前步还在跑：**不弃单、不交还** —— 等它跑完按真实结果收口 ──
        # 用户口径（2026-12-01）：停止只该停「还没开始的」步骤（比如编译）；正在跑的
        # 解析**等它完成** —— 解析不依赖编译，把在跑的活按失败判死是错的。
        #
        # 做法：把接管行标成「本步即最后一步」（`last_step=True`）。看门狗收口那一刻
        # 按它决定**直接交还**，不会再等一个永远不来的下一步派活（那会落进
        # `TC_NO_DISPATCH_SEC` 的兜底，白等 30 分钟）。**不报失败、不清在途痕迹** ——
        # `mark_released` 会把 `execution_id` / `rag_task_id` 清掉，看门狗从此看不到
        # 这单活，等于弃单，正是这次要改掉的行为。
        #
        # ⚠️ 代价（用户已知）：文档在解析结束前**一直锁着**（`reparse_document` /
        # `delete_document` 仍按「解析中」拒）。原来那条「停止就立刻解锁」的路径，
        # 现在只覆盖「两步之间」（`execution_id` 为空，见下面 ③）。
        if carrier.execution_id:
            async with get_db_session() as session:
                repo = TaskCenterDocumentRepository(session)
                fresh = await repo.read_by_task_id(task_id, require_tenant(tenant_id))
                if fresh is None or fresh.state == _State.RELEASED.value:
                    return ApiResponse.ok()
                if fresh.execution_id != carrier.execution_id:
                    # ① → 这里之间这一步已经收口（或换了新一轮执行）：按「不在途」处置。
                    # `only_if_idle` 保证换了新执行时一个字节都不动。
                    await repo.mark_released(
                        fresh.document_id, only_if_idle=True, keep_report=True,
                    )
                    return ApiResponse.ok()
                changed = await repo.mark_stop_after_current_step(
                    fresh.document_id, expect_execution_id=carrier.execution_id,
                )
            logger.info(
                "任务中心 task_stopped: task=%s doc=%s 当前步仍在跑，标记为收口后交还: changed=%s",
                task_id, doc_id, changed,
            )
            return ApiResponse.ok()

        # ── ③ 不在途（上一步已收口、正等下一步派活）：重读 → 交任务号 → 交还 ──
        # 重读一行：① 到这里的宽度里，另一次派活 / 另一次收口可能刚动过这行。
        async with get_db_session() as session:
            repo = TaskCenterDocumentRepository(session)
            fresh = await repo.read_by_task_id(task_id, require_tenant(tenant_id))
            if fresh is None or fresh.state == _State.RELEASED.value:
                # ① 之后被别的路交还了（或行没了）→ 已经不用我们交，收工。
                return ApiResponse.ok()
            if fresh.execution_id is not None:
                # ① 之后冒出了在途执行（新一轮派活刚接手）→ 不是「两步之间」，
                # 一个字节都不能动（尤其别把它的任务号抄到文档行上）。
                return ApiResponse.ok()

            # 交任务号与交还**同一个事务、且顺序不能反**：`mark_released` 会清掉行上的
            # `rag_task_id`，先交还就再也抄不出来了（理由见 `hand_over_in_flight_task_id`）。
            await hand_over_in_flight_task_id(
                session,
                document_id=fresh.document_id,
                tenant_id=fresh.tenant_id,
                rag_task_id=fresh.rag_task_id,
                step_code=fresh.current_step,
            )
            await repo.mark_released(
                fresh.document_id,
                error_message="任务被用户停止，接管交还给既有对账",
                # 走到这里的行**没有在途执行**（上一步已收口、正等下一步派活），
                # 交还它就是解开文档锁；`keep_report=True` 保留上一份成功报文，
                # 管理方补拉那一步时拿到的仍是真实结论，而不是 `unknown`。
                only_if_idle=True,
                keep_report=True,
            )
            doc_id = fresh.document_id
        logger.info(
            "任务中心 task_stopped: task=%s doc=%s 接管行已交还（任务被用户停止）",
            task_id,
            doc_id,
        )
        return ApiResponse.ok()

    async def query_step_status(
        self, envelope: ExecutionEnvelope
    ) -> Optional[StepStatusQuery]:
        """**管理方主动问**：这个子任务现在什么情况（§4.1 ④，2026-10-11 加）。

        ## 只读

        这是「看一眼」，不是「推一把」—— 整个方法**不写一个字**。想改状态的走它自己的
        收口路径（`mark_step_handled` / `mark_released`）。

        ## 靠接管行一行就能回答

        接管行（`task_center_documents`）本来就记着管理方要的全部东西：

        | 接管行 | 回答 |
        | --- | --- |
        | 在途 + `execution_id` **空** | `pending_dispatch`（收下了、还没等到派活） |
        | 在途 + `execution_id` **非空** | `running` |
        | 已交还 + `last_report` 里 `status='success'` | `succeeded` |
        | 已交还 + `last_report` 里 `status='failed'` | `failed` |
        | 没有接管行 / 已交还但**没有结论** | **`unknown`** |

        ⚠️ **最后一档不是「失败」**：`unknown` 的语义是「**这活不归我 / 我说不清**」——
        管理方对它有**独立处置**（记明确原因，不聚合进业务失败）。最典型的来源是
        「任务被删过」（`remove_task` 交还时**不表态**，`last_report` 留 NULL）。
        把它读成失败，等于把一次**管理侧的操作**算成**运行方的业务失败**。

        ⚠️ **`envelope.step_code` / `node_id` 这里不参与判断**：运行方手里**一份文档
        只有一条接管行**，它记的是「**最近**跑到哪一步」；管理方来问的必然是
        **在途或刚收口**的那一步，与接管行对得上。真要按 `node_id` 分别记账，
        得另开一张表 —— 那是另一种设计，本方法刻意不往那个方向走。
        """
        # 表格发布步骤没有 task_center_documents 接管行，先查本进程内存副本，
        # 再查 Redis：Redis 不可用时本进程执行过的长步骤仍能回答真实状态。
        payload = _LONG_STEP_LOCAL_STATES.get(envelope.execution_id)
        if payload is None:
            try:
                from jonex_core.common.cache import CacheUtil

                raw = await CacheUtil.get(self._step_report_key(envelope.execution_id))
                payload = json.loads(raw) if raw else None
            except Exception as exc:  # noqa: BLE001 — 缓存只是加速，回退接管行
                logger.warning(
                    "查询表格步骤终态缓存失败 execution=%s err=%s",
                    envelope.execution_id, exc,
                )
        if payload:
            status = str(payload.get("status") or "").lower()
            if status == "running":
                step = payload.get("step") or envelope.step_code or ""
                return StepStatusQuery(
                    status=STEP_STATUS_RUNNING,
                    detail=f"正在执行 {step}".strip(),
                )
            if status == "success":
                return StepStatusQuery(
                    status=STEP_STATUS_SUCCEEDED, report=payload,
                )
            if status == "failed":
                return StepStatusQuery(
                    status=STEP_STATUS_FAILED,
                    report=payload,
                    detail=str(payload.get("error_message") or "")[:500],
                )

        tenant_id = require_tenant(envelope.tenant_id)
        async with get_db_session() as session:
            row = await TaskCenterDocumentRepository(session).read_by_task_id(
                envelope.task_id, tenant_id,
            )
            if row is None:
                return StepStatusQuery(
                    status=STEP_STATUS_UNKNOWN,
                    detail=f"没有任务 {envelope.task_id} 的接管记录",
                )
            # 事务一关 ORM 对象就 detached 了 —— 用到的列**在这里全部取出来**。
            state = row.state
            execution_id = row.execution_id
            current_step = row.current_step or ""
            last_report = row.last_report
            handled_execution_id = row.handled_execution_id

        def _settled() -> Optional[StepStatusQuery]:
            """按**最后一次收口的那份上报报文**答终态（没有报文就说「说不清」）。

            ⚠️ **原样带回 `report`**：管理方拿它当一条上报消化，而「成功」那份里
            **带着产出**（`outputs` / `output_refs`）—— 没有产出，管理方写了「成功」
            也派不出下一步。
            """
            if not isinstance(last_report, dict):
                return None
            # **报文必须属于你问的那一次执行**：`mark_released` 写入时带了
            # `_execution_id`。不比对的话，补拉上一步（parse）会拿到下一步
            # （compile）的失败原因，答非所问。老报文没有标记，按原口径兜底。
            report_exec = last_report.get("_execution_id")
            if (
                report_exec
                and envelope.execution_id
                and report_exec != envelope.execution_id
            ):
                return None
            if last_report.get("status") == "success":
                return StepStatusQuery(status=STEP_STATUS_SUCCEEDED, report=last_report)
            if last_report.get("status") == "failed":
                return StepStatusQuery(
                    status=STEP_STATUS_FAILED, report=last_report,
                    detail=str(last_report.get("error_message") or "")[:500],
                )
            return None

        # ── ⚠️ **先看「管理方问的这一步是不是已经收口了」**（2026-10-11 加）──
        #
        # 非末步（`parse` / 遗留 `ingest`）收口时是 `release=False` —— 行**仍停在
        # `managed`**、`execution_id` 被清空。只按「在途」判会把它答成
        # `pending_dispatch`（「已受理，等派活」），而**这一步其实已经成功**了。
        #
        # 判据：`envelope.execution_id` 是**管理方派活时给的那个编号**，
        # `handled_execution_id` 是**运行方收口时记下的同一个编号** ——
        # 两者相等就说明「**你问的正是我已经收口的那一次**」，可以直接答终态。
        if envelope.execution_id and envelope.execution_id == handled_execution_id:
            settled = _settled()
            if settled is not None:
                return settled

        if state in ACTIVE_STATES:
            if execution_id:
                return StepStatusQuery(
                    status=STEP_STATUS_RUNNING, detail=f"正在跑 {current_step}".strip(),
                )
            return StepStatusQuery(
                status=STEP_STATUS_PENDING_DISPATCH, detail="已受理，等任务中心派活",
            )
        # 已交还 —— 看那份收口报文
        return _settled() or StepStatusQuery(
            status=STEP_STATUS_UNKNOWN,
            detail="接管记录已交还且没有收口报文（多半是任务被删过）",
        )


class _StepSnapshot:
    """`_prepare_step` 从 DB 里拍下来的、发下游要用的那几个值。

    存在的唯一理由：**事务一关 ORM 对象就 detached**，而「读 + 记账」与「发下游 + 回写」
    必须分在两段事务里（见 `_handle_step` 的注释）。所以中间横着一个普通的值对象，
    而不是让一段事务跨越一个 HTTP 调用。
    """

    __slots__ = (
        "tenant_id",
        "execution_id",
        "document_id",
        "knowledge_base_id",
        "file_path",
        "file_name",
        "storage_backend",
        "storage_key",
        "schema_version",
        "backend",
        "kb_type",
        "intent",
        "content_generation",
        "old_rag_doc_ids",
        "vlm_override",
        "table_ingestion_mode",
    )

    def __init__(
        self,
        *,
        tenant_id: str,
        execution_id: str,
        document_id: str,
        knowledge_base_id: str,
        file_path: str,
        file_name: str,
        storage_backend: str,
        storage_key: str,
        schema_version: int,
        backend: str,
        kb_type: str,
        intent: str = task_intent.INTENT_UPLOAD,
        content_generation: int = 0,
        old_rag_doc_ids: Optional[list] = None,
        vlm_override: str = "",
        table_ingestion_mode: str = "",
    ) -> None:
        # 前两个来自执行上下文（不是从文档行读的），其余来自接管行 + 文档行。
        # 全部在构造时定死 —— 快照就该是不可变的，不再有「事后补一个字段」这种口子。
        #
        # 后三项（`intent` / `content_generation` / `old_rag_doc_ids`）都给了默认值：
        # **只有「重新解析」那条路用得到它们**，上传那条路（`upload` / `prepare_only`）
        # 一格都不读。给默认值是让「上传那三步」的调用点不必凭空编三个值出来
        # —— 编出来的值（比如 `intent="reparse"`）恰好是会把一次上传变成全量替换的东西。
        self.tenant_id = tenant_id
        self.execution_id = execution_id
        self.document_id = document_id
        self.knowledge_base_id = knowledge_base_id
        self.file_path = file_path
        self.file_name = file_name
        self.storage_backend = storage_backend
        self.storage_key = storage_key
        self.schema_version = schema_version
        self.backend = backend
        self.kb_type = kb_type
        self.intent = intent
        self.content_generation = content_generation
        self.old_rag_doc_ids = list(old_rag_doc_ids or [])
        # [jonex] KB 级 VLM 覆盖（P2b）：派活那一刻从库里读到的覆盖值。
        # **空字符串 = 这个库没配置** ⇒ 下游请求里不带 `kb_vlm_override` 键，
        # 由引擎沿用自己现有的默认链（注册表 → VLM_MODEL_NAME）。
        # 存在快照里而不是发请求时现读：一份文档这次派活用哪个模型，应该与它的
        # 幂等键 / 起点时刻一致 —— 中途改配置只影响**下一次**派活。
        self.vlm_override = vlm_override
        # [阶段 0A] 表格入库模式：structured / document_safe。
        # 与 vlm_override 同理，派活那一刻从 knowledge_info 读定；空 = 老行为
        # （调用方没传时由引擎按 structured 处理，保证灰度外的调用零变化）。
        self.table_ingestion_mode = table_ingestion_mode


def _require_task_id(result: Any, step_code: str) -> str:
    """从下游回包里取 `task_id`；取不到就抛（由调用方转成显式拒）。

    **取不到不能当成功**：没有 task_id 就没有「这一步跑完了没有」的观测点，
    看门狗会一直等到硬超时。当场拒绝能让用户马上看见，而不是等 6 小时。
    """
    task_id = (result or {}).get("task_id") if isinstance(result, dict) else None
    if not task_id:
        raise RuntimeError(f"{step_code} 步骤的下游未返回 task_id")
    return str(task_id)


# ============================================================
# §4.2 ② 提交：上传路径与看门狗补交**共用这一处**
# ============================================================
#
# 两个调用点（`services/document_service.py::_upload_via_task_center` 与
# `services/task_watch_service.py::_supervise_submission`）做的事完全一样：拿同一个
# `task_id` 提交同一条编排。分开写两份的话，「哪一档算成」这种判据迟早分叉 ——
# 而它正好是最容易判错的地方（`REUSED` 看着像失败，其实是成功）。


async def submit_ontology_task(
    *,
    tenant_id: str,
    space_id: str,
    task_id: str,
    document_id: str,
    knowledge_base_id: str,
    kb_type: str,
    backend: str,
    task_source: str,
    task_name: Optional[str] = None,
    operator_id: Optional[str] = None,
    file_name: Optional[str] = None,
) -> SubmissionResult:
    """把一份接入任务中心的文档提交给任务中心（§4.2 ②）。

    **`task_id` 由调用方提前生成**（`str(uuid4())`）并先落到自己的行上，两个理由：

    1. 它是这条路**唯一的重试前提** —— `submit` 只在自带 `task_id` 时重试（服务端
       `init_task` 不做幂等去重，不带 id 重发就是新建第二条任务）；
    2. 重发撞上自己上一次建的那条会回 1006，SDK 判 `REUSED` —— **那是成功**，不是
       拒绝（详见 `SubmissionDisposition.REUSED`）。

    **租户显式传、不从上下文回落**：两个调用点里，看门狗那一个跑在后台循环那一帧，
    根本没有 `TenantContext`，回落会收出空租户 —— 而 `TenantIsolationError`（3005）
    属「明确拒绝」，重发多少次都是同一句话。

    `inputs` 只放两件东西：`document_id` 与 `knowledge_base_id`。任务的每一步都由
    任务中心按上一步的 `outputs` 往下传（`bind_inputs`），所以这里给的是**链路起点**
    需要的值，不是每一步的入参。

    `kb_type` **必须由调用方显式传**（`lightrag` / `openkb` / `jonex_wiki`）：与
    `backend` 一起决定提交到**哪条编排**（`definition_for_kb_type`）。两类 wiki 库的
    `backend` 都**决定 parse 走哪条下游**：`rag` → atomic-rag `parse_only`；
    `jonex_anything` → jonex_anything `insert` + 交付产物（openkb 交付 `content_md`、
    jonex_wiki 交付 `content_list`；编译步两边相同）。openkb 自 P4b 2026-10-17 起
    不再被 `resolve_backend` 硬回落 `rag`。

    `backend` **必须由调用方显式传**（`rag` / `jonex_anything`）：它决定提交到**哪条
    编排**（`definition_for_backend`）。**不要传「当前开关的值」** —— 传的是**这份
    文档当初提交时定下的那条**（粘性值）：看门狗补交与上传路径隔了几十分钟，中间开关
    可能被翻转过；按翻转后的值重交，会让一份已经在任务中心链上跑了一半的文档**换一条
    编排重来**（任务中心那边是同一条任务、同一个 `task_id`，但步骤集合变了）。

    ── `task_name`（纯展示）──

    任务实例名，调用方传**文档名**（`document.file_name`）。不传 / 只给空白的话，
    任务中心那边会退回用**编排定义的名字**（`TaskSubmission.name` 的既定语义）——
    于是任务列表里一排「文件处理（Ontology）」，看不出哪条是哪份文档。

    ⚠️ **它只在任务诞生那一刻有意义**，别指望它能被后来的操作改掉：
    「重新解析 / 重新编译」走的是任务中心现成的「重跑某一步」，**任务行一条都不重建**、
    名字自然也不动。在这两个按钮上花心思改任务名是白费力气。

    ⚠️ **它不参与任何判定**（不进 `inputs`、不决定跑哪条编排、不决定跑哪一版）——
    所以调用方读不到文档名时传空即可，不要为了拼一个名字去多查一次库。

    ── `task_source`（**必传**，2026-10-13 加）──

    这条任务是哪个入口来的（如 `knowledge_base.file.manual_upload`）。**必须由调用方显式传，
    不要在这里从 env / 库里现推** —— 两个调用点（上传路径、看门狗补交）拿到的都是
    **文档行上那个粘性值**（`data_source_type`），经 `task_source_for_access_type`
    换算后传进来。在这条公共出口里现推的话，看门狗那一帧要额外查一次库，
    多出来的那次查询没有任何收益。
    """
    from jonex_core.task_runtime import get_task_runtime

    return await get_task_runtime().submit(
        TaskSubmission(
            definition_id=definition_for_kb_type(kb_type, backend),
            space_id=space_id,
            task_id=task_id,
            # 2026-11-18 过渡期：**新旧四个键同传**。
            #   新契约（v3 起）：`document` = {document_id, file_name}、`knowledge_id`；
            #   旧契约（v1/v2）：`document_id`、`knowledge_base_id`。
            # `normalize_by_schema` 只装 schema 声明过的键，所以两套版本各取所需、
            # 都能通过必填校验。等旧版本不再被指定后可摘掉旧键。
            inputs={
                "document": {
                    "document_id": document_id,
                    "file_name": file_name or task_name or "",
                },
                "knowledge_id": knowledge_base_id,
                "document_id": document_id,
                "knowledge_base_id": knowledge_base_id,
            },
            # 任务来源（**任务中心那条路必传**）：协议层写死枚举，由调用方按
            # `data_source_type` 经 `task_source_for_access_type` 换算好传进来。
            # 看门狗补交时从文档行重算同一个值 —— 同一条映射，不会分叉。
            task_source=task_source,
            # 空白名交给任务中心回落成定义名（它的既定语义），这里不做「是不是空的」
            # 判断 —— 判据只能有一份，多一份就多一处会分叉的地方。
            name=task_name or None,
            operator_id=operator_id,
            # jonex_wiki 的 compile 是整库编译，同一知识库同时只能跑一个；
            # openkb / lightrag 是逐篇编译/本体抽取，不限制。
            concurrency_scopes=(
                [{"step_code": "compile", "key_inputs": ["knowledge_id"]}]
                if kb_type == "jonex_wiki"
                else []
            ),
        ),
        tenant_id=tenant_id,
    )


async def submit_semantic_publish_task(
    *,
    tenant_id: str,
    space_id: str,
    task_id: str,
    document_id: str,
    knowledge_base_id: str,
    table_index: Optional[int] = None,
    sheet_index: int = 0,
    transform: Optional[dict] = None,
    expected_spec_hash: str = "",
    task_name: Optional[str] = None,
    operator_id: Optional[str] = None,
) -> SubmissionResult:
    """提交一条 semantic 发布任务（独立于文档 parse/compile 链）。

    任务只含一个 `publish` 步骤；发布服务在步骤内完成转换、shadow、
    回归和 active 切换。`task_id` 由调用方生成并落到入库批次上，重发
    撞上同一条任务时按 `REUSED` 收口。
    """
    from jonex_core.task_runtime import get_task_runtime

    inputs: dict = {
        "document_id": document_id,
        "knowledge_base_id": knowledge_base_id,
        "sheet_index": int(sheet_index or 0),
    }
    if table_index is not None:
        inputs["table_index"] = int(table_index)
    if transform:
        inputs["transform"] = transform
    if expected_spec_hash:
        inputs["expected_spec_hash"] = expected_spec_hash
    return await get_task_runtime().submit(
        TaskSubmission(
            definition_id="definition-kb-semantic-publish",
            space_id=space_id,
            task_id=task_id,
            inputs=inputs,
            version_no=2,
            name=task_name or None,
            operator_id=operator_id,
            task_source="knowledge_base.semantic.publish",
        ),
        tenant_id=tenant_id,
    )


async def submit_managed_refresh_task(
    *,
    tenant_id: str,
    space_id: str,
    task_id: str,
    batch_id: str,
    knowledge_base_id: str,
    data_source_id: str,
    task_name: Optional[str] = None,
    operator_id: Optional[str] = None,
) -> SubmissionResult:
    """提交一条外部 PostgreSQL 受管入湖任务（单 `managed_publish` 步骤）。"""
    from jonex_core.task_runtime import get_task_runtime

    return await get_task_runtime().submit(
        TaskSubmission(
            definition_id="definition-kb-managed-refresh",
            space_id=space_id,
            task_id=task_id,
            inputs={
                "batch_id": batch_id,
                "knowledge_base_id": knowledge_base_id,
                "data_source_id": data_source_id,
            },
            version_no=1,
            name=task_name or None,
            operator_id=operator_id,
            task_source="knowledge_base.semantic.managed",
        ),
        tenant_id=tenant_id,
    )


def submission_accepted(result: SubmissionResult) -> bool:
    """这次提交算不算「任务已经在任务中心了」。

    `CREATED` 与 `REUSED` **都算成** —— 后者是「上一次其实已经建成了、只是响应在回来
    的路上丢了」，重发撞上的正是自己上次建的那条。判成失败会让调用方**换一个 id 重来**，
    于是同一条任务被建第二遍 —— 恰好是自带 `task_id` 要防的那件事。

    其余两档（`RETRYABLE_UNKNOWN` / `REJECTED`）都由调用方按「没成」处置：留痕、计数，
    下一轮（或看门狗下一拍）拿**同一个 `task_id`** 再来。
    """
    return result.disposition in (
        SubmissionDisposition.CREATED,
        SubmissionDisposition.REUSED,
    )


# ============================================================
# §4.2 ③ / ④ 重跑步骤：两个按钮的唯一出口
# ============================================================
#
# 「重新解析 / 重新编译」都走这里。**它们不是新任务**（用户定的）：用的是任务中心现成
# 的「重跑某一步」/「重跑某几步」—— 同一条任务、同一个 `task_id`，把那些步骤原地重置、
# 由它重新派活。任务中心那边一个字都不用改，我们只是去调它已有的口。
#
# ⚠️ **任务中心没给运行方开「整条任务重跑」的口**（SDK 里没有 `retry_task`），所以
# 「重跑一步 / 几步」是运行方唯一的重跑入口。
#
# ⚠️ **两者前提相同**（都是明确拒绝，不是静默失败）：任务已经跑完、要重跑的那一步也
# 已经结束、它的上游都成功。后两个正是「重跑 `compile_1`」必须在 `ingest_1` 成功之后
# 才发得出去的原因 —— 上游没成功时任务中心会回「上游还没成功」，我们据此显式报错。
#
# 批量版（④）多两条自己的校验：名单不能空/不能有重复、名单的顺序不能连成环 ——
# 都在任务中心那边判，这里只是原样转发（别排序、别去重）。


async def hand_over_in_flight_task_id(
    session: Any,
    *,
    document_id: str,
    tenant_id: str,
    rag_task_id: Optional[str],
    step_code: Optional[str] = None,
) -> None:
    """交还接管行**之前**，把在途的下游任务号抄到文档行上（2026-09-30 用户拍板，甲案）。

    ## 要治的链（已实测复现）

    运行方有两种「把接管行交还给既有对账」的时刻：用户点停止（`task_stopped`）与看门狗
    自己放弃（`_abandon`，比如「管理方那边这次编排已经结束」）。两处都只 `mark_released`
    —— 而这条链于是断在文档那一侧：

    - **任务中心链的文档行上没有 `rag_task_id`**：下游任务号只写在**接管行**上（上传时
      整段老路径不执行，那句 `set_status(rag_task_id=…)` 从来没跑过）；
    - 既有对账扫 `PARSING` / `INGESTING` 时带 `exclude_task_center_managed=True`，
      **唯一的保护就是「接管行还在途」**（`reconciliation_service.reconcile_documents`
      那段注释自己写明：排除就是为了防止 patrol 判超时后**重新 insert、产出重复向量**）；
    - 接管行一交还，这份文档立刻回到对账视野，而它**没有任务号** →
      `_verify_chain(entry="null_task_id")` → 连续 3 拍（≈90 秒）→
      「**RAG 任务确认丢失…请重新上传**」；跑过 SOFT（3600 秒）还会**再插一份解析**、
      与仍在跑的那份分叉 —— 重复向量。

    ## 抄过去之后

    对账按**老规矩**接着轮询这份解析：还在跑 → 跳过；跑完 → 照常收成 READY（切片确实
    推上去了，`rag_doc_ids` 也会补上）；真失败 → FAILED。**既不误判，也不会重复解析。**

    ## 三条边界

    - **`rag_task_id` 为空就什么都不做**：它非空才等于「这一步的活已经派给下游引擎了」。
      「两步之间、等下一步派活」那种形态不带任务号 —— 那时的文档要么没进 `PARSING`，
      要么由 `ontology_status` / `llm_wiki_compile_status` 单独跟，在文档行上乱写一个
      任务号只会让「重新解析」里那道「有没有在跑的任务」的检查问错对象。
    - **`compile` 步不交**（`step_code == "compile"` 直接返回）：那一步写进接管行的
      不是 atomic-rag 的解析任务号，而是 **openkb 的 Wiki 编译任务号**（`_submit_wiki_compile`），
      口径与文档列的 `rag_task_id` 不符；而编译步跑的时候文档已经是 `READY`，
      **不在既有对账的扫描面里**（它只扫 `PARSING` / `INGESTING`），压根不需要这个号。
    - **只写 `rag_task_id` 一列、不动文档状态**（走
      `KnowledgeDocumentRepository.set_rag_task_id`）：状态归既有对账与用户操作，这次交出去的
      只是「这份内容现在归谁在产」这个事实；而用 `set_status(doc, doc.status, …)` 会把
      刚才读到的状态**回写**一遍，白白多一个丢更新的窗口。

    ⚠️ **必须与 `mark_released` 在同一个会话（同一个事务）里、且排在它前面**：
    `mark_released` 会把接管行上的 `rag_task_id` 清掉，先交还就再也抄不出来了；
    而两次独立提交中间崩一下，就会留下「行已交还、文档行没有任务号」那格 —— 正是本函数
    要治的东西。
    """
    if not rag_task_id or step_code == STEP_COMPILE:
        # 没有在途任务号（「两步之间」）→ 没什么可交的；
        # `compile` 步手上的那个号是 **Wiki 编译任务号**、不是解析任务号（见 docstring），
        # 而且那时文档已 `READY`、不在对账扫描面里 → 不交。
        return
    # 只写这一列：文档行被别的流程同时改状态时，不会拿旧状态盖回去（见仓储那处的说明）。
    # 文档已被删 / 查不到时这条 UPDATE 命中 0 行，什么都不做 —— `mark_released` 该做还做。
    await KnowledgeDocumentRepository(session).set_rag_task_id(
        document_id, tenant_id, rag_task_id
    )
    logger.info(
        "接管行交还前把在途任务号交给文档行 doc=%s rag_task=%s（此后由既有对账接着轮询）",
        document_id,
        rag_task_id,
    )


async def shutdown_long_step_tasks(timeout: float = 30.0) -> None:
    """服务关闭时等待并收口长步骤后台任务（避免正常重启直接丢活）。"""
    pending = list(_LONG_STEP_BACKGROUND_TASKS)
    if not pending:
        return
    done, still = await asyncio.wait(pending, timeout=timeout)
    for task in still:
        task.cancel()
    if still:
        await asyncio.gather(*still, return_exceptions=True)
    logger.info("长步骤后台任务关闭收尾: done=%d cancelled=%d", len(done), len(still))


async def rearm_for_rerun(
    session: Any,
    *,
    tenant_id: str,
    document_id: str,
    step_code: str,
) -> Dict[str, str]:
    """两个按钮共用的第一段：**校验有没有可重跑的任务，并原子地把接管行武装好**。

    返回 `{"task_id": ..., "space_id": ...}`（调用方拿它去调 `retry_subtask_for_step` /
    `retry_subtasks_for_steps`）。**必须在调用方自己的事务里调**（`session` 是它传进来的
    那一个）—— 武装接管行要与「文档行上那些粘性值的写入」同一次提交，分两次的结果见
    `document_service.reparse_document` 里那段 ⚠️。

    ── 两种失败，都是**明确报错**、不是静默兜底 ──

    1. **没有接管行** → `err.kb.task_center.no_task`。成因只有两种：这份文档是在接入
       任务中心**之前**上传的（那时候还没有接管行），或者它的任务被删过（`remove_task`
       会把行留在 `released`、而不是删掉，所以严格说只剩第一种会走到这里）。
       ⚠️ **绝不「顺手新建一条任务」**：用户定的口径是「重新解析 / 重新编译只是重来一次、
       不是新起一个任务」，偷偷建一条等于把一次「重来」变成一份**新的**运行记录，
       配额、并发名额、任务列表都会多出一条没人预期的东西。
    2. **武装不上**（`rearm_for_step` 返回 `False`）→ `err.kb.task_center.rearm_conflict`。
       那个写口的条件是 `state='released'`，所以落空只可能是「从读到写之间行变了」：
       文档正好被接管（另一次上传 / 任务中心刚开始派活），或行已经不指向这条任务。
       ⚠️ 这里**不能再重试**：调用方读到的事实已经过期，重试会拿着旧前提去改当前的行。

    两个错误都用 `ResourceConflictError`（1003）—— 与「文档正在由任务中心处理」那道
    用户拦截**同一个码**：对用户来说这三件事是同一类（「现在这份文档不能这么操作」），
    分三个码只会让前端多三处分支，而处置动作完全一样（等一等 / 重新上传）。
    """
    repo = TaskCenterDocumentRepository(session)
    row = await repo.read(document_id, tenant_id)
    if row is None:
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.no_task",
                fallback=(
                    "这份文档没有任务中心任务，无法重跑它的步骤；"
                    "请重新上传这份文档后再试"
                ),
            ),
            details={"document_id": document_id},
        )
    armed = await repo.rearm_for_step(
        document_id,
        tenant_id=tenant_id,
        task_id=row.task_id,
        step_code=step_code,
        # **按钮武装要清掉 `handled_execution_id`**：否则「managed + execution_id 空 +
        # handled 非空」的形状与「任务重试」完全同形，派活时会被
        # `console_retry_reparse` 再判一次重跑，导致文档二次重置、代次跳号、
        # 多一条永远收不掉的 running 埋点。
        clear_handled=True,
    )
    if not armed:
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.rearm_conflict",
                fallback="这份文档的任务刚刚被别处改动，请稍后再试",
            ),
            details={"document_id": document_id, "state": row.state},
        )
    # 武装后的实况快照：`updated_at` 供调用方在失败补偿时做 CAS（防止旧武装的补偿
    # 拆掉另一次重新武装 / 已接手的新执行）。`read` 已带 populate_existing。
    armed_row = await repo.read(document_id, tenant_id)
    return {
        "task_id": row.task_id,
        "space_id": row.space_id,
        "row_updated_at": (
            getattr(armed_row, "updated_at", None) if armed_row is not None else None
        ),
    }


async def retry_subtask_for_step(
    *,
    tenant_id: str,
    space_id: str,
    task_id: str,
    step_code: str,
    operator_id: Optional[str] = None,
) -> SubtaskRetryResult:
    """要求任务中心**重跑这一条任务里的某一步**（按 `node_id` 寻址）。

    `step_code` 由调用方给（`parse` / `compile`），节点名在这里翻
    （`node_id_for_step`）—— 调用方不该知道 `parse_1` 这种编排内部的名字。

    **没被受理会在 SDK 里自动重发**（3 次 / 退避 0.5s、1s），所以这里的返回是
    「裁决」，不是「我发过」。`reused`/`retried` 都算成的判据收口在 `retry_accepted`。

    `tenant_id` 与 `space_id` 都**显式传**：一个调用点在用户请求里（两个按钮）、
    另一个在看门狗那一帧（**那里没有 `TenantContext`**）—— 回落会收出空租户，
    而 `TenantIsolationError`（3005）是「明确拒绝」，重发多少次都是同一句话。
    """
    from jonex_core.task_runtime import get_task_runtime

    return await get_task_runtime().retry_subtask(
        tenant_id,
        space_id,
        task_id,
        node_id_for_step(step_code),
        operator_id=operator_id,
    )


async def retry_subtasks_for_steps(
    *,
    tenant_id: str,
    space_id: str,
    task_id: str,
    step_codes: Sequence[str],
    operator_id: Optional[str] = None,
) -> SubtaskRetryResult:
    """要求任务中心**按给的顺序重跑这条任务里的某几步**（§4.2 ④）。

    `step_codes` 由调用方给（目前只有 `[parse, compile]` 一种用法），节点名在这里
    逐个翻（`node_id_for_step`）—— 调用方不该知道 `parse_1` 这种编排内部的名字。

    ── **顺序就是执行顺序，别排序、别去重** ──

    批量口按名单顺序把「先后」写进任务中心的依赖里（第 i 步等第 i-1 步成功），所以
    `[parse, compile]` 的含义是「先重解析、等它成功了再重编译」，不是「两步一起跑」。
    一旦在这里 `.sort()` 或塞进 `set` 去重，**顺序就没了** —— 那会让 `compile_1` 跟
    正在重建切片的解析步抢跑（读到的还是旧切片，重编译出来的是过期的本体），而这是
    **静默**的：两边都成功、没有任何报错。所以本函数对入参**一个字都不动**，原样转发。

    ⚠️ 反过来，名单要是写反了（下游在前），任务中心会**明确拒绝**（那会连成环）——
    这正是「顺序有意义」的证明：它宁可报错也不猜。

    **没被受理会在 SDK 里自动重发**（3 次 / 退避 0.5s、1s），所以这里的返回是
    「裁决」，不是「我发过」。`reused`/`retried` 都算成的判据收口在 `retry_accepted`
    （批量复用同一套判定与同一套枚举，见 SDK `TaskRuntime.retry_subtasks`）。

    `tenant_id` 与 `space_id` 都**显式传**：调用点在用户请求里（「重新解析」按钮），
    那里虽然有 `TenantContext`，但显式传能与另一个按钮（`retry_subtask_for_step`）
    保持同一形状 —— 两处的回落口径不一致是最难查的一类差异。
    """
    from jonex_core.task_runtime import get_task_runtime

    return await get_task_runtime().retry_subtasks(
        tenant_id,
        space_id,
        task_id,
        [node_id_for_step(step_code) for step_code in step_codes],
        operator_id=operator_id,
    )


#: 任务中心那侧「某一步**跑完了**」的四档（`SubtaskStatus` 的结束态）。
#:
#: ⚠️ **不是** KB 侧的 `DocStatus`、也**不是**协议层的 `STEP_STATUS_*`：这是
#: `task.subtask_get` 回包里 `data.status` 的取值域（`SubtaskItemResponse`），
#: 与任务中心 `SUBTASK_TERMINAL_STATUSES` 指的是同一件事 —— 那边住能力层
#: （`capabilities/task_center/`），KB 侧不该反向依赖，所以在这里写一份。
#: 漂移的症状是「名单里多带 / 少带一步」，两种都**不报错**（少带了由依赖兜住、
#: 多带了整批被拒）—— 改任务中心那几档时这里要一起改。
#: ⚠️ **`stopped` 是 2026-10-15 跟任务中心一起加的**：被用户停掉的那一步与失败 / 超时
#: 同档 —— 它同样「跑完了、有明确结论」，重跑它就是「重新排队」。
#: 少了它，KB 侧读到的 `stopped` 会被当成「还在跑」，保守侧会**只交解析**，
#: 于是「用户停过的那一步」永远重跑不到编译那一段。
SUBTASK_TERMINAL_STATUSES = frozenset({"success", "failed", "timeout", "stopped"})

#: 任务中心那侧「整条任务**已经结束**」的三档（`TaskStatus` 的终态）。
#:
#: 与 `SUBTASK_TERMINAL_STATUSES` 同一类拷贝：定义在
#: `capabilities/task_center/models/enums.py` 的 `TaskStatus`，KB 侧不该反向依赖能力层，
#: 所以在这里写一份。`stopped` 必须在内 —— 用户停任务时，正在跑的子任务还会停在
#: `running`，**只有任务这一问看得出已经结束**；少了它，看门狗会一直等到 6 小时硬超时。
#: 机器闸见 `tests/unit/test_reparse_step_codes_constants.py`。
TASK_TERMINAL_STATUSES = frozenset({"completed", "failed", "stopped"})

#: 上面那个取值域里「**正在跑**」那一档 —— 唯一一档不能按保守侧处置的
#: （保守侧 = 只交解析；对 `running` 那等同于把两轮叠在同一个节点上）。见
#: `reparse_step_codes`。
SUBTASK_RUNNING = "running"


def _subtask_status_of(resp: Any) -> str:
    """从 `task.subtask_get` 的回包里取那一步的状态；**读不到一律回空串**。

    三种读不到长同一个样：壳说 `success=False`、`data` 不是 dict、`data` 里没有
    `status`。生产代码对它们的处置是同一档（保守），所以在这里收口成同一个信号 ——
    调用方只判一次「有没有拿到状态」。
    """
    if not getattr(resp, "success", False):
        return ""
    data = getattr(resp, "data", None)
    if not isinstance(data, dict):
        return ""
    return str(data.get("status") or "")


def _task_status_of(resp: Any) -> str:
    """从 `task.get` 的回包里取整条任务的状态；读不到同样回空串。"""
    if not getattr(resp, "success", False):
        return ""
    data = getattr(resp, "data", None)
    if not isinstance(data, dict):
        return ""
    return str(data.get("status") or "").lower()


async def require_task_terminal_for_reparse(
    *, tenant_id: str, task_id: str, document_id: str,
) -> str:
    """重新解析前确认整条任务已终态；读不到也按拒绝处理（fail-closed）。

    任务中心在任务仍非终态时整批拒绝 `retry_subtasks`。若这里放行，本地会先
    重置文档并重新武装接管行；随后的重试失败补偿可能因并发派活接管接管行而
    落空，文档被留在 `parsing`（对账只扫 `ready` 文档）。因此任务状态读不到
    时不沿用「保守只交解析」的 fail-open —— 必须在任何本地写入前拒绝。
    """
    from jonex_core.task_runtime import get_task_runtime

    try:
        runtime = get_task_runtime()
        resp = await runtime.get_task(tenant_id, task_id)
    except Exception as exc:  # noqa: BLE001 —— 运行时不可用/传送层异常统一按未知处理
        logger.warning(
            "重新解析：读不到任务状态，拒绝本次操作 doc=%s tenant=%s task=%s: %s",
            document_id, tenant_id, task_id, exc,
        )
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.task_status_unknown",
                params={"task_id": task_id},
                fallback=f"暂时无法确认任务 {task_id} 的状态，请稍后重新解析",
            ),
            details={
                "task_id": task_id,
                "reason": "task_status_unknown",
            },
        ) from exc
    status = _task_status_of(resp)
    if not status:
        logger.warning(
            "重新解析：任务状态回包为空，拒绝本次操作 doc=%s tenant=%s task=%s",
            document_id, tenant_id, task_id,
        )
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.task_status_unknown",
                params={"task_id": task_id},
                fallback=f"暂时无法确认任务 {task_id} 的状态，请稍后重新解析",
            ),
            details={
                "task_id": task_id,
                "reason": "task_status_unknown",
            },
        )
    if status not in TASK_TERMINAL_STATUSES:
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.task_running",
                params={"task_id": task_id, "status": status},
                fallback=(
                    f"任务 {task_id} 仍在运行（status={status}），"
                    "请等任务结束后再重新解析"
                ),
            ),
            details={
                "task_id": task_id,
                "task_status": status,
                "reason": "task_running",
            },
        )
    return status


async def reparse_step_codes(
    *, tenant_id: str, task_id: str, document_id: str,
) -> Tuple[str, ...]:
    """「重新解析」这次该把哪几步交给任务中心：**名单里只放已终态的节点**（§4.2 ④ 的调用侧）。

    返回的元组直接喂 `retry_subtasks_for_steps`（顺序就是执行顺序，别排序、别去重）。

    ── 为什么名单必须按「那一步现在跑到哪了」定 ──

    任务中心的重跑口有**前提三条**（单步与批量逐条对齐）：① 任务已终态；② **那一步也已
    终态**（`success` / `failed` / `timeout` —— `pending` / `running` 还没结束，没什么可
    重试的）；③ 这一步的上游全都 `success`。批量口是**对名单里每一行**套同一套 ——
    带上一个没跑完的节点，**整批被拒**。

    而「从未成功编译过」的文档（= `jxa_reparse_is_safe` 判「安全」的那一档）其
    `compile_1` **必然是 `pending`**（判据 ⟺ 无 `extract` 事件 ⟺ `ontology_status`
    从未离开 `PENDING` ⟺ 编译从未跑过）⇒ 名单里带上它，主用例「解析失败后重试」
    100% 不可用。真机原文（2026-10-14 复现）：
    `Node compile_1 is currently pending; only finished subtasks … can be retried`。

    ── 判据：`parse` 恒在名单里，`compile` 只在它**已终态**时进名单 ──

    · **已终态**（`success` / `failed` / `timeout`）⇒ 交 `(parse, compile)`：这一步
      **跑过**、手里是上一轮的产出，上游重跑出新产出之后它必须跟着刷新 —— 这就是
      「连带下游」原本的理由，它**只对跑过的下游成立**；
    · **`pending`** ⇒ 只交 `(parse,)`：那一步**从未开始**、没有旧产出可旧，解析成功之后
      任务中心会**按依赖**把它自然派起来（真机实测：只交 `parse_1`，`compile_1` 随后
      `attempt=1` 一次成功、文档转 `ready`）；
    · **`running`** ⇒ **响亮报错、一步都不交**（`ResourceConflictError`）：与 `pending`
      的区别是实打实的 —— 它**正拿着上一轮的输入在干活**（用户把任务停了也一样：
      `task.stop` 不打断正在跑的那一步，那条任务已是终态、这一步仍是 `running`）。
      这时只交解析会被任务中心**受理**（任务终态 + 解析终态两条都过），两轮解析 / 编译
      就叠在同一个节点上；
    · **读不到**（`get_subtask` 抛了 / 回了失败壳 / `data` 里没有 `status`）⇒ 保守地按
      `pending` 那一档处置（**只交 `parse`**）+ warning。两侧的代价不对称：发多了
      **必被拒**（主用例当场不可用，而这是一次失败里最该能自救的那个按钮）；发少了最坏
      只是**少刷新一次下游** —— 本体可能还停在上一轮，但那是**可恢复**的（「重新编译」
      那个单步口还能补），而且它会在 `ontology_status` 上显出来、不会伪装成成功。
      所以保守侧就是「可用」侧。
      ⚠️ 读的异常**不许放出去**：那只值一次「名单要不要带上编译」的判断，不该让整次
      「重新解析」失败。

    ⚠️ **`parse` 自己不按这条判据过滤**：它就是用户按下去的那一步，重跑它正是这次操作
    本身。它要是也没终态，任务中心会按同一套前提**明确拒绝**（与从前逐字相同的行为）——
    本地不去猜它，猜错的方向是「用户点了重新解析、我们却什么都不发」。

    ⚠️ `tenant_id` 显式传，且**只在调用方自己的事务里调**（这个读发生在「武装接管行」
    与「这次是重新解析」那些写入的同一次提交里，见 `document_service.reparse_document`）：
    读回来是 `running` 时那个异常会把整笔写入一起回滚 —— 拒绝得干净，没有半成品窗口。

    ⚠️ `document_id` **不参与判据，只为日志在场**（2026-10-14 上一轮审查 Minor 1 收口）：
    `tenant_id` / `task_id` 都进不了「这是哪份文档」这一问（`task_id` 只能反查），
    而下面三条日志正是排查「名单交了几步 / 为什么少交一步」的唯一入口 —— 换目录、
    翻日志的人不该再去做一次关联查询。
    """
    from jonex_core.task_runtime import get_task_runtime

    await require_task_terminal_for_reparse(
        tenant_id=tenant_id, task_id=task_id, document_id=document_id,
    )

    node_id = node_id_for_step(STEP_COMPILE)
    try:
        resp = await get_task_runtime().get_subtask(tenant_id, task_id, node_id)
    except Exception as exc:  # noqa: BLE001 —— 读不到不改「能不能重跑」，见 docstring
        # 能抛到这里的不是传送层失败（那种回 `success=false` 的壳），而是「我们自己
        # 写错了」（运行时没装配……）。留 warning 而不是 debug：默认 `LOG_LEVEL=INFO`，
        # debug 等于没记 —— 那会让这个判断**静默**退化成「永远只交解析」。
        logger.warning(
            "重新解析：读不到 %s 现在的状态，按保守侧只交解析步 doc=%s tenant=%s task=%s: %s",
            node_id, document_id, tenant_id, task_id, exc,
        )
        return (STEP_PARSE,)

    status = _subtask_status_of(resp)
    if status == SUBTASK_RUNNING:
        raise ResourceConflictError(
            message=translate(
                "err.kb.task_center.compile_step_running",
                params={"node_id": node_id},
                fallback=(
                    f"节点 {node_id} 正在运行，现在重跑解析会与它叠在同一个节点上；"
                    "请等这一步结束后再试"
                ),
            ),
            details={
                "task_id": task_id,
                "node_id": node_id,
                "status": status,
                "reason": "compile_step_running",
            },
        )
    if status not in SUBTASK_TERMINAL_STATUSES:
        if status:
            # `pending`（正常：这一步从未跑过）与**未来新增的**非终态取值都走这里。
            logger.info(
                "重新解析：%s 还没到终态（status=%s），名单只交解析步 —— "
                "它跑成后任务中心会按依赖把下一步自然派起来 doc=%s tenant=%s task=%s",
                node_id, status, document_id, tenant_id, task_id,
            )
        else:
            logger.warning(
                "重新解析：%s 的状态读不到（回包里没有 status），按保守侧只交解析步 "
                "doc=%s tenant=%s task=%s",
                node_id, document_id, tenant_id, task_id,
            )
        return (STEP_PARSE,)
    return (STEP_PARSE, STEP_COMPILE)


def retry_accepted(result: SubtaskRetryResult) -> bool:
    """这次「重跑一步 / 某几步」算不算受理了。

    只有 `RETRIED` 一档算成 —— 但它的含义比字面宽：任务中心对这条路的处置是**幂等**的，
    「这一步已经回到队列上了（上一次其实成了、只是响应没回来）」也回 `RETRIED`。
    这正是 SDK 敢在这条路上自动重发的前提（`retry_subtask` 的 docstring）。

    **单步与批量共用这一条**（两边的返回类型、枚举、判定完全同构）—— 判据只有一份，
    改一处就是改两处。

    `RETRYABLE_UNKNOWN` 与 `PERMANENT_REJECTED` 都按「没成」处置：留痕，下一拍拿同一个
    `node_id` 再来（看门狗那一侧），或者当场报给用户（两个按钮那一侧）。

    ⚠️ **`PERMANENT_REJECTED` 不等于「这一步没被重跑」**：响应丢掉之后那一步若已经重跑完
    并回到终态、而任务本身还没终态，重发会撞「任务不是终态」那道前提、回 1003。
    要真相就按 `task_id` 去查那一步的状态 —— 别为了消掉这个误报去放宽判据。
    """
    return result.disposition is SubtaskRetryDisposition.RETRIED


__all__ = [
    "KB_DOCUMENT_DEFINITION_ID",
    "NODE_COMPILE",
    "NODE_INGEST",
    "NODE_PARSE",
    "STEP_COMPILE",
    "STEP_INGEST",
    "STEP_PARSE",
    "STEP_PUBLISH",
    "SUBTASK_RUNNING",
    "SUBTASK_TERMINAL_STATUSES",
    "TaskRunnerService",
    "SUPPORTED_KB_TYPES",
    "definition_for_backend",
    "definition_for_kb_type",
    "hand_over_in_flight_task_id",
    "insert_mode_for",
    "node_id_for_step",
    "rearm_for_rerun",
    "reparse_step_codes",
    "retry_accepted",
    "retry_subtask_for_step",
    "retry_subtasks_for_steps",
    "submission_accepted",
    "submit_ontology_task",
    "submit_semantic_publish_task",
    "task_source_for_access_type",
]
