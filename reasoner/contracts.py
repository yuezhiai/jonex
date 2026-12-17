"""Jonex ↔ reasoner 的公共契约（Pydantic v1）。

范围（v1，2026-10-28 定稿）：

- TBox 制品先上传 MinIO，API 只传 manifest / hash / object key；
- `validate` ≤5 MiB & ≤30 s 同步，超限转 202 异步作业；
- `compile` 一律 202 + `job_id`，按 `cache_key` 幂等；
- 契约用 semver，reasoner 只接受当前 major（1.x）。

`cache_key` 的四层标识见 ADR 0002：artifact_sha256 只做溯源，
`tbox_hash` 是逻辑身份，引擎/守卫/契约版本变化必须换 key。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

try:  # 与仓内其它 DTO 一致：优先 pydantic.v1，兜底 v1 直引
    from pydantic.v1 import BaseModel, Field, root_validator, validator
except ImportError:  # pragma: no cover - 仅兼容旧 pydantic
    from pydantic import BaseModel, Field, root_validator, validator

from .errors import PayloadTooLarge, ResourceLimitExceeded, UnsupportedContractVersion

# ── 契约版本 ────────────────────────────────────────────────────
CONTRACT_VERSION = "1.0"
SUPPORTED_MAJOR = 1

# ── 规模上限（路线图 Phase 4.5.1）────────────────────────────────
MAX_ARTIFACT_BYTES = 100 * 1024 * 1024          # 100 MiB
MAX_CLASSES = 100_000
MAX_AXIOMS = 1_000_000
COMPILE_TIMEOUT_SECONDS = 30 * 60                # 30 分钟
VALIDATE_SYNC_MAX_BYTES = 5 * 1024 * 1024        # 5 MiB
VALIDATE_SYNC_TIMEOUT_SECONDS = 30
MAX_ENTAILMENT_QUERIES = 5_000                    # 抽样差分的单次批量上限

_FORMAT_ALIASES = {
    "ttl": "ttl",
    "turtle": "ttl",
    "ofn": "ofn",
    "owl": "ofn",
    "rdfxml": "rdfxml",
    "rdf/xml": "rdfxml",
    "xml": "rdfxml",
}


# ── 版本协商 ────────────────────────────────────────────────────


def is_contract_supported(version: str) -> bool:
    """只接受 `major.minor` 形式且 major 等于当前 major。"""
    match = re.fullmatch(r"(\d+)\.(\d+)", (version or "").strip())
    if not match:
        return False
    return int(match.group(1)) == SUPPORTED_MAJOR


def ensure_contract_supported(version: str) -> None:
    if not is_contract_supported(version):
        raise UnsupportedContractVersion(
            message=f"不支持的契约版本 {version!r}；当前只接受 {SUPPORTED_MAJOR}.x",
            details={"contract_version": version, "supported_major": SUPPORTED_MAJOR},
        )


# ── 缓存键 ──────────────────────────────────────────────────────


def build_cache_key(
    *,
    tbox_hash: str,
    engine: str,
    engine_version: str,
    guard_version: str,
    profile: str,
    contract_version: str,
    abox_key: Optional[str] = None,
) -> str:
    """缓存键 = TBox 逻辑身份 + 引擎/守卫/profile/契约版本（+ 可选 ABox）。

    用可读字符串而不是纯哈希：出问题时能一眼看出为什么没命中。
    长度上限 VARCHAR(512)，由调用方保证各段已规范化。
    """
    parts = [
        f"tbox={tbox_hash}",
        f"engine={engine}@{engine_version}",
        f"guard={guard_version}",
        f"profile={profile}",
        f"contract={contract_version}",
    ]
    if abox_key:
        parts.append(f"abox={abox_key}")
    return "|".join(parts)


# ── 上限 ────────────────────────────────────────────────────────


def enforce_artifact_limits(byte_size: int) -> None:
    if byte_size > MAX_ARTIFACT_BYTES:
        raise PayloadTooLarge(
            message=f"制品 {byte_size} 字节超过上限 {MAX_ARTIFACT_BYTES} 字节",
            details={"bytes": byte_size, "max_bytes": MAX_ARTIFACT_BYTES},
        )


def enforce_manifest_limits(manifest: "TboxManifest") -> None:
    if manifest.artifact.bytes:
        enforce_artifact_limits(manifest.artifact.bytes)
    if manifest.class_count is not None and manifest.class_count > MAX_CLASSES:
        raise ResourceLimitExceeded(
            message=f"类数量 {manifest.class_count} 超过上限 {MAX_CLASSES}",
            details={"class_count": manifest.class_count, "max_classes": MAX_CLASSES},
        )
    if manifest.axiom_count is not None and manifest.axiom_count > MAX_AXIOMS:
        raise ResourceLimitExceeded(
            message=f"公理数量 {manifest.axiom_count} 超过上限 {MAX_AXIOMS}",
            details={"axiom_count": manifest.axiom_count, "max_axioms": MAX_AXIOMS},
        )


def validate_is_sync(byte_size: int) -> bool:
    return 0 <= byte_size <= VALIDATE_SYNC_MAX_BYTES


# ── DTO ─────────────────────────────────────────────────────────


class ArtifactRef(BaseModel):
    """MinIO 制品引用。大文件不内联。"""

    object_key: str = Field(min_length=1, max_length=1024)
    sha256: Optional[str] = Field(default=None, max_length=64)
    bytes: int = Field(default=0, ge=0)
    content_type: Optional[str] = Field(default=None, max_length=128)


class TboxManifest(BaseModel):
    contract_version: str = CONTRACT_VERSION
    tbox_hash: str = Field(min_length=8, max_length=128)
    logical_hash: Optional[str] = Field(default=None, max_length=128)
    artifact: ArtifactRef
    format: str = "ttl"
    profile: Optional[str] = None
    class_count: Optional[int] = Field(default=None, ge=0)
    axiom_count: Optional[int] = Field(default=None, ge=0)
    #: 只允许「已解析」的 imports；未解析 imports 一律拒绝，禁止联网抓取。
    imports: List[str] = Field(default_factory=list)
    source: Optional[str] = Field(default=None, max_length=64)

    @validator("format", pre=True)
    def _normalize_format(cls, value: Any) -> str:
        normalized = _FORMAT_ALIASES.get(str(value or "ttl").strip().lower())
        if normalized is None:
            raise ValueError(f"不支持的 TBox 格式: {value!r}")
        return normalized

    def ensure_supported(self) -> None:
        ensure_contract_supported(self.contract_version)


class ValidateRequest(BaseModel):
    """同步/异步校验入参：`manifest` 与 `content` 二选一。"""

    manifest: Optional[TboxManifest] = None
    content: Optional[str] = None
    filename: Optional[str] = Field(default=None, max_length=512)
    force: bool = False

    @root_validator(pre=False)
    def _exactly_one_source(cls, values):  # noqa: N805 - pydantic v1 约定
        has_manifest = values.get("manifest") is not None
        has_content = values.get("content") is not None
        if has_manifest == has_content:
            raise ValueError("必须且只能提供 manifest 或 content 之一")
        return values

    def source_kind(self) -> str:
        return "manifest" if self.manifest is not None else "inline"


class CompileRequest(BaseModel):
    manifest: TboxManifest
    engine: Optional[str] = None
    profile: Optional[str] = None
    priority: int = Field(default=100, ge=0, le=1000)
    force: bool = False


class EntailmentQuery(BaseModel):
    sub: str = Field(min_length=1, max_length=2048)
    sup: str = Field(min_length=1, max_length=2048)


class EntailmentRequest(BaseModel):
    """激活门禁的抽样差分：对一批类对向权威引擎求证。"""

    manifest: Optional[TboxManifest] = None
    content: Optional[str] = None
    engine: Optional[str] = None
    queries: List[EntailmentQuery] = Field(
        min_items=1, max_items=MAX_ENTAILMENT_QUERIES
    )

    @root_validator(pre=False)
    def _exactly_one_source(cls, values):  # noqa: N805
        has_manifest = values.get("manifest") is not None
        has_content = values.get("content") is not None
        if has_manifest == has_content:
            raise ValueError("必须且只能提供 manifest 或 content 之一")
        return values

    def source_kind(self) -> str:
        return "manifest" if self.manifest is not None else "inline"


class EntailmentAnswer(BaseModel):
    sub: str
    sup: str
    entails: bool


class EntailmentResponse(BaseModel):
    engine: str
    engine_version: str
    results: List[EntailmentAnswer] = Field(default_factory=list)


class UnsupportedConstruct(BaseModel):
    #: 构造名（如 `owl:hasKey`）。字段不叫 `construct`：pydantic v1 里
    #: `BaseModel.construct` 是保留方法，同名会直接 NameError。
    name: str
    severity: str = "info"      # info | medium | critical
    reason: Optional[str] = None


class ValidateResponse(BaseModel):
    tbox_hash: str
    artifact_sha256: str
    engine: str
    engine_version: str
    profile: str = "DL"
    route: str = "fake"
    reason: Optional[str] = None
    consistent: bool
    complete: bool
    truncated: bool
    counts: Dict[str, int] = Field(default_factory=dict)
    unsat_classes: List[str] = Field(default_factory=list)
    constructs: List[str] = Field(default_factory=list)
    unsupported: List[UnsupportedConstruct] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    elapsed_ms: int = 0
    cache_hit: bool = False
    job_id: Optional[str] = None
    #: 能力守卫决策（2026-10-29 边界 PoC）：与引擎实际执行结果分开记录。
    guard_route: Optional[str] = None
    guard_version: Optional[str] = None


class RealizeIndividual(BaseModel):
    iri: str = Field(..., min_length=1, max_length=512)
    class_iri: str = Field(..., min_length=1, max_length=512)


class AboxDatasource(BaseModel):
    """ABox 数据源身份（M7c2）：reasoner 只记录/校验版本，不连库。

    - `document`：审查文档事实，`snapshot` = 文档内容哈希；
    - `neo4j`：`graph_version`（物化 inferred view 按 `(graph_version, tbox_hash)` 失效）；
    - `rdbms`：`snapshot` = LSN/SCN/GTID（Mode B 不缓存）；
    - `prebuilt`：`dataset_version` = ETL run id（Mode C 预物化类型）；
    - `r2rml`：`mapping_version`（映射版本变化使派生缓存失效）。
    """

    kind: str = Field(default="document", max_length=32)
    snapshot: Optional[str] = Field(default=None, max_length=128)
    graph_version: Optional[str] = Field(default=None, max_length=128)
    dataset_version: Optional[str] = Field(default=None, max_length=128)
    mapping_version: Optional[str] = Field(default=None, max_length=128)


class RealizeRequest(BaseModel):
    """个体级 realization：TBox + 一组 (individual, class) 断言。

    ABox 交付模式（路线图 M7c）：
    - `A`：全量 realization，结果按 `(tbox_hash, abox_key)` 缓存；
    - `B`：不建 ABox 缓存（RDBMS/R2RML 走查询改写），只回结果并标记 `cacheable=false`；
    - `C`：预建模/ETL 已物化派生类型，**不调用引擎**，直接返回 `pre_inferred_types`。
    """

    manifest: Optional[TboxManifest] = None
    content: Optional[str] = None
    engine: Optional[str] = None
    individuals: List[RealizeIndividual] = Field(
        min_items=1, max_items=500
    )
    mode: str = Field(default="A", max_length=1)
    #: Mode A 缓存键：调用方给稳定 ABox 身份；缺省按个体断言规范化哈希。
    abox_key: Optional[str] = Field(default=None, max_length=128)
    #: Mode C：ETL 物化好的 (individual, class)；Mode A 也会并入结果。
    pre_inferred_types: List[RealizeIndividual] = Field(default_factory=list)
    #: Mode B/C 的数据源版本（DB snapshot / ETL run id / graph_version），仅回显。
    dataset_version: Optional[str] = Field(default=None, max_length=128)
    graph_version: Optional[str] = Field(default=None, max_length=128)
    #: M7c2 数据源身份：kind + 版本，进入 Mode A 缓存键；B/C 校验必填版本。
    datasource: Optional[AboxDatasource] = None

    @root_validator(pre=False)
    def _exactly_one_source(cls, values):  # noqa: N805
        has_manifest = values.get("manifest") is not None
        has_content = values.get("content") is not None
        if has_manifest == has_content:
            raise ValueError("必须且只能提供 manifest 或 content 之一")
        return values


class ConvertRequest(BaseModel):
    """制品格式转换（OFN/RDFXML → Turtle），供 SHACL 前置。"""

    manifest: Optional[TboxManifest] = None
    content: Optional[str] = None
    engine: Optional[str] = None
    #: inline 内容没有 manifest 时显式声明源格式（ttl/ofn/rdfxml）。
    format: Optional[str] = Field(default=None, max_length=16)

    @root_validator(pre=False)
    def _exactly_one_source(cls, values):  # noqa: N805
        has_manifest = values.get("manifest") is not None
        has_content = values.get("content") is not None
        if has_manifest == has_content:
            raise ValueError("必须且只能提供 manifest 或 content 之一")
        return values


class ExplainRequest(BaseModel):
    """TBox 蕴含解释：`manifest` 与 `content` 二选一。"""

    manifest: Optional[TboxManifest] = None
    content: Optional[str] = None
    engine: Optional[str] = None
    sub: str = Field(..., min_length=1, max_length=512)
    sup: str = Field(..., min_length=1, max_length=512)

    @root_validator(pre=False)
    def _exactly_one_source(cls, values):  # noqa: N805
        has_manifest = values.get("manifest") is not None
        has_content = values.get("content") is not None
        if has_manifest == has_content:
            raise ValueError("必须且只能提供 manifest 或 content 之一")
        return values


class JobAccepted(BaseModel):
    job_id: str
    kind: str
    status: str
    cache_key: Optional[str] = None
    deduplicated: bool = False
    engine: Optional[str] = None
    guard_route: Optional[str] = None
    guard_version: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)


class JobView(BaseModel):
    id: str
    kind: str
    status: str
    priority: int = 100
    cache_key: Optional[str] = None
    tbox_hash: Optional[str] = None
    engine: str = "fake"
    engine_version: Optional[str] = None
    attempts: int = 0
    max_attempts: int = 2
    created_at: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    elapsed_ms: Optional[int] = None
    result: Optional[Dict[str, Any]] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None


__all__ = [
    "ArtifactRef",
    "COMPILE_TIMEOUT_SECONDS",
    "CONTRACT_VERSION",
    "CompileRequest",
    "EntailmentAnswer",
    "EntailmentQuery",
    "EntailmentRequest",
    "EntailmentResponse",
    "JobAccepted",
    "JobView",
    "MAX_ARTIFACT_BYTES",
    "MAX_AXIOMS",
    "MAX_CLASSES",
    "MAX_ENTAILMENT_QUERIES",
    "SUPPORTED_MAJOR",
    "TboxManifest",
    "UnsupportedConstruct",
    "VALIDATE_SYNC_MAX_BYTES",
    "VALIDATE_SYNC_TIMEOUT_SECONDS",
    "ValidateRequest",
    "ValidateResponse",
    "build_cache_key",
    "enforce_artifact_limits",
    "enforce_manifest_limits",
    "ensure_contract_supported",
    "is_contract_supported",
    "validate_is_sync",
]
