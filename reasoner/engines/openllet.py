"""Openllet 引擎适配器（远程 HTTP）。

Openllet 是独立的 AGPL-3.0 服务（`reasoner-openllet`），主 reasoner **只走
网络契约**，不链接/不 import Openllet 类。本模块负责：

- 把制品编码成 text（默认）或 base64（非 UTF-8）后 POST `{base_url}/v1/reason`；
- 把响应归一化成 `EngineResult`（与 HermiT 输出同形，refresh 可复用）；
- 非 2xx / 超时 / 传输错误一律抛 `EngineUnavailable`（由 worker 重试）。

契约见 `docs/superpowers/specs/2026-10-30-tbox-reasoner-abox-design.md` §6.12。
"""
from __future__ import annotations

import base64
import logging
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from ..errors import EngineUnavailable
from ..guards import OPENLLET_BUILTIN_WHITELIST_VERSION
from .base import EngineRequest, EngineResult

logger = logging.getLogger(__name__)

_REASON_PATH = "/v1/reason"


class OpenlletEngine:
    name = "openllet"
    version = "2.6.5"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        timeout_seconds: Optional[float] = 1800,
        client: Optional[httpx.AsyncClient] = None,
    ):
        self._base_url = (base_url or "").rstrip("/")
        self._api_key = api_key or ""
        self.timeout_seconds = float(1800 if timeout_seconds is None else timeout_seconds)
        self._client = client

    @property
    def available(self) -> bool:
        return bool(self._base_url)

    # ── ReasonerEngine ─────────────────────────────────────

    async def validate(self, request: EngineRequest) -> EngineResult:
        return self._to_result(await self._post(request), request)

    async def compile(self, request: EngineRequest) -> EngineResult:
        return self._to_result(await self._post(request), request)

    async def realize(self, request):
        """Openllet 服务在 /v1/reason 里返回推断类断言，直接复用 validate。"""
        result = await self.validate(request)
        return result.types

    async def check_subsumptions(
        self, request: EngineRequest, pairs: Sequence[Tuple[str, str]]
    ) -> List[bool]:
        if not pairs:
            return []
        raw = await self._post(
            request, extra={"queries": [[sub, sup] for sub, sup in pairs]}
        )
        results = raw.get("results")
        if not isinstance(results, list) or len(results) != len(pairs):
            raise EngineUnavailable(
                message="Openllet 返回的蕴含结果数量与查询不一致",
                details={"expected": len(pairs), "actual": len(results or [])},
            )
        return [bool(item) for item in results]

    # ── 内部 ────────────────────────────────────────────────

    def _payload(
        self, request: EngineRequest, extra: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        manifest = request.manifest or {}
        try:
            artifact = request.artifact_bytes.decode("utf-8")
            encoding = "text"
        except UnicodeDecodeError:
            artifact = base64.b64encode(request.artifact_bytes).decode("ascii")
            encoding = "base64"
        payload: Dict[str, Any] = {
            "artifact": artifact,
            "artifact_encoding": encoding,
            "artifact_format": str(manifest.get("format") or "ttl").lower(),
            "builtin_whitelist_version": OPENLLET_BUILTIN_WHITELIST_VERSION,
            "timeout_s": self.timeout_seconds,
        }
        if extra:
            payload.update(extra)
        return payload

    async def _post(
        self, request: EngineRequest, extra: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        if not self._base_url:
            raise EngineUnavailable(
                message="Openllet 未配置：请设置 REASONER_OPENLLET_URL",
                details={"env": "REASONER_OPENLLET_URL"},
            )
        payload = self._payload(request, extra)
        headers = {"X-API-Key": self._api_key} if self._api_key else {}
        url = f"{self._base_url}{_REASON_PATH}"

        if self._client is not None:
            return await self._send(self._client, url, payload, headers)
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            return await self._send(client, url, payload, headers)

    async def _send(
        self,
        client: httpx.AsyncClient,
        url: str,
        payload: Dict[str, Any],
        headers: Dict[str, str],
    ) -> Dict[str, Any]:
        try:
            response = await client.post(url, json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise EngineUnavailable(
                message=f"Openllet 超时（{self.timeout_seconds}s）",
                details={
                    "kind": "timeout",
                    "timeout_seconds": self.timeout_seconds,
                },
            ) from exc
        except httpx.HTTPError as exc:
            raise EngineUnavailable(
                message=f"Openllet 请求失败: {exc}",
                details={"kind": "transport", "error": str(exc)},
            ) from exc

        if response.status_code >= 400:
            raise EngineUnavailable(
                message=f"Openllet 返回 HTTP {response.status_code}",
                details={
                    "status": response.status_code,
                    "body": response.text[-2000:],
                },
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise EngineUnavailable(
                message="Openllet 返回的不是合法 JSON",
                details={"body": response.text[-2000:]},
            ) from exc
        if not isinstance(data, dict):
            raise EngineUnavailable(
                message="Openllet 返回的 JSON 不是对象",
                details={"type": type(data).__name__},
            )
        return data

    def _to_result(
        self, raw: Dict[str, Any], request: EngineRequest
    ) -> EngineResult:
        edges: List[Tuple[str, str]] = [
            (str(pair[0]), str(pair[1]))
            for pair in raw.get("taxonomy_edges") or []
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        unsat = [str(item) for item in raw.get("unsat_classes") or []]
        types: List[Tuple[str, str]] = [
            (str(pair[0]), str(pair[1]))
            for pair in raw.get("types") or []
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        ]
        counts = {
            str(key): int(value)
            for key, value in (raw.get("counts") or {}).items()
        }
        manifest = request.manifest or {}
        return EngineResult(
            taxonomy_edges=edges,
            unsat_classes=unsat,
            property_table={},
            types=types,
            consistent=bool(raw.get("consistent", True)),
            complete=bool(raw.get("complete", True)),
            truncated=bool(raw.get("truncated", False)),
            counts=counts,
            constructs=[],
            unsupported=[],
            warnings=[str(item) for item in raw.get("warnings") or []],
            engine=str(raw.get("engine") or self.name),
            engine_version=str(raw.get("engine_version") or self.version),
            profile=str(manifest.get("profile") or "DL"),
            route=self.name,
            reason="openllet classification (builtin whitelist route)",
            elapsed_ms=int(raw.get("elapsed_ms") or 0),
        )


__all__ = ["OpenlletEngine"]
