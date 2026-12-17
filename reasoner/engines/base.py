"""引擎接口与结果结构。

引擎是子进程/外部二进制的封装，API 进程**不**直接调用它；
worker 通过 `ReasonerEngine` 协议拿到确定性结果，再落制品。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from ..contracts import UnsupportedConstruct


@dataclass(frozen=True)
class EngineRequest:
    """一次编译/校验的输入（制品字节 + manifest）。"""

    artifact_bytes: bytes
    manifest: Dict[str, Any]


@dataclass
class EngineResult:
    """引擎结论。制品序列化只依赖这里的字段。"""

    #: direct-edge 命名子类边；等价组已合并，闭包不展开。
    taxonomy_edges: List[Tuple[str, str]] = field(default_factory=list)
    unsat_classes: List[str] = field(default_factory=list)
    property_table: Dict[str, Any] = field(default_factory=dict)
    #: ABox realization 结果（v1 骨架为空；Mode A 才填）。
    types: List[Tuple[str, str]] = field(default_factory=list)

    consistent: bool = True
    complete: bool = True
    truncated: bool = False

    counts: Dict[str, int] = field(default_factory=dict)
    constructs: List[str] = field(default_factory=list)
    unsupported: List[UnsupportedConstruct] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    engine: str = "fake"
    engine_version: str = "0.0.0"
    profile: str = "DL"
    route: str = "fake"
    reason: Optional[str] = None
    elapsed_ms: int = 0

    def to_result_dict(self) -> Dict[str, Any]:
        """落 `reasoner.jobs.result` 的形状（不含制品字节）。"""
        return {
            "consistent": self.consistent,
            "complete": self.complete,
            "truncated": self.truncated,
            "counts": dict(self.counts),
            "unsat_classes": list(self.unsat_classes),
            "constructs": list(self.constructs),
            "unsupported": [item.dict() for item in self.unsupported],
            "warnings": list(self.warnings),
            "engine": self.engine,
            "engine_version": self.engine_version,
            "profile": self.profile,
            "route": self.route,
            "reason": self.reason,
            "elapsed_ms": self.elapsed_ms,
            "taxonomy_edges": [list(edge) for edge in self.taxonomy_edges],
            "types": [list(item) for item in self.types],
        }


class ReasonerEngine(Protocol):
    name: str
    version: str

    async def validate(self, request: EngineRequest) -> EngineResult:
        ...

    async def compile(self, request: EngineRequest) -> EngineResult:
        ...

    async def check_subsumptions(
        self, request: EngineRequest, pairs: Sequence[Tuple[str, str]]
    ) -> List[bool]:
        """批量回答 `sub ⊑ sup`，供激活门禁的抽样差分使用。"""
        ...
