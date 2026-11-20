"""内核级数值清洗（A11 预检裁定 2026-10-12）：自 `domain/span/extractor._finite` 提升。

三处消费（`domain/span/extractor.py` / `domain/audio.py` / `infra/asr.py`）统一
import 本函数 —— 3 行形制保持单源，改口径只有一处。
"""

from __future__ import annotations

import math


def finite(v: object) -> float | None:
    """有限数值 → float；bool / 非数值 / NaN / ±Inf → None。"""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None
