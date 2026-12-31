# -*- coding:utf-8 -*-
"""「更新模型」：文档行操作 → Ontology Builder 再解析 → 草稿 → 人工确认写回 KB schema。

流程（与 Ontology Builder 的 `apps/server/src/kbRefresh` 同契约）：

1. `start`：导出当前 KB compiled schema YAML + 选中文档的已解析切片正文，
   POST `{ONTOLOGY_BUILDER_BASE_URL}/api/kb-refresh/runs`（异步任务，202 + jobId）。
2. `get_status`：轮询 Ontology Builder 任务；远端 done 后**先在本地 dry-run 校验**草稿，
   只有无 errors 才置 `ready`，否则 `invalid`（草稿照样回传，供人看错误）。
3. `apply`：人审确认后，用当前 `schema_version` 做乐观锁，`dry_run=False` 导入。

任务表在进程内存里（KB 服务单实例）；服务重启丢任务只会让前端重新发起，
不写任何中间态到数据库。
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import inspect
import json
import os
import time
import uuid
from typing import Any, Optional, Protocol

import httpx
import yaml

from jonex_core.common.exceptions import (
    JonexException,
    ResourceConflictError,
    ResourceNotFoundError,
    ServiceUnavailableError,
    UpstreamServiceError,
)
from jonex_core.common.tenant import require_tenant


DEFAULT_ONTOLOGY_BUILDER_BASE_URL = "http://host.docker.internal:3000"
MODEL_UPDATE_MAX_INPUT_CHARS = 900_000
MODEL_UPDATE_HTTP_TIMEOUT = 30.0
MODEL_UPDATE_MAX_JOBS = 200

_TERMINAL = frozenset({"ready", "invalid", "failed", "applied"})
# Ontology Builder kb-refresh 的运行态阶段（终态 done/failed 不属于阶段）
_RUNNING_STAGES = frozenset({"queued", "normalizing", "upserting", "projecting", "schema"})


def sign_kb_refresh_token(
    tenant_id: str, secret: str, *, now_ms: Optional[int] = None,
) -> str:
    """与 Ontology Builder `kbRefresh/auth.ts` 同构的 HMAC 服务令牌。"""
    issued_at = int(now_ms if now_ms is not None else time.time() * 1000)
    payload = json.dumps(
        {"tenantId": tenant_id, "issuedAt": issued_at},
        separators=(",", ":"),
    ).encode("utf-8")
    payload_part = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
    signature = hmac.new(
        secret.encode("utf-8"), payload_part.encode("ascii"), hashlib.sha256,
    ).digest()
    signature_part = base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")
    return f"{payload_part}.{signature_part}"


class JsonTransport(Protocol):
    async def post_json(
        self, url: str, payload: dict, *, headers: Optional[dict] = None,
    ) -> dict: ...
    async def get_json(
        self, url: str, *, headers: Optional[dict] = None,
    ) -> dict: ...


class HttpxTransport:
    """最小 JSON 传输；测试注入假实现，生产走 httpx。"""

    def __init__(self, timeout: float = MODEL_UPDATE_HTTP_TIMEOUT):
        self._timeout = timeout

    async def post_json(
        self, url: str, payload: dict, *, headers: Optional[dict] = None,
    ) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(url, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise ServiceUnavailableError(
                message=f"Ontology Builder 服务不可达: {exc}",
            ) from exc
        return self._decode(url, resp)

    async def get_json(
        self, url: str, *, headers: Optional[dict] = None,
    ) -> dict:
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise ServiceUnavailableError(
                message=f"Ontology Builder 服务不可达: {exc}",
            ) from exc
        return self._decode(url, resp)

    @staticmethod
    def _decode(url: str, resp: httpx.Response) -> dict:
        if resp.status_code >= 400:
            detail = resp.text[:500]
            raise UpstreamServiceError(
                message=f"Ontology Builder 返回 {resp.status_code}: {detail}",
            )
        try:
            data = resp.json()
        except ValueError as exc:
            raise UpstreamServiceError(message="Ontology Builder 返回了非 JSON 响应") from exc
        if not isinstance(data, dict):
            raise UpstreamServiceError(message="Ontology Builder 返回了意外形状的响应")
        return data


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _draft_schema_from_yaml(yaml_text: str) -> Optional[dict]:
    """把更新模型草稿 YAML 转成用于 diff 的 compiled 形状（失败返回 None）。"""
    try:
        raw = yaml.safe_load(yaml_text)
    except yaml.YAMLError:
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("format") == "jonex-ontology-exchange" or raw.get("version") == 3:
        try:
            from jonex_core.common.ontology_exchange_v3 import parse_exchange_v3
            from .ontology_exchange_adapter import apply_exchange_v3_package

            pkg, _ = parse_exchange_v3(raw)
            if pkg is None:
                return None
            mapped = apply_exchange_v3_package(pkg)
            return {
                "entity_types": mapped["entity_types"],
                "relation_types": mapped["relation_types"],
                "constraints": mapped["constraints"],
            }
        except Exception:  # noqa: BLE001 — diff 只是辅助展示
            return None
    try:
        from jonex_core.common.ontology_yaml import parse_yaml

        doc, validation = parse_yaml(yaml_text)
        if doc is None or not validation.ok:
            return None
    except Exception:  # noqa: BLE001
        return None
    entities: list[dict] = []
    for entity in doc.entity_types:
        attributes = [{
            "name": attr.name,
            "display_name": attr.display_name or attr.name,
            "description": attr.description or "",
            "type": attr.type,
            "required": bool(attr.required),
            "is_primary_key": bool(attr.is_primary_key),
        } for attr in entity.attributes]
        entities.append({
            "name": entity.name,
            "display_name": entity.display_name or entity.name,
            "description": entity.description or "",
            "aliases": list(entity.aliases or []),
            "status": entity.status or "active",
            "extraction_skills": getattr(entity, "extraction_skills", None),
            "attributes": attributes,
        })
    relations = [{
        "name": rel.name,
        "display_name": rel.display_name or rel.name,
        "description": rel.description or "",
        "aliases": list(rel.aliases or []),
        "source": rel.source,
        "target": rel.target,
        "cardinality": rel.cardinality or "custom",
        "inverse_of": rel.inverse_of,
        "source_types": list(rel.source_types or []),
        "target_types": list(rel.target_types or []),
        "status": rel.status or "active",
    } for rel in doc.relation_types]
    constraints: list[dict] = []
    for item in doc.constraints:
        if item.relation:
            target_type, target_code = "relation", item.relation
        elif item.entity and item.attribute:
            target_type, target_code = "attribute", f"{item.entity}.{item.attribute}"
        elif item.entity:
            target_type, target_code = "entity", item.entity
        else:
            continue
        constraints.append({
            "name": f"{item.type}:{target_code}",
            "target_type": target_type,
            "target_code": target_code,
            "constraint_type": item.type,
            "severity": item.severity or "warning",
            "expression": item.expression or "",
            "suggestion": item.suggestion or "",
            "enabled": item.enabled is not False,
            **({"min": item.raw.get("min")} if isinstance(item.raw, dict) and item.raw.get("min") is not None else {}),
            **({"max": item.raw.get("max")} if isinstance(item.raw, dict) and item.raw.get("max") is not None else {}),
        })
    return {
        "entity_types": entities,
        "relation_types": relations,
        "constraints": constraints,
    }


def _entity_signature(entity: dict) -> dict:
    attributes = {}
    for attr in entity.get("attributes") or []:
        if not isinstance(attr, dict) or not attr.get("name"):
            continue
        attributes[str(attr["name"])] = {
            "type": attr.get("type") or "string",
            "required": bool(attr.get("required")),
            "is_primary_key": bool(attr.get("is_primary_key") or attr.get("primary_key")),
            "display_name": attr.get("display_name") or attr.get("name"),
            "description": attr.get("description") or "",
            "enum_values": list(attr.get("enum_values") or []),
        }
    return {
        "display_name": entity.get("display_name") or entity.get("name"),
        "description": entity.get("description") or "",
        "aliases": list(entity.get("aliases") or []),
        "status": entity.get("status") or "active",
        "extraction_skills": entity.get("extraction_skills"),
        "attributes": attributes,
    }


def _relation_signature(relation: dict) -> dict:
    return {
        "display_name": relation.get("display_name") or relation.get("name"),
        "description": relation.get("description") or "",
        "aliases": list(relation.get("aliases") or []),
        "source": relation.get("source"),
        "target": relation.get("target"),
        "cardinality": relation.get("cardinality") or "custom",
        "inverse_of": relation.get("inverse_of") or None,
        "source_types": list(relation.get("source_types") or []),
        "target_types": list(relation.get("target_types") or []),
        "status": relation.get("status") or "active",
    }


def _constraint_signature(item: dict) -> dict:
    return {
        "severity": item.get("severity") or "warning",
        "min": item.get("min"),
        "max": item.get("max"),
        "enabled": item.get("enabled") is not False,
        "expression": item.get("expression") or "",
        "suggestion": item.get("suggestion") or "",
        "prompt_hint": item.get("prompt_hint") or "",
        "description": item.get("description") or "",
    }


def diff_key(action: str, kind: str, name: str) -> str:
    return f"{action}:{kind}:{name}"


def diff_compiled_schema(old_schema: Optional[dict], new_schema: Optional[dict]) -> dict:
    """旧 TBox vs 新草稿的结构化 diff（新增/修改/删除），每项带稳定 key。"""
    old_schema = old_schema or {}
    new_schema = new_schema or {}
    added = {"entities": [], "attributes": [], "relations": [], "constraints": []}
    removed = {"entities": [], "attributes": [], "relations": [], "constraints": []}
    modified: list[dict] = []

    def add_modified(kind: str, name: str, changes: list[str]) -> None:
        modified.append({
            "kind": kind,
            "name": name,
            "changes": changes,
            "key": diff_key("modified", kind, name),
        })

    old_entities = {
        str(e.get("name")): e for e in old_schema.get("entity_types") or []
        if isinstance(e, dict) and e.get("name")
    }
    new_entities = {
        str(e.get("name")): e for e in new_schema.get("entity_types") or []
        if isinstance(e, dict) and e.get("name")
    }
    for name in sorted(set(new_entities) - set(old_entities)):
        added["entities"].append(name)
    for name in sorted(set(old_entities) - set(new_entities)):
        removed["entities"].append(name)
    for name in sorted(set(old_entities) & set(new_entities)):
        old_sig = _entity_signature(old_entities[name])
        new_sig = _entity_signature(new_entities[name])
        scalar_changes = [
            field for field in ("display_name", "description", "aliases", "status", "extraction_skills")
            if old_sig[field] != new_sig[field]
        ]
        if scalar_changes:
            add_modified("entity", name, scalar_changes)
        old_attrs = old_sig["attributes"]
        new_attrs = new_sig["attributes"]
        for attr_name in sorted(set(new_attrs) - set(old_attrs)):
            added["attributes"].append(f"{name}.{attr_name}")
        for attr_name in sorted(set(old_attrs) - set(new_attrs)):
            removed["attributes"].append(f"{name}.{attr_name}")
        for attr_name in sorted(set(old_attrs) & set(new_attrs)):
            if old_attrs[attr_name] != new_attrs[attr_name]:
                attr_changes = [
                    field for field in old_attrs[attr_name]
                    if old_attrs[attr_name][field] != new_attrs[attr_name][field]
                ]
                add_modified("attribute", f"{name}.{attr_name}", attr_changes)

    old_relations = {
        str(r.get("name")): r for r in old_schema.get("relation_types") or []
        if isinstance(r, dict) and r.get("name")
    }
    new_relations = {
        str(r.get("name")): r for r in new_schema.get("relation_types") or []
        if isinstance(r, dict) and r.get("name")
    }
    for name in sorted(set(new_relations) - set(old_relations)):
        added["relations"].append(name)
    for name in sorted(set(old_relations) - set(new_relations)):
        removed["relations"].append(name)
    for name in sorted(set(old_relations) & set(new_relations)):
        old_sig = _relation_signature(old_relations[name])
        new_sig = _relation_signature(new_relations[name])
        changes = [field for field in old_sig if old_sig[field] != new_sig[field]]
        if changes:
            add_modified("relation", name, changes)

    def constraint_key(item: dict) -> str:
        return (
            f"{item.get('constraint_type') or item.get('type') or 'custom'}|"
            f"{item.get('target_type') or ''}|{item.get('target_code') or ''}"
        )

    old_constraints = {
        constraint_key(c): c for c in old_schema.get("constraints") or []
        if isinstance(c, dict) and c.get("target_code")
    }
    new_constraints = {
        constraint_key(c): c for c in new_schema.get("constraints") or []
        if isinstance(c, dict) and c.get("target_code")
    }
    for key in sorted(set(new_constraints) - set(old_constraints)):
        added["constraints"].append(key)
    for key in sorted(set(old_constraints) - set(new_constraints)):
        removed["constraints"].append(key)
    for key in sorted(set(old_constraints) & set(new_constraints)):
        old_sig = _constraint_signature(old_constraints[key])
        new_sig = _constraint_signature(new_constraints[key])
        changes = [field for field in old_sig if old_sig[field] != new_sig[field]]
        if changes:
            add_modified("constraint", key, changes)

    added_count = sum(len(items) for items in added.values())
    removed_count = sum(len(items) for items in removed.values())
    return {
        "added": added,
        "removed": removed,
        "modified": modified,
        "counts": {
            "added": added_count,
            "removed": removed_count,
            "modified": len(modified),
        },
    }


def diff_constraint_key(item: dict) -> str:
    return (
        f"{item.get('constraint_type') or item.get('type') or 'custom'}|"
        f"{item.get('target_type') or ''}|{item.get('target_code') or ''}"
    )


def collect_diff_keys(diff: Optional[dict]) -> list[str]:
    """把 diff 展开为逐项决策 key（与前端 collectDiffKeys 同构）。"""
    out: list[str] = []
    kind_by_bucket = {
        "entities": "entity",
        "attributes": "attribute",
        "relations": "relation",
        "constraints": "constraint",
    }
    for action in ("added", "removed"):
        bucket = (diff or {}).get(action) or {}
        for plural, kind in kind_by_bucket.items():
            for name in bucket.get(plural) or []:
                out.append(diff_key(action, kind, str(name)))
    for item in (diff or {}).get("modified") or []:
        if not isinstance(item, dict) or not item.get("kind") or not item.get("name"):
            continue
        out.append(
            str(item.get("key") or diff_key("modified", str(item["kind"]), str(item["name"])))
        )
    return out


def _attribute_signature(entity_name: str, attr: dict) -> Optional[dict]:
    sig = _entity_signature({"name": entity_name, "attributes": [attr]})
    return sig["attributes"].get(str(attr.get("name")))


def _merge_entity_attributes(
    entity_name: str,
    old_entity: dict,
    draft_entity: dict,
    *,
    approved: set[str],
    key_fn,
) -> list:
    import copy

    old_map = {
        str(a.get("name")): a for a in old_entity.get("attributes") or []
        if isinstance(a, dict) and a.get("name")
    }
    draft_map = {
        str(a.get("name")): a for a in draft_entity.get("attributes") or []
        if isinstance(a, dict) and a.get("name")
    }
    out: list = []
    for name, old_attr in old_map.items():
        full_name = f"{entity_name}.{name}"
        draft_attr = draft_map.get(name)
        if draft_attr is None:
            # 草稿删除了该属性：仅在勾选删除时移除
            if key_fn("removed", "attribute", full_name) in approved:
                continue
            out.append(copy.deepcopy(old_attr))
            continue
        old_sig = _attribute_signature(entity_name, old_attr)
        new_sig = _attribute_signature(entity_name, draft_attr)
        if old_sig != new_sig and key_fn("modified", "attribute", full_name) in approved:
            out.append(copy.deepcopy(draft_attr))
        else:
            out.append(copy.deepcopy(old_attr))
    for name, draft_attr in draft_map.items():
        if name in old_map:
            continue
        full_name = f"{entity_name}.{name}"
        if key_fn("added", "attribute", full_name) in approved:
            out.append(copy.deepcopy(draft_attr))
    return out


def resolve_selected_changes(
    old_schema: Optional[dict],
    draft_schema: Optional[dict],
    approved_keys: list[str],
) -> dict:
    """以旧 TBox 为基线，仅应用已勾选的草稿变更（增量合并，非整份覆盖）。

    - 勾选的新增：追加草稿条目；未勾选不应用；
    - 勾选的修改：只把草稿中该条目已变化的字段/条目写回；未勾选保留旧值；
    - 勾选的删除：移除旧条目；未勾选保留旧 TBox 条目。
    """
    import copy

    old = copy.deepcopy(old_schema or {})
    draft = copy.deepcopy(draft_schema or {})
    # 兼容旧前端把 entities 去复数成 entitie 的 key
    approved = {
        str(key).replace(":entitie:", ":entity:") for key in (approved_keys or [])
    }

    def key(action: str, kind: str, name: str) -> str:
        return diff_key(action, kind, name)

    old_entities = {
        str(e.get("name")): e for e in old.get("entity_types") or []
        if isinstance(e, dict) and e.get("name")
    }
    draft_entities = {
        str(e.get("name")): e for e in draft.get("entity_types") or []
        if isinstance(e, dict) and e.get("name")
    }
    old_relations = {
        str(r.get("name")): r for r in old.get("relation_types") or []
        if isinstance(r, dict) and r.get("name")
    }
    draft_relations = {
        str(r.get("name")): r for r in draft.get("relation_types") or []
        if isinstance(r, dict) and r.get("name")
    }
    old_constraints = {
        diff_constraint_key(c): c for c in old.get("constraints") or []
        if isinstance(c, dict) and c.get("target_code")
    }
    draft_constraints = {
        diff_constraint_key(c): c for c in draft.get("constraints") or []
        if isinstance(c, dict) and c.get("target_code")
    }

    # 1) 实体：保持旧 TBox 顺序，追加勾选的新实体
    merged_entities: list[dict] = []
    for name, old_entity in old_entities.items():
        draft_entity = draft_entities.get(name)
        if draft_entity is None:
            if key("removed", "entity", name) in approved:
                continue
            merged_entities.append(copy.deepcopy(old_entity))
            continue
        merged = copy.deepcopy(old_entity)
        if key("modified", "entity", name) in approved:
            old_sig = _entity_signature(old_entity)
            draft_sig = _entity_signature(draft_entity)
            for field in ("display_name", "description", "aliases", "status", "extraction_skills"):
                if old_sig[field] == draft_sig[field]:
                    continue
                if field in draft_entity:
                    merged[field] = copy.deepcopy(draft_entity[field])
                else:
                    merged.pop(field, None)
        merged["attributes"] = _merge_entity_attributes(
            name,
            old_entity,
            draft_entity,
            approved=approved,
            key_fn=key,
        )
        merged_entities.append(merged)
    for name, draft_entity in draft_entities.items():
        if name in old_entities:
            continue
        if key("added", "entity", name) in approved:
            merged_entities.append(copy.deepcopy(draft_entity))

    # 2) 关系：保持旧顺序，追加勾选的新关系
    merged_relations: list[dict] = []
    for name, old_relation in old_relations.items():
        draft_relation = draft_relations.get(name)
        if draft_relation is None:
            if key("removed", "relation", name) in approved:
                continue
            merged_relations.append(copy.deepcopy(old_relation))
            continue
        if (
            _relation_signature(old_relation) != _relation_signature(draft_relation)
            and key("modified", "relation", name) in approved
        ):
            merged_relations.append(copy.deepcopy(draft_relation))
        else:
            merged_relations.append(copy.deepcopy(old_relation))
    for name, draft_relation in draft_relations.items():
        if name in old_relations:
            continue
        if key("added", "relation", name) in approved:
            merged_relations.append(copy.deepcopy(draft_relation))

    # 3) 约束：保持旧顺序，追加勾选的新约束
    merged_constraints: list[dict] = []
    for ckey, old_constraint in old_constraints.items():
        draft_constraint = draft_constraints.get(ckey)
        if draft_constraint is None:
            if key("removed", "constraint", ckey) in approved:
                continue
            merged_constraints.append(copy.deepcopy(old_constraint))
            continue
        if (
            _constraint_signature(old_constraint) != _constraint_signature(draft_constraint)
            and key("modified", "constraint", ckey) in approved
        ):
            merged_constraints.append(copy.deepcopy(draft_constraint))
        else:
            merged_constraints.append(copy.deepcopy(old_constraint))
    for ckey, draft_constraint in draft_constraints.items():
        if ckey in old_constraints:
            continue
        if key("added", "constraint", ckey) in approved:
            merged_constraints.append(copy.deepcopy(draft_constraint))

    # 4) 引用完整性收尾：端点缺失的关系跳过；目标缺失的约束跳过
    warnings: list[str] = []
    entity_names = {
        str(e.get("name")) for e in merged_entities
        if isinstance(e, dict) and e.get("name")
    }
    valid_relations: list[dict] = []
    for relation in merged_relations:
        if not isinstance(relation, dict):
            continue
        source = str(relation.get("source") or "")
        target = str(relation.get("target") or "")
        if source not in entity_names or target not in entity_names:
            warnings.append(
                f"关系 {relation.get('name')} 的 source/target 不在最终实体集合"
                f"（source={source}, target={target}），已跳过"
            )
            continue
        relation = copy.deepcopy(relation)
        if relation.get("source_types"):
            kept = [t for t in relation["source_types"] if t in entity_names]
            if kept and source in kept:
                relation["source_types"] = kept
            else:
                relation.pop("source_types", None)
        if relation.get("target_types"):
            kept = [t for t in relation["target_types"] if t in entity_names]
            if kept and target in kept:
                relation["target_types"] = kept
            else:
                relation.pop("target_types", None)
        valid_relations.append(relation)
    relation_names = {
        str(r.get("name")) for r in valid_relations if r.get("name")
    }
    attribute_codes = {
        f"{e.get('name')}.{a.get('name')}"
        for e in merged_entities if isinstance(e, dict)
        for a in e.get("attributes") or [] if isinstance(a, dict) and a.get("name")
    }
    valid_constraints: list[dict] = []
    for constraint in merged_constraints:
        if not isinstance(constraint, dict):
            continue
        target_type = str(constraint.get("target_type") or "").lower()
        target_code = str(constraint.get("target_code") or "")
        exists = (
            (target_type == "entity" and target_code in entity_names)
            or (target_type == "attribute" and target_code in attribute_codes)
            or (target_type == "relation" and target_code in relation_names)
        )
        if not exists:
            warnings.append(
                f"约束 {constraint.get('name') or target_code} 的目标不存在"
                f"（{target_type}:{target_code}），已跳过"
            )
            continue
        valid_constraints.append(constraint)
    if entity_names == set() and (
        (old_schema or {}).get("entity_types") or []
    ):
        raise ResourceConflictError(
            message="本次勾选的变更会使 TBox 实体全部为空，已拒绝保存；请至少保留或确认实体变更",
        )
    disambiguation = (
        draft.get("disambiguation")
        if "disambiguation" in draft
        else old.get("disambiguation")
    )
    return {
        "entity_types": merged_entities,
        "relation_types": valid_relations,
        "constraints": valid_constraints,
        "disambiguation": disambiguation,
        "warnings": warnings,
    }


class ModelUpdateService:
    def __init__(
        self,
        *,
        compiler: Any = None,
        documents: Any = None,
        knowledge_infos: Any = None,
        transport: Optional[JsonTransport] = None,
        base_url: Optional[str] = None,
        max_input_chars: int = MODEL_UPDATE_MAX_INPUT_CHARS,
    ) -> None:
        self.compiler = compiler
        self.documents = documents
        self.knowledge_infos = knowledge_infos
        self.transport = transport or HttpxTransport()
        # 新名优先；`NEXONTO_BASE_URL` 仅作存量部署的兼容回落。
        self.base_url = (
            base_url
            or os.getenv("ONTOLOGY_BUILDER_BASE_URL")
            or os.getenv("NEXONTO_BASE_URL")
            or DEFAULT_ONTOLOGY_BUILDER_BASE_URL
        ).rstrip("/")
        self.max_input_chars = max_input_chars
        self.kb_refresh_secret = os.getenv("KB_REFRESH_AUTH_SECRET", "")
        self._jobs: dict[str, dict] = {}

    # ── public actions ──────────────────────────────────────────────

    def _auth_headers(self, tenant_id: str) -> Optional[dict]:
        if not self.kb_refresh_secret:
            return None
        return {
            "X-KB-Refresh-Token": sign_kb_refresh_token(tenant_id, self.kb_refresh_secret),
        }

    @staticmethod
    def _supports_headers(func: Any) -> bool:
        try:
            params = inspect.signature(func).parameters
        except (TypeError, ValueError):
            return False
        return "headers" in params or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
        )

    async def _post_json(self, url: str, payload: dict, headers: Optional[dict]) -> dict:
        if headers and self._supports_headers(self.transport.post_json):
            return await self.transport.post_json(url, payload, headers=headers)
        return await self.transport.post_json(url, payload)

    async def _get_json(self, url: str, headers: Optional[dict]) -> dict:
        if headers and self._supports_headers(self.transport.get_json):
            return await self.transport.get_json(url, headers=headers)
        return await self.transport.get_json(url)

    async def start(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        *,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        ip: Optional[str] = None,
    ) -> dict:
        """收集输入并提交 Ontology Builder 异步任务。依赖不可达直接失败，不建空任务。"""
        tenant_id = require_tenant(tenant_id)

        schema = await self.compiler.export_compiled_schema_yaml(
            knowledge_base_id, tenant_id,
        )
        schema_yaml = schema.get("yaml_text") or ""
        if not schema_yaml.strip():
            raise ResourceNotFoundError(
                message="当前知识库还没有可导出的 compiled schema，请先编译或初始化 schema",
            )

        document = await self.documents.get_document(
            tenant_id, document_id, {"knowledge_base_id": knowledge_base_id},
        )
        chunk_result = await self.documents.get_document_chunks(tenant_id, document_id)
        text, warnings = self._render_document_text(chunk_result.get("chunks") or [])
        for warning in schema.get("warnings") or []:
            warnings.append(str(warning))
        if not text.strip():
            raise ResourceNotFoundError(
                message="该文档还没有已解析的切片内容，请等待解析完成后再更新模型",
            )

        kb_name = ""
        try:
            kb = await self.knowledge_infos.get(knowledge_base_id, tenant_id)
            kb_name = str(kb.get("name") or "")
        except JonexException:
            # KB 名称只是给 Ontology Builder 的展示标签，取不到不影响主流程。
            kb_name = ""

        file_name = (
            document.get("file_name")
            or document.get("title")
            or f"{document_id}.md"
        )
        payload = {
            "kbId": knowledge_base_id,
            "kbName": kb_name or knowledge_base_id,
            "schemaYaml": schema_yaml,
            "files": [{"name": file_name, "path": file_name, "text": text}],
        }
        try:
            remote = await self._post_json(
                f"{self.base_url}/api/kb-refresh/runs", payload,
                self._auth_headers(tenant_id),
            )
        except JonexException as exc:
            raise UpstreamServiceError(
                message=f"提交模型更新任务失败: {exc.message}",
            ) from exc

        remote_job_id = str(remote.get("jobId") or "")
        if not remote_job_id:
            raise UpstreamServiceError(message="Ontology Builder 未返回 jobId")

        job_id = uuid.uuid4().hex
        now = _now()
        self._prune()
        self._jobs[job_id] = {
            "job_id": job_id,
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "document_id": document_id,
            "remote_job_id": remote_job_id,
            "status": "running",
            "stage": "queued",
            "schema_yaml": None,
            "stats": None,
            "issues": [],
            "draft": None,
            "warnings": warnings,
            "error": None,
            "created_at": now,
            "updated_at": now,
        }
        return self._public(self._jobs[job_id])

    async def get_status(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        job_id: str,
    ) -> dict:
        job = self._get_job(tenant_id, knowledge_base_id, job_id)
        if job["status"] in _TERMINAL:
            return self._public(job)

        remote = await self._get_json(
            f"{self.base_url}/api/kb-refresh/runs/{job['remote_job_id']}",
            self._auth_headers(tenant_id),
        )
        remote_status = str(remote.get("status") or "")
        if remote_status in _RUNNING_STAGES:
            job["stage"] = remote_status
        elif remote_status == "done":
            # 草稿生成完成：停在最后一个执行阶段，避免前端收到 "done" 后进度回落到「排队中」
            job["stage"] = "schema"
        # failed / 未知状态：保留最后已知阶段，由 job["status"] 表达失败
        job["updated_at"] = _now()
        # 归一化阶段剔除的不合规条目（如 value_range 落在 string 字段）由 Ontology
        # Builder 回带；原样并进 warnings，让用户在任务详情里看到「丢了什么、为什么」。
        remote_warnings = [
            str(w).strip() for w in (remote.get("warnings") or []) if str(w).strip()
        ]
        if remote_warnings:
            existing = list(job.get("warnings") or [])
            job["warnings"] = [*existing, *[w for w in remote_warnings if w not in existing]]

        if remote_status == "failed":
            job["status"] = "failed"
            job["error"] = str(remote.get("error") or "Ontology Builder 任务失败")
            return self._public(job)

        if remote_status != "done":
            return self._public(job)

        yaml_text = str(remote.get("schemaYaml") or "")
        if not yaml_text.strip():
            job["status"] = "failed"
            job["error"] = "Ontology Builder 任务完成但没有返回 schema 草稿"
            return self._public(job)

        job["schema_yaml"] = yaml_text
        job["issues"] = list(remote.get("issues") or [])
        job["stats"] = remote.get("stats")
        current_schema = await self.compiler.get_compiled_schema(
            tenant_id, knowledge_base_id, auto_compile=False,
        )
        draft_schema = _draft_schema_from_yaml(yaml_text)
        diff = diff_compiled_schema(current_schema, draft_schema)
        job["diff"] = diff
        validation, abstract_active = await self._dry_run(job)
        errors = list(validation.get("errors") or [])
        if abstract_active and not any("抽象 schema" in str(item) for item in errors):
            # 防洗行护栏：有 active 抽象 schema 时 KB 级 compiled schema 不可直接保存。
            # 提前给出可执行的提示，而不是等人点「确认导入」再吃一句 1003。
            errors.append(
                "该知识库已启用抽象 schema（概念对齐层），知识库级 schema 不可直接写入；"
                "请先在抽象 schema 编辑器中修改或停用后再导入",
            )
        job["draft"] = {
            "yaml_text": yaml_text,
            "summary": validation.get("summary"),
            "warnings": list(validation.get("warnings") or []),
            "errors": errors,
            "diff": diff,
            "requires_confirmation": bool(
                diff["counts"]["removed"] or diff["counts"]["modified"]
            ),
        }
        job["status"] = "invalid" if errors else "ready"
        return self._public(job)

    async def apply(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        job_id: str,
        *,
        confirm_removed: bool = False,
        confirm_modified: bool = False,
        approved_changes: Optional[list[str]] = None,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        ip: Optional[str] = None,
    ) -> dict:
        job = self._get_job(tenant_id, knowledge_base_id, job_id)
        if job["status"] == "applied":
            raise ResourceConflictError(message="该草稿已导入，请重新发起模型更新")
        if job["status"] != "ready":
            raise ResourceConflictError(
                message="草稿尚未就绪或校验未通过，不能导入",
            )

        schema = await self.compiler.get_compiled_schema(
            tenant_id, knowledge_base_id, auto_compile=False,
        )
        old_schema = schema or {}
        draft_schema = _draft_schema_from_yaml(job["schema_yaml"])
        diff = job.get("diff") or diff_compiled_schema(old_schema, draft_schema)
        if approved_changes is None:
            # 兼容未传逐项勾选的旧调用：按 confirm 开关把对应类别视为已确认
            if diff["counts"]["removed"] > 0 and not confirm_removed:
                raise ResourceConflictError(
                    message="草稿包含删除项（实体/属性/关系/约束），需人工确认 confirm_removed=true 后才能应用",
                )
            if diff["counts"]["modified"] > 0 and not confirm_modified:
                raise ResourceConflictError(
                    message="草稿包含修改项，需人工确认 confirm_modified=true 后才能应用",
                )
            approved_changes = [
                key for key in collect_diff_keys(diff)
                if key.startswith("added:")
                or (confirm_modified and key.startswith("modified:"))
                or (confirm_removed and key.startswith("removed:"))
            ]
        # 逐项决策（类似冲突解决）：始终以旧 TBox 为基线，只应用已确认的增量，
        # 不是把整份草稿覆盖上去。
        from jonex_core.common.ontology_yaml import parse_yaml
        from jonex_core.common.ontology_exchange_v3 import parse_exchange_v3
        from .ontology_exchange_adapter import apply_exchange_v3_package

        resolved = resolve_selected_changes(old_schema, draft_schema, approved_changes)
        expected_version = int((schema or {}).get("schema_version") or 1)

        # 连同草稿中的公理一起应用（若存在）
        draft_axioms: list[dict] = []
        try:
            raw_draft = yaml.safe_load(job["schema_yaml"]) or {}
        except yaml.YAMLError:
            raw_draft = {}
        if isinstance(raw_draft, dict) and (
            raw_draft.get("format") == "jonex-ontology-exchange"
            or raw_draft.get("version") == 3
        ):
            pkg, _ = parse_exchange_v3(raw_draft)
            if pkg is not None:
                draft_axioms = apply_exchange_v3_package(pkg).get("axioms") or []
        else:
            doc, _ = parse_yaml(job["schema_yaml"])
            if doc is not None:
                draft_axioms = list(doc.axioms or [])

        result = await self.compiler.save_compiled_schema(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            entity_types=resolved["entity_types"],
            relation_types=resolved["relation_types"],
            edited_by=user_id,
            constraints=resolved["constraints"],
            expected_schema_version=expected_version,
            snapshot_source="model_update",
        )
        if resolved.get("warnings"):
            result = {
                **result,
                "warnings": [
                    *(result.get("warnings") or []),
                    *resolved["warnings"],
                ],
            }
        if draft_axioms:
            from .ontology_reasoning.axiom_service import AxiomService
            await AxiomService().import_axiom_list(
                tenant_id, knowledge_base_id, draft_axioms,
                dry_run=False, mode="merge",
            )
        errors = list(result.get("errors") or [])
        if errors:
            job["status"] = "invalid"
            job["draft"] = {
                "yaml_text": job["schema_yaml"],
                "summary": result.get("summary"),
                "warnings": list(result.get("warnings") or []),
                "errors": errors,
            }
            raise ResourceConflictError(message="草稿校验失败：" + "; ".join(errors))

        job["status"] = "applied"
        job["updated_at"] = _now()
        return {
            "job_id": job["job_id"],
            "status": "applied",
            "schema_version": result.get("schema_version"),
            "summary": result.get("summary"),
            "warnings": list(result.get("warnings") or []),
        }

    # ── internals ──────────────────────────────────────────────────

    async def _dry_run(self, job: dict) -> tuple[dict, bool]:
        """本地 dry-run 校验草稿；另回报「KB 级 schema 是否被抽象投影接管」。"""
        schema = await self.compiler.get_compiled_schema(
            job["tenant_id"], job["knowledge_base_id"], auto_compile=False,
        )
        expected_version = int((schema or {}).get("schema_version") or 1)
        result = await self.compiler.import_compiled_schema_yaml(
            job["knowledge_base_id"],
            job["tenant_id"],
            job["schema_yaml"],
            expected_version,
            dry_run=True,
        )
        return result, (schema or {}).get("source_type") == "abstract"

    def _render_document_text(self, chunks: list[dict]) -> tuple[str, list[str]]:
        ordered = sorted(
            chunks,
            key=lambda c: (
                c.get("chunk_order_index") is None,
                c.get("chunk_order_index") or 0,
            ),
        )
        parts = [
            str(c.get("content") or "").strip()
            for c in ordered
            if str(c.get("content") or "").strip()
        ]
        text = "\n\n".join(parts)
        warnings: list[str] = []
        if len(text) > self.max_input_chars:
            text = text[: self.max_input_chars]
            warnings.append(
                f"文档正文过长，已截断至 {self.max_input_chars} 字符后再解析",
            )
        return text, warnings

    def _get_job(self, tenant_id: str, knowledge_base_id: str, job_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        job = self._jobs.get(job_id)
        if (
            job is None
            or job["tenant_id"] != tenant_id
            or job["knowledge_base_id"] != knowledge_base_id
        ):
            raise ResourceNotFoundError(message="模型更新任务不存在或已过期")
        return job

    def _prune(self) -> None:
        if len(self._jobs) < MODEL_UPDATE_MAX_JOBS:
            return
        ordered = sorted(self._jobs.values(), key=lambda j: j["created_at"])
        for job in ordered[: len(self._jobs) - MODEL_UPDATE_MAX_JOBS + 1]:
            self._jobs.pop(job["job_id"], None)

    @staticmethod
    def _public(job: dict) -> dict:
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "stage": job["stage"],
            "document_id": job["document_id"],
            "stats": job["stats"],
            "issues": job["issues"],
            "draft": job["draft"],
            "warnings": job["warnings"],
            "error": job["error"],
            "created_at": job["created_at"],
            "updated_at": job["updated_at"],
        }
