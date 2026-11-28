"""VLM 客户端（spec §5.6 / D9）。OpenAI 兼容，图片走 data URI base64。

`_new_client` 是独立工厂（测试用 MockTransport 替换它），base_url / timeout
都走构造参数 —— 与 `infra/mineru.py` 同一条纪律：`timeout` **必须绑在客户端上**，
不能只当外层 `asyncio.wait_for` 的预算，否则 httpx 默认 5 秒的 read timeout
会先炸，运维把超时调大却一点用没有。
"""

from __future__ import annotations

import base64
import os
from dataclasses import dataclass

import httpx
import structlog

from jonex_anything.kernel.errors import ExternalServiceError

logger = structlog.get_logger(__name__)

_CHAT_PATH = "/v1/chat/completions"

# 思考控制：写法由 VLM_THINKING_FIELDS 决定（缺省 thinking.type.string，即历史
# TokenHub 的 {"thinking": {"type": "disabled"}}）。旧实现写死 tokenhub 格式，
# 对 vLLM/SGLang 自建服务无效（实测思考仍开启、content 为空）。
# 环境变量优先 VLM_THINKING_FIELDS，其次 JONEX_ANYTHING_VLM_THINKING_FIELDS。
try:
    from jonex_core.common.thinking import DEFAULT_FIELDS as _DEFAULT_THINKING_FIELDS
    from jonex_core.common.thinking import apply_thinking_fields as _apply_thinking_fields
except ImportError:  # 独立运行引擎（无 jonex_core）时退化为不注入
    _DEFAULT_THINKING_FIELDS = "thinking.type.string"

    def _apply_thinking_fields(body, spec, *, log_prefix=""):  # type: ignore[misc]
        return []


def _thinking_payload() -> dict:
    """按配置生成思考控制字段（摊平在请求体顶层）。"""
    spec = (
        os.getenv("VLM_THINKING_FIELDS")
        or os.getenv("JONEX_ANYTHING_VLM_THINKING_FIELDS")
        or ""
    ).strip()
    body: dict = {}
    _apply_thinking_fields(
        body, spec or _DEFAULT_THINKING_FIELDS, log_prefix="jonex_anything.vlm"
    )
    return body


@dataclass(frozen=True)
class VlmConfig:
    base_url: str
    model: str
    api_key: str
    timeout: float
    # 计量归因维度：网关按这四个头记 Token 归属。全部可选 ——
    # 取不到就不发对应请求头（由网关落 `unknown`），**绝不填默认值/编造租户**。
    # `scene` 由调用方给稳定值（`jonex_anything_vlm` / `jonex_anything_audio`）。
    tenant_id: str | None = None
    kb_id: str | None = None
    doc_id: str | None = None
    scene: str | None = None


def _new_client(base_url: str, timeout: float) -> httpx.AsyncClient:
    """独立工厂（测试用 MockTransport 替换）。超时绑在客户端上，理由见模块 docstring。"""
    return httpx.AsyncClient(base_url=base_url, timeout=timeout)


async def _chat(config: VlmConfig, messages: list[dict], *, max_tokens: int) -> str:
    """共享的 chat 调用（图像 / 纯文本两条路都走它）—— 关思考、错误映射、
    空正文契约只在这里维护一份。

    空正文**不在这里抛**（见 `ask_about_image` 的 docstring：判空是上层的事）。
    """
    if not config.base_url.strip() or not config.model.strip():
        # 「配错了」必须响亮：静默跳过会让它看起来像「有意不富化」（那条走 D4 的开关）
        raise ExternalServiceError(
            "VLM 未配置（JONEX_ANYTHING_VLM_BASE_URL / VLM_MODEL 为空）",
            detail={"base_url": config.base_url, "model": config.model},
        )

    payload = {
        "model": config.model,
        **_thinking_payload(),
        "max_tokens": max_tokens,
        "messages": messages,
    }
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    # 计量归因头：只按**非空**维度追加；取不到的维度不发头（网关落 `unknown`），
    # 绝不写 "unknown"/空串。头名字面量写死 —— 本模块要能脱离 `jonex_core` 独立运行。
    for header_name, value in (
        ("X-Jonex-Tenant-Id", config.tenant_id),
        ("X-Jonex-Kb-Id", config.kb_id),
        ("X-Jonex-Doc-Id", config.doc_id),
        ("X-Jonex-Scene", config.scene),
    ):
        if value:
            headers[header_name] = value

    try:
        async with _new_client(config.base_url.rstrip("/"), config.timeout) as client:
            response = await client.post(_CHAT_PATH, json=payload, headers=headers)
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeEncodeError) as exc:
        # 除「连不上 / 超时 / 传输中断」外还收两类**本地就能判出的**畸形配置：
        # `httpx.InvalidURL`（base_url 里有非法端口 / 控制字符）与 `UnicodeEncodeError`
        # （api_key 混进非 ASCII）。两者**都不是 `httpx.HTTPError` 的子类**，漏出去就是
        # 裸异常 —— 编排层只看 `AppError`，会落成 500 且丢掉 base_url，排查方向被指错。
        # 与 `infra/mineru.py:422` 收 `OSError` 同一条纪律。
        raise ExternalServiceError(
            f"VLM 请求失败：{exc}", detail={"base_url": config.base_url}
        ) from exc

    if response.status_code >= 400:
        raise ExternalServiceError(
            f"VLM 返回 HTTP {response.status_code}",
            detail={"status": response.status_code, "body": response.text[:500]},
        )
    try:
        body = response.json()
    except ValueError as exc:
        # 网关错误页（HTML）、代理超时页都会走到这里。漏出去就是裸 JSONDecodeError，
        # 而编排层只看 AppError —— 会落成 500 并丢掉上下文。
        raise ExternalServiceError(
            "VLM 的响应不是 JSON",
            detail={"status": response.status_code, "body": response.text[:200]},
        ) from exc

    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise ExternalServiceError(
            "VLM 响应里没有 choices[0].message.content",
            detail={"keys": sorted(body)[:10] if isinstance(body, dict) else None},
        ) from exc

    text = content if isinstance(content, str) else ""
    logger.info("vlm_answered", model=config.model, chars=len(text))
    return text


async def ask_about_image(
    image: bytes,
    *,
    mime: str,
    prompt: str,
    config: VlmConfig,
    max_tokens: int = 1500,
) -> str:
    """问一句关于这张图的问题，返回助手正文（**可能为空串**，判空是上层的事）。

    空正文**不在这里抛**：它是「思考没关」这个已知故障的指纹，要在上层落成
    一个可观测的计数（`compose` 的 `empty_reply`）。两层各判一半会让计数对不上。

    `max_tokens` 卡在 content 预算量级（§5.7）—— 开得太小会把 JSON 段截断，
    开得太大则思考型模型的空转成本变高。
    """
    data_uri = f"data:{mime};base64,{base64.b64encode(image).decode()}"
    return await _chat(
        config,
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }
        ],
        max_tokens=max_tokens,
    )


async def ask_text(
    prompt: str, *, config: VlmConfig, max_tokens: int = 1500
) -> str:
    """纯文本问一句（audio 摘要链用；A11 §4.5）。

    契约与 `ask_about_image` 完全同款（关思考 / 空正文不抛 / 502 收敛）——
    共用 `_chat`，差异只在 messages 形状（content 为单 text part 的数组，
    与图像路同形：同一端点已验证接受这种 shape）。
    """
    return await _chat(
        config,
        [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
        max_tokens=max_tokens,
    )
