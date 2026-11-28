"""embedding 客户端（spec §4.4）—— 乙阶段**唯一**的网络层。

`_new_client` 是独立工厂（测试用 MockTransport 替换它），`timeout` **必须绑在客户端上** ——
与 `infra/vlm.py` / `infra/mineru.py` 同一条纪律：只当外层预算的话，httpx 默认 5 秒的
read timeout 会先炸，运维把超时调大却一点用没有。

**两层时间预算**：`timeout` 是**每批**的、`total_timeout` 是**整篇**的
（`EmbeddingScorer.scores` 里的一个 deadline）—— 每批实际只拿到
`min(每批预算, 整篇剩余预算)`，故整篇耗时被总预算夹住（只按批算的话，
总耗时 = 批数 × 每批预算，随 unit 数线性放大）。
🔧 **「夹住」加半句限定**（2026-09-27，复审 Minor）：严格说是「总预算 **+** 每批
请求之外的收尾」—— `asyncio.timeout` 只包住那一次 POST，而批与批之间的
`response.json()` / 按 `index` 排序、以及全篇最后一次 `_l2_normalize` 与相邻点积
都在预算**之外**。这部分**随批数线性**（每批都要解析一次响应，末尾还要归一化全部
向量），但**不含任何超时乘子** —— 与「批数 × `timeout`」那种分钟级放大不是一回事，
故工程口径上「夹住」成立；它不是硬实时上界：边界处那点收尾耗时，正是 `scores` 里
`budget <= 0` 那一闸除「第一批之前」之外**还能在中途被判到**的原因。

**失败一律抛** `EmbeddingError` 子类，由本模块的 `score_units` 翻译成计数名 ——
调用方（`service/semantic_scoring.py`）永远只见 `ScoringOutcome`，不见异常。
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass

import httpx
import structlog

from jonex_anything.domain.chunk.models import SpanUnit
from jonex_anything.domain.chunk.semantic import (
    CoherenceScorer,
    ScoringOutcome,
    SemanticScores,
    unit_key,
)

logger = structlog.get_logger(__name__)

_EMBEDDINGS_PATH = "/v1/embeddings"


@dataclass(frozen=True)
class EmbeddingConfig:
    base_url: str
    model: str
    api_key: str
    # **单个批次**的预算（秒）—— 绑在客户端上，理由见模块 docstring。
    timeout: float
    batch_size: int
    # **整篇文档**的总预算（秒）。为什么必须单独有一项：`timeout` 只是**每批**的，
    # 总耗时 = `ceil(units / batch_size) × timeout`，它会随 unit 数线性放大 ——
    # 网关「变慢但没挂」时 `MAX_UNITS=20000` / `BATCH_SIZE=256`（79 批）最坏 ≈ 79 分钟，
    # 而这两条路都占着别人的东西：rebuild 那条在 `pg_advisory_xact_lock` **之内**
    # （`service/rebuild.py` 的 docstring）、ingest 那条占着 `ingest_max_concurrency`
    # 的名额。spec §4.5 说 ingest 是「有界流程」，那个界只能由这一项兑现。
    # 超了抛 `EmbeddingUnavailable` ⇒ `semantic_embedding_unavailable`（**已有**分类）。
    total_timeout: float
    # 计量归因维度：网关按这四个头记 Token 归属。全部可选 ——
    # 取不到就不发对应请求头（网关落 `unknown`），绝不填默认值/编造租户。
    tenant_id: str | None = None
    kb_id: str | None = None
    doc_id: str | None = None
    scene: str | None = None


class EmbeddingError(Exception):
    """embedding 层的失败基类 —— **只在 `score_units` 内部被接住**。"""


class EmbeddingUnavailable(EmbeddingError):
    """连不上 / 超时 / 本地就能判出的畸形配置。"""


class EmbeddingBatchFailed(EmbeddingError):
    """某一 batch 拿到了 4xx/5xx，或响应不是预期的 JSON 形状。"""


class EmbeddingBadLength(EmbeddingError):
    """返回的向量数与请求数不符。"""


def _new_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    """独立工厂（测试用 MockTransport 替换）。超时绑在客户端上，理由见模块 docstring。"""
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)


def _open_client(config: EmbeddingConfig) -> httpx.AsyncClient:
    """开**这一个**客户端并把构造期的畸形配置翻译成 `EmbeddingUnavailable`。

    构造点从 `_embed_batch` 提到了 `scores()`（整篇只开一次），但**翻译口径不变**：
    `httpx.InvalidURL`（base_url 畸形）不是 `httpx.HTTPError` 的子类，构造期抛出去会被
    `score_units` 的通用 `except Exception` 归成 `semantic_scorer_error` ——
    把**配置错**记成**代码错**，运维照着这个计数会去查我们的代码。
    """
    try:
        return _new_client(config.base_url.rstrip("/"), config.timeout)
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError) as exc:
        raise EmbeddingUnavailable(str(exc)) from exc


def _l2_normalize(vector: Sequence[float]) -> list[float]:
    """L2 归一化（spec §4.4：**先归一化再点积**，避免每对相邻向量重复算范数）。

    零向量（全 0，或非有限分量）**原样返回** —— 它的余弦无定义，但这里不抛：
    真正该弃用的是 NaN / inf（那条由 `SemanticScores.__post_init__` 拦），而 0.0 是个
    **有限值**，不会像 NaN 那样污染比较机制。但它**确实会参与判定**：0.0 落在（通常为
    正的）分数分布最低端，混合情形下多半被判为不连贯而切一刀；不过若**整篇皆零**，
    `linear_percentile` 算出的阈值同样是 0.0，`values[i] < threshold` 为假 ⇒ 一个切点都不切。
    （🔧 2026-09-27 订正，T4 再评审 Minor 4：原措辞「0.0 是最低的余弦」与「全零篇也切」均不实。）
    """
    norm = math.sqrt(sum(v * v for v in vector))
    if norm == 0 or not math.isfinite(norm):
        return list(vector)
    return [v / norm for v in vector]


class EmbeddingScorer:
    """`CoherenceScorer` 的 HTTP 实现：调 llm-gateway `/v1/embeddings`，回相邻 unit 的余弦。

    **批处理在它内部**（按 `config.batch_size` 切）：批的边界是传输层的事，
    `SemanticProvider`（算法层）不该知道网关一次能收几条。
    """

    def __init__(self, config: EmbeddingConfig) -> None:
        self._config = config

    async def scores(self, units: Sequence[SpanUnit]) -> list[float]:
        vectors: list[list[float]] = []
        size = max(1, self._config.batch_size)
        # **整篇一个 deadline**（`EmbeddingConfig.total_timeout`）：每批只允许用
        # `min(每批预算, 剩余预算)`，于是总耗时被总预算夹住（**严格说**是「总预算 +
        # 每批请求之外的收尾」—— 见模块 docstring 那半句限定），不再随批数线性放大。
        # 用完 ⇒ `EmbeddingUnavailable`（整篇弃用，与「网关连不上」同一个分类）。
        deadline = time.monotonic() + self._config.total_timeout
        # ⚠ **客户端开在循环之外**（一个整篇一次）：批是**传输层**的切法，79 批就该是
        # 79 次请求，而不是 79 次连接/TLS 握手。超时仍绑在客户端上（模块 docstring 的纪律）。
        async with _open_client(self._config) as client:
            for start in range(0, len(units), size):
                budget = min(self._config.timeout, deadline - time.monotonic())
                # 剩余预算已经见底 —— 这道预检有**两半**职责（原注释只写了前一半）：
                #   ① 连第一批都发不出去时（配置里给了非正的总预算）**当场**判据，
                #      而不是带着一个非正预算往下走；
                #   ② 不让一次**已经越过 deadline** 的请求发出去。真实网络请求一定会让出
                #      控制权 ⇒ `_embed_batch` 那层 `asyncio.timeout(非正预算)` 当场到期、
                #      把它取消掉，于是这一半只表现为「少一次无用往返」；但那**不是**它的
                #      全部作用 —— 不让出控制权的传输（测试里的 `MockTransport`）会一口气
                #      跑完、把分数交给调用方：实测拆掉这道预检后，`total_timeout=0` 的
                #      用例反而拿到 `[1.0]`、两批请求全部发出（deadline 被整个架空）。
                # 中途走到②的路径：上一批**连同它之外的**收尾（响应解析 / 按 index 排序）
                # 把累计耗时推过了总预算 —— 那部分收尾不在预算内，见模块 docstring 的限定。
                # **不静默跳过**：静默跳过会返回一份「少了几段」的分数，切点看着正常、
                # 位置全错。
                if budget <= 0:
                    raise EmbeddingUnavailable(
                        f"语义档总预算 {self._config.total_timeout}s 用尽："
                        f"已打 {start} / {len(units)} 条 unit（每批预算 {self._config.timeout}s）"
                    )
                batch = units[start : start + size]
                vectors.extend(
                    await self._embed_batch(
                        [u.text for u in batch], client=client, budget=budget
                    )
                )

        normalized = [_l2_normalize(v) for v in vectors]
        return [
            sum(a * b for a, b in zip(normalized[i], normalized[i + 1]))
            for i in range(len(normalized) - 1)
        ]

    async def _embed_batch(
        self, texts: Sequence[str], *, client: httpx.AsyncClient, budget: float
    ) -> list[list[float]]:
        payload = {
            "model": self._config.model,
            "input": list(texts),
            # **显式要 float**：OpenAI 的 `encoding_format` 缺省虽是 float，但把
            # 「回 base64 字符串」这条路在协议层关掉，比等它出问题再查便宜得多。
            "encoding_format": "float",
        }
        headers = {"Authorization": f"Bearer {self._config.api_key}"} if self._config.api_key else {}
        # 计量归因头：只按**非空**维度追加；取不到的发头会伪造租户，故一律省略。
        # 头名字面量写死 —— 本模块要能脱离 `jonex_core` 独立运行。
        for header_name, value in (
            ("X-Jonex-Tenant-Id", self._config.tenant_id),
            ("X-Jonex-Kb-Id", self._config.kb_id),
            ("X-Jonex-Doc-Id", self._config.doc_id),
            ("X-Jonex-Scene", self._config.scene),
        ):
            if value:
                headers[header_name] = value

        try:
            # 客户端上绑的 `timeout` 是**每批**预算；这一层套的是**这一次请求实际能用
            # 的**预算（= `min(每批预算, 整篇剩余)`，由 `scores` 算好）—— 剩余比每批
            # 小时由剩余说了算，否则整篇会超 deadline 一个批次的量。
            async with asyncio.timeout(budget):
                response = await client.post(_EMBEDDINGS_PATH, json=payload, headers=headers)
        except TimeoutError as exc:
            # `asyncio.timeout` 到期抛的是内建 `TimeoutError`（httpx 自己的
            # `ReadTimeout` 是 `httpx.HTTPError`、走下面那一条，两者不重叠）。
            raise EmbeddingUnavailable(f"单批预算 {budget:.3f}s 内没等到响应") from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError) as exc:
            # 后两类**不是** `httpx.HTTPError` 的子类，漏出去就是裸异常 ——
            # 与 `infra/vlm.py:89` 收同样的三类，理由见那里的注释。
            raise EmbeddingUnavailable(str(exc)) from exc

        if response.status_code >= 400:
            raise EmbeddingBatchFailed(
                f"HTTP {response.status_code}: {response.text[:200]}"
            )
        try:
            body = response.json()
            data = body["data"]
        except (ValueError, KeyError, TypeError) as exc:
            raise EmbeddingBatchFailed(f"响应不是预期的 embeddings 形状：{exc}") from exc

        try:
            # **按 `index` 排序取回**，不信任数组顺序：OpenAI 契约里 `index` 才是
            # 「这条向量对应第几个输入」。乱序回包若被按位置消费，会让**别的句子**
            # 的向量参与相邻判定 —— 静默、且数字看起来正常。
            ordered = sorted(data, key=lambda item: item["index"])
            vectors = [item["embedding"] for item in ordered]
        except (KeyError, TypeError) as exc:
            raise EmbeddingBatchFailed(f"响应条目缺 index/embedding：{exc}") from exc

        if len(vectors) != len(texts):
            raise EmbeddingBadLength(
                f"请求 {len(texts)} 条、返回 {len(vectors)} 条"
            )
        return vectors


async def score_units(
    units: Sequence[SpanUnit], *, scorer: CoherenceScorer
) -> ScoringOutcome:
    """打字分并把**任何**失败翻译成一个分类过的计数名。**绝不向外抛。**

    分层的理由（spec §4.4 的「算法与信号分离」）：`score_units` 对 scorer 一无所知 ——
    它只认 `CoherenceScorer` 协议，故换 `LLMScorer` / `ClassifierScorer` 时这一段
    一个字都不用改，异常映射也照旧。
    """
    if not units:
        return ScoringOutcome(scores=SemanticScores(by_key={}), reason=None)

    try:
        values = list(await scorer.scores(units))
    except EmbeddingUnavailable as exc:
        logger.warning("semantic_embedding_unavailable", error=str(exc))
        return ScoringOutcome(scores=None, reason="semantic_embedding_unavailable")
    except EmbeddingBadLength as exc:
        logger.warning("semantic_embedding_bad_length", error=str(exc))
        return ScoringOutcome(scores=None, reason="semantic_embedding_bad_length")
    except EmbeddingBatchFailed as exc:
        logger.warning("semantic_batch_failed", error=str(exc))
        return ScoringOutcome(scores=None, reason="semantic_batch_failed")
    except Exception as exc:                      # noqa: BLE001 —— 见下方理由
        # **故意裸收**：语义档是可选增强，「不阻塞 ingest」是 spec §4.5 的第一条契约。
        # 让任何一个 scorer 内部的意外异常漏出去，都会把一次本可降级的切片变成
        # 整条 ingest 失败 —— 代价方向完全相反。
        logger.warning("semantic_scorer_error", error=repr(exc))
        return ScoringOutcome(scores=None, reason="semantic_scorer_error")

    if len(values) != len(units) - 1:
        logger.warning(
            "semantic_embedding_bad_length", expected=len(units) - 1, got=len(values)
        )
        return ScoringOutcome(scores=None, reason="semantic_embedding_bad_length")

    by_key = {unit_key(units[i]): values[i] for i in range(len(units) - 1)}
    try:
        return ScoringOutcome(scores=SemanticScores(by_key=by_key), reason=None)
    except ValueError as exc:
        # `SemanticScores.__post_init__` 拒收 NaN / inf —— 转成计数，不让它飞出去。
        logger.warning("semantic_nonfinite_score", error=str(exc))
        return ScoringOutcome(scores=None, reason="semantic_nonfinite_score")
    except Exception as exc:
        # 🔧 **结构化兜底（2026-09-27 补，T4 第三轮评审 Important 1）**。
        # `SemanticScores.__post_init__` 用 `math.isfinite(value)` 校验，而它对
        # **非数值**抛的是 `TypeError`（`isfinite(None)` / `isfinite("0.5")` 都抛），
        # 上面那条 `except ValueError` 接不住 ⇒ 穿出 `score_units`。
        #
        # ⚠️ **刻意用裸 `except Exception`，而不是再补一个 `except TypeError`**：
        # 这是「逃逸」家族的**第二只**了（第一只是返回 `None`/生成器）。根因是
        # 「值类型不对」是一个**开放的**集合（None / str / Decimal / 自定义对象…），
        # 逐个枚举就是打地鼠 —— 每换一个 scorer 就冒出一个新洞。一整族一次收口。
        # 归到 `semantic_scorer_error` 而不是 nonfinite：**类型不对**是 scorer 的问题，
        # **类型对但非有限**（NaN / inf）才是 nonfinite —— 两个计数不许互相冒充。
        logger.warning("semantic_scorer_error", error=repr(exc))
        return ScoringOutcome(scores=None, reason="semantic_scorer_error")
