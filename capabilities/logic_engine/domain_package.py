"""Schema-free domain package and baseline regulation YAML loaders.

A domain package carries the review scope's constants only. Two things deliberately
live elsewhere:

- the review fact vocabulary: the KB ontology (projected at snapshot time)
- the fact-extraction profile: the execution side (deterministic reader first, model
  only for gaps), because it is an execution concern, not a per-scope declaration
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

import yaml
from jonex_core.common.exceptions import InvalidParameterError

from .ruleset_ir import RuleSet, load_ruleset


class DomainPackageError(InvalidParameterError):
    """Domain package or baseline regulation YAML is invalid."""


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DomainPackage:
    scope: str
    package_version: int
    constants: dict
    content_hash: str
    #: 领域显示名称（可选；空则展示时回落 scope）
    name: str = ""

    def to_dict(self) -> dict:
        return {
            "scope": self.scope,
            "name": self.name,
            "package_version": self.package_version,
            "content_hash": self.content_hash,
            "constants": self.constants,
        }


def load_domain_package(
    text: str, *, default_scope: str = "", default_name: str = "",
) -> DomainPackage:
    """Parse a schema-free ``package.yaml``.

    Three fields are intentionally rejected:

    - ``schema`` / ``extensions``: they would reintroduce a second fact vocabulary
      beside the KB ontology
    - ``reader``: extraction profile is an execution concern (deterministic reader
      first, model only for gaps). It used to be declared here while the executor read
      an env var, so the field looked effective and did nothing
    """
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise DomainPackageError(message=f"package.yaml 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise DomainPackageError(message="package.yaml 顶层必须是对象")
    unsupported = sorted(key for key in ("schema", "extensions") if key in raw)
    if unsupported:
        raise DomainPackageError(
            message="领域包不再定义审核事实，移除字段: " + ", ".join(unsupported),
        )
    if "reader" in raw:
        raise DomainPackageError(
            message="领域包不再定义事实抽取档位，移除字段: reader",
            details={"hint": "抽取档位由执行侧决定：确定性 reader 起底，关键事实缺失时才补模型抽取"},
        )
    scope = str(raw.get("scope") or default_scope or "").strip()
    if not scope:
        raise DomainPackageError(message="package.yaml 缺少 scope")
    try:
        package_version = int(raw.get("package_version") or raw.get("version") or 1)
    except (TypeError, ValueError) as exc:
        raise DomainPackageError(message="package_version 必须是整数") from exc
    if package_version < 1:
        raise DomainPackageError(message="package_version 必须 >= 1")
    constants = raw.get("constants") or {}
    if not isinstance(constants, dict):
        raise DomainPackageError(message="constants 必须是对象")
    content_hash = _canonical_hash({
        "scope": scope,
        "constants": constants,
    })
    return DomainPackage(
        scope=scope,
        name=str(raw.get("name") or default_name or "").strip(),
        package_version=package_version,
        constants=constants,
        content_hash=content_hash,
    )


def load_regulation_yaml(text: str) -> RuleSet:
    """Parse ``rules.yaml`` into the RuleSet IR."""
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise DomainPackageError(message=f"rules.yaml 解析失败: {exc}") from exc
    if not isinstance(raw, dict):
        raise DomainPackageError(message="rules.yaml 顶层必须是对象")
    rules = raw.get("rules")
    if not isinstance(rules, list) or not rules:
        raise DomainPackageError(message="rules.yaml 缺少 rules（非空数组）")
    header = raw.get("rule_set") if isinstance(raw.get("rule_set"), dict) else {}
    payload = {
        "id": str(header.get("id") or raw.get("id") or "regulation"),
        "version": int(header.get("version") or raw.get("version") or 1),
        "status": str(header.get("status") or raw.get("status") or "draft"),
        "rules": rules,
    }
    try:
        return load_ruleset(payload)
    except InvalidParameterError as exc:
        raise DomainPackageError(message=f"rules.yaml 不合法: {exc.message}") from exc
