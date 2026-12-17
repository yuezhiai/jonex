#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""Task Center API routes（§4.4）。

网关是薄 REST 适配层：租户从当前 Authorization token 来、转发给 Sidecar；请求体从不
接 ``tenant_id``。

**任务中心自己不开 REST 端点**，所以这里全部经 Sidecar `/invoke` 走 action，落到
`TaskCenterCapability.execute()` 的 dispatch —— 跟 knowledge_base / business_domain
一个模式，只是 action 名字不同。

这一组是 §4.4「任务中心不提供面向浏览器/前端的网络接口」那条边界**开的口子**：
**四个只读**接口（任务列表 / 子任务列表 / **任务详情 / 子任务详情**）加**四个写接口** ——
停止任务、停止子任务、重试任务、重试子任务（三个写 2026-09-29 加；两个**详情读**
2026-10-13 加）。**删除接口仍然一概没有** —— 再加新接口之前，先回设计文档确认 §4.4 的边界。

**四个写接口都只改任务中心自己的库**：其中三个（停止子任务 / 重试任务 / 重试子任务）
**一律不出站**；`task.stop` 唯一例外 —— 它**收口完成之后**会尽力而为地给运行方发一条
`task_stopped` **通知**（§4.1 ③：单发、不重发、超时 5 秒、失败只记 warning）。但这条
通知**不改变「停止」一族的能力边界**：运行方侧正在跑的子任务**杀不掉**（通知不是命令，
它停不停由它自己决定），它会跑完并照常上报，各归各的（详见 `stop_task` 与
`stop_subtask` 的 docstring）。所以「停止」的成功回执表达的仍是「平台这边不再推进它了」，
不是「对方那边停了」。
"""

import asyncio
import json
import os
import random
from typing import Any, List, Optional
from uuid import uuid4

import httpx
from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile

from api_gateway.deps import raise_from_capability_result, require_auth_header
from api_gateway.client_ip import get_client_ip
from api_gateway.routes.knowledge_base import _call_kb_capability
from api_gateway.identity import identity_fields
from jonex_core.common import (
    MIN_ATTEMPT_MS,
    CapabilityInvokeError,
    JonexException,
    get_config,
    get_logger,
    http_timeout,
    prepare_attempt,
    success_response,
    transmit_locale_header,
)
from jonex_core.common.exceptions import (
    InvalidParameterError,
    OperationNotSupportedError,
    ResourceConflictError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.object_storage import build_object_key, get_object_storage
from jonex_core.common.monitor_collector import attempt_span
from jonex_core.common.tenant import extract_tenant_id
from jonex_core.task_protocol import TASK_CENTER_REJECTED_CODES

logger = get_logger("api_task_center")

router = APIRouter(dependencies=[Depends(require_auth_header)])


async def _call_tc_capability(
    request: Request,
    action: str,
    payload: dict[str, Any],
    *,
    retry_transport: bool = True,
) -> Any:
    """把一次调用转成 Sidecar `/invoke`。

    返回能力的 `data`（**可能是数组**：子任务列表就回裸数组，§4.0 点名的「不设分页」
    接口不包 `{"items": [...]}`）。

    Sidecar 瞬态**连接**错误（拒绝连接 / DNS 解析不了 / 连接被重置）做指数退避 + 全抖动
    重试 —— 跟 `_call_kb_capability` 同一套参数（`GATEWAY_SIDECAR_*` 环境变量）。

    ⚠️ **超时一律不重发**，这是刻意的：底下两个 `except` 是 `TimeoutException` 在前、
    `TransportError` 在后，而 **`TimeoutException` 本身就是 `TransportError` 的子类**
    （实测父类链 `TimeoutException → TransportError → RequestError`）—— **这个先后顺序
    是有作用的，谁把两行调换，超时就会静默开始重发**。不重发的理由：超时意味着「请求
    可能已经送达、只是没等到回包」，而这一组里有四个**写**接口，重发可能让同一个动作做
    两遍（能力侧的幂等档能挡住大部分，但用户会看到一个「明明成功了却报错」的回执）。

    ⚠️ **已知不精确之处**：`ConnectTimeout` 也归在「不重发」这一支（它是 `TimeoutException`
    的子类，实测），而它表达的是「连都没连上」—— 本该跟上面的连接类错误一起重试。
    要收拾它就得把 `ConnectTimeout` 单独拆一支放在最前面，那是**改重发行为**，先记着。
    """
    config = get_config()
    tenant_id = extract_tenant_id(request)
    request_id = getattr(request.state, "request_id", "")

    sidecar_payload: dict[str, Any] = {
        "capability_id": "business.task_center.v1",
        "payload": {"action": action, "data": payload},
        "tenant_id": tenant_id,
    }
    # 调用者身份进 invoke 报文体（用户 JWT 到不了 Sidecar，只能网关自己解，详见
    # `api_gateway/identity.py`）。**八个路由一律带上**：读接口带了没坏处，而四个写接口
    # 都要它 —— 判权看它（`_ACTION_PERMISSIONS` 那张表），`task.stop` / `stop_subtask`
    # 还靠它落 `tasks.updated_by`。⚠️ 漏带的方向是「**悄悄放行**」不是报错
    # （`has_permission` 的口径是「没有 `user_id` 就放行」），加新路由时别忘。
    sidecar_payload.update(identity_fields(request))

    headers = {
        "X-API-Key": config.GATEWAY_API_KEY,
        "X-Request-ID": request_id,
        "X-Tenant-ID": tenant_id,
        "X-Forwarded-For": get_client_ip(request),
    }
    transmit_locale_header(headers)

    max_retries = int(os.getenv("GATEWAY_SIDECAR_RETRIES", "2"))
    base_delay = float(os.getenv("GATEWAY_SIDECAR_BASE_DELAY", "1.0"))
    max_delay = float(os.getenv("GATEWAY_SIDECAR_MAX_DELAY", "8.0"))
    timeout = float(os.getenv("GATEWAY_SIDECAR_TIMEOUT", "180"))

    wait_before_ms: Optional[int] = None
    for attempt in range(max_retries + 1):
        # N2 物理 Attempt 埋点（监控旁路，采不到不影响主链路）。wait_before_ms 为
        # 「进入本次尝试前」等的那段 jitter 毫秒（首传 None）。
        with attempt_span(
            request_id=request_id,
            tenant_id=tenant_id,
            attempt_no=attempt + 1,
            # 先按「最后一次尝试」记；只有下面真会重试的 transport 分支才降级为 False
            # （成功 / 超时 / 其它异常都立即结束、不重试 ⇒ 都是本次逻辑调用的最后一次）。
            is_final=True,
            wait_before_ms=wait_before_ms,
        ) as att:
            # 请求级超时预算：每次尝试前重算（退避 sleep 与在途耗时都要扣掉），
            # 并把本跳准备等待的时间下发给 Sidecar。
            attempt_timeout, remaining_ms = prepare_attempt(timeout, headers)
            if remaining_ms is not None and remaining_ms <= MIN_ATTEMPT_MS:
                raise CapabilityInvokeError(
                    message=translate(
                        "err.task_center.console.timeout", fallback="任务中心能力调用超时"
                    ),
                    details={"action": action},
                )
            try:
                async with httpx.AsyncClient(timeout=http_timeout(attempt_timeout)) as client:
                    response = await client.post(
                        f"{config.SIDECAR_URL}/invoke",
                        json=sidecar_payload,
                        headers=headers,
                    )
                result = response.json()
                if response.status_code != 200 or not result.get("success", False):
                    raise_from_capability_result(result)
                return result.get("data")
            except httpx.TimeoutException as e:
                att.fail(error_code=504, error_message=e)
                raise CapabilityInvokeError(
                    message=translate(
                        "err.task_center.console.timeout", fallback="任务中心能力调用超时"
                    ),
                    details={"action": action},
                )
            except httpx.TransportError as e:
                att.fail(error_code=502, error_message=e)
                if attempt < max_retries and retry_transport:
                    # 还会重试 ⇒ 本次不是最后一次尝试。is_final 无 setter，就地降级快照。
                    att.mark_final(False)
                    delay = min(base_delay * (2**attempt), max_delay)
                    jitter = random.uniform(0, delay)
                    wait_before_ms = int(jitter * 1000)
                    logger.warning(
                        "任务中心 Sidecar 调用 %s 瞬断 (attempt %s/%s)，%.1fs 后重试: %s",
                        action,
                        attempt + 1,
                        max_retries + 1,
                        jitter,
                        e,
                    )
                    await asyncio.sleep(jitter)
                else:
                    logger.error(
                        "任务中心 Sidecar 调用 %s 失败，已重试 %s 次: %s",
                        action,
                        max_retries,
                        e,
                    )
                    raise CapabilityInvokeError(
                        message=translate(
                            "err.task_center.console.unavailable",
                            fallback="任务中心能力不可用",
                        ),
                        details={"action": action},
                    )
            except JonexException:
                raise
            except Exception as exc:
                if hasattr(exc, "code") and hasattr(exc, "status_code"):
                    raise
                logger.error(
                    "Task Center capability call failed: action=%s error=%s", action, exc
                )
                raise CapabilityInvokeError(
                    message=translate(
                        "err.task_center.console.unavailable", fallback="任务中心能力不可用"
                    ),
                    details={"action": action},
                )


# 注意：字面量路径要声明在 `{param}` 路径之前（FastAPI 按注册顺序匹配）。
# 这两个深度不同、其实撞不上，但顺序摆对，以后加 `/tasks/stats` 之类才不会踩。


# ============================================================
# 任务定义管理（2026-11-18 加，需求 3~8 / 11~15）
# ============================================================
#
# 全部经 Sidecar `/invoke` 走 `def.*` action；能力入口已登记权限码
# （读 `task_center:read`、写 `task_center:write`），服务层再判空间身份。
# 写操作要求「空间管理员 且 task_center:write」，两者缺一只能看。


@router.get("/steps", summary="编排步骤清单")
async def list_steps(request: Request):
    """需求 15：无入参，返回 `id / step_code / name / input_schema / output_schema`。"""
    result = await _call_tc_capability(request, "def.steps", {})
    return success_response(data=result)


@router.get("/definitions", summary="任务定义分页列表")
async def list_definitions(
    request: Request,
    keyword: Optional[str] = Query(None, description="任务定义名称模糊搜索"),
    status: Optional[str] = Query(
        None, description="定义状态：draft / published / disabled"
    ),
    scope: Optional[str] = Query(None, description="system / space"),
    # `space_id` **必填**（2026-11-27）：列表按空间收口，系统级定义也照常返回，
    # 但它的执行统计只算该空间内的任务；不给空间 = 跨空间混算，直接拒（1001）。
    space_id: str = Query(..., min_length=1, max_length=64, description="空间 ID（必填）"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1),
):
    """需求 3：系统级定义也会返回（前端按 `scope` 标记为只读）。"""
    payload: dict[str, Any] = {
        "page": page,
        "page_size": page_size,
        "space_id": space_id,
    }
    if keyword:
        payload["keyword"] = keyword
    if status:
        payload["status"] = status
    if scope:
        payload["scope"] = scope
    result = await _call_tc_capability(request, "def.list", payload)
    return success_response(data=result)


@router.post("/definitions", summary="创建任务定义")
async def create_definition(request: Request, body: dict[str, Any]):
    """需求 4：`space_id` + `name` 必填，`description` 可选；创建为草稿状态。"""
    result = await _call_tc_capability(request, "def.create", body)
    return success_response(data=result)


@router.get("/definitions/{definition_id}", summary="任务定义详情")
async def get_definition(request: Request, definition_id: str):
    """定义详情：定义本身 + 版本概览 + 当前草稿版本号（前端编辑回显用）。"""
    result = await _call_tc_capability(
        request, "def.get", {"definition_id": definition_id}
    )
    return success_response(data=result)


@router.patch("/definitions/{definition_id}", summary="编辑任务定义")
async def update_definition(
    request: Request, definition_id: str, body: dict[str, Any]
):
    """需求 5：名称必填（判重排除自己）、描述可选。"""
    payload = {**body, "definition_id": definition_id}
    result = await _call_tc_capability(request, "def.update", payload)
    return success_response(data=result)


@router.delete("/definitions/{definition_id}", summary="删除任务定义")
async def delete_definition(request: Request, definition_id: str):
    """需求 8：仅草稿 / 已停用可删；软删定义 + 版本 + 触发器。"""
    result = await _call_tc_capability(
        request, "def.delete", {"definition_id": definition_id}
    )
    return success_response(data=result)


@router.get(
    "/definitions/{definition_id}/input-schema",
    summary="查询执行所需的开始节点参数定义",
)
async def definition_input_schema(request: Request, definition_id: str):
    """执行前置：返回**最新已发布编排**的开始节点参数（字段名 → 规格，含 file 类型）。

    前端「执行」弹窗按它渲染表单；没有已发布版本时返回空 `input_schema`。
    """
    result = await _call_tc_capability(
        request, "def.input_schema", {"definition_id": definition_id}
    )
    return success_response(data=result)


@router.post("/definitions/{definition_id}/run", summary="执行任务定义（带文件，一次请求）")
async def run_definition(
    request: Request,
    definition_id: str,
    file: UploadFile = File(..., description="要入库的文件"),
    inputs: str = Form("{}", description="其它开始参数（JSON 字符串；知识库那个参数由用户填）"),
):
    """执行 = **落文件 + 建任务**，一次请求完成（2026-11-23 改）。

    - 只接受 multipart：`file` + `inputs`（JSON 字符串）。**不再接受 JSON 形态**、
      也不允许选库里已有文档 —— 执行永远是新文件入库；已入库文档的重跑走知识库的
      「重新解析 / 重新编译」。
    - 文件 / 知识库对应哪个开始变量由任务中心按 parse 节点的 `bind_inputs` 反推
      （`def.run_bindings`），变量名由编排作者自定义，这里**不硬编码**。
    - 落库走与 `POST /api/v1/documents/upload-only` 同一条内部路径（文档 PENDING、不触发处理）；
      **执行失败会补偿删除**刚落的文档（best-effort，残留由巡检按长保留期回收）。
    """
    raw_inputs = (inputs or "").strip() or "{}"
    try:
        parsed_inputs = json.loads(raw_inputs)
    except Exception:
        raise InvalidParameterError(
            message=translate(
                "err.task_center.run.inputs_invalid",
                fallback="inputs 必须是 JSON 对象字符串",
            ),
            details={"inputs": raw_inputs[:200]},
        )
    if not isinstance(parsed_inputs, dict):
        raise InvalidParameterError(
            message=translate(
                "err.task_center.run.inputs_invalid",
                fallback="inputs 必须是 JSON 对象字符串",
            ),
            details={"type": type(parsed_inputs).__name__},
        )

    bindings = await _call_tc_capability(
        request,
        "def.run_bindings",
        {"definition_id": definition_id, "inputs": parsed_inputs},
    ) or {}
    file_var = bindings.get("file_var")
    knowledge_value = bindings.get("knowledge_value")
    knowledge_var = bindings.get("knowledge_var")
    # ── 先把「这份定义现在能不能执行」判完，再动对象存储 ──
    # 否则 disabled / 系统级 / 没发布 / 无空间管理权的用户，都会先落一份完整文件
    # 再被 def.run 拒掉、再删掉 —— 白写字节，还给了只读用户一条写盘通道。
    if bindings.get("definition_status") not in (None, "published"):
        raise ResourceConflictError(
            message=translate(
                "err.task_center.def.not_runnable",
                params={
                    "definition_id": definition_id,
                    "status": bindings.get("definition_status"),
                },
                fallback="该任务定义只有已发布状态才能执行",
            ),
            details={
                "definition_id": definition_id,
                "status": bindings.get("definition_status"),
            },
        )
    if bindings.get("definition_scope") not in (None, "space"):
        raise OperationNotSupportedError(
            message=translate(
                "err.task_center.def.system_not_runnable",
                fallback="系统级定义由平台内部触发，不能从任务中心手动执行",
            ),
            details={"definition_id": definition_id},
        )
    if bindings.get("version_no") is None:
        # 没有已发布版本时绑定解析全空，直接说原因 —— 否则用户会看到
        # 「没有文件参数」这种驴唇不对马嘴的提示。
        raise ResourceConflictError(
            message=translate(
                "err.task_center.run.not_published",
                fallback="该任务定义还没有已发布版本，请先发布编排再执行",
            ),
            details={"definition_id": definition_id},
        )
    if not file_var:
        raise InvalidParameterError(
            message=translate(
                "err.task_center.run.no_file_param",
                fallback="该任务定义没有文件类型的开始参数，不能通过执行接口上传文件",
            ),
            details={"definition_id": definition_id},
        )
    if not knowledge_value:
        raise InvalidParameterError(
            message=translate(
                "err.task_center.run.knowledge_required",
                params={"var": bindings.get("knowledge_var") or ""},
                fallback="请填写知识库参数（执行前要把文件存进某个知识库）",
            ),
            details={
                "definition_id": definition_id,
                "knowledge_var": bindings.get("knowledge_var"),
            },
        )

    content = await file.read()
    if not content:
        raise InvalidParameterError(
            message=translate("err.kb.upload_file_required", fallback="上传文件不能为空"),
            details={"file_name": file.filename},
        )

    # ── 文件类型预检（2026-11-27）：**在落对象存储之前**按该知识库的解析器配置判 ──
    # 「后缀 → 该库已选中的 active 解析器声明的 file_types」是唯一判据（与
    # `upload_document` 内部同一份实现）；不支持的类型当场 1001，不留字节、不建文档。
    # 知识库不存在也在这里回 1002（预检先查库，不冒充"没有可用解析器"）。
    await _call_kb_capability(
        request,
        "preview_parser_preset",
        {
            "knowledge_base_id": knowledge_value,
            "file_name": file.filename or "",
        },
    )

    # 上传用的知识库值做了 strip（绑定解析里做的），写回 inputs：否则用户填
    # `" kb_x "` 时文件进 kb_x、def.run 拿原值去校验，必然对不上。
    if knowledge_var:
        parsed_inputs[knowledge_var] = knowledge_value

    tenant_id = extract_tenant_id(request)
    backend = os.getenv("OBJECT_STORAGE_BACKEND", "local").strip().lower()
    doc_id = str(uuid4())
    storage_key = build_object_key(tenant_id, knowledge_value, doc_id, file.filename)
    await get_object_storage().put_bytes(
        storage_key, content, content_type=file.content_type
    )
    try:
        staged = await _call_kb_capability(
            request,
            "upload_document_only",
            {
                "knowledge_base_id": knowledge_value,
                "doc_id": doc_id,
                "file_name": file.filename or "unnamed",
                "mime_type": file.content_type,
                "file_size": len(content),
                "storage_key": storage_key,
                "storage_backend": backend,
            },
            # 非幂等：连接瞬断后重发会在 KB 侧撞内容判重（1003），把「第一次其实
            # 已经落好了」掩盖成失败，紧接着还会去删那份文档的对象。
            retry_transport=False,
        ) or {}
    except Exception:
        # 落库前先落对象：知识库不存在 / 配额已满 / 内容判重都会在这一步失败。
        # ⚠️ 但失败点可能在「文档行已提交」之后（upload_document 先落行、再做解析器
        # 校验，校验失败会把行标 FAILED 保留）—— 那种情况下对象是那份行唯一的数据
        # 来源，**不能删**。所以先确认 KB 侧到底有没有这一行，没有才是孤儿对象。
        row_exists = True  # 查不清楚时按「可能有行」处理，宁可留对象也不制造悬空行
        try:
            await _call_kb_capability(
                request,
                "get_document",
                {"document_id": doc_id, "knowledge_base_id": knowledge_value},
            )
        except Exception as probe:
            row_exists = getattr(probe, "code", None) != 1002
        if not row_exists:
            try:
                await get_object_storage().delete(storage_key)
            except Exception:
                logger.warning(
                    "执行失败后清理刚落库文件也失败（留下孤儿对象）: key=%s",
                    storage_key,
                    exc_info=True,
                )
        raise
    document_id = staged.get("document_id") or staged.get("id") or doc_id
    file_name = staged.get("file_name") or file.filename or "unnamed"

    parsed_inputs[file_var] = {"document_id": document_id, "file_name": file_name}
    try:
        result = await _call_tc_capability(
            request,
            "def.run",
            {
                "definition_id": definition_id,
                "inputs": parsed_inputs,
                # 任务名用**上传的文件名**（不是定义名）：运行记录里一眼知道跑的是哪份文件
                "name": file_name,
                # 网关已从 `def.run_bindings` 解析出知识库；执行接口据此在内部
                # 判断是否需要“同一 key 并发 = 1”，不把业务判断塞进 SDK。
                "knowledge_id": knowledge_value,
            },
            retry_transport=False,
        )
    except Exception as exc:
        # 补偿：执行被**明确拒绝**（定义未发布 / 空间不符 / 文档被占用 …）就把刚落的
        # 文档删掉，不留一条谁也不认的 PENDING。删不掉只告警 —— 巡检按长保留期回收。
        #
        # ⚠️ **只有 `TASK_CENTER_REJECTED_CODES` 里的明确业务拒绝才补偿**：连接/超时
        # （`CapabilityInvokeError` 2002 / `CapabilityTimeoutError` 2003 等）与无法判定
        # 的异常语义是「**可能已经送达**」—— 任务可能已经建好、正指着这份文档，删了
        # 就是删掉在途任务的输入。这种情况宁可留一条 PENDING（巡检 720h 回收），也
        # 不赌它没送到。判据不能是「有没有 code」：网关会把超时/断连统一包成
        # `CapabilityInvokeError`，它的 code 恒为 2002、永远不为 None。
        if getattr(exc, "code", None) not in TASK_CENTER_REJECTED_CODES:
            logger.warning(
                "执行调用结果未知或不可判定（code=%s），保留刚落库文档等巡检兜底: doc=%s",
                getattr(exc, "code", None),
                document_id,
            )
            raise
        try:
            await _call_kb_capability(
                request,
                "delete_document",
                {"document_id": document_id, "knowledge_base_id": knowledge_value},
            )
        except Exception:
            logger.warning(
                "执行失败后清理刚落库文档也失败（由巡检兜底回收）: doc=%s",
                document_id,
                exc_info=True,
            )
        raise
    return success_response(data=result)


@router.post("/definitions/{definition_id}/copy", summary="复制任务定义")
async def copy_definition(request: Request, definition_id: str):
    """需求 7：同空间、新定义草稿、编排与全部历史版本原样复制。"""
    # copy 非幂等：瞬断重试会复制出第二份定义（2026-11-20 审计）
    result = await _call_tc_capability(
        request, "def.copy", {"definition_id": definition_id}, retry_transport=False
    )
    return success_response(data=result)


@router.get("/definitions/{definition_id}/versions", summary="编排版本查询")
async def list_definition_versions(request: Request, definition_id: str):
    """需求 11：全部版本号+状态、最新版本号+状态、执行用版本号。"""
    result = await _call_tc_capability(
        request, "def.version_list", {"definition_id": definition_id}
    )
    return success_response(data=result)


@router.get(
    "/definitions/{definition_id}/versions/{version_no}", summary="编排版本详情"
)
async def get_definition_version(
    request: Request, definition_id: str, version_no: int
):
    """取某版编排详情（草稿、已发布都能取）。"""
    result = await _call_tc_capability(
        request,
        "def.version_get",
        {"definition_id": definition_id, "version_no": version_no},
    )
    return success_response(data=result)


@router.put(
    "/definitions/{definition_id}/orchestration", summary="保存编排（草稿 / 发布）"
)
async def save_orchestration(
    request: Request, definition_id: str, body: dict[str, Any]
):
    """需求 12：`config` + `status`（draft / published）；四分支见设计文档。"""
    payload = {**body, "definition_id": definition_id}
    result = await _call_tc_capability(request, "def.orchestration_save", payload)
    return success_response(data=result)


@router.post("/definitions/{definition_id}/publish", summary="发布任务定义")
async def publish_definition(request: Request, definition_id: str):
    """需求 13：草稿 / 已停用 → 已发布，前提是有已发布版本。"""
    result = await _call_tc_capability(
        request, "def.publish", {"definition_id": definition_id}
    )
    return success_response(data=result)


@router.post("/definitions/{definition_id}/disable", summary="停用任务定义")
async def disable_definition(request: Request, definition_id: str):
    """需求 14：已发布 → 已停用；调度扫描会跳过停用定义。"""
    result = await _call_tc_capability(
        request, "def.disable", {"definition_id": definition_id}
    )
    return success_response(data=result)


# ============================================================
# 开放任务模板与 Key 绑定管理（管理端入口）
# ============================================================
#
# 复用能力层已登记的 `open_task.*` action（`business.task_center.v1`）：
# 读走 `task_center:read`、写走 `task_center:write`，服务层再校验空间归属与
# 空间管理者身份（`identity_fields(request)` 随 invoke 一并下发）。网关这里只做
# REST 薄适配，不自行判权；租户始终取自当前访问令牌，请求体不接受 `tenant_id`。


def _reject_body_tenant_id(body: dict[str, Any]) -> None:
    """拒绝请求体里显式携带的 `tenant_id`（租户只认认证上下文）。"""
    if "tenant_id" in body:
        raise InvalidParameterError(
            message=translate(
                "err.task_center.body_tenant_id_forbidden",
                fallback="请求体不接受 tenant_id，租户取自当前访问令牌",
            ),
            details={"field": "tenant_id"},
        )


@router.get("/open-task-templates", summary="开放任务模板列表")
async def list_open_task_templates(
    request: Request,
    space_id: str = Query(..., min_length=1, max_length=64, description="空间 ID"),
):
    """按空间查询开放任务模板（`open_task.template_list`，要求该空间读权限）。"""
    result = await _call_tc_capability(
        request, "open_task.template_list", {"space_id": space_id}
    )
    return success_response(data=result)


@router.post("/open-task-templates", summary="创建开放任务模板")
async def create_open_task_template(request: Request, body: dict[str, Any]):
    """创建开放任务模板（`open_task.template_create`，需空间管理者 + 写权限）。"""
    _reject_body_tenant_id(body)
    result = await _call_tc_capability(request, "open_task.template_create", dict(body))
    return success_response(data=result)


@router.patch("/open-task-templates/{template_id}", summary="编辑开放任务模板")
async def update_open_task_template(
    request: Request, template_id: str, body: dict[str, Any]
):
    """编辑开放任务模板（`open_task.template_update`，路径参数为准）。"""
    _reject_body_tenant_id(body)
    payload = {**body, "template_id": template_id}
    result = await _call_tc_capability(request, "open_task.template_update", payload)
    return success_response(data=result)


@router.get("/open-task-bindings", summary="开放任务 Key 绑定列表")
async def list_open_task_bindings(
    request: Request,
    key_id: str = Query(..., min_length=1, max_length=64, description="API Key ID"),
):
    """按 Key 查询开放任务模板绑定（`open_task.binding_list`）。"""
    result = await _call_tc_capability(
        request, "open_task.binding_list", {"key_id": key_id}
    )
    return success_response(data=result)


@router.post("/open-task-bindings", summary="创建开放任务 Key 绑定")
async def create_open_task_binding(request: Request, body: dict[str, Any]):
    """创建 Key 与开放任务模板的绑定（`open_task.binding_create`，需空间管理者 + 写权限）。"""
    _reject_body_tenant_id(body)
    result = await _call_tc_capability(request, "open_task.binding_create", dict(body))
    return success_response(data=result)


@router.get("/tasks", summary="任务分页列表")
async def list_tasks(
    request: Request,
    # `definition_id` **可选**（2026-11-20 放宽）：传了就精确筛该定义下的任务；
    # 不传 = 不按定义筛，可见范围由能力侧的空间权限收敛
    # （`visible_space_ids_for`，见 `page_tasks` 的空间维度那段）。
    # 先前写成必填（`Query(...)`）会让所有没有定义上下文的口子直接 422 ——
    # 平台管理「任务中心」列表页就只传 space_id / 分页。
    definition_id: Optional[str] = Query(
        None, min_length=1, description="任务定义 ID（可选；不传 = 不按定义筛）"
    ),
    keyword: Optional[str] = Query(None, description="模糊匹配任务名或任务 id"),
    start_time: Optional[str] = Query(
        None, description="按建任务时间筛的起始（ISO 8601，含）"
    ),
    end_time: Optional[str] = Query(
        None, description="按建任务时间筛的结束（ISO 8601，含）"
    ),
    status: Optional[list[str]] = Query(
        None,
        description=(
            "任务状态多选，可重复传（?status=pending&status=running）："
            "pending/running/completed/failed；不传为全部"
        ),
    ),
    space_id: Optional[str] = Query(
        None,
        max_length=64,
        description="按任务落在哪个空间筛（精确匹配，字段名与任务行上的 space_id 同名）；不传为全部",
    ),
    task_source: Optional[str] = Query(
        None,
        max_length=64,
        description=(
            "按任务来源筛（∈ 协议层 TASK_SOURCES，如 knowledge_base.file.manual_upload；"
            "精确匹配）；不传为全部。⚠️ 域外值由能力侧当场拒（1001）。"
            "筛它永远筛不到平台侧自己触发的任务 —— 那些行这一列为空"
        ),
    ),
    page: int = Query(1, ge=1, description="页码"),
    # 不设上限：原先卡了 `le=100`，但这是照抄知识库那套路由抄来的，任务中心没有
    # 对应的理由 —— 后台循环跑的是 `TASK_CENTER_SCHEDULER_BATCH`（默认 10），跟这个
    # 分页 DTO 半点关系没有；页大小只该由调用方按自己一次能渲染多少行决定。
    page_size: int = Query(20, ge=1, description="每页条数"),
):
    """任务分页列表：返回任务本身 + 各状态数量。

    `status_counts` 里的数字**只受「除 status 外」的筛选条件影响**（§4.4）——
    前端切状态页签时它们不变，是给页签角标用的。
    """
    payload: dict[str, Any] = {
        "page": page,
        "page_size": page_size,
    }
    if definition_id:
        payload["definition_id"] = definition_id
    if keyword:
        payload["keyword"] = keyword
    if start_time:
        payload["start_time"] = start_time
    if end_time:
        payload["end_time"] = end_time
    if status:
        payload["status"] = status
    if space_id:
        payload["space_id"] = space_id
    if task_source:
        payload["task_source"] = task_source
    result = await _call_tc_capability(request, "task.console_page", payload)
    return success_response(data=result)


@router.get("/tasks/token-usage", summary="任务 Token 消耗补值")
async def get_task_token_usage(
    request: Request,
    task_ids: Optional[List[str]] = Query(
        None,
        description=(
            "任务 ID 列表（重复参数：?task_ids=a&task_ids=b）；"
            "一次最多 100 条，超出由能力侧当场拒（1001）"
        ),
    ),
):
    """任务 Token 消耗补值（2026-11-11 加，按文档归集）。

    ⚠️ **静态段必须声明在 `/tasks/{task_id}` 之前** —— FastAPI 按注册顺序匹配，
    反过来 `token-usage` 会被当成任务 ID 吞掉（同文件顶部那条顺序注释）。

    返回 `{items: [{task_id, document_id, document_name, total_tokens}]}`：
    `total_tokens = null` 表示没有精确计量（前端渲染「-」），**不是 0**；
    不可见 / 不存在 / 别的租户的任务**静默不出现**（不做存在性探针）。
    """
    payload: dict[str, Any] = {"task_ids": task_ids or []}
    result = await _call_tc_capability(request, "task.console_token_usage", payload)
    return success_response(data=result)


@router.get("/tasks/{task_id}", summary="任务详情")
async def get_task(request: Request, task_id: str):
    """任务详情：**返回体与任务列表里的一行完全一致**（§4.4）。

    没有 `<列表行>` 之外的东西 —— 要多给什么字段，改 `dtos/console.py` 的
    `TaskConsoleItem`，**两个口子一起给**（详情不是"另一份 DTO"）。
    """
    result = await _call_tc_capability(request, "task.console_detail", {"task_id": task_id})
    return success_response(data=result)


@router.get("/tasks/{task_id}/attempts", summary="任务运行历史（分页）")
async def list_task_attempts(
    request: Request,
    task_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1),
):
    """这个任务**每一次运行**一条（只追加）：重跑产生新的一行，最新一次在前。

    任务列表的每一行只有「最新一次运行」的快照；这里给的是完整历史。
    """
    result = await _call_tc_capability(
        request,
        "task.attempt_list",
        {"task_id": task_id, "page": page, "page_size": page_size},
    )
    return success_response(data=result)


@router.get("/tasks/{task_id}/subtasks", summary="子任务列表")
async def list_subtasks(
    request: Request,
    task_id: str,
    attempt: Optional[int] = Query(None, ge=1, description="第几次运行；不传为最新一次"),
):
    """任务下的子任务列表。**不分页、回裸数组**（§4.0 点名的「不设分页」接口）。"""
    payload: dict[str, Any] = {"task_id": task_id}
    if attempt is not None:
        payload["attempt"] = attempt
    result = await _call_tc_capability(request, "task.console_subtask_list", payload)
    return success_response(data=result)


@router.get("/tasks/{task_id}/subtasks/{node_id}", summary="子任务详情")
async def get_subtask(request: Request, task_id: str, node_id: str):
    """子任务详情：**返回体与子任务列表里的一行完全一致**（§4.4）。

    ⚠️ 入参**只有 `task_id` + `node_id`**（2026-10-13 定）：页面手上就这两个。

    ⚠️ 按 **`node_id`（节点名，如 `parse_1`）** 寻址，**不是**子任务行的主键 `id`
    —— 与那两条子任务级写接口同口径。取的是**当前那次运行**里的那一行
    （`node_id` 只在同一次运行内唯一，跨运行会重复出现）。
    """
    result = await _call_tc_capability(
        request,
        "task.console_subtask_detail",
        {"task_id": task_id, "node_id": node_id},
    )
    return success_response(data=result)


@router.post("/tasks/{task_id}/stop", summary="停止任务")
async def stop_task(request: Request, task_id: str):
    """停止任务：把还没开始的子任务判死，任务就地收成 `failed`（原因「用户手动停止」）。

    **`POST` 而不是 `PATCH` / `PUT`**：这不是「改某个字段」，是一次动作，没有请求体。

    **一个写接口，做完就完，不幂等**（同 `task.delete` 的脾性）：重复点**不会**回
    「找不到」，而是回「已经结束了，停不了」（1003）—— 第一次已经把这个任务收成
    `failed` 了。前端按 `code` 判就行，不需要自己去重。

    **已经派出去、正在跑的子任务不受影响**（运行方没有「停止」这个动作 —— 这条链只在
    收口之后发一条通知，并不去掐那个正在跑的活）：
    接口成功之后，页面会是「任务已失败 + 某个子任务仍显示运行中」。它跑完照常上报，
    子任务按上报结果落最终状态，**任务层面已经是终态、不会被改回去** —— 派活是「锁外
    出站、回来再收尾」，收尾那一步带着状态闸门（只从 `pending` / `running` 出发），
    任务的终态翻不回来（见 `TaskRepository.mark_running`）。

    **可能被拒的两种情形**（都回 1003 冲突，`code` 见 §4.0）：

    - 任务已经是 `completed` / `failed` —— 已经结束了，停不了；
    - 任务在跑但**一个没开始的子任务都没有** —— 能停的只有正在跑的活，而它们杀不掉，
      这时收下停止等于什么都没停。

    成功时回**收口后的任务对象**（同 `task.get` 的形状），前端可以直接拿它刷新那一行。
    """
    payload: dict[str, Any] = {"task_id": task_id}
    result = await _call_tc_capability(request, "task.stop", payload)
    return success_response(data=result)


# ── 2026-09-29 新增的三个写接口 ───────────────────────────────
#
# 与 `task.stop` 同一族的「管理端写」：都要求 `task_center:write`
# （能力侧 `_ACTION_PERMISSIONS` 登记），都**回任务对象**（同 `task.stop` 的形状），
# 前端拿它直接刷新那一行。三个都**不幂等**：重复点会按当前状态拒掉（1003 / 1002），
# 前端按 `code` 判就行，不需要自己去重。
#
# `node_id` 是**节点名**（编排里 `config.steps[].node_id`，如 `parse_1` / `compile_1`），
# 不是 `step_code` —— 同一个 `step_code` 允许在编排里出现多次，唯一的是 `node_id`。


@router.post("/tasks/{task_id}/retry", summary="重试任务")
async def retry_task(request: Request, task_id: str):
    """整条任务**原地重跑**：同一条任务（`id` 不换）新建一次运行，从头跑一遍。

    **前提是任务已经结束**（`completed` / `failed`）—— 还在跑一律拒（1003）。重跑会
    新建一条 `task_attempts`、为这次运行生成一整套全新子任务，并把过去每一次运行的历史
    原样保留。**不是新建一条任务**：用户口径的「重来一次 ≠ 新起一个」（同上一次接入时
    定的那条，见 `CLAUDE.md` 任务中心段）。

    成功时回**重跑后的任务对象**（`status` 已回到 `pending`）。
    """
    payload: dict[str, Any] = {"task_id": task_id}
    result = await _call_tc_capability(request, "task.console_task_retry", payload)
    return success_response(data=result)


@router.post("/tasks/{task_id}/subtasks/{node_id}/stop", summary="停止子任务")
async def stop_subtask(request: Request, task_id: str, node_id: str):
    """停止某一步：把这个**还没开始**的子任务判死，并让任务按子任务现状收口。

    **只能停 `pending` 的**：`running` 与已终态都拒（1003）。这不是保守 ——
    **运行方没有「停止」这个动作**，已经派出去的活平台杀不掉，收下这次停止等于给用户一个
    「停了」的假象（与整条任务的那个「停止」完全同口径）。想重来请用「重试子任务」。

    判死之后**任务不一定跟着结束**：同一次运行里若还有别的分支在跑或等着跑，任务继续跑；
    都没有了才收敛成 `failed`（`error_message` 带「节点 xxx: 用户手动停止」）。
    返回的那份任务对象就是收口后的实况，前端直接拿它刷新。

    任务已结束（`completed` / `failed`）时拒（1003）—— 任务都收口了，单停一步无从谈起。
    """
    payload: dict[str, Any] = {"task_id": task_id, "node_id": node_id}
    result = await _call_tc_capability(request, "task.console_subtask_stop", payload)
    return success_response(data=result)


@router.post("/tasks/{task_id}/subtasks/{node_id}/retry", summary="重试子任务")
async def retry_subtask(request: Request, task_id: str, node_id: str):
    """重跑某一步：**新开一次运行**（`task_attempt+1`），旧运行原样保留为历史一行。

    新运行里：被点步骤的**上游结转**上一次的成功结果与产出（**不重跑**），该步及其下游
    重新排队。于是运行历史会多一条，点开能看到「上游成功（结转）、目标步新跑」。

    **前提三条**（任一不满足就拒）：任务已结束（`completed` / `failed` / `stopped`，否则 1003）、
    要重跑的那一步也已结束（`success` / `failed` / `timeout`，否则 1001）、
    **它的上游全部 `success`**（要拿上游产出当入参；否则 1001，`details.upstream` 列出
    哪些没成功 —— 这时要么先把上游重试成功，要么整条任务重跑）。

    ⚠️ **一次只能重跑一步**。要「解析 + 编译都重来」而这两步在编排里不是直连的，
    **分两次调会出错**：先调前面那步，任务已经在跑，紧接着那次会撞「任务还在跑」被拒。
    这种「必须一起重来且要保证先后」的场景用内部的批量口 `task.subtask_retry_batch`
    （运行方 SDK 那条路，不对前端开放）。
    """
    payload: dict[str, Any] = {"task_id": task_id, "node_id": node_id}
    result = await _call_tc_capability(request, "task.console_subtask_retry", payload)
    return success_response(data=result)
