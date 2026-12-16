"""环境变量数值读取的统一入口（缺失 / 空串 / 非法 / 越界四态收敛）。

背景：平台里数值型配置（限流阈值、超时、体积上限、缓存 TTL）过去大量裸写
``int(os.getenv(...))``。配置缺失时靠默认值没问题，但显式空串、拼写错误
（如 ``"6O"``）或未预期的负值会在请求期抛 ``ValueError`` → 500，在模块导入期
甚至让 gateway / knowledge_base 整体起不来；负值在某些读取点还会被当成
「不限量 / 关闭」静默放大安全风险。

本模块把四态统一到一处，返回的值永远是合法的 ``int`` / ``float``，调用方不再
需要自己 try/except：

* 缺失（未设置）          → 默认值 + warning
* 显式空串 / 纯空白字符串 → 视同缺失 → 默认值 + warning
* 无法解析为数字          → 非法 → 默认值 + warning
* 超出 ``min_value`` / ``max_value``，或不允许 0 却配了 0 → 非法 → 默认值 + warning

同名变量每进程只告警一次（``_WARNED``），避免 Sidecar 请求期逐次读取时刷屏；
告警正文一次说清「变量名=原值，回落到默认值」。

``fail_closed=True`` 用于安全相关配置（限流、配额、超时、体积上限等）：
回落时把默认值夹进合法区间，保证即使调用方把默认值写错，也不会返回越界或
「不设防」的值。默认方向（写进配置模板）：

* 限流 / 配额：非法值回落 **默认保护值**；``0`` 只有在显式配置且
  ``allow_zero=True`` 时才代表「不限量 / 关闭」，负值不再等价于不限量。
* 超时：非法值回落默认，不在导入期抛错。
* TTL：调用方拿到合法整数后再自行 ``max(1, value)`` 夹到 1（``<=0`` 夹到 1
  是既有业务语义，不是非法回落）。

非有限浮点（``nan`` / ``inf``）按非法处理——它们能骗过 ``float()`` 但会让所有
比较失效，属于最隐蔽的配置事故。
"""
from __future__ import annotations

import logging
import math
import os
from typing import Optional

logger = logging.getLogger(__name__)

#: 已告警过的变量名；每进程每个变量只告警一次，避免请求期重复刷屏。
_WARNED: set[str] = set()


def _fallback(
    name: str,
    raw: Optional[str],
    default: float,
    reason: str,
    *,
    fail_closed: bool,
    min_value: Optional[float],
    max_value: Optional[float],
    allow_zero: bool,
) -> float:
    """统一的回落出口：安全配置把默认值夹进合法区间，再告警一次。"""
    value = default
    if fail_closed:
        if not allow_zero and value == 0:
            value = 1
        if min_value is not None and value < min_value:
            value = min_value
        if max_value is not None and value > max_value:
            value = max_value
    if name not in _WARNED:
        _WARNED.add(name)
        logger.warning(
            "环境变量 %s=%r %s，回落到默认值 %r%s",
            name,
            raw,
            reason,
            value,
            "（fail-closed：采用安全默认值）" if fail_closed else "",
        )
    return value


def _parse(
    name: str,
    default: float,
    cast,
    *,
    min_value: Optional[float],
    max_value: Optional[float],
    allow_zero: bool,
    fail_closed: bool,
    kind: str,
    finite: bool,
) -> float:
    raw = os.getenv(name)

    def fallback(reason: str) -> float:
        return _fallback(
            name,
            raw,
            default,
            reason,
            fail_closed=fail_closed,
            min_value=min_value,
            max_value=max_value,
            allow_zero=allow_zero,
        )

    if raw is None:
        return fallback("未配置")
    text = raw.strip()
    if text == "":
        return fallback("为空白字符串")
    try:
        value = cast(text)
    except (TypeError, ValueError):
        return fallback(f"不是合法{kind}")
    if finite and not math.isfinite(value):
        return fallback(f"不是有限{kind}")
    if not allow_zero and value == 0:
        return fallback("不允许为 0")
    if min_value is not None and value < min_value:
        return fallback(f"小于最小值 {min_value}")
    if max_value is not None and value > max_value:
        return fallback(f"大于最大值 {max_value}")
    return value


def env_int(
    name: str,
    default: int,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
    allow_zero: bool = True,
    fail_closed: bool = False,
) -> int:
    """读取整数环境变量，四态异常一律回落到 ``default`` 并告警一次。"""
    return int(
        _parse(
            name,
            default,
            int,
            min_value=min_value,
            max_value=max_value,
            allow_zero=allow_zero,
            fail_closed=fail_closed,
            kind="整数",
            finite=False,
        )
    )


def env_float(
    name: str,
    default: float,
    *,
    min_value: Optional[float] = None,
    max_value: Optional[float] = None,
    allow_zero: bool = True,
    fail_closed: bool = False,
) -> float:
    """读取浮点环境变量；``nan`` / ``inf`` 按非法处理，其余语义同 :func:`env_int`。"""
    return float(
        _parse(
            name,
            default,
            float,
            min_value=min_value,
            max_value=max_value,
            allow_zero=allow_zero,
            fail_closed=fail_closed,
            kind="数字",
            finite=True,
        )
    )


__all__ = ["env_int", "env_float"]
