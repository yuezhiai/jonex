"""Jonex Logic：规则审查业务能力（business.logic_engine.v1）。

本包只暴露能力类供 `deploy/start_capability.py` 动态加载；不开并行 REST 层。
"""

from .capability import LogicEngineCapability

__all__ = ["LogicEngineCapability"]
