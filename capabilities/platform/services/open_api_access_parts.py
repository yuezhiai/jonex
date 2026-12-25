"""兼容转发层：实现已上移到 ``jonex_core.common.open_api_access_parts``。

新代码请直接 import 内核模块；本文件仅保留既有 import 路径不中断。
"""
from __future__ import annotations

from jonex_core.common.open_api_access_parts import (
    __all__,
    build_access_payload,
)
