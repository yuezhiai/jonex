"""Openllet 独立推理服务（AGPL-3.0 边界内的独立进程，端口 8021）。

- `app.py`：FastAPI 契约层（`POST /v1/reason`、`GET /health`、X-API-Key 鉴权）；
- `runner_client.py`：调用同镜像内 `openllet-runner.jar` 的子进程客户端。

主 reasoner 通过 `REASONER_OPENLLET_URL` 以 HTTP 调用本服务，不链接
Openllet 类。runner 源码/许可/构建见 `reasoner/runners/openllet-runner/`。
"""

OPENLLET_VERSION = "2.6.5"

__all__ = ["OPENLLET_VERSION"]
