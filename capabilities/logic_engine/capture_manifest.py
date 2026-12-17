"""审查快照 manifest：键布局、哈希与字段装配（执行计划 §3.3）。

纯函数：不读库、不碰对象存储，便于单测与跨进程复算。
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Optional

#: v3：审核事实目录由 ontology 生成并完整冻结在 manifest，不再从领域包 schema 重建。
MANIFEST_VERSION = "review-snapshot-v3"

#: 快照里必须固定的语义侧指纹（来自 OntologySemanticContext）
SEMANTIC_FINGERPRINTS = (
    "semantic_fingerprint",
    "schema_fingerprint",
    "axiom_fingerprint",
    "rule_fingerprint",
    "synonym_fingerprint",
    "tool_binding_fingerprint",
    "source_mapping_fingerprint",
)


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def input_object_key(
    *, tenant_id: str, knowledge_base_id: str, snapshot_id: str, document_id: str, file_name: str = "",
) -> str:
    """review-owned 输入副本的键。每次都新（含 snapshot_id），天然不撞。"""
    _, ext = os.path.splitext(file_name or "")
    suffix = ext if ext and len(ext) <= 10 else ""
    return (
        f"review-input/{tenant_id}/{knowledge_base_id}/{snapshot_id}/"
        f"{document_id}/source{suffix}"
    )


def build_manifest(
    *,
    tenant_id: str,
    knowledge_base_id: str,
    batch_id: str,
    job_id: str,
    semantic: dict,
    catalog: Optional[dict] = None,
    package: Optional[dict] = None,
    ruleset: Optional[dict] = None,
    review_profile_fingerprint: str = "",
    documents: Optional[list[str]] = None,
    runtime: Optional[dict] = None,
) -> dict:
    """装配快照 manifest。缺哪一块就留空字符串，不编造。"""
    fingerprints = {key: str(semantic.get(key) or "") for key in SEMANTIC_FINGERPRINTS}
    return {
        "manifest_version": MANIFEST_VERSION,
        "tenant_id": tenant_id,
        "knowledge_base_id": knowledge_base_id,
        "batch_id": batch_id,
        "job_id": job_id,
        "semantic_context": {
            **fingerprints,
            "fact_catalog_hash": str((catalog or {}).get("hash") or ""),
            "canonicalizer_version": str(semantic.get("canonicalizer_version") or ""),
            # 只读增强解释要用：本体规模（公理/规则/同义词/工具绑定各多少条）
            "counts": semantic.get("counts") or {},
        },
        "review_fact_catalog": catalog or {},
        "domain_package": {
            "package_id": (package or {}).get("id"),
            "package_version": (package or {}).get("package_version"),
            "content_hash": (package or {}).get("content_hash"),
            "constants": (package or {}).get("constants") or {},
        },
        "ruleset": {
            "ruleset_id": (ruleset or {}).get("id"),
            "ruleset_hash": (ruleset or {}).get("hash"),
            # 冻结规则集本体与所属领域：只记 id/hash 时，执行与回放仍会去读「当前的」规制，
            # 期间一旦有人改规制并发布，同一快照就能评出两套结论。
            "scope": (ruleset or {}).get("scope") or "",
            "payload": (ruleset or {}).get("payload") or {},
            # 解析摘要（来源数 / 规则数 / 每条规则的来源）必须冻结：
            # 少了它，报告和文件详情只能说"有 N 条规则"，说不出"来自哪几份规制"。
            "resolved": (ruleset or {}).get("resolved") or {},
            # 适用范围版本同样要冻结：历史 plan 按 revision id 直读，不看 active 状态
            "applicability_revision": (ruleset or {}).get("applicability_revision") or {},
            # 文档分类快照：每条规则是否适用于这份文档，取决于它
            "document_classifications": (ruleset or {}).get("document_classifications") or [],
            # 计划集合：权威记录在 logic_document_rule_plans，这里只放校验用的指针
            "resolved_ruleset_release_id": (ruleset or {}).get("resolved_ruleset_release_id") or "",
            "applicability_revision_id": (ruleset or {}).get("applicability_revision_id") or "",
            "plan_count": (ruleset or {}).get("plan_count"),
            "plan_set_hash": (ruleset or {}).get("plan_set_hash") or "",
            "plan_ids": (ruleset or {}).get("plan_ids") or [],
        },
        "review_profile_fingerprint": review_profile_fingerprint,
        "documents": sorted(documents or []),
        "runtime": runtime or {},
    }


def manifest_sha256(manifest: dict) -> str:
    return hashlib.sha256(_canonical(manifest).encode("utf-8")).hexdigest()


def review_profile_fingerprint(
    *, package: Optional[dict], ruleset: Optional[dict], catalog: Optional[dict] = None,
    reader_profiles: Optional[list[dict]] = None,
) -> str:
    """审查侧配置指纹：领域包 + 规则集 + reader profiles 的规范化哈希。"""
    payload = {
        "version": MANIFEST_VERSION,
        "package": {
            "id": (package or {}).get("id"),
            "package_version": (package or {}).get("package_version"),
            "content_hash": (package or {}).get("content_hash"),
            "constants": (package or {}).get("constants") or {},
        },
        "catalog": {
            "version": (catalog or {}).get("version"),
            "hash": (catalog or {}).get("hash"),
        },
        "ruleset": {"id": (ruleset or {}).get("id"), "hash": (ruleset or {}).get("hash")},
        "reader_profiles": sorted(
            [
                {
                    "id": item.get("id"),
                    "kb_tool_id": item.get("kb_tool_id"),
                    "prompt_hash": item.get("prompt_hash"),
                    "params": item.get("params"),
                    "completion_policy": item.get("completion_policy"),
                }
                for item in (reader_profiles or [])
            ],
            key=lambda entry: str(entry.get("id")),
        ),
    }
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()
