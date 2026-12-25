"""审计日志 API 路由（platform 容器内部）

提供：
- GET /audit-logs           — 分页 + 多维筛选
- GET /audit-logs/actions   — 操作类型枚举（C 方案）
- GET /audit-logs/{id}      — 详情（含 response_body / error_stack）
- POST /audit-logs:ingest   — 内部批量入库（仅 internal-auth）
"""
import csv
import io
import json
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse

from jonex_core.common.database import get_db
from jonex_core.common.response import success_response
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import extract_tenant_id
from jonex_core.security.internal_auth import verify_internal_service
from jonex_core.security.permission import require_any_permission

from capabilities.platform.dtos.audit import AuditEntryBatch
from capabilities.platform.services.audit_log_service import AuditLogService

router = APIRouter()

# [jonex] 权限重构 B1：审计日志放开给租户管理员（方案 §8 第 3 条）。
#
# 这些端点的**数据边界一直是对的** —— 每个都先 extract_tenant_id(request) 再传给
# AuditLogService，行为就是「仅当前租户」。问题只在权限码用错了层：
# platform:audit:read 是 scope='platform'，只发给平台管理员角色，
# 而该角色只在运营租户（demo）存在 → 租户管理员看不到自己租户的审计日志。
#
# 所以改动只有一处：加一个 tenant scope 的 audit:read 作为并列码。
# **数据过滤一行都不改** —— 加码不会让任何人看到别的租户的数据。
#
# 平台管理员要看别的租户 → 走模拟态（D3），切过去后 extract_tenant_id 自然给出目标租户。
# 这也意味着 platform:audit:read 的 platform: 前缀名不副实（它并不跨租户），
# 重命名会牵动菜单表与前端配置，本次保留码名，见方案 §11.2 与执行文档 §9.2-L2。
_AUDIT_READ = require_any_permission("platform:audit:read", "audit:read")


@router.get("/audit-logs", summary="分页查询审计日志")
async def list_audit_logs(
    request: Request,
    log_type: Optional[str] = Query(None, description="日志大类：LOGIN/OPERATION/SYSTEM/TASK"),
    action: Optional[str] = Query(None, description="动作码过滤"),
    action_group: Optional[str] = Query(
        None,
        max_length=64,
        description="动作大类过滤（open_api/mcp/auth_account/platform_management/knowledge_base/task_center/other）",
    ),
    outcome: Optional[str] = Query(None, description="SUCCESS/FAILED"),
    service_name: Optional[str] = Query(None, description="来源服务名"),
    user_id: Optional[int] = Query(None, description="用户 ID"),
    keyword: Optional[str] = Query(None, description="关键字（用户名/resource_id）"),
    resource_type: Optional[str] = Query(None, description="资源类型精确过滤（如 open_api_key）"),
    resource_id: Optional[str] = Query(None, description="资源 ID 精确过滤（如开放 API Key ID）"),
    key_id: Optional[str] = Query(None, description="开放 API Key ID 精确过滤"),
    key_prefix: Optional[str] = Query(None, description="开放 API Key 前缀精确过滤"),
    start_time: Optional[str] = Query(None, description="开始时间 ISO 格式"),
    end_time: Optional[str] = Query(None, description="结束时间 ISO 格式"),
    page: int = Query(1, ge=1, description="页码"),
    page_size: int = Query(20, ge=1, le=100, description="每页条数"),
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """获取当前租户的审计日志分页列表"""
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    result = await svc.query(
        tenant_id=tenant_id,
        log_type=log_type,
        action=action,
        action_group=action_group,
        outcome=outcome,
        service_name=service_name,
        user_id=user_id,
        keyword=keyword,
        resource=resource_type,
        resource_id=resource_id,
        key_id=key_id,
        key_prefix=key_prefix,
        start_time=start_time,
        end_time=end_time,
        page=page,
        page_size=page_size,
    )
    return success_response(data=result.dict())


@router.get("/audit-logs/actions", summary="获取当前租户所有已使用的操作类型")
async def list_audit_actions(
    request: Request,
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """返回当前租户审计日志中已使用（去重、排序）的操作类型列表。

    供前端动态渲染筛选下拉框，替代硬编码映射。
    由 C 方案引入，解决前后端操作类型值不匹配问题。
    """
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    actions = await svc.list_actions(tenant_id)
    return success_response(data={"actions": actions})


@router.get("/audit-logs/action-groups", summary="获取审计动作大类列表")
async def list_audit_action_groups(
    request: Request,
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """返回审计动作大类静态白名单与中英文名称，供操作筛选下拉使用。"""
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    groups = await svc.list_action_groups()
    return success_response(data={"groups": groups})


@router.get("/audit-logs/resource-types", summary="获取当前租户所有已使用的资源类型")
async def list_audit_resource_types(
    request: Request,
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """返回当前租户审计日志中已使用（去重、排序）的资源类型列表。

    供前端动态渲染资源类型筛选下拉框。
    """
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    resources = await svc.list_resource_types(tenant_id)
    return success_response(data={"resources": resources})


_EXPORT_COLUMNS = (
    "id", "created_at", "tenant_id", "user_id", "username", "ip", "log_type",
    "action", "resource", "resource_id", "outcome", "log_level", "service_name",
    "method", "path", "status_code", "duration_ms", "key_id", "key_prefix",
    "trace_id", "error_message", "request_params", "response_body",
)


def _export_value(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    if value is None:
        return ""
    return str(value)


@router.get("/audit-logs/export", summary="导出租户审计日志（CSV/JSONL，含冷存储）")
async def export_audit_logs(
    request: Request,
    format: str = Query("csv", description="导出格式：csv 或 jsonl"),
    log_type: Optional[str] = Query(None, description="日志大类：LOGIN/OPERATION/SYSTEM/TASK"),
    action: Optional[str] = Query(None, description="动作码过滤"),
    action_group: Optional[str] = Query(
        None,
        max_length=64,
        description="动作大类过滤（open_api/mcp/auth_account/platform_management/knowledge_base/task_center/other）",
    ),
    outcome: Optional[str] = Query(None, description="SUCCESS/FAILED"),
    service_name: Optional[str] = Query(None, description="来源服务名"),
    user_id: Optional[int] = Query(None, description="用户 ID"),
    keyword: Optional[str] = Query(None, description="关键字（用户名/resource_id）"),
    resource_type: Optional[str] = Query(None, description="资源类型精确过滤"),
    resource_id: Optional[str] = Query(None, description="资源 ID 精确过滤"),
    key_id: Optional[str] = Query(None, description="开放 API Key ID 精确过滤"),
    key_prefix: Optional[str] = Query(None, description="开放 API Key 前缀精确过滤"),
    start_time: Optional[str] = Query(None, description="开始时间 ISO 格式"),
    end_time: Optional[str] = Query(None, description="结束时间 ISO 格式"),
    include_cold: bool = Query(True, description="是否包含冷存储归档数据"),
    limit: int = Query(10000, ge=1, le=50000, description="最多导出条数"),
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """导出当前租户审计日志为 CSV 或 JSONL 附件；支持与列表相同的筛选条件。"""
    export_format = (format or "").strip().lower()
    if export_format not in ("csv", "jsonl"):
        raise InvalidParameterError(
            message=translate(
                "err.audit.invalid_export_format",
                fallback="format 仅支持 csv 或 jsonl",
            ),
            details={"field": "format", "reason": "invalid_format"},
        )
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    try:
        items = await svc.export_rows(
            tenant_id=tenant_id,
            include_cold=include_cold,
            limit=limit,
            log_type=log_type,
            action=action,
            action_group=action_group,
            outcome=outcome,
            service_name=service_name,
            user_id=user_id,
            keyword=keyword,
            resource=resource_type,
            resource_id=resource_id,
            key_id=key_id,
            key_prefix=key_prefix,
            start_time=start_time,
            end_time=end_time,
        )
    except ValueError as exc:
        raise InvalidParameterError(
            message=translate("err.invalid_parameter", fallback="时间参数格式不合法"),
            details={"field": "start_time/end_time", "reason": "invalid_datetime"},
        ) from exc

    if export_format == "jsonl":
        def _jsonl_iter():
            for item in items:
                row = item.dict()
                yield json.dumps(
                    {key: row.get(key) for key in _EXPORT_COLUMNS},
                    ensure_ascii=False,
                    default=str,
                ) + "\n"

        return StreamingResponse(
            _jsonl_iter(),
            media_type="application/x-ndjson; charset=utf-8",
            headers={
                "Content-Disposition": 'attachment; filename="audit-logs.jsonl"',
                "X-Export-Count": str(len(items)),
                "X-Export-Limit": str(limit),
            },
        )

    def _csv_iter():
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(_EXPORT_COLUMNS)
        yield ("\ufeff" + buffer.getvalue()).encode("utf-8")
        for item in items:
            row = item.dict()
            buffer.seek(0)
            buffer.truncate(0)
            writer.writerow([_export_value(row.get(key)) for key in _EXPORT_COLUMNS])
            yield buffer.getvalue().encode("utf-8")

    return StreamingResponse(
        _csv_iter(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="audit-logs.csv"',
            "X-Export-Count": str(len(items)),
            "X-Export-Limit": str(limit),
        },
    )


@router.get("/audit-logs/{log_id}", summary="获取审计日志详情")
async def get_audit_log_detail(
    request: Request,
    log_id: int,
    db=Depends(get_db),
    _p: dict = Depends(_AUDIT_READ),
):
    """获取单条审计日志详情（含 response_body / error_stack）"""
    tenant_id = extract_tenant_id(request)
    svc = AuditLogService(db)
    result = await svc.get_log_detail(tenant_id, log_id)
    if not result:
        raise ResourceNotFoundError(
            message=translate("err.audit.not_found", params={"log_id": str(log_id)}, fallback=f"审计日志不存在: {log_id}")
        )  # 原消息: 审计日志不存在: {log_id}
    return success_response(data=result.dict())


@router.post("/audit-logs:ingest", summary="内部批量入库", dependencies=[Depends(verify_internal_service)])
async def ingest_audit_logs(
    batch: AuditEntryBatch,
    db=Depends(get_db),
):
    """内部批量入库接口，供 Sidecar AuditForwarder / 其他能力服务调用"""
    svc = AuditLogService(db)
    entries = [e.dict(exclude_none=True) for e in batch.entries]
    await svc.ingest_batch(entries, strict=batch.strict)
    return success_response(message=f"已接收 {len(entries)} 条审计日志")
