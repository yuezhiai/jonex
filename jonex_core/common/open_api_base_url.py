"""开放 API 对外公开基址解析。

服务接入信息（服务详情 ``access.api``、开放 API 服务目录与接入文档）需要
告诉调用方「这些 ``/open/v1/...`` 路径拼在哪个网关地址后面」。本模块是唯一
解析入口，避免各层各写一份 ``os.getenv`` 与字符串拼接。

唯一配置来源为 ``OPEN_API_PUBLIC_BASE_URL``：``os.getenv`` 优先，缺失时读
``get_config()`` 快照中的同名字段。不再接受任何备用环境变量或请求推导值。

归一化规则：

* 只接受 ``http`` / ``https``（scheme 大小写不敏感，输出统一小写）；
* 只返回 origin —— ``scheme://host[:port]``，路径、查询串、片段一律丢弃，
  因此不会把 ``/open/v1`` 重复拼进结果，也不允许用户输入把前缀带偏；
* 含用户信息（``user:pass@``）的地址视为非法；
* 缺失、显式空串、纯空白、非法 URL 或非 http(s) 一律返回 ``None``，由前端
  回落相对路径；不做启动期拦截。
"""
from __future__ import annotations

import os
from typing import Optional
from urllib.parse import urlsplit

from jonex_core.common.config import get_config

#: 配置来源及优先级顺序（唯一来源）。
_BASE_URL_SOURCES: tuple[str, ...] = ("OPEN_API_PUBLIC_BASE_URL",)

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
    """读取配置来源的原始值。

    环境变量优先于 ``get_config()`` 快照：进程启动后通过环境变量覆盖（或
    运维热更新后重新加载环境）能立即生效；未设置环境变量时再读配置对象，
    兼容直接修改配置对象的调用方与测试。显式空串仍按「已配置但为空」返回，
    由归一化判定为无效。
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


def resolve_open_api_base_url() -> Optional[str]:
    """解析开放 API 对外公开 origin；未配置、空串、空白或非法返回 ``None``。"""
    for name in _BASE_URL_SOURCES:
        origin = normalize_open_api_origin(_read_raw_source(name))
        if origin is not None:
            return origin
    return None


__all__ = [
    "normalize_open_api_origin",
    "resolve_open_api_base_url",
]
