"""Konclude 引擎适配器（子进程，C++ SROIQ(D)）。

Konclude 不链接 OWL API，只接受 OWL 输入文件并输出 OWL 2 XML。适配器：

1. 制品不是 OFN 时，先用 HermiT runner 的 `--to-ofn` 做 OWL API 转换；
2. `konclude consistency` 判一致；一致时再 `konclude classification -o out.xml`；
3. 解析 XML 的 `<SubClassOf>`（direct edges）与 `<EquivalentClasses>`（等价组），
   按 M7b 口径**展开等价组、剔除组内对与 top/bottom 平凡边**；缓存用 direct edges，
   蕴含查询用闭包。

环境变量：
- `REASONER_KONCLUDE_BIN`：Konclude 可执行文件（必须存在才注册）
- `REASONER_KONCLUDE_LIB`：`LD_LIBRARY_PATH` 目录（官方发行版 lib/）
- `REASONER_KONCLUDE_PREP_JAR` / `_PREP_JAVA_BIN`：OWL API 转换 runner
  （默认 `REASONER_HERMIT_JAR` / java）
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..errors import EngineUnavailable
from .base import EngineRequest, EngineResult
from .hermit import normalize_taxonomy

logger = logging.getLogger(__name__)

OWL_NS = "http://www.w3.org/2002/07/owl#"
OWL_THING = f"{OWL_NS}Thing"
OWL_NOTHING = f"{OWL_NS}Nothing"
_FORMAT_SUFFIX = {"ttl": ".ttl", "ofn": ".ofn", "rdfxml": ".rdf"}


def _iri(node: Optional[ET.Element]) -> Optional[str]:
    if node is None:
        return None
    return node.attrib.get("IRI") or None


def parse_taxonomy_xml(text: str) -> Tuple[List[List[str]], List[Tuple[str, str]]]:
    """解析 Konclude classification 输出：等价组 + direct SubClassOf 边。"""
    root = ET.fromstring(text)
    ns = {"o": OWL_NS}
    groups: List[List[str]] = []
    for node in root.findall("o:EquivalentClasses", ns):
        members = [
            iri
            for iri in (
                _iri(child) for child in node.findall("o:Class", ns)
            )
            if iri
        ]
        if members:
            groups.append(members)
    edges: List[Tuple[str, str]] = []
    for node in root.findall("o:SubClassOf", ns):
        classes = node.findall("o:Class", ns)
        if len(classes) < 2:
            continue
        sub, sup = _iri(classes[0]), _iri(classes[1])
        if sub and sup:
            edges.append((sub, sup))
    return groups, edges


def _group_index(groups: Sequence[Sequence[str]]) -> Dict[str, int]:
    index: Dict[str, int] = {}
    for gid, members in enumerate(groups):
        for member in members:
            index[member] = gid
    return index


def _members(groups: Sequence[Sequence[str]], key) -> List[str]:
    if isinstance(key, int):
        return list(groups[key])
    if isinstance(key, tuple) and len(key) == 2 and key[0] == "raw":
        return [str(key[1])]
    return [str(key)]


def _group_edges(
    groups: Sequence[Sequence[str]], edges: Sequence[Tuple[str, str]]
) -> Dict[Any, Set[Any]]:
    index = _group_index(groups)
    adj: Dict[Any, Set[Any]] = {}

    def gid(value: str):
        return index.get(value, ("raw", value))

    for sub, sup in edges:
        gs, gp = gid(sub), gid(sup)
        if gs == gp:
            continue
        adj.setdefault(gs, set()).add(gp)
    return adj


def direct_taxonomy(
    groups: Sequence[Sequence[str]], edges: Sequence[Tuple[str, str]]
) -> List[Tuple[str, str]]:
    """等价组展开后的 direct edges（组内成员不互为父类，去掉 top/bottom）。"""
    adj = _group_edges(groups, edges)
    out: Set[Tuple[str, str]] = set()
    for start, targets in adj.items():
        for end in targets:
            for sub in _members(groups, start):
                for sup in _members(groups, end):
                    if sub == sup or sub in (OWL_THING, OWL_NOTHING):
                        continue
                    if sup in (OWL_THING, OWL_NOTHING):
                        continue
                    out.add((sub, sup))
    return sorted(out)


def closure_pairs(
    groups: Sequence[Sequence[str]], edges: Sequence[Tuple[str, str]]
) -> Set[Tuple[str, str]]:
    """组图传递闭包后展开成成员对（用于蕴含查询）。"""
    adj = _group_edges(groups, edges)
    out: Set[Tuple[str, str]] = set()
    for start in list(adj):
        seen: Set[Any] = set()
        stack = list(adj.get(start, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(adj.get(node, ()))
        for end in seen:
            for sub in _members(groups, start):
                for sup in _members(groups, end):
                    if sub == sup or sub in (OWL_THING, OWL_NOTHING):
                        continue
                    if sup in (OWL_THING, OWL_NOTHING):
                        continue
                    out.add((sub, sup))
    return out


def subsumptions_from_closure(
    closure: Set[Tuple[str, str]], pairs: Sequence[Tuple[str, str]]
) -> List[bool]:
    return [sub == sup or (sub, sup) in closure for sub, sup in pairs]


class KoncludeEngine:
    name = "konclude"
    version = "0.7.0-1137"

    def __init__(
        self,
        *,
        binary: Optional[str] = None,
        library_path: Optional[str] = None,
        prep_command: Optional[Sequence[str]] = None,
        prep_jar: Optional[str] = None,
        prep_java_bin: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
    ):
        self._binary = (
            binary
            if binary is not None
            else os.getenv("REASONER_KONCLUDE_BIN", "")
        )
        self._library_path = (
            library_path
            if library_path is not None
            else os.getenv("REASONER_KONCLUDE_LIB", "")
        )
        self._prep_command = list(prep_command) if prep_command else None
        self._prep_jar = (
            prep_jar
            if prep_jar is not None
            else os.getenv("REASONER_KONCLUDE_PREP_JAR", "")
            or os.getenv("REASONER_HERMIT_JAR", "")
        )
        self._prep_java_bin = prep_java_bin or os.getenv(
            "REASONER_KONCLUDE_PREP_JAVA_BIN",
            os.getenv("REASONER_HERMIT_JAVA_BIN", "java"),
        )
        self.timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("REASONER_KONCLUDE_TIMEOUT_SECONDS", "1800")
        )

    @property
    def available(self) -> bool:
        return bool(self._binary) and Path(self._binary).is_file()

    # ── ReasonerEngine ─────────────────────────────────────

    async def validate(self, request: EngineRequest) -> EngineResult:
        return self._to_result(await self._run(request), request)

    async def compile(self, request: EngineRequest) -> EngineResult:
        return self._to_result(await self._run(request), request)

    async def check_subsumptions(
        self, request: EngineRequest, pairs: Sequence[Tuple[str, str]]
    ) -> List[bool]:
        if not pairs:
            return []
        raw = await self._run(request)
        return subsumptions_from_closure(
            raw["closure"], [(str(sub), str(sup)) for sub, sup in pairs]
        )

    # ── 内部 ────────────────────────────────────────────────

    def _env(self) -> Dict[str, str]:
        env = os.environ.copy()
        if self._library_path:
            existing = env.get("LD_LIBRARY_PATH", "")
            env["LD_LIBRARY_PATH"] = (
                f"{self._library_path}:{existing}" if existing else self._library_path
            )
        return env

    async def _exec(
        self, args: Sequence[str], *, timeout: Optional[float] = None
    ) -> Tuple[int, str]:
        logger.info("konclude: %s", " ".join(args[:3]) + " ...")
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=self._env(),
            )
        except FileNotFoundError as exc:
            raise EngineUnavailable(
                message=f"无法启动 Konclude: {exc}",
                details={"command": args[0]},
            ) from exc
        limit = timeout if timeout is not None else self.timeout_seconds
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=limit)
        except asyncio.TimeoutError as exc:
            process.kill()
            await process.wait()
            raise EngineUnavailable(
                message=f"Konclude 超时（{limit}s）",
                details={"kind": "timeout", "timeout_seconds": limit},
            ) from exc
        return process.returncode, output.decode("utf-8", errors="replace")

    async def _to_ofn(
        self, request: EngineRequest, input_path: Path, tmp_path: Path
    ) -> Tuple[Path, Dict[str, int]]:
        fmt = str((request.manifest or {}).get("format") or "ttl").lower()
        if fmt in {"ofn", "owlfunctional", "functional"}:
            return input_path, {}
        if self._prep_command:
            args = list(self._prep_command)
        else:
            if not self._prep_jar or not Path(self._prep_jar).is_file():
                raise EngineUnavailable(
                    message="Konclude 需要 OWL API 转换：请设置 REASONER_KONCLUDE_PREP_JAR",
                    details={"jar": self._prep_jar},
                )
            args = [self._prep_java_bin, "-jar", self._prep_jar]
        ofn_path = tmp_path / "input.ofn"
        stats_path = tmp_path / "stats.json"
        args = args + [
            "--to-ofn",
            f"--out={ofn_path}",
            f"--stats-out={stats_path}",
            str(input_path),
        ]
        code, output = await self._exec(args)
        if code != 0 or not ofn_path.exists():
            raise EngineUnavailable(
                message="Konclude 制品格式转换失败",
                details={"returncode": code, "output": output[-1000:]},
            )
        stats: Dict[str, int] = {}
        if stats_path.exists():
            try:
                raw = json.loads(stats_path.read_text(encoding="utf-8"))
                stats = {
                    "class_count": int(raw.get("class_count") or 0),
                    "axiom_count": int(raw.get("axiom_count") or 0),
                }
            except (ValueError, TypeError):
                stats = {}
        return ofn_path, stats

    async def _run(self, request: EngineRequest) -> Dict[str, Any]:
        manifest = request.manifest or {}
        fmt = str(manifest.get("format") or "ttl").lower()
        suffix = _FORMAT_SUFFIX.get(fmt, ".ttl")
        with tempfile.TemporaryDirectory(prefix="konclude-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / f"input{suffix}"
            input_path.write_bytes(request.artifact_bytes)
            ofn_path, stats = await self._to_ofn(request, input_path, tmp_path)

            code, output = await self._exec(
                [self._binary, "consistency", "-w", "AUTO", "-i", str(ofn_path)],
                timeout=min(self.timeout_seconds, 600),
            )
            if code != 0:
                raise EngineUnavailable(
                    message=f"Konclude consistency 退出码 {code}",
                    details={"output": output[-1500:]},
                )
            if "is inconsistent" in output:
                return {
                    "consistent": False,
                    "closure": set(),
                    "direct": [],
                    "output": output,
                }
            if "is consistent" not in output:
                raise EngineUnavailable(
                    message="Konclude 未给出明确的一致性结论",
                    details={"output": output[-1500:]},
                )

            xml_path = tmp_path / "taxonomy.xml"
            code, output = await self._exec(
                [
                    self._binary,
                    "classification",
                    "-w",
                    "AUTO",
                    "-i",
                    str(ofn_path),
                    "-o",
                    str(xml_path),
                ]
            )
            if code != 0 or not xml_path.exists():
                raise EngineUnavailable(
                    message=f"Konclude classification 失败（退出码 {code}）",
                    details={"output": output[-1500:]},
                )
            groups, edges = parse_taxonomy_xml(
                xml_path.read_text(encoding="utf-8", errors="replace")
            )
            return {
                "consistent": True,
                "direct": direct_taxonomy(groups, edges),
                "closure": closure_pairs(groups, edges),
                "class_count": stats.get("class_count", 0),
                "axiom_count": stats.get("axiom_count", 0),
                "output": output,
            }

    def _to_result(
        self, raw: Dict[str, Any], request: EngineRequest
    ) -> EngineResult:
        consistent = bool(raw.get("consistent"))
        edges = normalize_taxonomy(raw.get("direct") or [], [])
        return EngineResult(
            taxonomy_edges=edges,
            unsat_classes=[],
            property_table={},
            types=[],
            consistent=consistent,
            complete=consistent,
            truncated=False,
            counts={
                "classes": int(raw.get("class_count") or 0),
                "axioms": int(raw.get("axiom_count") or 0),
                "taxonomy_edges": len(edges),
                "unsat": 0,
            },
            constructs=[],
            unsupported=[],
            warnings=[] if consistent else ["ontology inconsistent"],
            engine=self.name,
            engine_version=self.version,
            profile=str((request.manifest or {}).get("profile") or "DL"),
            route=self.name,
            reason="konclude classification (direct edges, equivalence-normalized)",
            elapsed_ms=0,
        )


__all__ = [
    "KoncludeEngine",
    "closure_pairs",
    "direct_taxonomy",
    "parse_taxonomy_xml",
    "subsumptions_from_closure",
]
