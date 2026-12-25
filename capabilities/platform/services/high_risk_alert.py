"""高危审计告警投递与去重策略。

审计页的高危标记负责「可查询、可追责」，本模块负责把高危事件同时投递到
服务端结构化日志，供日志采集 / SIEM 规则消费（平台当前没有站内通知或邮件
通道，本期不新增外部推送）。

投递策略：
- 投递通道：① 审计记录落库（``is_high_risk`` + 风险标签）；② 服务端 WARN
  结构化日志（只包含租户、动作、操作者、资源、Key 标识、风险标签、trace_id，
  不包含请求正文、响应正文与任何 secret）。
- 写失败策略：审计记录本身由 ``AuditLogService`` 按调用方要求同步/异步写入；
  管理写操作使用 ``emit_audit_strict``，落库失败会向上抛出由事务回滚。

去重策略：
- 审计记录本身**不去重**（每条事件都可追溯）。
- 日志告警按 ``(tenant_id, action, actor, target, risk_tags)`` 聚合；同一键在
  窗口内（默认 600 秒，``HIGH_RISK_ALERT_DEDUP_SECONDS``，显式 <= 0 表示关闭
  去重）只投递一次，首次必发；期间被合并的次数会在窗口结束后的下一次投递
  中附带 ``suppressed`` 计数。
- 窗口配置走 ``env_int`` 四态收敛：缺失 / 空串 / 非法 / 越界回落默认 600。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional, Tuple

from jonex_core.common.audit_enums import is_high_risk_audit_action
from jonex_core.common.env_config import env_int

logger = logging.getLogger(__name__)

_DEDUP_ENV = "HIGH_RISK_ALERT_DEDUP_SECONDS"
_DEDUP_DEFAULT_SECONDS = 600
_DEDUP_MAX_SECONDS = 86400

#: 进程内去重表：dedup_key -> (last_delivered_monotonic, suppressed_count)
_DEDUP: Dict[str, Tuple[float, int]] = {}
_LOCK = threading.Lock()


def dedup_window_seconds() -> int:
    """当前去重窗口（秒）；显式 <= 0 关闭去重。"""
    return env_int(
        _DEDUP_ENV,
        _DEDUP_DEFAULT_SECONDS,
        min_value=None,
        max_value=_DEDUP_MAX_SECONDS,
        allow_zero=True,
    )


def reset_high_risk_alert_dedup() -> None:
    """清空进程内去重状态（测试与运行期重置用）。"""
    with _LOCK:
        _DEDUP.clear()


def _params(entry: Dict[str, Any]) -> Dict[str, Any]:
    params = entry.get("request_params")
    return params if isinstance(params, dict) else {}


def _alert_dedup_key(entry: Dict[str, Any]) -> str:
    params = _params(entry)
    actor = params.get("actor_user_id")
    if actor in (None, ""):
        actor = entry.get("user_id") if entry.get("user_id") is not None else entry.get("username")
    target = (
        params.get("target_user_id")
        or params.get("target_role_id")
        or entry.get("resource_id")
        or ""
    )
    risk_tags = params.get("risk_tags")
    tags = sorted(str(tag) for tag in risk_tags) if isinstance(risk_tags, list) else []
    return "|".join(
        [
            str(entry.get("tenant_id") or ""),
            str(entry.get("action") or ""),
            str(actor if actor not in (None, "") else "unknown"),
            str(target),
            ",".join(tags),
        ]
    )


def _log_alert(entry: Dict[str, Any], *, suppressed: int = 0) -> None:
    params = _params(entry)
    risk_tags = params.get("risk_tags")
    logger.warning(
        "高危审计告警: action=%s tenant=%s resource=%s:%s key_id=%s key_prefix=%s "
        "actor_source=%s actor=%s risk_tags=%s trace_id=%s suppressed=%d",
        entry.get("action"),
        entry.get("tenant_id"),
        entry.get("resource"),
        entry.get("resource_id"),
        entry.get("key_id"),
        entry.get("key_prefix"),
        params.get("actor_source"),
        params.get("actor_user_id") or entry.get("username") or "unknown",
        risk_tags if isinstance(risk_tags, list) else [],
        entry.get("trace_id"),
        suppressed,
    )


def deliver_high_risk_alert(
    entry: Dict[str, Any], *, now: Optional[float] = None
) -> bool:
    """投递一条高危审计告警；返回本次是否实际输出（去重合并时返回 False）。"""
    if not is_high_risk_audit_action(entry.get("action")):
        return False
    window = dedup_window_seconds()
    if window <= 0:
        _log_alert(entry)
        return True

    timestamp = time.monotonic() if now is None else now
    key = _alert_dedup_key(entry)
    with _LOCK:
        previous = _DEDUP.get(key)
        if previous is not None:
            last_at, suppressed = previous
            if timestamp - last_at < window:
                _DEDUP[key] = (last_at, suppressed + 1)
                return False
            _DEDUP[key] = (timestamp, 0)
            suppressed_before = suppressed
        else:
            _DEDUP[key] = (timestamp, 0)
            suppressed_before = 0
    _log_alert(entry, suppressed=suppressed_before)
    return True


__all__ = [
    "dedup_window_seconds",
    "deliver_high_risk_alert",
    "reset_high_risk_alert_dedup",
]
