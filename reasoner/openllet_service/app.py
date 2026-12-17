"""reasoner-openllet：Openllet 独立服务（AGPL-3.0 边界内的独立进程）。

主 reasoner 只通过 `POST /v1/reason` 走 HTTP，不链接/不 import 任何
Openllet 类。本服务把制品写到临时文件，调用同镜像内的
`openllet-runner.jar`（Openllet 2.6.5 + OWL API），再把 runner 的 JSON
映射成主 reasoner 客户端（`reasoner/engines/openllet.py`）期望的契约。

契约（设计 §6.12）：

```text
POST /v1/reason
  {artifact, artifact_encoding?, artifact_format?, builtin_whitelist_version?, timeout_s?, queries?}
  -> 200 {consistent, complete, truncated, unsat_classes[], taxonomy_edges[][],
          counts{}, engine, engine_version, elapsed_ms,
          results[]/query_results[]（有 queries 时）}
```

`queries` 与 `results` 用于 `check_subsumptions`；`query_results` 是同一数据
的别名（设计文档用词与客户端读键不一致时两边都满足）。
"""

from __future__ import annotations

import base64
import binascii
import logging
import secrets
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse

from jonex_core.common.exception_handler import register_exception_handlers
from jonex_core.common.exceptions import (InvalidApiKeyError,
                                          InvalidParameterError,
                                          MissingApiKeyError,
                                          ServiceUnavailableError)
from jonex_core.common.i18n import install_locale_middleware

from .runner_client import (OPENLLET_VERSION, ArtifactTooLarge,
                            OpenlletRunnerClient, RunnerExecutionError)

try:  # 单仓共享白名单；独立镜像构建时随源码一起 COPY（见 Dockerfile）。
    from ..guards import (
        OPENLLET_BUILTIN_WHITELIST,
        extract_builtin_iris,
        validate_builtin_atom_forms,
    )
except ImportError:  # pragma: no cover - 极简部署缺 guards.py 时 fail closed
    OPENLLET_BUILTIN_WHITELIST = frozenset()

    def extract_builtin_iris(text: str):  # type: ignore[misc]
        return ()

    def validate_builtin_atom_forms(text: str):  # type: ignore[misc]
        return None

try:  # pragma: no cover - 取决于安装的 pydantic 大版本
    from pydantic.v1 import BaseModel, BaseSettings, Field
except ImportError:  # pragma: no cover
    from pydantic import BaseModel, BaseSettings, Field

logger = logging.getLogger(__name__)

DEFAULT_MAX_ARTIFACT_BYTES = 100 * 1024 * 1024

OWL_THING = "http://www.w3.org/2002/07/owl#Thing"
OWL_NOTHING = "http://www.w3.org/2002/07/owl#Nothing"


class OpenlletServiceSettings(BaseSettings):
    service_name: str = "reasoner-openllet"
    service_port: int = 8021

    #: 内网鉴权。未配置时 /v1/* 一律 503（fail closed），/health 仍可用。
    api_key: str = Field("", env="REASONER_OPENLLET_API_KEY")
    max_artifact_bytes: int = Field(
        DEFAULT_MAX_ARTIFACT_BYTES, env="OPENLLET_MAX_ARTIFACT_BYTES"
    )
    default_timeout_seconds: float = Field(1800.0, env="OPENLLET_TIMEOUT_SECONDS")
    max_timeout_seconds: float = Field(1800.0, env="OPENLLET_MAX_TIMEOUT_SECONDS")

    #: runner jar / JVM（生产由 Dockerfile 固定）。
    runner_jar: str = Field("", env="OPENLLET_RUNNER_JAR")
    java_bin: str = Field("java", env="OPENLLET_JAVA_BIN")
    heap: str = Field("", env="OPENLLET_HEAP")

    log_level: str = Field("INFO", env="LOG_LEVEL")

    class Config:
        env_prefix = ""
        case_sensitive = False
        extra = "ignore"


class ReasonRequest(BaseModel):
    artifact: str
    artifact_encoding: str = "text"
    artifact_format: str = "ttl"
    builtin_whitelist_version: str = ""
    timeout_s: Optional[float] = None
    queries: Optional[List[List[str]]] = None


health_router = APIRouter()
v1_router = APIRouter(prefix="/v1")


# ── 鉴权 ──────────────────────────────────────────────────────


async def require_api_key(
    request: Request,
    x_api_key: str = Header(default=None),
) -> None:
    """内网 API Key；未配置 key 时 fail closed（503）。"""
    settings: OpenlletServiceSettings = request.app.state.settings
    if not settings.api_key:
        raise ServiceUnavailableError(
            message="openllet API key 未配置（REASONER_OPENLLET_API_KEY），拒绝服务"
        )
    if not x_api_key:
        raise MissingApiKeyError()
    if not secrets.compare_digest(x_api_key, settings.api_key):
        raise InvalidApiKeyError()


# ── 健康检查（免鉴权）─────────────────────────────────────────


@health_router.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "reasoner-openllet",
        "engine": "openllet",
        "engine_version": OPENLLET_VERSION,
    }


# ── 推理 ──────────────────────────────────────────────────────


@v1_router.post("/reason", dependencies=[Depends(require_api_key)])
async def reason(payload: ReasonRequest, request: Request):
    settings: OpenlletServiceSettings = request.app.state.settings
    runner: OpenlletRunnerClient = request.app.state.runner

    artifact = _decode_artifact(payload.artifact, payload.artifact_encoding)
    if len(artifact) > settings.max_artifact_bytes:
        raise ArtifactTooLarge(
            message=f"制品 {len(artifact)} 字节超过上限",
            details={
                "bytes": len(artifact),
                "max_bytes": settings.max_artifact_bytes,
            },
        )

    # OFN 等格式先用 runner 转 TTL 再做结构校验（白名单 + 写法）。
    # 转换失败时退回原格式：只做白名单（文本扫描），写法校验记为不可用。
    check_bytes, check_format = artifact, payload.artifact_format
    fmt = (payload.artifact_format or "ttl").lower()
    if fmt not in ("ttl", "turtle"):
        try:
            converted = await runner.to_turtle(
                artifact, artifact_format=fmt
            )
            check_bytes, check_format = converted.encode("utf-8"), "ttl"
        except Exception as exc:  # noqa: BLE001 - 转换失败不阻断（已知限制）
            logger.info(
                "Openllet 写法校验跳过：制品格式 %s 转换失败: %s",
                fmt,
                str(exc)[:200],
            )

    _assert_builtin_whitelist(check_bytes, check_format)

    timeout = _effective_timeout(settings, payload.timeout_s)
    raw = await runner.reason(
        artifact,
        artifact_format=payload.artifact_format,
        queries=payload.queries,
        whitelist_version=payload.builtin_whitelist_version,
        timeout_seconds=timeout,
    )
    return JSONResponse(content=_to_contract(raw, payload))


def _builtin_iris(artifact: bytes, artifact_format: Optional[str]):
    """结构化优先（rdflib），不可解析时退回保守文本扫描。

    返回 `None` 表示无法枚举（由调用方决定是否 fail closed）。
    """
    try:
        from rdflib import Graph, URIRef
    except ImportError:  # pragma: no cover
        Graph = None  # type: ignore[assignment]
    if Graph is not None:
        try:
            graph = Graph().parse(
                data=artifact, format=(artifact_format or "ttl").lower()
            )
            builtin_pred = URIRef("http://www.w3.org/2003/11/swrl#builtin")
            return [
                str(obj)
                for obj in graph.objects(None, builtin_pred)
                if isinstance(obj, URIRef)
            ]
        except Exception:  # noqa: BLE001 - OFN 等 rdflib 不支持，退回文本
            pass
    text = artifact.decode("utf-8", errors="ignore")
    return list(extract_builtin_iris(text))


def _assert_builtin_whitelist(artifact: bytes, artifact_format: Optional[str]) -> None:
    """第二道防线：Openllet 只允许执行白名单 builtin（fail closed）。

    主 reasoner 的守卫已经拦过一次；这里独立再校验一次，防止上游绕过
    （或守卫规则漏扫）时 Openllet 对未知 builtin 静默忽略、给出过近似结论。
    """
    iris = _builtin_iris(artifact, artifact_format)
    unknown = sorted(iri for iri in iris if iri not in OPENLLET_BUILTIN_WHITELIST)
    if unknown:
        raise InvalidParameterError(
            message="Openllet 拒绝白名单外 SWRL builtin",
            details={"builtin_iris": unknown},
        )

    # 第二道防线：写法校验（谓词式写法 + 函数式 builtin 的结果参数位置）。
    # 谓词式写法 OWL API 解析不了；结果写最后时 Openllet 静默不触发 ——
    # 两者都会让平台把错误结论当权威结论。
    forms = validate_builtin_atom_forms(
        artifact.decode("utf-8", errors="ignore")
    )
    if forms and forms.get("predicate_form"):
        raise InvalidParameterError(
            message="Openllet 拒绝谓词式 SWRL builtin 写法（请用 swrl:builtin + swrl:arguments）",
            details={"violations": forms["predicate_form"]},
        )
    if forms and forms.get("argument_order"):
        raise InvalidParameterError(
            message="Openllet 拒绝函数式 SWRL builtin 的错误写法",
            details={"violations": forms["argument_order"]},
        )


def _decode_artifact(artifact: str, encoding: str) -> bytes:
    normalized = (encoding or "text").lower()
    if normalized == "text":
        return artifact.encode("utf-8")
    if normalized == "base64":
        try:
            return base64.b64decode(artifact, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise InvalidParameterError(
                message=f"artifact 不是合法 base64: {exc}"
            ) from exc
    raise InvalidParameterError(message=f"不支持的 artifact_encoding: {encoding!r}")


def _effective_timeout(
    settings: OpenlletServiceSettings, requested: Optional[float]
) -> float:
    if requested is None or requested <= 0:
        return settings.default_timeout_seconds
    return min(float(requested), settings.max_timeout_seconds)


def _normalize_taxonomy(pairs: Any, unsat_classes: List[str]) -> List[List[str]]:
    """runner 的 direct-edge → 缓存用 taxonomy。

    与 `reasoner/engines/hermit.py:normalize_taxonomy` 同一口径：Openllet 对
    等价于 `owl:Nothing` 的类会给出 `Unsat ⊑ <leaf>` 伪边（ex falso），
    必须剔除，否则 unsat 类会污染类树/闭包。同时去掉自环与
    `owl:Thing`/`owl:Nothing` 参与的所有边，去重后排序。
    """
    unsat = {str(item) for item in unsat_classes}
    edges = set()
    for pair in pairs or []:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        sub, sup = str(pair[0]), str(pair[1])
        if sub in (OWL_THING, OWL_NOTHING) or sup in (OWL_THING, OWL_NOTHING):
            continue
        if sub == sup or sub in unsat or sup in unsat:
            continue
        edges.add((sub, sup))
    return [[sub, sup] for sub, sup in sorted(edges)]


def _to_contract(raw: Dict[str, Any], payload: ReasonRequest) -> Dict[str, Any]:
    pairs = raw.get("subclass_pairs")
    if pairs is None:
        pairs = raw.get("taxonomy_edges")
    unsat = [str(item) for item in raw.get("unsat_classes") or []]
    edges = _normalize_taxonomy(pairs, unsat)

    types: List[List[str]] = []
    for row in raw.get("class_assertions") or []:
        if not isinstance(row, dict) or row.get("asserted"):
            continue
        individual = row.get("individual")
        cls = row.get("class")
        if individual and cls:
            types.append([str(individual), str(cls)])

    counts: Dict[str, int] = {}
    for key, value in (raw.get("counts") or {}).items():
        try:
            counts[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    # 过滤伪边后重算，不能沿用 runner 的原始计数。
    counts["taxonomy_edges"] = len(edges)

    contract: Dict[str, Any] = {
        "consistent": bool(raw.get("consistent", True)),
        "complete": bool(raw.get("complete", True)),
        "truncated": bool(raw.get("truncated", False)),
        "unsat_classes": unsat,
        "taxonomy_edges": edges,
        "subclass_pairs": edges,
        "types": types,
        "counts": counts,
        "engine": str(raw.get("engine") or "openllet"),
        "engine_version": str(raw.get("engine_version") or OPENLLET_VERSION),
        "elapsed_ms": int(raw.get("elapsed_ms") or 0),
        "warnings": [str(item) for item in raw.get("errors") or []],
        "builtin_whitelist_version": str(
            raw.get("builtin_whitelist_version")
            or payload.builtin_whitelist_version
            or ""
        ),
    }

    if payload.queries is not None:
        results = raw.get("query_results")
        if not isinstance(results, list) or len(results) != len(payload.queries):
            raise RunnerExecutionError(
                message="Openllet 返回的蕴含结果数量与查询不一致",
                details={
                    "kind": "query_mismatch",
                    "expected": len(payload.queries),
                    "actual": len(results) if isinstance(results, list) else None,
                },
            )
        answers = [bool(item) for item in results]
        # 客户端读 `results`；设计文档写 `query_results`，两个键都给。
        contract["results"] = answers
        contract["query_results"] = answers

    return contract


# ── 应用工厂 ──────────────────────────────────────────────────


def create_app(
    *,
    settings: Optional[OpenlletServiceSettings] = None,
    runner: Optional[OpenlletRunnerClient] = None,
) -> FastAPI:
    settings = settings or OpenlletServiceSettings()

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    if runner is None:
        runner = OpenlletRunnerClient(
            jar_path=settings.runner_jar,
            java_bin=settings.java_bin,
            jvm_args=[f"-Xmx{settings.heap}"] if settings.heap else None,
            timeout_seconds=settings.max_timeout_seconds,
        )

    app = FastAPI(title="jonex-reasoner-openllet", version=OPENLLET_VERSION)
    # 立即挂上（不依赖 lifespan）：测试用 ASGITransport 不会触发 lifespan。
    app.state.settings = settings
    app.state.runner = runner
    install_locale_middleware(app)
    register_exception_handlers(app)
    app.include_router(health_router)
    app.include_router(v1_router)

    if not settings.api_key:
        logger.error("REASONER_OPENLLET_API_KEY 未配置：/v1/* 将返回 503，拒绝服务")
    if not runner.available:
        logger.warning(
            "Openllet runner jar 不可用（OPENLLET_RUNNER_JAR=%s）：推理请求将 503",
            settings.runner_jar,
        )
    return app


app = create_app()


__all__ = ["OpenlletServiceSettings", "ReasonRequest", "create_app"]
