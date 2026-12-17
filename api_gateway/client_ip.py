"""网关侧客户端真实 IP 解析。

统一给所有代理路由（platform / auth / knowledge_base / business_domain /
task_center / open_api）设置转发给 Sidecar 的 ``X-Forwarded-For``，替代原先
直接取 ``request.client.host`` 的做法（那会把上游 nginx 容器 IP 写进审计）。

解析优先级见 ``jonex_core/common/client_ip.py``（``X-Real-IP`` → XFF 末段 →
TCP 对端，无白名单配置）。
"""

from __future__ import annotations

from jonex_core.common.client_ip import resolve_client_ip


def get_client_ip(request) -> str:
    """解析请求的真实客户端 IP，用作下游 ``X-Forwarded-For``。"""
    headers = request.headers
    peer_host = request.client.host if request.client else ""
    return resolve_client_ip(
        peer_host,
        headers.get("x-real-ip"),
        headers.get("x-forwarded-for"),
    )


__all__ = ["get_client_ip"]
