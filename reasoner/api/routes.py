"""reasoner HTTP 路由门面（facade）。

实现按资源拆分在 `reasoner/api/routers/`：

| 模块 | 端点 |
| --- | --- |
| `health` | `GET /health`、`GET /ready`（免鉴权） |
| `tbox` | `POST /v1/tbox/validate`、`/convert`、`/entailment-check` |
| `compile_job` | `POST /v1/tbox/compile`（202 + cache_key 幂等） |
| `explain` | `POST /v1/tbox/explain` |
| `abox` | `POST /v1/abox/realize`（Mode A/B/C） |
| `jobs` | `/v1/jobs*`、`GET /v1/artifacts` |

两条契约容易踩错，写在这里：

1. `validate` 的 202 **不是失败**：超过 5 MiB 或 30 s 阈值就转异步作业，
   客户端拿 `job_id` 轮询；
2. `compile` 永远 202，并且按 `cache_key` 幂等 —— 同键已存在时返回旧作业，
   `deduplicated=true`，不会再排一次队。

`app.py` 与既有测试继续从这里导入 `health_router` / `v1_router`。
"""
from __future__ import annotations

from .routers import health_router, v1_router

__all__ = ["health_router", "v1_router"]
