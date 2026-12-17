"""本体语义的规范化与指纹：唯一实现点（执行计划 §4.4 / 统一方案 §2.4）。

两条链路都要算「同一份语义的指纹」：

- lightrag 推理链：`resolve_reasoning_context()`（schema + active axioms）
- jonex_logic 审查：`resolve_ontology_semantic_context()`（再加规则/同义词/工具绑定）

算法只要分叉成两份，同一 KB 就会算出两个指纹、历史快照再也解释不清。
所以投影与哈希都收在这里，两侧只调用、不复制。

投影刻意只取语义字段（名称/状态/类型/约束/公理键），不取时间戳、updated_at 之类
与语义无关的字段 —— 否则改个描述就会让指纹漂移。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Iterable, Optional

#: 规范化算法版本：投影字段或排序规则一改就必须升版本，否则旧快照无法复算。
CANONICALIZER_VERSION = "osc-v2"


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )


def sha256_of(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def schema_projection(schema: Optional[dict]) -> dict:
    """schema 的语义投影：只有会改变推理结果的字段才进指纹。"""
    data = schema if isinstance(schema, dict) else {}
    return {
        "schema_version": data.get("schema_version"),
        "source_hash": data.get("source_hash"),
        "sources": data.get("sources"),
        "entities": [
            [
                e.get("name"),
                e.get("status"),
                e.get("aliases"),
                sorted(str(p) for p in (e.get("parent_codes") or [])),
                [
                    [
                        a.get("name"),
                        sorted(str(p) for p in (a.get("parent_attributes") or [])),
                    ]
                    for a in (e.get("attributes") or [])
                    if isinstance(a, dict)
                ],
            ]
            for e in data.get("entity_types") or []
        ],
        "relations": [
            [
                r.get("name"),
                r.get("status"),
                r.get("source"),
                r.get("target"),
                r.get("source_types"),
                r.get("target_types"),
                r.get("inverse_of"),
            ]
            for r in data.get("relation_types") or []
        ],
        "constraints": [
            [
                c.get("name"),
                c.get("target_type"),
                c.get("target_code"),
                c.get("constraint_type"),
                c.get("enabled"),
            ]
            for c in data.get("constraints") or []
        ],
    }


def axiom_projection(axioms: Iterable[dict]) -> list:
    """公理投影：只取键、内容修订与内容哈希（标题/描述不影响判定）。"""
    return [
        [a.get("axiom_key"), a.get("content_revision"), a.get("content_hash")]
        for a in axioms or []
    ]


def schema_fingerprint(schema: Optional[dict]) -> str:
    return sha256_of({"version": CANONICALIZER_VERSION, "schema": schema_projection(schema)})


def axiom_fingerprint(axioms: Iterable[dict]) -> str:
    return sha256_of({"version": CANONICALIZER_VERSION, "axioms": axiom_projection(axioms)})
