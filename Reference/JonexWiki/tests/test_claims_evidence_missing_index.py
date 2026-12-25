"""ClaimsEvidence must tolerate a publication without claims/index.jsonl.

The claims index is optional in a published wiki bundle. Missing index means
"no claim evidence"; it must not crash later reads. A declared but corrupt
index still raises, and the legacy claims.jsonl is never used as fallback.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pydantic
import pytest

if not hasattr(pydantic, "model_validator"):
    pytest.skip(
        "JonexWiki requires pydantic v2; run engine tests with its own environment",
        allow_module_level=True,
    )

from jonex_wiki.domain.reading.claims_evidence import ClaimsEvidence


class _View:
    tenant_id = "tenant-demo"
    context_id = "kb-demo"

    def __init__(self, root: Path, hashes: dict[str, str]) -> None:
        self._dir = root
        self._hashes = dict(hashes)

    def list_entries(self, prefix: str = "") -> list[str]:
        return sorted(path for path in self._hashes if path.startswith(prefix))

    def read_bytes(self, path: str) -> bytes:
        return (self._dir / path).read_bytes()

    def verified_file_path(self, path: str) -> str:
        target = self._dir / path
        actual = hashlib.sha256(target.read_bytes()).hexdigest()
        if actual != self._hashes.get(path):
            raise ValueError(f"bundle artifact checksum mismatch: {path}")
        return str(target)


def _base_files() -> dict[str, str]:
    return {
        "query/resources.json": json.dumps(
            {
                "objects": [{
                    "document_id": "doc-1",
                    "kind": "document",
                    "label": "示例文档",
                }],
                "evidence": [],
            },
            ensure_ascii=False,
        ),
        "sources/registry.json": json.dumps(
            {
                "sources": [{
                    "source_id": "doc-1",
                    "document_id": "doc-1",
                    "title": "示例文档",
                }]
            },
            ensure_ascii=False,
        ),
        "sources/articles/doc-1.md": "# 示例文档\n\n这是示例正文内容，用于检索测试。",
    }


def _write_view(
    root: Path,
    files: dict[str, str],
    *,
    overrides: dict[str, str] | None = None,
) -> _View:
    hashes: dict[str, str] = {}
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        hashes[name] = hashlib.sha256(content.encode()).hexdigest()
    hashes.update(overrides or {})
    return _View(root, hashes)


def test_missing_claims_index_initializes_empty_evidence_maps(tmp_path):
    view = _write_view(tmp_path, _base_files())

    evidence = ClaimsEvidence(view, None)

    assert evidence.first_claim == {}
    assert evidence.bridges == {}
    assert evidence.references == {}
    # Paths that previously raised AttributeError remain callable.
    assert isinstance(evidence.search_menu("这份文档讲了什么"), list)
    assert isinstance(evidence.collect("这份文档讲了什么"), list)


def test_legacy_claims_jsonl_is_not_used_as_fallback(tmp_path):
    files = _base_files()
    files["claims.jsonl"] = json.dumps(
        {
            "record_id": "legacy-1",
            "proposition": "旧格式声明",
            "source_locations": [{
                "source_id": "doc-1",
                "status": "located",
                "start_char": 0,
                "end_char": 4,
            }],
        },
        ensure_ascii=False,
    ) + "\n"
    view = _write_view(tmp_path, files)

    evidence = ClaimsEvidence(view, None)

    assert evidence.first_claim == {}
    assert evidence.rankings["claim"].items == []


def test_declared_index_checksum_mismatch_still_raises(tmp_path):
    files = _base_files()
    files["claims/index.jsonl"] = '{"record_id": "r1"}\n'
    view = _write_view(
        tmp_path,
        files,
        overrides={"claims/index.jsonl": "0" * 64},
    )

    with pytest.raises(ValueError, match="checksum"):
        ClaimsEvidence(view, None)


def test_declared_index_invalid_json_still_raises(tmp_path):
    files = _base_files()
    files["claims/index.jsonl"] = "{not-json\n"
    view = _write_view(tmp_path, files)

    with pytest.raises(json.JSONDecodeError):
        ClaimsEvidence(view, None)
