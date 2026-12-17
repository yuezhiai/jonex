"""推理引擎适配层。

v1 骨架只有 `fake`（确定性替身）；真实接入顺序按路线图：
Konclude 主 → HermiT 补缺口 → ELK 补 EL。
"""

from .base import EngineRequest, EngineResult, ReasonerEngine
from .registry import EngineRegistry, build_registry

__all__ = [
    "EngineRegistry",
    "EngineRequest",
    "EngineResult",
    "ReasonerEngine",
    "build_registry",
]
