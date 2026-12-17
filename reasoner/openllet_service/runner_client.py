"""Openllet runner 子进程客户端。

服务只负责「把 TTL 写到临时文件 → 调 `java -jar openllet-runner.jar` →
读回 JSON」。Openllet 类库只存在于 runner 的 JVM 里，本模块（以及整个
Python 服务）不链接、不 import 任何 Openllet 类 —— AGPL 边界见
`reasoner/runners/openllet-runner/LICENSE`。

runner 契约（CLI + JSON）见 `reasoner/runners/openllet-runner/README.md`。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from jonex_core.common.exceptions import JonexException

logger = logging.getLogger(__name__)

OPENLLET_VERSION = "2.6.5"

#: runner 输出格式 → 临时文件扩展名（OWL API 按扩展名推断格式）。
_FORMAT_SUFFIX = {
    "ttl": ".ttl",
    "turtle": ".ttl",
    "ofn": ".ofn",
    "functional": ".ofn",
    "rdfxml": ".rdf",
    "rdf": ".rdf",
    "owl": ".owl",
}


class RunnerUnavailable(JonexException):
    """runner 未配置 / 可执行文件不存在。"""

    code = 5001
    status_code = 503
    default_message = "Openllet runner 未配置或不可用"


class RunnerExecutionError(JonexException):
    """runner 非零退出 / 未产出结果 / 结果不合法。"""

    code = 5003
    status_code = 502
    default_message = "Openllet runner 执行失败"


class RunnerTimeout(JonexException):
    """runner 超过请求给定的时间预算。"""

    code = 5004
    status_code = 504
    default_message = "Openllet runner 执行超时"


class ArtifactTooLarge(JonexException):
    """制品超过服务端硬上限。"""

    code = 1001
    status_code = 413
    default_message = "TBox 制品超过大小上限"


class OpenlletRunnerClient:
    """调用 AGPL runner jar 的异步客户端。"""

    def __init__(
        self,
        *,
        command: Optional[Sequence[str]] = None,
        jar_path: Optional[str] = None,
        java_bin: Optional[str] = None,
        jvm_args: Optional[Sequence[str]] = None,
        timeout_seconds: Optional[float] = None,
    ):
        #: 测试/本地调试直接注入完整命令（如 `[python, fake_runner.py]`）。
        self._command = list(command) if command else None
        self._jar_path = (
            jar_path if jar_path is not None else os.getenv("OPENLLET_RUNNER_JAR", "")
        )
        self._java_bin = java_bin or os.getenv("OPENLLET_JAVA_BIN", "java")
        self._jvm_args = list(jvm_args or [])
        heap = os.getenv("OPENLLET_HEAP", "").strip()
        if heap and not any(arg.startswith("-Xmx") for arg in self._jvm_args):
            self._jvm_args.append(f"-Xmx{heap}")
        self.timeout_seconds = float(
            timeout_seconds
            if timeout_seconds is not None
            else os.getenv("OPENLLET_TIMEOUT_SECONDS", "1800")
        )

    @property
    def available(self) -> bool:
        if self._command:
            return True
        return bool(self._jar_path) and Path(self._jar_path).is_file()

    # ── 公共入口 ────────────────────────────────────────────

    async def reason(
        self,
        artifact: bytes,
        *,
        artifact_format: str = "ttl",
        queries: Optional[Sequence[Sequence[str]]] = None,
        whitelist_version: str = "",
        timeout_seconds: Optional[float] = None,
    ) -> Dict[str, Any]:
        """跑一次分类（可选附带蕴含查询），返回 runner 的原始 JSON。"""
        suffix = _FORMAT_SUFFIX.get((artifact_format or "ttl").lower(), ".ttl")
        # 请求只能收紧、不能放大服务端配置的硬上限。
        effective_timeout = self.timeout_seconds
        if timeout_seconds is not None:
            effective_timeout = min(float(timeout_seconds), self.timeout_seconds)

        with tempfile.TemporaryDirectory(prefix="openllet-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / f"input{suffix}"
            input_path.write_bytes(artifact)
            out_path = tmp_path / "out.json"

            args = self._command_prefix() + [
                f"--out={out_path}",
                f"--format={artifact_format or 'ttl'}",
            ]
            if whitelist_version:
                args.append(f"--whitelist-version={whitelist_version}")
            if queries:
                query_path = tmp_path / "queries.json"
                query_path.write_text(
                    json.dumps([[str(sub), str(sup)] for sub, sup in queries]),
                    encoding="utf-8",
                )
                args.append(f"--queries={query_path}")
            args.append(str(input_path))

            logger.info("openllet runner: %s ...", " ".join(args[:5]))
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise RunnerUnavailable(
                    message=f"无法启动 Openllet runner: {exc}",
                    details={"command": args[0]},
                ) from exc

            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=effective_timeout
                )
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.wait()
                raise RunnerTimeout(
                    message=f"Openllet runner 超时（{effective_timeout}s）",
                    details={"kind": "timeout", "timeout_seconds": effective_timeout},
                ) from exc

            stderr_tail = stderr.decode("utf-8", errors="replace")[-2000:]
            if process.returncode != 0:
                raise RunnerExecutionError(
                    message=f"Openllet runner 退出码 {process.returncode}",
                    details={
                        "kind": "runner_exit",
                        "returncode": process.returncode,
                        "stderr_tail": stderr_tail,
                    },
                )
            if not out_path.exists():
                raise RunnerExecutionError(
                    message="Openllet runner 未产出结果文件",
                    details={"kind": "no_output", "stderr_tail": stderr_tail},
                )
            try:
                raw = json.loads(out_path.read_text(encoding="utf-8"))
            except ValueError as exc:
                raise RunnerExecutionError(
                    message="Openllet runner 产出的不是合法 JSON",
                    details={
                        "kind": "invalid_json",
                        "stderr_tail": stderr_tail,
                    },
                ) from exc
            if not isinstance(raw, dict):
                raise RunnerExecutionError(
                    message="Openllet runner 产出的 JSON 不是对象",
                    details={"kind": "invalid_json", "type": type(raw).__name__},
                )
            return raw

    async def to_turtle(
        self,
        artifact: bytes,
        *,
        artifact_format: str = "ofn",
        timeout_seconds: Optional[float] = None,
    ) -> str:
        """把任意 OWL 格式转成 Turtle 文本（用于 OFN 的写法校验）。"""
        suffix = _FORMAT_SUFFIX.get((artifact_format or "ofn").lower(), ".ofn")
        effective_timeout = min(
            float(timeout_seconds) if timeout_seconds is not None
            else self.timeout_seconds,
            self.timeout_seconds,
        )
        with tempfile.TemporaryDirectory(prefix="openllet-conv-") as tmp:
            tmp_path = Path(tmp)
            input_path = tmp_path / f"input{suffix}"
            input_path.write_bytes(artifact)
            out_path = tmp_path / "out.ttl"
            args = self._command_prefix() + [
                "--to-turtle",
                f"--out={out_path}",
                f"--format={artifact_format or 'ofn'}",
                str(input_path),
            ]
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except FileNotFoundError as exc:
                raise RunnerUnavailable(
                    message=f"无法启动 Openllet runner: {exc}",
                    details={"command": args[0]},
                ) from exc
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), timeout=effective_timeout
                )
            except asyncio.TimeoutError as exc:
                process.kill()
                await process.wait()
                raise RunnerTimeout(
                    message=f"Openllet 转换超时（{effective_timeout}s）",
                    details={"kind": "timeout"},
                ) from exc
            if process.returncode != 0 or not out_path.exists():
                raise RunnerExecutionError(
                    message=f"Openllet 格式转换失败（退出码 {process.returncode}）",
                    details={
                        "kind": "runner_exit",
                        "returncode": process.returncode,
                        "stderr_tail": stderr.decode(
                            "utf-8", errors="replace"
                        )[-1000:],
                    },
                )
            return out_path.read_text(encoding="utf-8")

    # ── 内部 ────────────────────────────────────────────────

    def _command_prefix(self) -> List[str]:
        if self._command:
            return list(self._command)
        if not self._jar_path:
            raise RunnerUnavailable(
                message="Openllet runner 未配置：请设置 OPENLLET_RUNNER_JAR",
                details={"env": "OPENLLET_RUNNER_JAR"},
            )
        if not Path(self._jar_path).is_file():
            raise RunnerUnavailable(
                message=f"Openllet runner jar 不存在: {self._jar_path}",
                details={"jar": self._jar_path},
            )
        return [self._java_bin, *self._jvm_args, "-jar", self._jar_path]


__all__ = [
    "ArtifactTooLarge",
    "OPENLLET_VERSION",
    "OpenlletRunnerClient",
    "RunnerExecutionError",
    "RunnerTimeout",
    "RunnerUnavailable",
]
