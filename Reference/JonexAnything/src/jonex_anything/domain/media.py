"""媒体档位判定（单源）—— 后缀三表 + 三级判据 + 交付面推断。

**本模块是引擎内唯一的事实来源**（2026-10-12 A11 收敛）：`decide_media_kind`
（摄取路径，5 拒会抛）与 `media_kind_for_delivery`（交付面推断值，不抛）共用
同一套后缀表 —— 从前散在三处（`infra/mineru.AV_EXTENSIONS` /
`service/bundle._AV_EXTENSIONS` / MinerU 内容标签白名单），每处不同步都会静默
出不同的档。

⚠ **MinerU 的上传门是 magika 内容标签、不是后缀**（2026-10-12 实测）：mp4 系
容器（mp4/mov/m4v…isobmff）内容标签恒 `mp4` ⇒ 全通；avi/flv/wmv/mpg/mpeg 的
标签（实测 avi → `wav`）必不在白名单 ⇒ 不改 fork 的前提下**永久不支持**——
故这几个后缀在这里就**响亮拒绝**（`UnsupportedMediaError`），不再外呼 MinerU
换一个语义误导的 400（旧行为拿的是内容标签，如 `Unsupported file type: wav`）。
"""

from __future__ import annotations

from pathlib import Path

import structlog

from jonex_anything.domain.span.models import MediaKind
from jonex_anything.kernel.errors import UnsupportedMediaError

logger = structlog.get_logger(__name__)

# 音频：引擎直连 ASR（OpenAI 兼容 `/v1/audio/transcriptions`），**不进 MinerU**。
# 9 后缀与平台上传配额（`AUDIO_FORMATS`）逐字对齐。
AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    ".mp3", ".wav", ".m4a", ".flac", ".ogg", ".opus", ".aac", ".wma", ".amr",
})

# 视频：走 MinerU 视频链。`.m4v` 是 2026-10-12 实测救活的一行（MinerU 侧内容
# 标签恒 `mp4`、全通；此前只死在引擎 AV 表缺它）；`.qt` 是旧判断的遗漏修正。
VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    ".mp4", ".mov", ".qt", ".webm", ".mkv", ".3gp", ".m4v",
})

# 非 mp4 系容器：MinerU 内容标签必不在白名单 ⇒ 永久不支持，响亮拒绝。
UNSUPPORTED_VIDEO_EXTENSIONS: frozenset[str] = frozenset({
    ".avi", ".flv", ".wmv", ".mpg", ".mpeg",
})

# D11 三级判据的 MIME 档（顺序即优先级，spec §3.1）。
_AUDIO_MIME_PREFIX = "audio/"
_VIDEO_MIME_PREFIX = "video/"

_UNSUPPORTED_VIDEO_MESSAGE = (
    "不支持的视频格式 {suffix}：视频链仅支持 mp4（含 mov/m4v 等 mp4 系容器）"
    "/mkv/webm/3gp，请转码为 mp4 后重新上传"
)


def _suffix_of(file_name: str | None) -> str:
    """文件名后缀（小写，含点）。**Path 语义**：无点名 → 空串；`.mp4` 这种
    只有扩展名的隐藏文件名 → 空串（不是扩展名）。"""
    return Path(file_name).suffix.lower() if file_name else ""


def decide_media_kind(mime: str | None, file_name: str | None) -> MediaKind:
    """三级判据：MIME 白名单 → 扩展名 → 默认 `document`。

    第一级命中但**不是**音视频前缀时**直接返回 `document`**，不再看扩展名 ——
    MIME 是服务端给的、比文件名可信；否则 `notes.mp4` 这种误命名会推翻明确的
    `text/plain`。

    两处对**脏输入**的容忍（都是 Task 5 真跑出来的，不是推演）：

    - MIME 先 `.lower()` —— RFC 2045 规定类型不区分大小写，`VIDEO/MP4` 不许漏判；
    - 后缀先 `.lower()` —— `infra/fetch.py::_suffix_of` 对 `.MP4` 是**原样返回大写**的
      （它只是从 URL 尾巴上切一段，不做归一化）；
    - 后缀「看着像但不是真扩展名」时也只是回落 `document`，不抛错 ——
      无路径的 URL（`https://files.example.com`）会被切出个 `.com`，
      它是真主机名的一部分，不是扩展名。

    空白 MIME 按「没给」处理（与 `infra/fetch.py` 的 `url.strip()` 同一口径）。

    **5 个非 mp4 系视频后缀响亮拒绝**（`UnsupportedMediaError`）：拒绝发生在
    `run_ingest` 的 fetch **之前**，零字节下载、零 MinerU 调用。
    """
    if mime and mime.strip():
        lowered = mime.strip().lower()
        if lowered.startswith(_AUDIO_MIME_PREFIX):
            return "audio"
        if lowered.startswith(_VIDEO_MIME_PREFIX):
            return "av"
        return "document"
    suffix = _suffix_of(file_name)
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if suffix in VIDEO_EXTENSIONS:
        return "av"
    if suffix in UNSUPPORTED_VIDEO_EXTENSIONS:
        raise UnsupportedMediaError(
            _UNSUPPORTED_VIDEO_MESSAGE.format(suffix=suffix),
            detail={"suffix": suffix},
        )
    if suffix:
        return "document"
    logger.warning("media_kind_undetermined", mime=mime, file_name=file_name)
    return "document"


def media_kind_for_delivery(file_name: str | None) -> str:
    """交付面（manifest/snapshot 的 `doc.media_kind`）的**推断值** —— 宽松版。

    与 `decide_media_kind` 同源后缀表，但**不抛错**（交付面只搬任务行既有字段、
    没有拒绝语义）：audio → `"audio"`；video ∪ unsupported → `"av"`
    （5 拒后缀标 `"av"` 是保守推断 —— 这种任务必然 FAILED 在前，理论不可达）；
    其余 / 无后缀 / None → `"document"`。
    """
    suffix = _suffix_of(file_name)
    if suffix in AUDIO_EXTENSIONS:
        return "audio"
    if suffix in VIDEO_EXTENSIONS or suffix in UNSUPPORTED_VIDEO_EXTENSIONS:
        return "av"
    return "document"
