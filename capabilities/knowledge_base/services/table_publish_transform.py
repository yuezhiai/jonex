# -*- coding: utf-8 -*-
"""[兼容转发] 表格受控转换已迁到内核，供 KB 发布与 RAG 入库共用。

实现与测试口径见
`jonex_core/capability/atomic/rag/table_publish_transform.py`；
本文件只保留原 import 路径，避免 KB 服务与既有测试大范围改 import。
"""
from __future__ import annotations

from jonex_core.capability.atomic.rag.table_publish_transform import *  # noqa: F401,F403
from jonex_core.capability.atomic.rag.table_publish_transform import (  # noqa: F401
    CONVERTIBLE_REASONS,
    PUBLISH_MAX_CELLS,
    PUBLISH_MAX_COLS,
    PUBLISH_MAX_ROWS,
    PublishTableError,
    normalize_transform,
    prepare_publish_document,
    suggest_transpose,
    suggest_unit,
    transform_document,
)
