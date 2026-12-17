"""制品序列化与对象键。

格式（与缓存方案 §4.1/§4.4 一致）：

```text
reasoner/v1/tbox/<tbox_hash>/<cache_digest>/
    meta.json
    taxonomy.jsonl.gz      # 每行 ["<sub>", "<super>"]，direct-edge
    unsat_classes.json
    property_table.json
    report.json
```

`cache_digest` 是 cache_key 的 sha256 前 16 位：cache_key 含 `|`、`@` 等字符，
直接当路径既不安全也不好看；保留 digest 便于从对象键反查（meta.json 里写全文）。
"""
from __future__ import annotations

import gzip
import hashlib
import json
from typing import Any, Dict, Iterable, List, Tuple

TAXONOMY_SUFFIX = "taxonomy.jsonl.gz"
UNSAT_SUFFIX = "unsat_classes.json"
PROPERTY_TABLE_SUFFIX = "property_table.json"
REPORT_SUFFIX = "report.json"
META_SUFFIX = "meta.json"


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def serialize_taxonomy(edges: Iterable[Tuple[str, str]]) -> bytes:
    """direct-edge taxonomy → gzip JSONL（排序去重，输出确定）。"""
    unique = sorted({(str(sub), str(sup)) for sub, sup in edges})
    text = "".join(_canonical_json([sub, sup]) + "\n" for sub, sup in unique)
    return gzip.compress(text.encode("utf-8"), mtime=0)


def deserialize_taxonomy(blob: bytes) -> List[Tuple[str, str]]:
    text = gzip.decompress(blob).decode("utf-8")
    result: List[Tuple[str, str]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        sub, sup = json.loads(line)
        result.append((sub, sup))
    return result


def serialize_json(payload: Any) -> bytes:
    return _canonical_json(payload).encode("utf-8")


def parse_json(blob: bytes) -> Any:
    return json.loads(blob.decode("utf-8"))


def cache_digest(cache_key: str) -> str:
    return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]


def artifact_keys(tbox_hash: str, cache_key: str) -> Dict[str, str]:
    base = f"reasoner/v1/tbox/{tbox_hash}/{cache_digest(cache_key)}/"
    return {
        "taxonomy": base + TAXONOMY_SUFFIX,
        "unsat": base + UNSAT_SUFFIX,
        "property_table": base + PROPERTY_TABLE_SUFFIX,
        "report": base + REPORT_SUFFIX,
        "meta": base + META_SUFFIX,
    }


__all__ = [
    "artifact_keys",
    "cache_digest",
    "deserialize_taxonomy",
    "parse_json",
    "serialize_json",
    "serialize_taxonomy",
]
