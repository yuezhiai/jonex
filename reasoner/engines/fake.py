"""确定性假引擎（骨架期替身）。

只识别一个很小的 Turtle 子集：

- `X rdfs:subClassOf Y` → direct edge；
- `X a owl:Class` → 计入类数量；
- `X rdfs:subClassOf owl:Nothing` → 不可满足类，边丢弃；
- `X rdfs:subClassOf owl:Thing` → 平凡边，丢弃；
- 注释标记 `# reasoner-fake:inconsistent` / `# reasoner-fake:truncated`
  用于测试不一致与截断路径；
- `owl:hasKey` / `xsd:pattern` 产出 capability note（info / critical）。

它**不**做推理。接入真实 Konclude/HermiT 后整块替换，
但 `EngineResult` 形状保持不变。
"""
from __future__ import annotations

import re
import time
from typing import Dict, List, Set, Tuple

from ..contracts import UnsupportedConstruct
from .base import EngineRequest, EngineResult

# 命名节点：`<full iri>` / `urn:...` / `prefix:local`
_NODE = r"(<[^>]+>|urn:[^\s;,]+|[A-Za-z_][\w.-]*:[^\s;,]+)"
_SUBCLASS_RE = re.compile(
    _NODE
    + r"\s+(?:rdfs:subClassOf|<http://www\.w3\.org/2000/01/rdf-schema#subClassOf>)\s+"
    + _NODE
)
_CLASS_DECL_RE = re.compile(_NODE + r"\s+a\s+owl:Class")

_THING = "owl:Thing"
_NOTHING = "owl:Nothing"

_INCONSISTENT_MARKER = "reasoner-fake:inconsistent"
_TRUNCATED_MARKER = "reasoner-fake:truncated"


def _normalize(node: str) -> str:
    if node.startswith("<") and node.endswith(">"):
        return node[1:-1]
    return node


def _scan_unsupported(text: str) -> List[UnsupportedConstruct]:
    notes: List[UnsupportedConstruct] = []
    if "owl:hasKey" in text:
        notes.append(
            UnsupportedConstruct(
                name="owl:hasKey",
                severity="info",
                reason="Konclude 不支持 HasKey；真实接入时路由到 HermiT",
            )
        )
    if "xsd:pattern" in text:
        notes.append(
            UnsupportedConstruct(
                name="xsd:pattern",
                severity="critical",
                reason="pattern 双引擎都可能假阳性；按守卫规则拒绝缓存",
            )
        )
    if "owl:oneOf" in text:
        notes.append(
            UnsupportedConstruct(
                name="owl:oneOf",
                severity="medium",
                reason="nominals 影响性能，需人工确认",
            )
        )
    return notes


class FakeEngine:
    name = "fake"
    version = "0.1.0"

    async def validate(self, request: EngineRequest) -> EngineResult:
        return self._analyze(request)

    async def compile(self, request: EngineRequest) -> EngineResult:
        return self._analyze(request)

    async def realize(self, request):
        return [("urn:i1", "urn:C")]

    async def to_turtle(self, request):
        return request.artifact_bytes

    async def explain_subsumption(self, request, sub, sup):
        return {
            "entails": True,
            "method": "fake justification",
            "target": f"{sub} ⊑ {sup}",
            "axioms": [f"{sub} rdfs:subClassOf {sup}"],
        }

    async def check_subsumptions(self, request, pairs):
        """用 direct-edge 闭包回答批量类对（fake 引擎的「权威」结论）。

        Thing / Nothing 的语义按 OWL 处理：Thing 是所有类的祖先；
        Nothing 只被不可满足类蕴含。
        """
        result = self._analyze(request)
        up: Dict[str, Set[str]] = {}
        for sub, sup in result.taxonomy_edges:
            up.setdefault(sub, set()).add(sup)
        unsat = set(result.unsat_classes)

        def entails(sub: str, sup: str) -> bool:
            sub = _normalize(sub)
            sup = _normalize(sup)
            if sub == sup:
                return True
            if sup in (_THING, "http://www.w3.org/2002/07/owl#Thing"):
                return True
            if sup in (_NOTHING, "http://www.w3.org/2002/07/owl#Nothing"):
                return sub in unsat
            if sub in unsat:
                # 不可满足类蕴含一切（ex falso）。
                return True
            seen: Set[str] = set()
            stack = list(up.get(sub, ()))
            while stack:
                node = stack.pop()
                if node == sup:
                    return True
                if node in seen:
                    continue
                seen.add(node)
                stack.extend(up.get(node, ()))
            return False

        return [entails(sub, sup) for sub, sup in pairs]

    # ── 内部 ────────────────────────────────────────────────

    def _analyze(self, request: EngineRequest) -> EngineResult:
        started = time.perf_counter()
        text = request.artifact_bytes.decode("utf-8", errors="ignore")

        edges: Set[Tuple[str, str]] = set()
        unsat: Set[str] = set()
        classes: Set[str] = set()

        for match in _CLASS_DECL_RE.finditer(text):
            classes.add(_normalize(match.group(1)))

        for match in _SUBCLASS_RE.finditer(text):
            sub = _normalize(match.group(1))
            sup = _normalize(match.group(2))
            if sub == sup:
                continue
            if sup == _THING:
                continue
            if sup == _NOTHING:
                unsat.add(sub)
                continue
            edges.add((sub, sup))
            classes.update((sub, sup))

        classes.difference_update(unsat)
        classes.discard(_THING)
        classes.discard(_NOTHING)

        truncated = _TRUNCATED_MARKER in text
        inconsistent = _INCONSISTENT_MARKER in text
        unsupported = _scan_unsupported(text)

        return EngineResult(
            taxonomy_edges=sorted(edges),
            unsat_classes=sorted(unsat),
            property_table={},
            types=[],
            consistent=not inconsistent,
            # 截断意味着输出不完整，不能当「通过」。
            complete=not truncated,
            truncated=truncated,
            counts={
                "classes": len(classes),
                "axioms": len(edges) + len(unsat),
                "taxonomy_edges": len(edges),
                "unsat": len(unsat),
            },
            constructs=[item.name for item in unsupported],
            unsupported=unsupported,
            warnings=[],
            engine=self.name,
            engine_version=self.version,
            profile=str(request.manifest.get("profile") or "DL"),
            route="fake",
            reason="fake engine（骨架，未接真实推理机）",
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
