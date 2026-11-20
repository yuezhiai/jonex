"""ASR 客户端（A11 spec §4.2）：OpenAI 兼容 `/v1/audio/transcriptions`（verbose_json）。

纪律与 `infra/vlm.py` 逐条同款（本模块是它的第二个用户）：

- `_new_client` 独立工厂（测试用 MockTransport 替换它），**timeout 绑在客户端上**
  —— httpx 默认 5 秒 read timeout 会先炸，运维把 `ASR_TIMEOUT` 调到 1200 也一点用没有；
- 「配错了」响亮（未配置直接 `ExternalServiceError`），不静默跳过；
- HTTP / JSON / 形状错误一律 `ExternalServiceError`（502，责任在对面不在本服务）。

与 `vlm.py` 的差异（逐条有理由）：

- **瞬时重试** `config.max_retries` 次：长音频一次请求跑几分钟，一次网络抖动就整
  任务 FAILED 太贵。只重试 `httpx.HTTPError` 与 5xx；4xx 与本地判得出的畸形配置
  （`httpx.InvalidURL` / `UnicodeEncodeError`）不重试 —— 重试只会原样再失败一次。
- **multipart** 上传而非 JSON（对面契约定死）。

响应归一（P1 实测 2026-10-12）：**只取 `start`/`end`/`text`** —— `id` 不消费
（对面的 1 起编号无消费方）、`words` 丢弃（词级时间轴无消费方）、坏行跳过
（单行畸形不该让整段失败，同 extractor 对畸形 item 的口径）。
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
import structlog

from jonex_anything.domain.audio import AsrResult, AsrSegment
from jonex_anything.kernel.errors import ExternalServiceError
from jonex_anything.kernel.numeric import finite

logger = structlog.get_logger(__name__)

_TRANSCRIBE_PATH = "/v1/audio/transcriptions"


@dataclass(frozen=True)
class AsrConfig:
    base_url: str
    api_key: str
    model: str
    timeout: float
    max_retries: int = 1


def _new_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    """独立工厂（测试用 MockTransport 替换）。超时绑在客户端上，理由见模块 docstring。"""
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)


def _normalize_segments(raw: object) -> list[AsrSegment]:
    if not isinstance(raw, list):
        raise ExternalServiceError(
            "ASR 响应缺少 segments 列表",
            detail={"actual_type": type(raw).__name__},
        )
    out: list[AsrSegment] = []
    for row in raw:
        if not isinstance(row, dict):
            continue
        start, end = finite(row.get("start")), finite(row.get("end"))
        text = row.get("text")
        if start is None or end is None or not isinstance(text, str):
            continue
        out.append(AsrSegment(start=start, end=end, text=text))
    return out


async def transcribe(audio: bytes, *, filename: str, config: AsrConfig) -> AsrResult:
    """转写一段音频。返回归一后的 `AsrResult`（**不做**空段过滤 —— 那是
    `service/audio.py` 的语义：这里只管「契约读得懂」）。

    未配置（base_url / model 空）→ 响亮 `ExternalServiceError`，不发网络。
    """
    if not config.base_url.strip() or not config.model.strip():
        raise ExternalServiceError(
            "ASR 未配置（JONEX_ANYTHING_ASR_BASE_URL / ASR_MODEL 为空）",
            detail={"base_url": config.base_url, "model": config.model},
        )
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    files = {"file": (filename, audio, "application/octet-stream")}
    data = {"model": config.model, "response_format": "verbose_json"}

    # 负 `max_retries`（配置笔误）按零重试处理：至少发一次。旧写法
    # `range(max_retries + 1)` 在 -1 时零轮 ⇒ 下面的 assert 变成可达路径，
    # 把配置错误报成 AssertionError（`-O` 下 AttributeError）—— E2。
    attempts = max(1, config.max_retries + 1)
    response: httpx.Response | None = None
    for attempt in range(attempts):
        is_last = attempt == attempts - 1
        try:
            async with _new_client(config.base_url.rstrip("/"), config.timeout) as client:
                response = await client.post(
                    _TRANSCRIBE_PATH, files=files, data=data, headers=headers
                )
        except (httpx.InvalidURL, UnicodeEncodeError) as exc:
            # 本地就能判出的畸形配置（非法端口 / api_key 混非 ASCII）—— 不重试。
            raise ExternalServiceError(
                f"ASR 请求失败：{exc}", detail={"base_url": config.base_url}
            ) from exc
        except httpx.HTTPError as exc:
            if is_last:
                raise ExternalServiceError(
                    f"ASR 请求失败（{attempts} 次尝试）：{exc}",
                    detail={"base_url": config.base_url, "attempts": attempts},
                ) from exc
            logger.warning("asr_retry", attempt=attempt + 1, error=str(exc))
            continue

        if response.status_code >= 500 and not is_last:
            # 5xx 是「对面瞬时可重试态」的强信号（网关重启 / 过载）；4xx 不是。
            logger.warning("asr_retry", attempt=attempt + 1, status=response.status_code)
            continue
        break  # 2xx / 4xx / 5xx 的最后一试：交给下面统一处置
    assert response is not None  # 循环退出时必已赋值（HTTPError 在最后一试直接 raise）

    if response.status_code >= 400:
        raise ExternalServiceError(
            f"ASR 返回 HTTP {response.status_code}",
            detail={"status": response.status_code, "body": response.text[:500]},
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise ExternalServiceError(
            "ASR 的响应不是 JSON",
            detail={"status": response.status_code, "body": response.text[:200]},
        ) from exc
    if not isinstance(body, dict):
        raise ExternalServiceError(
            "ASR 响应不是 JSON 对象", detail={"actual_type": type(body).__name__}
        )
    segments = _normalize_segments(body.get("segments"))
    language = body.get("language")
    duration = finite(body.get("duration"))
    logger.info(
        "asr_transcribed",
        model=config.model,
        segments=len(segments),
        duration=duration,
        language=language if isinstance(language, str) else None,
    )
    return AsrResult(
        language=language if isinstance(language, str) and language else None,
        duration=duration,
        segments=segments,
    )
