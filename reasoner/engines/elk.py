"""ELK 引擎适配器（子进程，OWL 2 EL）。

runner 源码在 `reasoner/runners/elk-runner/`（改造自 reasoner-lab：全 IRI +
`--entailment-queries`）。ELK 只支持 OWL 2 EL，范围外公理会被忽略——因此
`complete` 仍要求 `consistent and 无 precompute_errors`，与 HermiT 同口径；
需要 DL 语义的 TBox 由守卫路由到 HermiT/Openllet。

环境变量：
- `REASONER_ELK_JAR`：runner jar（必须有）
- `REASONER_ELK_CP`：额外 classpath（ELK/OWLAPI/slf4j/gson jar，`:` 分隔）
- `REASONER_ELK_JAVA_BIN`（默认 java）
- `REASONER_ELK_HEAP` / `REASONER_ELK_TIMEOUT_SECONDS`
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
from .hermit import normalize_taxonomy

logger = logging.getLogger(__name__)

_MAIN_CLASS = "local.jonex.lab.ElkRunner"
_FORMAT_SUFFIX = {"ttl": ".ttl", "ofn": ".ofn", "rdfxml": ".rdf"}


class ElkEngine:
    name = "elk"
    version = "0.6.0"

    def __init__(
        self,
        *,
        command: Optional[Sequence[str]] = None,
        jar_path: Optional[str] = None,
        classpath: Optional[str] = None,
        java_bin: Optional[str] = None,
        jvm_args: Optional[Sequence[str]] = None,
        timeout_seconds: Optional[float] = None,
    ):
        self._command = list(command) if command else None
        self._jar_path = (
            jar_path if jar_path is not None else os.getenv("REASONER_ELK_JAR", "")
        )
        self._classpath = (
            classpath if classpath is not None else os.getenv("REASONER_ELK_CP", "")
        )
        self._java_bin = java_bin or os.getenv(
            "REASONER_ELK_JAVA_BIN", "java"
        )
        self._jvm_args = list(jvm_args or [])
        heap = os.getenv("REASONER_ELK_HEAP", "").strip()
        if heap and not any(arg.startswith("-Xmx") for arg in self._jvm_args):
            self._jvm_args.append(f"-Xmx{heap}")
        self.timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("REASONER_ELK_TIMEOUT_SECONDS", "1800")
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
        raw = await self._run(request, queries=None, stats_only=False)
        return self._to_result(raw, request).types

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
                message="ELK 蕴含查询部分失败",
                details={"errors": errors[:5]},
            )
        if len(results) != len(pairs):
            raise EngineUnavailable(
                message="ELK 返回的蕴含结果数量与查询不一致",
                details={"expected": len(pairs), "actual": len(results)},
            )
        return [bool(item) for item in results]

    # ── 内部 ────────────────────────────────────────────────

    def _command_prefix(self) -> List[str]:
        if self._command:
            return list(self._command)
        if not self._jar_path:
            raise EngineUnavailable(
                message="ELK 未配置：请设置 REASONER_ELK_JAR 或注入 command",
                details={"env": "REASONER_ELK_JAR"},
            )
        if not Path(self._jar_path).is_file():
            raise EngineUnavailable(
                message=f"ELK runner jar 不存在: {self._jar_path}",
                details={"jar": self._jar_path},
            )
        classpath = self._jar_path
        if self._classpath:
            classpath = f"{classpath}:{self._classpath}"
        return [
            self._java_bin,
            *self._jvm_args,
            "-cp",
            classpath,
            _MAIN_CLASS,
        ]

    async def _run(
        self,
        request: EngineRequest,
        *,
        queries: Optional[List[Tuple[str, str]]],
        stats_only: bool = True,
    ) -> Dict[str, Any]:
        manifest = request.manifest or {}
        fmt = str(manifest.get("format") or "ttl").lower()
        suffix = _FORMAT_SUFFIX.get(fmt, ".ttl")

        with tempfile.TemporaryDirectory(prefix="elk-") as tmp:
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
            args.append(str(input_path))

            logger.info("elk: %s", " ".join(args[:5]) + " ...")
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise EngineUnavailable(
                    message=f"无法启动 ELK 进程: {exc}",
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
                    message=f"ELK 超时（{self.timeout_seconds}s）",
                    details={
                        "kind": "timeout",
                        "timeout_seconds": self.timeout_seconds,
                    },
                ) from exc

            if process.returncode != 0:
                raise EngineUnavailable(
                    message=f"ELK 退出码 {process.returncode}",
                    details={
                        "returncode": process.returncode,
                        "stderr": stderr.decode("utf-8", errors="replace")[-2000:],
                    },
                )
            if not out_path.exists():
                raise EngineUnavailable(
                    message="ELK 未产出结果文件",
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
            profile=str((request.manifest or {}).get("profile") or "EL"),
            route=self.name,
            reason="elk classification (direct edges)",
            elapsed_ms=int(timings.get("total_ms") or 0),
        )


__all__ = ["ElkEngine"]
