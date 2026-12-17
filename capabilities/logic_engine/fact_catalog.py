"""Ontology-derived review fact catalog.

The KB ontology is the sole source of review facts. Domain packages no longer own a
parallel JSON schema. A catalog is a deterministic projection of active ontology
entities, attributes and relations, then frozen into each review snapshot.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, Optional

from jonex_core.common.exceptions import InvalidParameterError

CATALOG_VERSION = "ontology-fact-catalog-v2"

_TYPE_MAP = {
    "integer": "number",
    "number": "number",
    "float": "number",
    "double": "number",
    "boolean": "boolean",
    "bool": "boolean",
    "string": "string",
    "text": "string",
    "enum": "string",
    "date": "date",
    "datetime": "date",
}


def normalize_value_type(raw: Any) -> str:
    value = str(raw or "string").strip().lower()
    return _TYPE_MAP.get(value, "string")


def _active(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    return str(item.get("status") or "active").strip().lower() == "active"


def _name(value: object) -> str:
    return str(value or "").strip()


def _entity_path(entity: str) -> str:
    return f"entity.{entity}"


def _attribute_path(entity: str, attribute: str) -> str:
    return f"entity.{entity}.{attribute}"


def _relation_path(relation: str) -> str:
    return f"relation.{relation}"


@dataclass(frozen=True)
class FactEntry:
    path: str
    value_type: str
    title: str = ""
    origin: str = "ontology"
    ontology_kind: str = "attribute"  # entity | attribute | relation
    entity: str = ""
    attribute: str = ""
    relation: str = ""

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "value_type": self.value_type,
            "title": self.title,
            "origin": self.origin,
            "ontology_kind": self.ontology_kind,
            "entity": self.entity,
            "attribute": self.attribute,
            "relation": self.relation,
        }


@dataclass(frozen=True)
class FactCatalog:
    entries: tuple[FactEntry, ...]
    hash: str
    version: str = CATALOG_VERSION

    def get(self, path: str) -> Optional[FactEntry]:
        return next((entry for entry in self.entries if entry.path == path), None)

    def allowed_paths(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.entries)

    def subset(self, paths) -> "FactCatalog":
        """只保留给定路径的子目录（缺口补抽时用：prompt 里只出现要它找的字段）。

        子目录的 hash 由内容重算，不会伪装成原目录 —— 它只用于构造 prompt，
        不参与快照冻结或目录比对。
        """
        wanted = {str(path) for path in paths or ()}
        entries = tuple(entry for entry in self.entries if entry.path in wanted)
        raw = json.dumps(
            [entry.to_dict() for entry in entries],
            ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
        )
        return FactCatalog(
            entries=entries,
            hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            version=self.version,
        )

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "hash": self.hash,
            "entries": [entry.to_dict() for entry in self.entries],
        }

    @classmethod
    def from_dict(cls, raw: object) -> "FactCatalog":
        if not isinstance(raw, dict):
            raise InvalidParameterError(message="冻结事实目录必须是对象")
        if raw.get("version") != CATALOG_VERSION:
            raise InvalidParameterError(
                message=f"不支持的冻结事实目录版本: {raw.get('version')!r}",
            )
        entries: list[FactEntry] = []
        for item in raw.get("entries") or []:
            if not isinstance(item, dict):
                raise InvalidParameterError(message="冻结事实目录条目必须是对象")
            path = _name(item.get("path"))
            if not path:
                raise InvalidParameterError(message="冻结事实目录条目缺少 path")
            entries.append(FactEntry(
                path=path,
                value_type=normalize_value_type(item.get("value_type")),
                title=_name(item.get("title")),
                origin=_name(item.get("origin")) or "ontology",
                ontology_kind=_name(item.get("ontology_kind")) or "attribute",
                entity=_name(item.get("entity")),
                attribute=_name(item.get("attribute")),
                relation=_name(item.get("relation")),
            ))
        catalog = _catalog(tuple(sorted(entries, key=lambda entry: entry.path)))
        if raw.get("hash") and str(raw["hash"]) != catalog.hash:
            raise InvalidParameterError(message="冻结事实目录 hash 不一致")
        return catalog


def _catalog(entries: tuple[FactEntry, ...]) -> FactCatalog:
    payload = {
        "version": CATALOG_VERSION,
        "entries": [
            [
                entry.path,
                entry.value_type,
                entry.origin,
                entry.ontology_kind,
                entry.entity,
                entry.attribute,
                entry.relation,
            ]
            for entry in entries
        ],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return FactCatalog(
        entries=entries,
        hash=hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    )


def build_fact_catalog(ontology_schema: object) -> FactCatalog:
    """Project active ontology definitions into review facts.

    Paths use ontology canonical names, never display names:

    - ``entity.<Entity>``: whether an entity instance is present;
    - ``entity.<Entity>.<attribute>``: scalar attribute value;
    - ``relation.<Relation>``: whether a declared source→target relation is present.

    Display names affect reader labels only. Renaming a display label therefore does
    not invalidate rules or snapshots.
    """
    schema = ontology_schema if isinstance(ontology_schema, dict) else {}
    entries: list[FactEntry] = []
    seen: set[str] = set()

    def add(entry: FactEntry) -> None:
        if entry.path in seen:
            raise InvalidParameterError(message=f"ontology fact path 重复: {entry.path}")
        seen.add(entry.path)
        entries.append(entry)

    for entity in schema.get("entity_types") or []:
        if not _active(entity):
            continue
        entity_name = _name(entity.get("name"))
        if not entity_name:
            continue
        entity_title = _name(entity.get("display_name")) or entity_name
        add(FactEntry(
            path=_entity_path(entity_name),
            value_type="boolean",
            title=entity_title,
            ontology_kind="entity",
            entity=entity_name,
        ))
        # 属性没有独立生命周期：实体 active 就全部进目录。
        # KB 的 compiled schema 保存白名单里没有属性的 status 字段（实体/关系有），
        # 在这里判它只会得到一个永远为真的分支，还让"属性停用"看起来可行、实际静默无效。
        # 要下线某个事实：删属性，或停用所属实体。
        for attribute in entity.get("attributes") or []:
            attribute_name = _name(attribute.get("name"))
            if not attribute_name:
                continue
            attribute_title = _name(attribute.get("display_name")) or f"{entity_title}.{attribute_name}"
            add(FactEntry(
                path=_attribute_path(entity_name, attribute_name),
                value_type=normalize_value_type(
                    attribute.get("x-value-type") or attribute.get("type"),
                ),
                title=attribute_title,
                ontology_kind="attribute",
                entity=entity_name,
                attribute=attribute_name,
            ))

    for relation in schema.get("relation_types") or []:
        if not _active(relation):
            continue
        relation_name = _name(relation.get("name"))
        if not relation_name:
            continue
        add(FactEntry(
            path=_relation_path(relation_name),
            value_type="boolean",
            title=_name(relation.get("display_name")) or relation_name,
            ontology_kind="relation",
            relation=relation_name,
        ))

    return _catalog(tuple(sorted(entries, key=lambda entry: entry.path)))


def diff_fact_catalogs(old_ontology_schema: object, new_ontology_schema: object) -> dict:
    old_catalog = build_fact_catalog(old_ontology_schema)
    new_catalog = build_fact_catalog(new_ontology_schema)
    old_entries = {entry.path: entry for entry in old_catalog.entries}
    new_entries = {entry.path: entry for entry in new_catalog.entries}
    return {
        "old_hash": old_catalog.hash,
        "new_hash": new_catalog.hash,
        "added": [new_entries[path].to_dict() for path in sorted(set(new_entries) - set(old_entries))],
        "removed": [old_entries[path].to_dict() for path in sorted(set(old_entries) - set(new_entries))],
        "type_changed": [
            {
                "path": path,
                "old_type": old_entries[path].value_type,
                "new_type": new_entries[path].value_type,
            }
            for path in sorted(set(old_entries) & set(new_entries))
            if old_entries[path].value_type != new_entries[path].value_type
        ],
        "counts": {
            "old": len(old_entries),
            "new": len(new_entries),
            "added": len(set(new_entries) - set(old_entries)),
            "removed": len(set(old_entries) - set(new_entries)),
            "type_changed": sum(
                old_entries[path].value_type != new_entries[path].value_type
                for path in set(old_entries) & set(new_entries)
            ),
        },
    }


def referenced_fact_paths(ruleset_payload: dict) -> set[str]:
    """规则集真正用到的事实路径（check / when 的 args + evidence）。

    抽取侧据此判断「哪些事实缺失值得花一次模型调用」：规则没引用的路径，
    抽到了也不会影响判定，不值得为它付钱。
    """
    paths: set[str] = set()

    def _walk(check: dict) -> None:
        for arg in (check or {}).get("args") or []:
            if isinstance(arg, dict) and arg.get("fact"):
                paths.add(str(arg["fact"]))
        for child in (check or {}).get("checks") or []:
            _walk(child)

    rules = (ruleset_payload or {}).get("rules") or (ruleset_payload or {}).get("rule_set") or []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        _walk(rule.get("check") or {})
        for condition in rule.get("when") or []:
            _walk(condition or {})
        paths.update(str(item) for item in (rule.get("evidence") or []) if item)
    return paths


__all__ = [
    "CATALOG_VERSION",
    "FactCatalog",
    "FactEntry",
    "build_fact_catalog",
    "diff_fact_catalogs",
    "normalize_value_type",
    "referenced_fact_paths",
]
