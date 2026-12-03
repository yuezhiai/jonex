# [jonex] 新增文件：KB 级 VLM 覆盖的**预检与降级护栏**
#
# 为什么需要预检（而不是"跑挂了再说"）
# ------------------------------------
# 1. ``modalprocessors`` 对 VLM 失败是**宽容**的：重试 3 次仍失败会写
#    ``"Image content: ..."`` 占位并让任务成功（:1253-1266）。所以"模型名填错"今天
#    表现为"任务成功但图片全空"，用户看不出问题。
# 2. ``reparse_strict`` 会在多模态**之前**就删光旧 doc（task_manager.py 的
#    _reparse_delete_all_old）。等跑到多模态才判定失败时，用户数据已经没了。
#
# 因此：有覆盖时先打一发极小的真实 VLM 请求（1x1 PNG + max_tokens=1）。
# 模型名错 / 无权限 / 端点不通 ⇒ 在**删数据之前**失败，且错误码归类为
# MODEL_NOT_FOUND，前端可读。
#
# 设计见 docs/knowledge-base/kb-model-settings-design.md §5.1.3。

from __future__ import annotations

import asyncio
import base64
import logging
import os
from typing import Optional

from raganything.service.jonex_metering_ctx import (
    get_vlm_degraded_count,
    get_vlm_override,
    get_vlm_strict_mode,
)

logger = logging.getLogger(__name__)

#: 降级比例阈值（仅 full / parse_only 生效）。默认 50%：超过一半多模态项降级，
#: 基本可以断定模型不可用，而不是"个别图片有问题"。
DEFAULT_STRICT_FAIL_RATIO = 0.5
STRICT_RATIO_ENV = "VLM_STRICT_FAIL_RATIO"

#: 预检单次超时（秒）。预检是"能不能用"的探测，不该等满常规 VLM 超时。
DEFAULT_PRECHECK_TIMEOUT = 20.0
PRECHECK_TIMEOUT_ENV = "VLM_PRECHECK_TIMEOUT"

#: 预检图：64x64 **RGB**（color type 2）纯色 PNG，约 180 字节。
#:
#: 为什么不是原来那张 1x1 透明 PNG：它是 **RGBA**（color type 6，带 alpha），
#: tokenhub 的 MaaS 对它返回 `400 400001`「the request was rejected by an internal
#: MaaS component」，而同一 token 下 1x1 RGB / 64x64 / 256x256 都返回 200
#: （2026-12-03 用真实网关逐张对照过）。后果是**任何** KB 级 VLM 覆盖都会被预检
#: 判成"模型不可用"，而真实图片请求一直是成功的（metering 里 `raganything_vlm`
#: 有 2707 次成功记录）。上游的图片校验规则可能再变，所以预检另有一条兜底：
#: 图片请求被上游以"请求不合法"拒绝时，用一次纯文本调用复核，文本能过就放行。
_TINY_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAeUlEQVR4nO3PQQkAMAzAwCqpfymT"
    "NRF7HINABFzm7H7dcEEDWtCAFjSgBQ1oQQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1o"
    "QQNa0IAWNKAFDWhBA1rQgBY0oAUNaEEDWtCAFjSgBQ1oQQNa0IAWNKAFj13Kp0DxHeM4GQAAAABJ"
    "RU5ErkJggg=="
)


class VlmOverridePrecheckError(RuntimeError):
    """KB 级 VLM 覆盖预检失败（模型不可用）。归类为 MODEL_NOT_FOUND。"""

    code = "MODEL_NOT_FOUND"


class VlmStrictModeError(RuntimeError):
    """多模态降级比例超过阈值，任务判失败。归类为 VLM_STRICT_MODE。"""

    code = "VLM_STRICT_MODE"


def strict_fail_ratio() -> float:
    """降级阈值（0~1）。非法配置回落默认值，不让一个坏 env 把任务全判失败。"""
    raw = os.getenv(STRICT_RATIO_ENV, "")
    if not raw:
        return DEFAULT_STRICT_FAIL_RATIO
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("[jonex] %s=%r 不是数字，回落 %.2f", STRICT_RATIO_ENV, raw,
                       DEFAULT_STRICT_FAIL_RATIO)
        return DEFAULT_STRICT_FAIL_RATIO
    if value < 0 or value > 1:
        logger.warning("[jonex] %s=%r 超出 0~1，回落 %.2f", STRICT_RATIO_ENV, raw,
                       DEFAULT_STRICT_FAIL_RATIO)
        return DEFAULT_STRICT_FAIL_RATIO
    return value


def _precheck_timeout() -> float:
    raw = os.getenv(PRECHECK_TIMEOUT_ENV, "")
    try:
        value = float(raw) if raw else DEFAULT_PRECHECK_TIMEOUT
    except (TypeError, ValueError):
        value = DEFAULT_PRECHECK_TIMEOUT
    return value if value > 0 else DEFAULT_PRECHECK_TIMEOUT


#: 上游"模型不存在 / 未开通"的业务码（tokenhub MaaS：401006 = 服务 ID 不存在，
#: 或模型与服务不匹配）。
_MODEL_UNAVAILABLE_CODES = {"401006"}

#: 同上，但上游没给业务码时按文案兜底（不同渠道措辞不完全一致）。
_MODEL_UNAVAILABLE_HINTS = (
    "service id does not exist",
    "model does not match",
    "model not found",
    "no available channel",
    "does not exist or you do not have access",
)

#: 上游"请求本身不合法"的业务码（400001）：模型在线，是这次 payload 有问题。
_REQUEST_INVALID_CODES = {"400001"}


def _classify_precheck_failure(exc: BaseException) -> str:
    """把预检异常归成三类，决定后面"能不能放行"。

    - ``model_unavailable``：模型/服务确实不可用（401006、鉴权失败、文案命中）→ 硬失败；
    - ``request_invalid``：模型在线但这次请求被拒（400001 / 其他 400）→ 允许文本复核；
    - ``unknown``：超时、连接失败、5xx 等 → 硬失败（不猜）。

    只看 HTTP 码是不够的：``400001`` 与 ``401006`` 都是 400，含义却相反。
    """
    code = str(getattr(exc, "error_code", "") or "")
    status = getattr(exc, "status_code", None)
    text = f"{code} {exc}".lower()
    if code in _MODEL_UNAVAILABLE_CODES:
        return "model_unavailable"
    if any(hint in text for hint in _MODEL_UNAVAILABLE_HINTS):
        return "model_unavailable"
    if status in (401, 403):
        return "model_unavailable"
    if code in _REQUEST_INVALID_CODES or status == 400:
        return "request_invalid"
    return "unknown"


async def _text_ping(bound, timeout: float) -> bool:
    """用纯文本再打一发，判断"模型到底在不在线"（复核用，不参与内容判定）。"""
    try:
        await asyncio.wait_for(
            bound.complete(
                [{"role": "user", "content": "ping"}],
                max_tokens=8,
                timeout=timeout,
            ),
            timeout=timeout + 5,
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 复核失败只影响"是否放行"，不外抛
        logger.info(
            "[jonex] VLM 覆盖预检的纯文本复核也失败：%s: %s",
            type(exc).__name__, str(exc)[:200],
        )
        return False


async def precheck_vlm_override(bound, *, stage: str = "") -> None:
    """在删除旧数据/开始解析之前，用覆盖模型打一发极小视觉请求。

    Args:
        bound: ``BoundModel``（process 级 VLM 绑定）。None 表示进程没绑定 VLM ——
            此时**不能**静默放过：有覆盖却用不了，用户会以为配置生效了。
        stage: 日志里的阶段名（``reparse_strict`` / ``full`` / ``parse_only``）。

    Raises:
        VlmOverridePrecheckError: 覆盖模型不可用（模型名错、鉴权失败、端点不通、超时）。
    """
    override = (get_vlm_override() or "").strip()
    if not override:
        return
    if bound is None:
        raise VlmOverridePrecheckError(
            f"VLM 覆盖 '{override}' 无法生效：本进程未绑定 VLM（检查 VLM 绑定配置）"
        )

    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "ping"},
            {"type": "image_url", "image_url": {
                "url": f"data:image/png;base64,{_TINY_PNG_B64}",
            }},
        ],
    }]
    timeout = _precheck_timeout()
    try:
        await asyncio.wait_for(
            bound.complete(messages, max_tokens=1, timeout=timeout),
            timeout=timeout + 5,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 覆盖不可用时必须在这里失败
        kind = _classify_precheck_failure(exc)
        # 模型在线、只是这次请求（通常就是预检这张图）被上游拒 → 用纯文本复核。
        # 文本能过就说明"模型可用"，记 warning 放行：否则上游一条图片校验规则，
        # 就能让所有 KB 级 VLM 覆盖永久不可用（2026-12-03 的真实故障）。
        if kind == "request_invalid" and await _text_ping(bound, timeout):
            logger.warning(
                "[jonex] VLM 覆盖 '%s' 的图片预检被上游拒绝（%s），但纯文本调用成功 "
                "→ 判定模型可用、放行（stage=%s，详情：%s）",
                override, type(exc).__name__, stage or "-", str(exc)[:200],
            )
            return
        raise VlmOverridePrecheckError(
            f"VLM 覆盖 '{override}' 预检失败（stage={stage or '-'}）："
            f"{type(exc).__name__}: {str(exc)[:200]}"
        ) from exc
    logger.info("[jonex] VLM 覆盖预检通过：%s（stage=%s）", override, stage or "-")


def guard_vlm_degraded(total: int, degraded: Optional[int] = None, *, stage: str = "") -> None:
    """降级比例护栏：仅在有覆盖且 strict_mode == ``record`` 时判定失败。

    - 无覆盖（未配置 KB 模型）⇒ 完全不介入，行为与改造前一致；
    - ``fail``（reparse_strict）⇒ 旧数据已删，运行期降级只留痕，不判失败；
    - ``record``（full / parse_only）⇒ 比例 > 阈值即失败，避免"任务成功但内容全空"。

    Raises:
        VlmStrictModeError: 降级比例超过阈值。
    """
    override = (get_vlm_override() or "").strip()
    mode = get_vlm_strict_mode()
    if not override or mode != "record":
        return

    total = max(0, int(total or 0))
    counted = get_vlm_degraded_count() if degraded is None else int(degraded)
    if total <= 0 or counted <= 0:
        return

    ratio = counted / total
    threshold = strict_fail_ratio()
    logger.info(
        "[jonex] VLM 降级比例：%d/%d = %.2f（阈值 %.2f，模型=%s，stage=%s）",
        counted, total, ratio, threshold, override, stage or "-",
    )
    if ratio > threshold:
        raise VlmStrictModeError(
            f"VLM_STRICT_MODE: 模型 '{override}' 降级 {counted}/{total}（{ratio:.0%}）"
            f"超过阈值 {threshold:.0%}，任务判失败（stage={stage or '-'}）"
        )


__all__ = [
    "DEFAULT_PRECHECK_TIMEOUT",
    "DEFAULT_STRICT_FAIL_RATIO",
    "PRECHECK_TIMEOUT_ENV",
    "STRICT_RATIO_ENV",
    "VlmOverridePrecheckError",
    "VlmStrictModeError",
    "guard_vlm_degraded",
    "precheck_vlm_override",
    "strict_fail_ratio",
]
