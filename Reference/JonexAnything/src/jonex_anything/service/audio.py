"""audio 摄取管道（A11 spec §4.4）：转写 → 分组 → 组摘要 → 全局综合 → payload。

出口**全部可注入**（`transcribe` / `ask` 两个函数参数，`None` ⇒ 生产默认）——
单测零网络；生产默认 = `infra/asr.transcribe` 与 `infra/vlm.ask_text`。

失败语义（spec §4.10 总表）：

- 转写失败 / 0 有效段 → **响亮**（`ExternalServiceError` / `ValidationError`）；
- 组摘要失败或空回 → **降级**（空串 + 计数，绝不 fail 任务）—— 组摘要与全局综合
  都是「增强」档（RA 同款口径），且空回正是「思考没关」的静默指纹（`vlm.py`
  模块头）：fail 任务会把一个可端点配置修复的问题变成一批 FAILED；
- 全局综合失败 → **两级降级**（组摘要拼接截断 → 连降级输入都空则 `summary=None`）。

摘要**内联进 chunk 正文**（extractor 加 `【组摘要】` / `【全局摘要】` 前缀）：
JXA 投影只有 `content` / `file_source` 两列、消费侧（A18）只读
`{chunk_index, content, file_source}` 三键 —— RA「组摘要挂 chunk metadata」的
落点在 JXA **不存在**，内联是唯一能被消费到的载体。
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

import structlog

from jonex_anything.domain.audio import AsrResult, AudioGroup, group_segments
from jonex_anything.infra.asr import AsrConfig
from jonex_anything.infra.asr import transcribe as _asr_transcribe
from jonex_anything.infra.settings import Settings, get_settings
from jonex_anything.infra.vlm import VlmConfig, ask_text
from jonex_anything.kernel.errors import ExternalServiceError, ValidationError

logger = structlog.get_logger(__name__)

# 摘要链的 max_tokens：组摘要 3-5 行、全局 3-6 行 —— 比 `vlm.py` 的 1500 默认
# 刻意收紧（摘要不是富化正文；撞 max_tokens 时思考型模型的空转成本会放大）。
GROUP_SUMMARY_MAX_TOKENS = 500
GLOBAL_SUMMARY_MAX_TOKENS = 800
# 全局综合输入端：每组摘要截 400 字符（RA 截 400 token；此处**字符**口径的刻意
# 偏离 —— 本模块不做 token 计数，400 字符与 400 token 同量级，够表达一条摘要）。
_PER_SUMMARY_CHARS = 400
# 全局降级正文的截断（两级降级第一级的输出上限）。
_GLOBAL_FALLBACK_CHARS = 2000

# 「类型：X」首行解析（中文/英文冒号都收、大小写不敏感）。不命中 → 类型 None、
# 全部行都是正文（不猜）。
_TYPE_LINE_RE = re.compile(r"^\s*(?:类型|type)\s*[:：]\s*(.+?)\s*$", re.IGNORECASE)

TranscribeFn = Callable[..., Awaitable[AsrResult]]
AskTextFn = Callable[..., Awaitable[str]]


def _mmss(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    total = int(seconds)
    return f"{total // 60:02d}:{total % 60:02d}"


def _asr_config(settings: Settings) -> AsrConfig:
    return AsrConfig(
        base_url=settings.asr_base_url,
        api_key=settings.asr_api_key,
        model=settings.asr_model,
        timeout=settings.asr_timeout,
        max_retries=settings.asr_max_retries,
    )


# 音频摘要链的计量 scene（固定值）：与图像路分开，便于按请求类型观察用量。
_AUDIO_SCENE = "jonex_anything_audio"


def _vlm_config(
    settings: Settings,
    *,
    tenant_id: str | None = None,
    kb_id: str | None = None,
    doc_id: str | None = None,
    scene: str | None = None,
) -> VlmConfig:
    return VlmConfig(
        base_url=settings.vlm_base_url,
        model=settings.vlm_model,
        api_key=settings.vlm_api_key,
        timeout=settings.vlm_timeout,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        scene=scene,
    )


# 摘要语言指令（E4）：按 ASR 检出的语言**显式点名**，而不是软引导。
# jfk 实测（2026-10-12）：中文书写的 prompt + 英文转写 + 「用与转写相同的语言」
# ⇒ 摘要仍回中文（软引导未获遵守）。ASR 给了 language 就直接指名该语言
# （zh/en 用中文名，其余用语言代码原文）；没给（None）时才退回软引导措辞。
_LANG_NAMES = {"zh": "中文", "en": "英文"}


def _language_directive(language: str | None) -> str:
    if not language:
        return "请用与转写相同的语言"
    name = _LANG_NAMES.get(language.lower(), language)
    return f"摘要必须用{name}书写（转写语言 {language}），不要翻译成其他语言"


_GROUP_PROMPT = (
    "以下是一段音频转写（第 {index}/{total} 组，时间 {start}–{end}）。\n"
    "{lang_directive}。写 3-5 行内容小结，直接输出正文，"
    "不要标题、不要前后缀。\n\n{text}"
)

_GLOBAL_PROMPT = (
    "以下是一段音频（时长 {duration}）的分组小结。{lang_directive}。"
    "请输出两件事：\n"
    "第一行固定为「类型：X」，X 从 会议/讲座/播客/访谈/通话/对话/其他 中选一个"
    "（英文音频用 meeting/lecture/podcast/interview/call/dialogue/other）；\n"
    "随后 3-6 行概述。直接输出正文，不要标题、不要前后缀。\n\n{parts}"
)


async def _summarize_groups(
    groups: list[AudioGroup],
    *,
    language: str | None,
    ask: AskTextFn,
    config: VlmConfig,
    concurrency: int,
) -> tuple[list[str], int]:
    """并发组摘要（Semaphore 限流 = `vlm_concurrency`）。

    **失败/空回一律降级成空串 + 计数**（绝不 fail 任务）。空回是「思考没关」的
    静默指纹（`vlm.py` 模块头）：它必须落进 `summary_failed` 计数，否则就是
    又一个「HTTP 200、什么都看不见」。
    """
    sem = asyncio.Semaphore(max(1, concurrency))
    failed = 0

    async def _one(i: int, group: AudioGroup) -> str:
        nonlocal failed
        prompt = _GROUP_PROMPT.format(
            index=i + 1, total=len(groups),
            lang_directive=_language_directive(language),
            start=_mmss(group.start), end=_mmss(group.end), text=group.text,
        )
        async with sem:
            try:
                out = await ask(prompt, config=config, max_tokens=GROUP_SUMMARY_MAX_TOKENS)
            except Exception:  # noqa: BLE001 —— 降级口径（spec §4.10）
                failed += 1
                logger.warning("audio_group_summary_failed", group=i)
                return ""
        text = out.strip()
        if not text:
            failed += 1
            logger.warning("audio_group_summary_empty", group=i)
        return text

    results = await asyncio.gather(*[_one(i, g) for i, g in enumerate(groups)])
    return list(results), failed


async def _reduce_summary(
    summaries: list[str],
    *,
    language: str | None,
    duration: float | None,
    ask: AskTextFn,
    config: VlmConfig,
) -> tuple[str | None, str | None, str]:
    """MapReduce 的 reduce 端。返回 `(正文, 类型, 状态)`，状态 ∈ `{ok, fallback, none}`。

    两级降级（spec §4.4-6）：调用失败/空回 → 组摘要拼接截 `_GLOBAL_FALLBACK_CHARS`
    为正文（`fallback`）；连降级输入都空 → `(None, None, "none")`（不产前导 span）。
    """
    parts = [s[:_PER_SUMMARY_CHARS] for s in summaries if s]
    if not parts:
        return None, None, "none"
    joined = "\n\n".join(parts)
    fallback_text = joined[:_GLOBAL_FALLBACK_CHARS]
    prompt = _GLOBAL_PROMPT.format(
        duration=_mmss(duration),
        lang_directive=_language_directive(language),
        parts=joined,
    )
    try:
        out = await ask(prompt, config=config, max_tokens=GLOBAL_SUMMARY_MAX_TOKENS)
    except Exception:  # noqa: BLE001 —— 第一级降级
        logger.warning("audio_global_summary_failed")
        return fallback_text, None, "fallback"
    text = out.strip()
    if not text:
        logger.warning("audio_global_summary_empty")
        return fallback_text, None, "fallback"
    lines = text.split("\n")
    match = _TYPE_LINE_RE.match(lines[0])
    if match is None:
        return text, None, "ok"
    entity_type = match.group(1)
    body = "\n".join(lines[1:]).strip()
    if not body:
        # 只给了一行「类型：X」没给正文 —— 用降级正文顶上，类型保留（不产空 span）
        return fallback_text, entity_type, "fallback"
    return body, entity_type, "ok"


async def build_audio_payload(
    path: Path,
    *,
    file_name: str,
    enrich: bool,
    transcribe: TranscribeFn | None = None,
    ask: AskTextFn | None = None,
    tenant_id: str | None = None,
    kb_id: str | None = None,
    doc_id: str | None = None,
) -> dict:
    """音频 → payload（spec §4.6 契约）。`enrich=False` ⇒ 零 LLM 调用（纯转写链路）。

    `None` 哨兵而不是默认参数绑生产实现：默认参数在**定义时**求值，
    monkeypatch 模块属性替不掉它（测试注入的坑，同 `orchestrator._real_parse`
    打桩 `parse_file` 的手法）。
    """
    transcribe = transcribe or _asr_transcribe
    ask = ask or ask_text
    settings = get_settings()

    if enrich and (not settings.vlm_base_url.strip() or not settings.vlm_model.strip()):
        # 前置检查**先于 ASR**（spec §4.10）：配错了立刻响亮，不白花一次完整转写
        # （长音频是分钟级成本）。关富化（per-task）⇒ 不检查 —— 纯转写链路
        # 不该被 VLM 空配置拦住。
        raise ExternalServiceError(
            "VLM 未配置（JONEX_ANYTHING_VLM_BASE_URL / VLM_MODEL 为空）—— "
            "音频摘要链需要它；或对本任务显式关富化（modality_enrich=false）"
        )

    audio = path.read_bytes()
    result = await transcribe(audio, filename=file_name, config=_asr_config(settings))
    groups = group_segments([s for s in result.segments if s.text.strip()])
    if not groups:
        raise ValidationError(
            "音频未识别到任何语音内容（ASR 返回 0 有效段），无可入库内容"
        )

    summaries: list[str] = [""] * len(groups)
    summary_failed = 0
    summary_text: str | None = None
    entity_type: str | None = None
    global_state = "none"
    if enrich:
        # 两份 config 各自构造（组摘要 / 全局综合），两个构造点都要带同一组作用域 ——
        # 漏一处，那一次调用的 Token 就落 `unknown`。
        summaries, summary_failed = await _summarize_groups(
            groups, language=result.language, ask=ask,
            config=_vlm_config(
                settings,
                tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                scene=_AUDIO_SCENE,
            ),
            concurrency=settings.vlm_concurrency,
        )
        summary_text, entity_type, global_state = await _reduce_summary(
            summaries, language=result.language, duration=result.duration,
            ask=ask,
            config=_vlm_config(
                settings,
                tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                scene=_AUDIO_SCENE,
            ),
        )

    logger.info(
        "audio_summary_stats",
        file_name=file_name,
        segments=len(result.segments),
        groups=len(groups),
        summary_ok=sum(1 for s in summaries if s),
        summary_failed=summary_failed,
        global_state=global_state,
        enrich=enrich,
    )
    return {
        "language": result.language,
        "duration": result.duration,
        "summary": (
            None if summary_text is None
            else {"text": summary_text, "entity_type": entity_type}
        ),
        "groups": [
            {
                "start": g.start,
                "end": g.end,
                "text": g.text,
                "summary": summaries[i] or "",
            }
            for i, g in enumerate(groups)
        ],
    }
