"""客户端真实 IP 提取。

背景：浏览器经 nginx → gateway → sidecar 访问时，gateway 过去用
``request.client.host`` 覆盖 ``X-Forwarded-For``，把它看到的 TCP 对端（nginx
容器 IP）当成了客户端 IP，操作日志/审计的 IP 列因此全是少数几个内部地址。

解析优先级（纯函数，无白名单配置）：

1. ``X-Real-IP``：nginx 以 ``$remote_addr`` **覆盖写入**，客户端自带的同名头
   会被覆盖，是首选来源；
2. ``X-Forwarded-For`` 的**最后一段**：nginx 的 ``$proxy_add_x_forwarded_for``
   追加在末尾，左侧可被客户端伪造；
3. 以上都缺失或非法时回落到 TCP 对端地址。

⚠️ 不做来源白名单意味着：绕过 nginx 直连 gateway 端口（如 8000）的调用方可以
自带 ``X-Real-IP`` 伪造日志里的 IP。生产部署应避免把 gateway / sidecar 端口
直接对公网暴露；对外只开放 nginx（80/443）。
"""

from __future__ import annotations

import ipaddress
from typing import Optional


def _parse_ip(value: Optional[str]):
    """把单个地址文本解析为 ``ip_address``；非法返回 ``None``。"""
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.startswith("[") and "]" in text:
        # 容忍 ``[::1]:1234`` 这类带端口的 IPv6 形式
        text = text[1 : text.index("]")]
    elif text.count(":") == 1 and "." in text:
        # 容忍 ``1.2.3.4:5678`` 这类带端口的 IPv4 形式
        text = text.split(":", 1)[0]
    # 去掉 IPv6 scope id（如 ``fe80::1%eth0``）
    if "%" in text:
        text = text.split("%", 1)[0]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _normalized(value: Optional[str]) -> Optional[str]:
    addr = _parse_ip(value)
    return str(addr) if addr is not None else None


def _first_valid_ip(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    for part in header_value.split(","):
        ip = _normalized(part)
        if ip:
            return ip
    return None


def _last_valid_ip(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    for part in reversed(header_value.split(",")):
        ip = _normalized(part)
        if ip:
            return ip
    return None


def resolve_client_ip(
    peer_host: Optional[str],
    x_real_ip: Optional[str],
    x_forwarded_for: Optional[str],
) -> str:
    """解析真实客户端 IP（优先级见模块文档）。"""
    real_ip = _first_valid_ip(x_real_ip)
    if real_ip:
        return real_ip
    forwarded = _last_valid_ip(x_forwarded_for)
    if forwarded:
        return forwarded
    return _normalized(peer_host) or (peer_host or "").strip()


__all__ = ["resolve_client_ip"]
