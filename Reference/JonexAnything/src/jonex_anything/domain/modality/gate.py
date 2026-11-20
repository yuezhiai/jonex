"""成本闸（spec §5.4 / D7）：决定某张图值不值得调 VLM。

**只有长宽比一条判据**，阈值是实测校准的，不是拍的（P2 spec §7.4 的规矩）。
三条被否掉的判据与理由见 `tests/test_modality_gate.py` 的模块 docstring。
"""

from __future__ import annotations

import io

from PIL import Image

# 实测校准（真实文档 306 张模态目标图，spec §6.4）：
#   ar > 10 或 < 0.1 → 23/306（7.5%），全是分割横线（实测 ar 到 28.0）
#   chart 40 张的 ar ∈ [1.06, 2.31] —— 阈值离它最近的边界还有 4 倍余量
MAX_ASPECT_RATIO = 10.0
MIN_ASPECT_RATIO = 0.1


def read_dimensions(raw: bytes) -> tuple[int, int] | None:
    """读 `(宽, 高)`；读不出返回 `None`。

    **不抛异常**：格式不认识、字节被截断、对面哪天换了个我们没见过的编码 ——
    这些都是**单张图的问题**，调用方据 `None` 跳过该图即可，绝不能把整批带崩。
    `Image.open` 是惰性的，尺寸在 `open` 时就定，不需要 `load()` 全解。
    """
    try:
        with Image.open(io.BytesIO(raw)) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001 —— 任何解码失败都是「读不出」，见 docstring
        return None


def is_layout_artifact(width: int, height: int) -> bool:
    """极端长宽比 ⇒ 版式线 / 装饰条，跳过（**不上传、不调 VLM**）。

    边界是**严格大于 / 小于**：`ar == 10.0` 不算（`tests/test_modality_gate.py`
    的第一条断言钉住这一点）—— 阈值放宽一点点的代价是可能误伤一张真图表，
    而收紧一点点的代价只是多调几次 VLM，两者不对称。
    """
    if width <= 0 or height <= 0:
        # 非正尺寸是坏数据，不是「版式线」。判 False 让调用方按「读不出」处置，
        # 而不是在这里悄悄把它归类成「有意跳过」—— 两者在计数上必须可区分。
        return False
    ar = width / height
    return ar > MAX_ASPECT_RATIO or ar < MIN_ASPECT_RATIO
