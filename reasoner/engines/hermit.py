"""HermiT 引擎适配器（子进程）。

runner 源码在 `reasoner/runners/hermit-runner/`（从 reasoner-lab 引入，
改为输出全 IRI + direct-edge + 批量蕴含查询）。本模块只负责：

- 把制品写成临时文件（按 manifest.format 选扩展名）；
- 调 `java -jar hermit-runner.jar ...`，解析 JSON；
- 归一化 direct-edge taxonomy（过滤 `owl:Nothing`/unsat 产生的伪边）；
- 把 runner 的字段映射成 `EngineResult`。

runner 契约（JSON）见 `reasoner/runners/hermit-runner/README.md`。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..errors import EngineUnavailable
from .base import EngineRequest, EngineResult

logger = logging.getLogger(__name__)

OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"

_FORMAT_SUFFIX = {"ttl": ".ttl", "ofn": ".ofn", "rdfxml": ".rdf"}


def normalize_taxonomy(
    pairs: Sequence[Sequence[str]], unsat_classes: Sequence[str]
) -> List[Tuple[str, str]]:
    """runner 的 direct-edge → 缓存用 taxonomy。

    真机实测（2026-10-29）会额外出现三类伪边，必须剔除：

    - `owl:Nothing ⊑ A`（bottom 是全体祖先）；
    - `Unsat ⊑ A`（不可满足类 ex falso 蕴含一切；它已在 unsat 列表）；
    - 自环与 `⊑ owl:Thing` 平凡边。
    """
    unsat = {str(item) for item in unsat_classes}
    edges = set()
    for pair in pairs:
        sub, sup = str(pair[0]), str(pair[1])
        if sub in (OWL_THING, OWL_NOTHING) or sup in (OWL_THING, OWL_NOTHING):
            continue
        if sub == sup or sub in unsat or sup in unsat:
            continue
        edges.add((sub, sup))
    return sorted(edges)


class HermitEngine:
    name = "hermit"
    version = "1.4.5.519"

    def __init__(
        self,
        *,
        command: Optional[Sequence[str]] = None,
        jar_path: Optional[str] = None,
        java_bin: Optional[str] = None,
        jvm_args: Optional[Sequence[str]] = None,
        timeout_seconds: Optional[float] = None,
    ):
        self._command = list(command) if command else None
        self._jar_path = (
            jar_path if jar_path is not None else os.getenv("REASONER_HERMIT_JAR", "")
        )
        self._java_bin = java_bin or os.getenv(
            "REASONER_HERMIT_JAVA_BIN", "java"
        )
        self._jvm_args = list(jvm_args or [])
        heap = os.getenv("REASONER_HERMIT_HEAP", "").strip()
        if heap and not any(arg.startswith("-Xmx") for arg in self._jvm_args):
            self._jvm_args.append(f"-Xmx{heap}")
        self.timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("REASONER_HERMIT_TIMEOUT_SECONDS", "1800")
        )

    @property
    def available(self) -> bool:
        if self._command:
            return True
        return bool(self._jar_path) and Path(self._jar_path).is_file()

    # ── ReasonerEngine ─────────────────────────────────────

    async def validate(self, request: EngineRequest) -> EngineResult:
        raw = await self._run(request, queries=None)
        return self._to_result(raw, request)

    async def compile(self, request: EngineRequest) -> EngineResult:
        raw = await self._run(request, queries=None)
        return self._to_result(raw, request)

    async def realize(self, request: EngineRequest):
        """个体级 realization：返回引擎推断出的 (individual, class) 列表。

        与 validate 的区别：必须枚举 per-individual 断言（不能 --stats-only）。
        """
        raw = await self._run(request, queries=None, stats_only=False)
        return self._to_result(raw, request).types

    async def to_turtle(self, request: EngineRequest) -> bytes:
        """把 OFN/RDFXML 制品交给 OWL API 解析并导出 Turtle（SHACL 前置）。"""
        manifest = request.manifest or {}
        fmt = str(manifest.get("format") or "ttl").lower()
        suffix = _FORMAT_SUFFIX.get(fmt, ".ttl")
        with tempfile.TemporaryDirectory(prefix="hermit-convert-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / f"input{suffix}"
            input_path.write_bytes(request.artifact_bytes)
            out_path = tmp_path / "out.ttl"
            args = self._command_prefix() + [
                "--to-turtle",
                f"--out={out_path}",
                str(input_path),
            ]
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise EngineUnavailable(
                    message=f"无法启动 HermiT runner: {exc}"
                ) from exc
            _stdout, stderr = await process.communicate()
            if process.returncode != 0:
                raise EngineUnavailable(
                    message="HermiT 制品格式转换失败",
                    details={
                        "stderr": stderr.decode("utf-8", errors="replace")[-1000:]
                    },
                )
            return out_path.read_bytes()

    async def explain_subsumption(
        self, request: EngineRequest, sub: str, sup: str
    ) -> Dict[str, Any]:
        """黑盒解释 `sub ⊑ sup`：删除法最小公理集（runner 内完成）。"""
        raw = await self._run(
            request,
            queries=None,
            extra_args=[
                f"--explain-sub={sub}",
                f"--explain-sup={sup}",
            ],
        )
        justification = raw.get("justification") or {}
        axioms = [str(item) for item in justification.get("axioms") or []]
        return {
            "entails": bool(
                justification.get("entails", raw.get("consistent", False))
            ),
            "method": str(
                justification.get("method")
                or "DefaultExplanationGenerator (black-box)"
            ),
            "target": str(justification.get("target") or f"{sub} ⊑ {sup}"),
            "axioms": axioms,
        }

    async def check_subsumptions(
        self, request: EngineRequest, pairs: Sequence[Tuple[str, str]]
    ) -> List[bool]:
        if not pairs:
            return []
        raw = await self._run(request, queries=list(pairs))
        results = raw.get("entailment_results") or []
        errors = raw.get("entailment_errors") or []
        if errors:
            raise EngineUnavailable(
                message="HermiT 蕴含查询部分失败",
                details={"errors": errors[:5]},
            )
        if len(results) != len(pairs):
            raise EngineUnavailable(
                message="HermiT 返回的蕴含结果数量与查询不一致",
                details={"expected": len(pairs), "actual": len(results)},
            )
        return [bool(item) for item in results]

    # ── 内部 ────────────────────────────────────────────────

    def _command_prefix(self) -> List[str]:
        if self._command:
            return list(self._command)
        if not self._jar_path:
            raise EngineUnavailable(
                message="HermiT 未配置：请设置 REASONER_HERMIT_JAR 或注入 command",
                details={"env": "REASONER_HERMIT_JAR"},
            )
        if not Path(self._jar_path).is_file():
            raise EngineUnavailable(
                message=f"HermiT runner jar 不存在: {self._jar_path}",
                details={"jar": self._jar_path},
            )
        return [self._java_bin, *self._jvm_args, "-jar", self._jar_path]

    async def _run(
        self,
        request: EngineRequest,
        *,
        queries: Optional[List[Tuple[str, str]]],
        extra_args: Optional[List[str]] = None,
        stats_only: bool = True,
    ) -> Dict[str, Any]:
        manifest = request.manifest or {}
        fmt = str(manifest.get("format") or "ttl").lower()
        suffix = _FORMAT_SUFFIX.get(fmt, ".ttl")

        with tempfile.TemporaryDirectory(prefix="hermit-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / f"input{suffix}"
            input_path.write_bytes(request.artifact_bytes)
            out_path = tmp_path / "out.json"

            args = self._command_prefix() + [f"--out={out_path}"]
            if queries is None:
                args.append("--no-pairs-truncate")
                if stats_only:
                    args.append("--stats-only")
            else:
                query_path = tmp_path / "queries.json"
                query_path.write_text(
                    json.dumps([[sub, sup] for sub, sup in queries]),
                    encoding="utf-8",
                )
                args.append(f"--entailment-queries={query_path}")
            if extra_args:
                args.extend(extra_args)
            args.append(str(input_path))

            logger.info("hermit: %s", " ".join(args[:4]) + " ...")
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise EngineUnavailable(
                    message=f"无法启动 HermiT 进程: {exc}",
                    details={"command": args[0]},
                ) from exc

            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=self.timeout_seconds
                )
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.wait()
                raise EngineUnavailable(
                    message=f"HermiT 超时（{self.timeout_seconds}s）",
                    details={
                        "kind": "timeout",
                        "timeout_seconds": self.timeout_seconds,
                    },
                ) from exc

            if process.returncode != 0:
                raise EngineUnavailable(
                    message=f"HermiT 退出码 {process.returncode}",
                    details={
                        "returncode": process.returncode,
                        "stderr": stderr.decode("utf-8", errors="replace")[-2000:],
                    },
                )
            if not out_path.exists():
                raise EngineUnavailable(
                    message="HermiT 未产出结果文件",
                    details={
                        "stderr": stderr.decode("utf-8", errors="replace")[-2000:]
                    },
                )
            return json.loads(out_path.read_text(encoding="utf-8"))

    def _to_result(
        self, raw: Dict[str, Any], request: EngineRequest
    ) -> EngineResult:
        unsat = [str(item) for item in raw.get("unsatisfiable_classes") or []]
        edges = normalize_taxonomy(
            raw.get("inferred_subclass_pairs") or [], unsat
        )
        errors = [str(item) for item in raw.get("precompute_errors") or []]
        consistent = bool(raw.get("consistent"))
        truncated = bool(raw.get("subclass_pairs_truncated"))
        rule_count = int(raw.get("rule_count") or 0)
        empty_rule_count = int(raw.get("empty_rule_count") or 0)
        # TTL 里 SWRL 结构写错时 OWL API 会生成空规则
        # （DLSafeRule(Body()Head())）：规则数 > 0 且空规则数 > 0 才是真的丢了内容。
        artifact = (request.artifact_bytes or b"").lower()
        has_rule_text = any(
            marker in artifact
            for marker in (b"swrl:imp", b"swrl#imp", b"dlsaferule", b"builtinatom")
        )
        if has_rule_text and rule_count == 0:
            errors.append(
                "SWRL 规则未被解析（rule_count=0）：检查 TTL 的 SWRL 结构是否被 OWL API 识别"
            )
        elif empty_rule_count:
            errors.append(
                f"SWRL 规则体/头为空（{empty_rule_count} 条）：TTL 的 SWRL 结构未被 OWL API 识别"
            )
        complete = consistent and not errors and not truncated

        types: List[Tuple[str, str]] = []
        for row in raw.get("inferred_class_assertions") or []:
            if row.get("asserted"):
                continue
            individual = str(row.get("individual") or "")
            cls = str(row.get("class") or "")
            if individual and cls:
                types.append((individual, cls))

        timings = raw.get("timings_ms") or {}
        return EngineResult(
            taxonomy_edges=edges,
            unsat_classes=unsat,
            property_table={},
            types=types,
            consistent=consistent,
            complete=complete,
            truncated=truncated,
            counts={
                "classes": int(raw.get("class_count") or 0),
                "axioms": int(raw.get("axiom_count") or 0),
                "taxonomy_edges": len(edges),
                "unsat": len(unsat),
            },
            constructs=[],
            unsupported=[],
            warnings=errors,
            engine=str(raw.get("engine") or self.name),
            engine_version=str(raw.get("engine_version") or self.version),
            profile=str((request.manifest or {}).get("profile") or "DL"),
            route=self.name,
            reason="hermit classification (direct edges)",
            elapsed_ms=int(timings.get("total_ms") or 0),
        )


__all__ = ["HermitEngine", "normalize_taxonomy", "OWL_NOTHING", "OWL_THING"]
