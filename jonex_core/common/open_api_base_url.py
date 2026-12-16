"""开放 API 对外公开基址解析。

服务接入信息（服务详情 ``access.api`` 与开放 API 服务目录）需要告诉调用方
「这些 ``/open/v1/...`` 路径拼在哪个网关地址后面」。本模块是唯一解析入口，
避免各层各写一份 ``os.getenv`` 与字符串拼接。

优先级固定为::

    OPEN_API_PUBLIC_BASE_URL > GATEWAY_PUBLIC_BASE_URL > 请求推导基址

``OPEN_API_PUBLIC_BASE_URL`` 用于显式指定开放 API 的对外入口（例如独立域名），
``GATEWAY_PUBLIC_BASE_URL`` 是网关自身的公开地址，最后才回落到网关在处理请求时
推导并透传的 ``X-Open-Api-Public-Base-Url`` 请求头（见网关代理层）。

归一化规则：

* 只接受 ``http`` / ``https``（scheme 大小写不敏感，输出统一小写）；
* 只返回 origin —— ``scheme://host[:port]``，路径、查询串、片段一律丢弃，
  因此不会把 ``/open/v1`` 重复拼进结果，也不允许用户输入把前缀带偏；
* 含用户信息（``user:pass@``）的地址视为非法；
* 缺失、显式空串、纯空白、非法 URL 或非 http(s) 一律返回 ``None``，调用方
  跳过该来源回落到下一级；全部来源都不可用时返回 ``None``，由前端回落相对路径。
"""
from __future__ import annotations

import os
from typing import Optional
from urllib.parse import urlsplit

from jonex_core.common.config import get_config

#: 网关代理层透传「当前请求公开基址」的请求头名（与网关侧保持一致）。
OPEN_API_PUBLIC_BASE_URL_HEADER = "X-Open-Api-Public-Base-Url"

#: 配置来源及优先级顺序。
_BASE_URL_SOURCES: tuple[str, ...] = (
    "OPEN_API_PUBLIC_BASE_URL",
    "GATEWAY_PUBLIC_BASE_URL",
)

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def normalize_open_api_origin(value: Optional[str]) -> Optional[str]:
    """把候选地址归一化为 ``scheme://host[:port]``；非法或为空返回 ``None``。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
        scheme = (parsed.scheme or "").lower()
        if scheme not in _ALLOWED_SCHEMES:
            return None
        netloc = parsed.netloc
        if not netloc or not parsed.hostname:
            return None
        # 显式访问端口以触发非法端口（如 ``:abc`` / 越界）的 ValueError。
        _ = parsed.port
    except ValueError:
        return None
    if any(ch.isspace() for ch in netloc):
        return None
    # 公开基址不应携带凭据。
    if parsed.username is not None or parsed.password is not None:
        return None
    return f"{scheme}://{netloc}"


def _read_raw_source(name: str) -> Optional[str]:
    """读取单个配置来源的原始值。

    环境变量优先级高于 ``get_config()`` 快照：进程启动后通过环境变量覆盖（或
    运维热更新后重新加载环境）能立即生效；未设置环境变量时再读配置对象，
    兼容直接修改配置对象的调用方与测试。显式空串仍按「已配置但为空」返回，
    由归一化判定为无效并继续回落下一级。
    """
    env_value = os.getenv(name)
    if env_value is not None:
        return env_value
    try:
        cfg = get_config()
    except Exception:  # noqa: BLE001 - 配置对象异常不应让接入信息构造失败
        return None
    value = getattr(cfg, name, None)
    return value if isinstance(value, str) else None


def resolve_open_api_base_url(
    request_base_url: Optional[str] = None,
) -> Optional[str]:
    """按优先级解析开放 API 对外公开 origin。

    配置来源（``OPEN_API_PUBLIC_BASE_URL`` → ``GATEWAY_PUBLIC_BASE_URL``）中
    缺失、空串或非法的值会被跳过；都不可用时再尝试 ``request_base_url``。
    全部无效返回 ``None``。
    """
    for name in _BASE_URL_SOURCES:
        origin = normalize_open_api_origin(_read_raw_source(name))
        if origin is not None:
            return origin
    return normalize_open_api_origin(request_base_url)


__all__ = [
    "OPEN_API_PUBLIC_BASE_URL_HEADER",
    "normalize_open_api_origin",
    "resolve_open_api_base_url",
]
