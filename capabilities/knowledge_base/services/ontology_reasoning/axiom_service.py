"""公理表服务：CRUD / 列表筛选 / 校验 / 导入导出 / 契约。

公理表是 KB 级唯一权威（D8）；本服务不读写抽象 schema 的 axioms 镜像
（镜像同步属于 T12 merge 的职责）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceAlreadyExistsError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ...models.ontology_axiom import (
    AXIOM_ORIGIN_PLATFORM,
    AXIOM_SOURCE_MANUAL,
    OntologyAxiom,
)
from ...repository.ontology_axiom_repository import OntologyAxiomRepository
from ...repository.ontology_reasoning_rule_repository import (
    OntologyReasoningRuleRepository,
)
from .axiom_checks import (
    axiom_content_hash,
    axiom_identity,
    canonicalize_axiom_refs,
    check_axioms,
    has_violation,
)
from .axiom_expression import render_axiom_expression
from .axiom_yaml import (
    dump_axiom_yaml,
    parse_axiom_yaml,
)
from .context import ReasoningContext
from .contract import (
    AXIOM_KINDS,
    AXIOM_STATUS_ACTIVE,
    AXIOM_STATUS_INACTIVE,
    AXIOM_STATUSES,
    CONTRACT_VERSION,
    contract_payload,
    normalize_axiom_status,
)
from .rule_checks import check_rules
from .rule_conflicts import check_rule_conflicts
from .schema_context import SchemaContext, load_schema_context
from .view import build_reasoning_view

logger = logging.getLogger(__name__)

_ZERO_IMPACT_SUMMARY = {
    "entities": 0, "relations": 0, "attributes": 0, "characteristics": 0,
}


def _row_get(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def _set_row_field(row: Any, name: str, value: Any) -> None:
    if isinstance(row, dict):
        if name == "object_ref":
            row["object_ref"] = value
            row["object"] = value
        else:
            row[name] = value
    else:
        setattr(row, name, value)


def _row_dict(row: Any) -> dict:
    if isinstance(row, dict):
        data = dict(row)
        if "object" not in data and "object_ref" in data:
            data["object"] = data.get("object_ref")
        return data
    to_dict = getattr(row, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, dict):
            return dict(data)
    data: dict = {}
    raw_dict = getattr(row, "__dict__", None)
    if isinstance(raw_dict, dict):
        data.update({k: v for k, v in raw_dict.items() if not k.startswith("_")})
    if "object" not in data and "object_ref" in data:
        data["object"] = data.get("object_ref")
    data.pop("object_ref", None)
    return data


def _rule_is_active(row: Any) -> bool:
    """规则是否生效：只看两态 status；不依赖已移除的 enabled 列。"""
    status = str(_row_get(row, "status", "") or "").strip().lower()
    if status != AXIOM_STATUS_ACTIVE:
        return False
    # 兼容尚未迁移完成的旧数据 / 旧桩对象：仅在属性存在且显式为 False 时排除。
    enabled = _row_get(row, "enabled", None)
    return enabled is not False


def _rule_payload_for_compat(row: Any) -> dict:
    """存量规则进入规则校验前启用旧版对象编码变量的类型推断。"""
    data = _row_dict(row)
    data["_infer_legacy_types"] = True
    return data


class AxiomService:
    def __init__(
        self,
        *,
        context_loader=load_schema_context,
        session_cm=get_db_session,
        repo_cls=OntologyAxiomRepository,
        rule_repo_cls=OntologyReasoningRuleRepository,
    ):
        self._context_loader = context_loader
        self._session_cm = session_cm
        self._repo_cls = repo_cls
        self._rule_repo_cls = rule_repo_cls

    async def _context(
        self, tenant_id: str, kb_id: str, schema_override: Optional[dict] = None,
    ) -> SchemaContext:
        if schema_override is not None:
            return SchemaContext.from_schema(schema_override)
        return await self._context_loader(tenant_id, kb_id)

    async def _invalidate_compile_cache(self, tenant_id: str, kb_id: str) -> None:
        """公理变化会影响读时展开，清掉 compiled/抽取侧缓存避免继续读旧层级。"""
        try:
            from ..ontology_compiler import OntologyCompiler

            await OntologyCompiler().invalidate_cache(tenant_id, kb_id)
        except Exception as exc:  # noqa: BLE001 — 缓存清理失败不阻断公理写入
            logger.warning(
                "公理变更后清编译缓存失败 tenant=%s kb=%s: %s",
                tenant_id, kb_id, exc,
            )

    async def _load_rows(self, tenant_id: str, kb_id: str) -> list:
        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            return await repo.list_by_kb(tenant_id, kb_id, limit=10_000)

    async def _load_rule_rows(self, tenant_id: str, kb_id: str) -> list:
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            return await repo.list_by_kb(tenant_id, kb_id, limit=10_000)

    @staticmethod
    def _find_row(rows: list, axiom_key: str):
        return next(
            (r for r in rows if str(_row_get(r, "axiom_key", "") or "") == str(axiom_key)),
            None,
        )

    @staticmethod
    def _active_rows(rows: list) -> list[dict]:
        """只取 status == active 的公理（列表 / 详情仍应返回全部含 inactive）。"""
        return [
            _row_dict(row) for row in rows
            if normalize_axiom_status(_row_get(row, "status", ""), default="inactive")
            == AXIOM_STATUS_ACTIVE
        ]

    @staticmethod
    def _canonical_axiom(data: dict, context: SchemaContext, *, status=None) -> dict:
        item = canonicalize_axiom_refs(dict(data), context)
        effective = status if status is not None else item.get("status")
        item["status"] = normalize_axiom_status(effective, default=AXIOM_STATUS_ACTIVE)
        item.setdefault("subject", {})
        item.setdefault("object", None)
        item.setdefault("chain", [])
        item.setdefault("facets", [])
        return item

    def _canonical_active(
        self, rows: list, context: SchemaContext, *, exclude_key: Optional[str] = None,
    ) -> list[dict]:
        out: list[dict] = []
        for row in rows:
            data = _row_dict(row)
            if normalize_axiom_status(data.get("status"), default="inactive") \
                    != AXIOM_STATUS_ACTIVE:
                continue
            if exclude_key is not None and str(data.get("axiom_key") or "") == str(exclude_key):
                continue
            out.append(self._canonical_axiom(data, context, status=AXIOM_STATUS_ACTIVE))
        return out

    @staticmethod
    def _normalize_status_input(value, *, default: Optional[str] = None) -> str:
        raw = str(value or "").strip().lower()
        if not raw:
            if default is not None:
                return normalize_axiom_status(default, default=AXIOM_STATUS_ACTIVE)
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.invalid_status",
                    params={"status": raw},
                    fallback=f"不支持的公理状态: {raw}（只允许 active / inactive）",
                ),
            )
        status = normalize_axiom_status(raw, default="")
        if status not in AXIOM_STATUSES:
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.invalid_status",
                    params={"status": raw},
                    fallback=f"不支持的公理状态: {raw}（只允许 active / inactive）",
                ),
            )
        return status

    @staticmethod
    def _attribute_types(context: SchemaContext) -> dict:
        """从 schema context 构造属性类型映射，供 datatypeFacet 的 Range 渲染。"""
        result: dict = {}
        attributes = getattr(context, "attributes", None) or {}
        entities = getattr(context, "entities", None) or {}
        for resolved, attr in attributes.items():
            if not isinstance(resolved, tuple) or len(resolved) != 2:
                continue
            if not isinstance(attr, dict):
                continue
            owner_key, attr_key = resolved
            owner_entity = entities.get(owner_key) or {}
            owner_name = str(owner_entity.get("name") or owner_key)
            attr_name = str(attr.get("name") or attr_key)
            data_type = str(
                attr.get("type") or attr.get("data_type") or "string"
            ).strip().lower()
            result[(owner_name, attr_name)] = data_type
            result[(owner_key, attr_key)] = data_type
            result[f"{owner_name}.{attr_name}"] = data_type
            result[f"{owner_key}.{attr_key}"] = data_type
        return result

    def _decorate(
        self,
        data: dict,
        context: SchemaContext,
        *,
        issues: Optional[list[dict]] = None,
        attribute_types: Optional[dict] = None,
    ) -> dict:
        item = dict(data)
        item["status"] = normalize_axiom_status(
            item.get("status"), default=AXIOM_STATUS_ACTIVE,
        )
        item.setdefault("object", None)
        item.setdefault("chain", [])
        item.setdefault("facets", [])
        item["expression"] = render_axiom_expression(
            item, attribute_types if attribute_types is not None
            else self._attribute_types(context),
        )
        if issues is not None:
            item["issues"] = issues
        return item

    def _item_issues(
        self, item: dict, context: SchemaContext, active: list[dict],
    ) -> list[dict]:
        canonical_item = self._canonical_axiom(item, context)
        others = [
            a for a in active
            if str(a.get("axiom_key") or "") != str(canonical_item.get("axiom_key") or "")
        ]
        _, issues = check_axioms([canonical_item], context, others)
        # 只返回「加入本条公理后新出现」的问题：既过滤掉其它既有公理之间的
        # 冲突泄漏，也保留跨公理冲突（issue.target 可能指向既有公理 key 的场景）。
        _, baseline_issues = check_axioms([], context, others)
        baseline_sigs = {self._issue_signature(issue) for issue in baseline_issues}
        return [
            issue for issue in issues
            if self._issue_signature(issue) not in baseline_sigs
        ]

    @staticmethod
    def _issue_signature(issue: dict) -> str:
        return json.dumps(issue, ensure_ascii=False, sort_keys=True, default=str)

    @staticmethod
    def _conflict_details(preview: dict) -> dict:
        """1003 的 details：按契约把影响面字段放在顶层，而不是只包在 impact 里。"""
        keys = (
            "axiom_key", "from_status", "to_status", "has_violation",
            "impact", "affected_rules", "new_axiom_issues", "notes",
        )
        return {key: preview.get(key) for key in keys if key in preview}

    # ── 列表 / 详情 ─────────────────────────────────────────────

    @staticmethod
    def _keyword_haystack(
        item: dict, context: SchemaContext, expression: str,
    ) -> str:
        parts: list[str] = [
            expression,
            str(item.get("description") or ""),
            str(item.get("kind") or ""),
        ]
        refs = [item.get("subject"), item.get("object"), *(item.get("chain") or [])]
        entities = getattr(context, "entities", None) or {}
        relations = getattr(context, "relations", None) or {}
        attributes = getattr(context, "attributes", None) or {}

        def add_ref(ref: Any) -> None:
            if not isinstance(ref, dict):
                return
            kind = str(ref.get("kind") or "").strip().lower()
            ref_value = str(ref.get("ref") or "").strip()
            owner = str(ref.get("owner") or "").strip()
            if ref_value:
                parts.append(ref_value)
            if owner:
                parts.append(owner)
            try:
                if kind == "entity":
                    key = context.resolve_entity(ref_value)
                    entity = entities.get(key) if key else None
                    if isinstance(entity, dict):
                        for field in ("name", "display_name"):
                            if entity.get(field):
                                parts.append(str(entity[field]))
                        parts.extend(str(a) for a in (entity.get("aliases") or []))
                elif kind == "relation":
                    key = context.resolve_relation(ref_value)
                    relation = relations.get(key) if key else None
                    if isinstance(relation, dict):
                        for field in ("name", "display_name"):
                            if relation.get(field):
                                parts.append(str(relation[field]))
                        parts.extend(str(a) for a in (relation.get("aliases") or []))
                elif kind == "attribute":
                    owner_key = context.resolve_entity(owner)
                    entity = entities.get(owner_key) if owner_key else None
                    if isinstance(entity, dict):
                        for field in ("name", "display_name"):
                            if entity.get(field):
                                parts.append(str(entity[field]))
                        parts.extend(str(a) for a in (entity.get("aliases") or []))
                    resolved = context.resolve_attribute(owner, ref_value)
                    attr = attributes.get(resolved) if resolved else None
                    if isinstance(attr, dict):
                        for field in ("name", "display_name"):
                            if attr.get(field):
                                parts.append(str(attr[field]))
            except Exception:  # noqa: BLE001 — 兼容精简 schema context 桩
                return

        for ref in refs:
            add_ref(ref)
        for facet in item.get("facets") or []:
            if isinstance(facet, dict):
                parts.append(str(facet.get("kind") or ""))
                parts.append(str(facet.get("value") or ""))
        return " ".join(p for p in parts if p).lower()

    async def list_axioms(
        self,
        tenant_id: str,
        kb_id: str,
        kind: Optional[str] = None,
        status: Optional[str] = None,
        keyword: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        attribute_types = self._attribute_types(context)
        active = self._canonical_active(rows, context)

        # 左侧导航计数基于该 KB 全部未删除公理，不受筛选影响。
        kind_counts: dict = {"all": len(rows)}
        kind_counts.update({item: 0 for item in AXIOM_KINDS})
        for row in rows:
            row_kind = str(_row_get(row, "kind", "") or "")
            if row_kind in kind_counts and row_kind != "all":
                kind_counts[row_kind] += 1

        kind_filter = str(kind or "").strip()
        status_filter = ""
        raw_status_filter = str(status or "").strip().lower()
        if raw_status_filter:
            status_filter = normalize_axiom_status(raw_status_filter, default="")
        keyword_filter = str(keyword or "").strip().lower()

        candidates: list[dict] = []
        for row in rows:
            data = _row_dict(row)
            item = self._decorate(data, context, attribute_types=attribute_types)
            if kind_filter and str(item.get("kind") or "") != kind_filter:
                continue
            if status_filter and item.get("status") != status_filter:
                continue
            if keyword_filter:
                haystack = self._keyword_haystack(item, context, item["expression"])
                if keyword_filter not in haystack:
                    continue
            candidates.append(item)

        total = len(candidates)
        paginated = page is not None or page_size is not None
        current_page = 1
        current_page_size = 10
        if paginated:
            try:
                current_page = int(page) if page is not None else 1
                current_page_size = int(page_size) if page_size is not None else 10
            except (TypeError, ValueError):
                raise InvalidParameterError(
                    message=translate(
                        "err.common.invalid_parameter",
                        fallback="分页参数必须是正整数",
                    ),
                )
            if current_page < 1 or current_page_size < 1:
                raise InvalidParameterError(
                    message=translate(
                        "err.common.invalid_parameter",
                        fallback="分页参数必须是正整数",
                    ),
                )
            start = (current_page - 1) * current_page_size
            candidates = candidates[start:start + current_page_size]

        for item in candidates:
            item["issues"] = self._item_issues(item, context, active)
        result: dict = {
            "items": candidates,
            "total": total,
            "kind_counts": kind_counts,
        }
        if paginated:
            result["page"] = current_page
            result["page_size"] = current_page_size
        return result

    async def get_axiom(self, tenant_id: str, kb_id: str, axiom_key: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        row = self._find_row(rows, axiom_key)
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology_axiom.not_found",
                    params={"axiom_key": axiom_key},
                    fallback=f"公理不存在: {axiom_key}",
                ),
            )
        active = self._canonical_active(rows, context)
        data = _row_dict(row)
        issues = self._item_issues(data, context, active)
        return self._decorate(data, context, issues=issues)

    # ── 逐条 CRUD ──────────────────────────────────────────────

    def _raise_duplicate_key(self, axiom_key: str) -> None:
        raise ResourceAlreadyExistsError(
            message=translate(
                "err.ontology_axiom.key_conflict",
                params={"axiom_key": axiom_key},
                fallback=f"公理已存在: {axiom_key}",
            ),
            details={"field": "axiom_key", "value": axiom_key},
        )

    def _raise_duplicate_identity(self, existing_key: str) -> None:
        raise ResourceAlreadyExistsError(
            message=translate(
                "err.ontology_axiom.identity_conflict",
                params={"axiom_key": existing_key},
                fallback="公理内容已存在，不能重复创建",
            ),
            details={
                "field": "identity",
                "value": existing_key,
                "axiom_key": existing_key,
            },
        )

    def _find_duplicate_identity(
        self,
        candidate: dict,
        rows: list,
        context: SchemaContext,
        *,
        exclude_key: Optional[str] = None,
    ) -> Optional[str]:
        identity = axiom_identity(candidate)
        for row in rows:
            data = _row_dict(row)
            key = str(data.get("axiom_key") or "")
            if exclude_key is not None and key == str(exclude_key):
                continue
            other = self._canonical_axiom(data, context)
            if axiom_identity(other) == identity:
                return key or "?"
        return None

    @staticmethod
    def _raise_validation_violations(issues: list[dict]) -> None:
        violations = [i for i in issues if i.get("severity") == "Violation"]
        if not violations:
            return
        raise InvalidParameterError(
            message=translate(
                "err.ontology_axiom.validation_failed",
                fallback="公理校验失败，未写入",
            ),
            details={"issues": violations[:50]},
        )

    def _raise_rule_violation(self, preview: dict) -> None:
        raise ResourceConflictError(
            message=translate(
                "err.ontology_axiom.status_rule_violation",
                fallback="公理状态变更会导致规则校验失败，请先处理受影响规则",
            ),
            details=self._conflict_details(preview),
        )

    async def create_axiom(
        self,
        tenant_id: str,
        kb_id: str,
        payload: dict,
        user_id: str = "",
        force: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        payload = dict(payload or {})
        force = bool(force or payload.get("force") is True)
        status = self._normalize_status_input(payload.get("status"), default=AXIOM_STATUS_ACTIVE)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)

        axiom_key = str(payload.get("axiom_key") or "").strip() \
            or f"ax_{uuid.uuid4().hex}"
        if any(str(_row_get(r, "axiom_key", "") or "") == axiom_key for r in rows):
            self._raise_duplicate_key(axiom_key)

        raw = {
            "axiom_key": axiom_key,
            "kind": payload.get("kind"),
            "subject": payload.get("subject"),
            "object": payload.get("object"),
            "chain": payload.get("chain") if payload.get("chain") is not None else [],
            "facets": payload.get("facets") if payload.get("facets") is not None else [],
            "status": status,
            "source": AXIOM_SOURCE_MANUAL,
            "origin": AXIOM_ORIGIN_PLATFORM,
            "module": payload.get("module"),
            "description": payload.get("description"),
        }
        active = self._canonical_active(rows, context)
        normalized, issues = check_axioms([raw], context, active)
        candidate = normalized[0]
        candidate["source"] = AXIOM_SOURCE_MANUAL
        candidate["origin"] = AXIOM_ORIGIN_PLATFORM

        duplicate_key = self._find_duplicate_identity(candidate, rows, context)
        if duplicate_key is not None:
            self._raise_duplicate_identity(duplicate_key)
        self._raise_validation_violations(issues)

        if status == AXIOM_STATUS_ACTIVE:
            next_active = [
                *active,
                self._canonical_axiom(candidate, context, status=AXIOM_STATUS_ACTIVE),
            ]
            impact = await self._evaluate_change(
                tenant_id, kb_id, context, active, next_active,
                axiom_key, "missing", AXIOM_STATUS_ACTIVE,
                str(candidate.get("kind") or ""),
            )
            if impact.get("has_violation") and not force:
                self._raise_rule_violation(impact)

        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            row = OntologyAxiom(
                tenant_id=tenant_id,
                knowledge_base_id=kb_id,
                axiom_key=axiom_key,
                kind=candidate.get("kind") or "",
                subject=candidate.get("subject") or {},
                object_ref=candidate.get("object"),
                chain=candidate.get("chain") or [],
                facets=candidate.get("facets") or [],
                status=status,
                source=AXIOM_SOURCE_MANUAL,
                origin=AXIOM_ORIGIN_PLATFORM,
                module=candidate.get("module"),
                description=candidate.get("description"),
                content_revision=1,
                content_hash=candidate.get("content_hash"),
                created_by=user_id or None,
                updated_by=user_id or None,
            )
            await repo.create(row)
            row_data = _row_dict(row)
        await self._invalidate_compile_cache(tenant_id, kb_id)
        return self._decorate(row_data, context, issues=issues)

    async def update_axiom(
        self,
        tenant_id: str,
        kb_id: str,
        axiom_key: str,
        payload: dict,
        user_id: str = "",
        force: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        payload = dict(payload or {})
        force = bool(force or payload.get("force") is True)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        row = self._find_row(rows, axiom_key)
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology_axiom.not_found",
                    params={"axiom_key": axiom_key},
                    fallback=f"公理不存在: {axiom_key}",
                ),
            )
        old_data = _row_dict(row)
        old_revision = int(_row_get(row, "content_revision", 0) or 0)
        expected_revision: Optional[int] = None
        if "expected_content_revision" in payload \
                and payload.get("expected_content_revision") is not None:
            try:
                expected_revision = int(payload.get("expected_content_revision"))
            except (TypeError, ValueError):
                raise InvalidParameterError(
                    message=translate(
                        "err.ontology_axiom.invalid_revision",
                        fallback="expected_content_revision 必须是整数",
                    ),
                )
            if expected_revision != old_revision:
                raise ResourceConflictError(
                    message=translate(
                        "err.ontology_axiom.revision_conflict",
                        fallback="公理内容已被修改，请刷新后重试",
                    ),
                    details={
                        "expected_content_revision": expected_revision,
                        "current_content_revision": old_revision,
                    },
                )

        old_status = normalize_axiom_status(old_data.get("status"), default=AXIOM_STATUS_ACTIVE)
        if "status" in payload and payload.get("status") not in (None, ""):
            new_status = self._normalize_status_input(payload.get("status"))
        else:
            new_status = old_status

        def pick(field: str, default=None):
            if field in payload:
                value = payload.get(field)
                if field in {"chain", "facets"} and value is None:
                    return []
                return value
            return old_data.get(field, default)

        new_kind = pick("kind")
        object_kinds = {"subClassOf", "disjointWith", "equivalentClass", "subPropertyOf"}
        chain_kinds = {"propertyChain"}
        facet_kinds = {"datatypeFacet"}
        raw = {
            "axiom_key": axiom_key,
            "kind": new_kind,
            "subject": pick("subject"),
            "object": (
                payload.get("object") if "object" in payload else old_data.get("object")
            ) if new_kind in object_kinds else None,
            "chain": (
                payload.get("chain") if "chain" in payload else old_data.get("chain")
            ) if new_kind in chain_kinds else [],
            "facets": (
                payload.get("facets") if "facets" in payload else old_data.get("facets")
            ) if new_kind in facet_kinds else [],
            "status": new_status,
            "source": old_data.get("source") or AXIOM_SOURCE_MANUAL,
            "origin": old_data.get("origin") or AXIOM_ORIGIN_PLATFORM,
            "module": pick("module"),
            "description": pick("description"),
        }
        active_others = self._canonical_active(rows, context, exclude_key=axiom_key)
        normalized, issues = check_axioms([raw], context, active_others)
        candidate = normalized[0]

        duplicate_key = self._find_duplicate_identity(
            candidate, rows, context, exclude_key=axiom_key,
        )
        if duplicate_key is not None:
            self._raise_duplicate_identity(duplicate_key)

        old_canonical = self._canonical_axiom(old_data, context)
        old_identity = axiom_identity(old_canonical)
        new_identity = axiom_identity(candidate)
        self._raise_validation_violations(issues)

        needs_rule_check = (
            new_status == AXIOM_STATUS_ACTIVE
            and (old_status != AXIOM_STATUS_ACTIVE or old_identity != new_identity)
        )
        if needs_rule_check:
            current_active = self._canonical_active(rows, context)
            next_active = list(active_others)
            if new_status == AXIOM_STATUS_ACTIVE:
                next_active.append(self._canonical_axiom(
                    candidate, context, status=AXIOM_STATUS_ACTIVE,
                ))
            impact = await self._evaluate_change(
                tenant_id, kb_id, context, current_active, next_active,
                axiom_key, old_status, new_status,
                str(candidate.get("kind") or ""),
            )
            if impact.get("has_violation") and not force:
                self._raise_rule_violation(impact)

        new_hash = candidate.get("content_hash") or axiom_content_hash(candidate)
        old_hash = axiom_content_hash(old_canonical)
        content_changed = old_hash != new_hash

        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            current = await repo.get_by_key(tenant_id, kb_id, axiom_key)
            if current is None:
                raise ResourceNotFoundError(
                    message=translate(
                        "err.ontology_axiom.not_found",
                        params={"axiom_key": axiom_key},
                        fallback=f"公理不存在: {axiom_key}",
                    ),
                )
            if expected_revision is not None:
                current_revision = int(_row_get(current, "content_revision", 0) or 0)
                if current_revision != expected_revision:
                    raise ResourceConflictError(
                        message=translate(
                            "err.ontology_axiom.revision_conflict",
                            fallback="公理内容已被修改，请刷新后重试",
                        ),
                        details={
                            "expected_content_revision": expected_revision,
                            "current_content_revision": current_revision,
                        },
                    )
            _set_row_field(current, "kind", candidate.get("kind") or "")
            _set_row_field(current, "subject", candidate.get("subject") or {})
            _set_row_field(current, "object_ref", candidate.get("object"))
            _set_row_field(current, "chain", candidate.get("chain") or [])
            _set_row_field(current, "facets", candidate.get("facets") or [])
            _set_row_field(current, "status", new_status)
            _set_row_field(current, "source", raw.get("source") or AXIOM_SOURCE_MANUAL)
            _set_row_field(current, "origin", raw.get("origin") or AXIOM_ORIGIN_PLATFORM)
            _set_row_field(current, "module", candidate.get("module"))
            _set_row_field(current, "description", candidate.get("description"))
            if content_changed:
                _set_row_field(
                    current, "content_revision",
                    int(_row_get(current, "content_revision", 0) or 0) + 1,
                )
            _set_row_field(current, "content_hash", new_hash)
            _set_row_field(current, "updated_by", user_id or None)
            row_data = _row_dict(current)
        # 部分桩对象的 to_dict 不会回读刚设置的属性，显式兜底同步关键字段。
        row_data["status"] = new_status
        row_data["content_hash"] = new_hash
        await self._invalidate_compile_cache(tenant_id, kb_id)
        return self._decorate(row_data, context, issues=issues)

    async def delete_axiom(
        self,
        tenant_id: str,
        kb_id: str,
        axiom_key: str,
        user_id: str = "",
        force: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        if self._find_row(rows, axiom_key) is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology_axiom.not_found",
                    params={"axiom_key": axiom_key},
                    fallback=f"公理不存在: {axiom_key}",
                ),
            )
        current_active = self._canonical_active(rows, context)
        next_active = [
            a for a in current_active
            if str(a.get("axiom_key") or "") != str(axiom_key)
        ]
        if len(next_active) != len(current_active):
            violations, affected = await self._rule_violation_delta(
                tenant_id, kb_id, context, current_active, next_active,
            )
            if violations and not force:
                raise ResourceConflictError(
                    message=translate(
                        "err.ontology_axiom.status_rule_violation",
                        fallback="公理状态变更会导致规则校验失败，请先处理受影响规则",
                    ),
                    details={"issues": violations[:50], "affected_rules": affected},
                )
        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            row = await repo.get_by_key(tenant_id, kb_id, axiom_key)
            if row is None:
                raise ResourceNotFoundError(
                    message=translate(
                        "err.ontology_axiom.not_found",
                        params={"axiom_key": axiom_key},
                        fallback=f"公理不存在: {axiom_key}",
                    ),
                )
            if user_id and hasattr(row, "updated_by"):
                _set_row_field(row, "updated_by", user_id or None)
            await repo.delete_soft(row, tenant_id)
        await self._invalidate_compile_cache(tenant_id, kb_id)
        return {"deleted": True}

    # ── 状态启停（两态）：preview → apply ────────────────────────

    @staticmethod
    def _status_fingerprint(
        active: list[dict], context: SchemaContext,
        *,
        tenant_id: str = "", kb_id: str = "",
    ) -> str:
        from ..ontology_canonical import axiom_fingerprint, schema_fingerprint

        payload = {
            "tenant_id": tenant_id,
            "knowledge_base_id": kb_id,
            "schema": schema_fingerprint(getattr(context, "schema", None) or {}),
            "axioms": axiom_fingerprint(active),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @classmethod
    def _group_issues(cls, issues: list[dict]) -> dict[str, dict[str, dict]]:
        grouped: dict[str, dict[str, dict]] = {}
        for issue in issues:
            rule_key = (issue.get("target") or {}).get("id") or ""
            if not rule_key:
                continue
            grouped.setdefault(rule_key, {})[cls._issue_signature(issue)] = issue
        return grouped

    @staticmethod
    def _diff_view_map(
        before: dict, after: dict, key_text=lambda key: str(key),
    ) -> list[dict]:
        changes: list[dict] = []
        for key in sorted(set(before) | set(after), key=lambda item: str(item)):
            old = set(before.get(key) or [])
            new = set(after.get(key) or [])
            if old == new:
                continue
            changes.append({
                "key": key_text(key),
                "added": sorted(new - old),
                "removed": sorted(old - new),
            })
        return changes

    async def _rule_violation_delta(
        self,
        tenant_id: str,
        kb_id: str,
        context: SchemaContext,
        current_active: list[dict],
        next_active: list[dict],
    ) -> tuple[list[dict], list[dict]]:
        """比较 active 公理集合变化前后 active 规则的新增 Violation。

        返回 (new_violations, affected_rules)；用于公理导入/删除也遵守
        「新增 Violation 默认阻断，force 才放行」的口径。
        """
        rule_rows = [
            r for r in await self._load_rule_rows(tenant_id, kb_id)
            if _rule_is_active(r)
        ]
        if not rule_rows:
            return [], []
        raw_rules = [_rule_payload_for_compat(r) for r in rule_rows]
        before_norm, before_issues = check_rules(
            raw_rules, context, current_active,
        )
        after_norm, after_issues = check_rules(
            raw_rules, context, next_active,
        )
        before_issues.extend(check_rule_conflicts(
            before_norm, context, active_axioms=current_active,
        ))
        after_issues.extend(check_rule_conflicts(
            after_norm, context, active_axioms=next_active,
        ))
        before_by_rule = self._group_issues(before_issues)
        after_by_rule = self._group_issues(after_issues)
        new_violations: list[dict] = []
        affected: list[dict] = []
        for row in rule_rows:
            key = str(_row_get(row, "rule_key", "") or "")
            before = before_by_rule.get(key, {})
            after = after_by_rule.get(key, {})
            new_issues = [
                issue for sig, issue in after.items() if sig not in before
            ]
            resolved = [
                issue for sig, issue in before.items() if sig not in after
            ]
            violations = [
                i for i in new_issues if i.get("severity") == "Violation"
            ]
            if violations:
                new_violations.extend(violations)
            if new_issues or resolved:
                affected.append({
                    "rule_key": key,
                    "name": str(_row_get(row, "name", "") or key),
                    "new_issues": new_issues,
                    "resolved_issues": resolved,
                })
        return new_violations, affected

    async def _evaluate_change(
        self,
        tenant_id: str,
        kb_id: str,
        context: SchemaContext,
        current_active: list[dict],
        next_active: list[dict],
        axiom_key: str,
        from_status: str,
        to_status: str,
        kind: str,
    ) -> dict:
        """计算读时展开变化 + 公理自身重校验 + 规则影响面（create/update/status 共用）。"""
        current_ctx = ReasoningContext(
            merged_schema=context.schema or {},
            axioms=current_active,
            schema_context=context,
            fingerprint=(
                "status-current:"
                f"{self._status_fingerprint(current_active, context, tenant_id=tenant_id, kb_id=kb_id)}"
            ),
        )
        next_ctx = ReasoningContext(
            merged_schema=context.schema or {},
            axioms=next_active,
            schema_context=context,
            fingerprint=(
                "status-next:"
                f"{self._status_fingerprint(next_active, context, tenant_id=tenant_id, kb_id=kb_id)}"
            ),
        )
        current_view = build_reasoning_view(current_ctx)
        next_view = build_reasoning_view(next_ctx)

        entities = self._diff_view_map(
            current_view.class_ancestors, next_view.class_ancestors,
        )
        relations = self._diff_view_map(
            current_view.relation_descendants, next_view.relation_descendants,
        )
        attributes = self._diff_view_map(
            current_view.attribute_ancestors, next_view.attribute_ancestors,
            key_text=lambda key: f"{key[0]}.{key[1]}",
        )
        characteristics = self._diff_view_map(
            current_view.characteristics, next_view.characteristics,
        )
        impact = {
            "entities": entities,
            "relations": relations,
            "attributes": attributes,
            "characteristics": characteristics,
            "summary": {
                "entities": len(entities),
                "relations": len(relations),
                "attributes": len(attributes),
                "characteristics": len(characteristics),
            },
        }

        # 公理自身重校验：启用 / 修改生效公理可能引入环 / 互斥冲突。
        _, current_ax_issues = check_axioms(current_active, context)
        _, next_ax_issues = check_axioms(next_active, context)
        current_ax_sigs = {
            self._issue_signature(issue) for issue in current_ax_issues
        }
        new_axiom_issues = [
            issue for issue in next_ax_issues
            if self._issue_signature(issue) not in current_ax_sigs
        ]

        # 规则重校验：只关心 active 规则（不依赖已移除的 enabled 列）。
        rule_rows = [
            r for r in await self._load_rule_rows(tenant_id, kb_id)
            if _rule_is_active(r)
        ]
        raw_rules = [_rule_payload_for_compat(r) for r in rule_rows]
        before_norm, before_issues = check_rules(raw_rules, context, current_active)
        after_norm, after_issues = check_rules(raw_rules, context, next_active)
        before_issues.extend(check_rule_conflicts(
            before_norm, context, active_axioms=current_active,
        ))
        after_issues.extend(check_rule_conflicts(
            after_norm, context, active_axioms=next_active,
        ))
        before_by_rule = self._group_issues(before_issues)
        after_by_rule = self._group_issues(after_issues)

        affected_rules: list[dict] = []
        has_any_violation = any(
            issue.get("severity") == "Violation" for issue in new_axiom_issues
        )
        for rule in rule_rows:
            key = str(_row_get(rule, "rule_key", "") or "")
            before = before_by_rule.get(key, {})
            after = after_by_rule.get(key, {})
            new_issues = [
                issue for sig, issue in after.items() if sig not in before
            ]
            resolved_issues = [
                issue for sig, issue in before.items() if sig not in after
            ]
            if not new_issues and not resolved_issues:
                continue
            if any(i.get("severity") == "Violation" for i in new_issues):
                has_any_violation = True
            affected_rules.append({
                "rule_key": key,
                "name": str(_row_get(rule, "name", "") or key),
                "status": normalize_axiom_status(
                    _row_get(rule, "status", ""), default=AXIOM_STATUS_INACTIVE,
                ),
                "new_issues": new_issues,
                "resolved_issues": resolved_issues,
            })

        notes: list[str] = []
        if kind in {"propertyChain", "datatypeFacet"}:
            notes.append("display_only")
        if kind in {"disjointWith", "equivalentClass"}:
            notes.append("conflict_only")
        if not any(impact["summary"].values()) and not affected_rules:
            notes.append("no_impact")

        return {
            "axiom_key": axiom_key,
            "from_status": from_status,
            "to_status": to_status,
            "impact": impact,
            "affected_rules": affected_rules,
            "new_axiom_issues": new_axiom_issues,
            "has_violation": has_any_violation,
            "notes": notes,
        }

    async def _preview_status_internal(
        self, tenant_id: str, kb_id: str, axiom_key: str, status: str,
    ):
        tenant_id = require_tenant(tenant_id)
        target_status = self._normalize_status_input(status)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        row = self._find_row(rows, axiom_key)
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.ontology_axiom.not_found",
                    params={"axiom_key": axiom_key},
                    fallback=f"公理不存在: {axiom_key}",
                ),
            )

        row_data = _row_dict(row)
        from_status = normalize_axiom_status(
            row_data.get("status"), default=AXIOM_STATUS_ACTIVE,
        )
        current_active = self._canonical_active(rows, context)

        if from_status == target_status:
            base = {**row_data, "status": from_status}
            issues = self._item_issues(base, context, current_active)
            axiom = self._decorate(base, context, issues=issues)
            preview = {
                "axiom_key": axiom_key,
                "from_status": from_status,
                "to_status": target_status,
                "status": target_status,
                "unchanged": True,
                "axiom": axiom,
                "impact": {
                    "entities": [], "relations": [], "attributes": [],
                    "characteristics": [],
                    "summary": dict(_ZERO_IMPACT_SUMMARY),
                },
                "affected_rules": [],
                "new_axiom_issues": [],
                "has_violation": False,
                "notes": [],
            }
            return context, rows, preview

        next_active: list[dict] = []
        for item_row in rows:
            item_data = _row_dict(item_row)
            item_key = str(item_data.get("axiom_key") or "")
            if item_key == str(axiom_key):
                if target_status == AXIOM_STATUS_ACTIVE:
                    next_active.append(self._canonical_axiom(
                        item_data, context, status=AXIOM_STATUS_ACTIVE,
                    ))
                continue
            if normalize_axiom_status(item_data.get("status"), default="inactive") \
                    == AXIOM_STATUS_ACTIVE:
                next_active.append(self._canonical_axiom(
                    item_data, context, status=AXIOM_STATUS_ACTIVE,
                ))

        kind = str(row_data.get("kind") or "")
        preview = await self._evaluate_change(
            tenant_id, kb_id, context, current_active, next_active,
            axiom_key, from_status, target_status, kind,
        )
        base = {**row_data, "status": from_status}
        issues = self._item_issues(base, context, current_active)
        preview["axiom"] = self._decorate(base, context, issues=issues)
        preview["unchanged"] = False
        preview["status"] = target_status
        return context, rows, preview

    async def preview_axiom_status(
        self, tenant_id: str, kb_id: str, axiom_key: str, status: str,
    ) -> dict:
        """预览启用/停用的读时展开变化与规则校验变化；不写库。"""
        _, _, preview = await self._preview_status_internal(
            tenant_id, kb_id, axiom_key, status,
        )
        return preview

    async def set_axiom_status(
        self,
        tenant_id: str,
        kb_id: str,
        axiom_key: str,
        status: str,
        user_id: str = "",
        force: bool = False,
        expected_status: Optional[str] = None,
    ) -> dict:
        """启用/停用公理；置 active 有新增规则 Violation 时默认阻断，force=True 放行。"""
        tenant_id = require_tenant(tenant_id)
        context, rows, preview = await self._preview_status_internal(
            tenant_id, kb_id, axiom_key, status,
        )
        target_status = preview["to_status"]
        if preview.get("unchanged"):
            return {**preview, "applied": False}
        # 关闭直接成功；只有置 active 才会因规则冲突被阻断。
        if target_status == AXIOM_STATUS_ACTIVE and preview.get("has_violation") and not force:
            self._raise_rule_violation(preview)

        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            row = await repo.get_by_key(tenant_id, kb_id, axiom_key)
            if row is None:
                raise ResourceNotFoundError(
                    message=translate(
                        "err.ontology_axiom.not_found",
                        params={"axiom_key": axiom_key},
                        fallback=f"公理不存在: {axiom_key}",
                    ),
                )
            current_status = normalize_axiom_status(
                _row_get(row, "status", ""), default=AXIOM_STATUS_ACTIVE,
            )
            if expected_status is not None:
                expected = normalize_axiom_status(expected_status, default="")
                if current_status != expected:
                    raise ResourceConflictError(
                        message=translate(
                            "err.ontology_axiom.status_conflict",
                            fallback="公理状态已被其他操作修改，请刷新后重试",
                        ),
                        details={"current_status": current_status},
                    )
            _set_row_field(row, "status", target_status)
            _set_row_field(row, "updated_by", user_id or None)
            row_data = _row_dict(row)
        row_data["status"] = target_status
        others = self._canonical_active(rows, context, exclude_key=axiom_key)
        new_active = list(others)
        if target_status == AXIOM_STATUS_ACTIVE:
            new_active.append(self._canonical_axiom(
                row_data, context, status=AXIOM_STATUS_ACTIVE,
            ))
        issues = self._item_issues(row_data, context, new_active)
        axiom = self._decorate(row_data, context, issues=issues)
        await self._invalidate_compile_cache(tenant_id, kb_id)
        return {**preview, "axiom": axiom, "status": target_status, "applied": True}

    # ── 校验 / 导入导出 ─────────────────────────────────────────

    @staticmethod
    def _normalized_api_dict(axiom: dict) -> dict:
        out: dict = {
            "axiom_key": axiom.get("axiom_key"),
            "kind": axiom.get("kind"),
            "subject": axiom.get("subject") or {},
            "object": axiom.get("object"),
            "chain": axiom.get("chain") or [],
            "facets": axiom.get("facets") or [],
            "status": normalize_axiom_status(
                axiom.get("status"), default=AXIOM_STATUS_ACTIVE,
            ),
            "source": axiom.get("source") or "imported",
            "origin": axiom.get("origin") or "imported",
            "description": axiom.get("description"),
        }
        if axiom.get("module"):
            out["module"] = axiom.get("module")
        if axiom.get("base_revision") is not None:
            out["base_revision"] = axiom.get("base_revision")
        return out

    async def validate_axioms(
        self, tenant_id: str, kb_id: str, payload: dict,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        context = await self._context(tenant_id, kb_id)
        rows = await self._load_rows(tenant_id, kb_id)
        raw, parse_errors, parse_warnings = self._extract_payload(payload)
        if parse_errors:
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.invalid_yaml",
                    fallback="公理 YAML 无效",
                ),
                details={"errors": parse_errors},
            )
        validating_keys = {
            str(item.get("axiom_key") or item.get("id") or "").strip()
            for item in raw
            if isinstance(item, dict)
        } - {""}
        active = [
            a for a in self._canonical_active(rows, context)
            if str(a.get("axiom_key") or "") not in validating_keys
        ]
        normalized, issues = check_axioms(raw, context, active)
        # 只返回提交公理引入的新问题，隐藏既有公理之间早已存在的冲突。
        _, baseline_issues = check_axioms([], context, active)
        baseline_sigs = {self._issue_signature(i) for i in baseline_issues}
        issues = [
            issue for issue in issues
            if self._issue_signature(issue) not in baseline_sigs
        ]
        by_key: dict[str, list[dict]] = {}
        for issue in issues:
            target_key = (issue.get("target") or {}).get("id") or ""
            if target_key:
                by_key.setdefault(target_key, []).append(issue)
        attribute_types = self._attribute_types(context)
        items: list[dict] = []
        for axiom in normalized:
            key = str(axiom.get("axiom_key") or "")
            item = self._normalized_api_dict(axiom)
            item = self._decorate(
                item, context,
                issues=by_key.get(key, []),
                attribute_types=attribute_types,
            )
            items.append(item)
        return {
            "contract_version": CONTRACT_VERSION,
            "axioms": items,
            "issues": issues,
            "has_violation": has_violation(issues),
            "warnings": parse_warnings,
        }

    async def import_axioms(
        self,
        tenant_id: str,
        kb_id: str,
        yaml_text: str,
        *,
        user_id: str = "",
        dry_run: bool = False,
        mode: str = "merge",
        removed_axiom_keys: Optional[list[str]] = None,
        force: bool = False,
    ) -> dict:
        payload, errors, warnings = parse_axiom_yaml(yaml_text)
        if errors or payload is None:
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.invalid_yaml",
                    fallback="公理 YAML 无效",
                ),
                details={"errors": errors},
            )
        removed = list(payload.get("removed_axiom_keys") or [])
        for key in removed_axiom_keys or []:
            key = str(key or "").strip()
            if key and key not in removed:
                removed.append(key)
        return await self.import_axiom_list(
            tenant_id, kb_id, payload.get("axioms") or [],
            user_id=user_id, dry_run=dry_run, mode=mode,
            removed_axiom_keys=removed, warnings=warnings, force=force,
        )

    async def import_axiom_list(
        self,
        tenant_id: str,
        kb_id: str,
        axioms: list[dict],
        *,
        user_id: str = "",
        dry_run: bool = False,
        mode: str = "merge",
        removed_axiom_keys: Optional[list[str]] = None,
        schema_override: Optional[dict] = None,
        warnings: Optional[list[str]] = None,
        force: bool = False,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        mode = (mode or "merge").strip().lower()
        if mode not in {"merge", "replace"}:
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.invalid_mode",
                    params={"mode": mode},
                    fallback=f"不支持的导入模式: {mode}",
                ),
            )
        warnings = list(warnings or [])
        removed = []
        for key in removed_axiom_keys or []:
            key = str(key or "").strip()
            if key and key not in removed:
                removed.append(key)

        seen_keys: set[str] = set()
        duplicate_keys: list[str] = []
        for item in axioms:
            if not isinstance(item, dict):
                continue
            key = str(item.get("axiom_key") or item.get("id") or "").strip()
            if not key:
                continue
            if key in seen_keys and key not in duplicate_keys:
                duplicate_keys.append(key)
            seen_keys.add(key)
        if duplicate_keys:
            raise InvalidParameterError(
                message="导入公理中存在重复的 axiom_key",
                details={
                    "field": "axioms",
                    "reason": "duplicate_axiom_key",
                    "duplicate_keys": duplicate_keys,
                },
            )

        context = await self._context(tenant_id, kb_id, schema_override)
        rows = await self._load_rows(tenant_id, kb_id)
        existing_by_key = {
            str(_row_get(row, "axiom_key", "") or ""): row for row in rows
        }
        existing_active = self._canonical_active(rows, context)
        # 本批会替换/移除的同 key 旧公理不能参与校验，否则修改或翻转现有公理
        # 时会被自己的旧版本冲突/环阻断；replace 模式旧公理整批作废，同理排除。
        incoming_keys = {
            str(item.get("axiom_key") or item.get("id") or "").strip()
            for item in axioms
            if isinstance(item, dict)
        } - {""}
        excluded_keys = incoming_keys | set(removed)
        if mode == "replace":
            validation_existing: list[dict] = []
        else:
            validation_existing = [
                item for item in existing_active
                if str(item.get("axiom_key") or "") not in excluded_keys
            ]
        normalized, issues = check_axioms(axioms, context, validation_existing)
        if has_violation(issues) and not dry_run:
            violations = [i for i in issues if i.get("severity") == "Violation"]
            raise InvalidParameterError(
                message=translate(
                    "err.ontology_axiom.validation_failed",
                    fallback="公理校验失败，未写入",
                ),
                details={"issues": violations[:50]},
            )

        existing_hashes: dict[str, str] = {}
        for key, row in existing_by_key.items():
            canonical_row = self._canonical_axiom(_row_dict(row), context)
            existing_hashes[key] = axiom_content_hash(canonical_row)

        plan = self._build_plan(
            normalized, existing_by_key, mode=mode, removed=removed,
            existing_hashes=existing_hashes, context=context,
        )
        # 模拟导入后的 active 公理集合，评估对 active 规则的新增 Violation。
        simulated = {key: _row_dict(row) for key, row in existing_by_key.items()}
        for item in plan["items"]:
            action = item.get("action")
            key = item.get("axiom_key")
            if action == "reject":
                simulated.pop(key, None)
            elif action in {"create", "update", "unchanged"} and item.get("axiom"):
                simulated[key] = dict(item["axiom"])
        next_active = self._canonical_active(list(simulated.values()), context)
        rule_violations, affected_rules = await self._rule_violation_delta(
            tenant_id, kb_id, context, existing_active, next_active,
        )
        if rule_violations:
            _seen: set[str] = set()
            _merged: list[dict] = []
            for _issue_item in [*issues, *rule_violations]:
                _sig = self._issue_signature(_issue_item)
                if _sig in _seen:
                    continue
                _seen.add(_sig)
                _merged.append(_issue_item)
            issues = _merged
            if dry_run:
                return {
                    "dry_run": True,
                    "contract_version": CONTRACT_VERSION,
                    "summary": plan["summary"],
                    "plan": plan["items"],
                    "issues": issues,
                    "warnings": warnings,
                    "affected_rules": affected_rules,
                }
            if not force:
                raise ResourceConflictError(
                    message=translate(
                        "err.ontology_axiom.status_rule_violation",
                        fallback="公理状态变更会导致规则校验失败，请先处理受影响规则",
                    ),
                    details={
                        "issues": rule_violations[:50],
                        "affected_rules": affected_rules,
                    },
                )
        if dry_run:
            return {
                "dry_run": True,
                "contract_version": CONTRACT_VERSION,
                "summary": plan["summary"],
                "plan": plan["items"],
                "issues": issues,
                "warnings": warnings,
                "affected_rules": affected_rules,
            }

        async with self._session_cm() as session:
            repo = self._repo_cls(session)
            written = []
            for item in plan["items"]:
                key = item["axiom_key"]
                existing = existing_by_key.get(key)
                # plan 阶段读的行来自另一个 session；更新/作废前必须在当前
                # session 里重新取一次，否则改的是 detached 对象、不会落库。
                if item["action"] in {"update", "reject"}:
                    existing = await repo.get_by_key(tenant_id, kb_id, key) or existing
                if item["action"] == "unchanged":
                    continue
                if item["action"] == "reject":
                    # 两态后不再写 rejected；被移除的旧公理统一置 inactive。
                    if existing is not None:
                        old_hash = axiom_content_hash(self._canonical_axiom(
                            _row_dict(existing), context,
                        ))
                        _set_row_field(existing, "status", AXIOM_STATUS_INACTIVE)
                        _set_row_field(existing, "content_hash", old_hash)
                        _set_row_field(existing, "updated_by", user_id or None)
                    continue
                if item["action"] == "conflict":
                    continue
                axiom = item["axiom"]
                if existing is None:
                    row = OntologyAxiom(
                        tenant_id=tenant_id,
                        knowledge_base_id=kb_id,
                        axiom_key=key,
                        kind=axiom["kind"],
                        subject=axiom.get("subject") or {},
                        object_ref=axiom.get("object"),
                        chain=axiom.get("chain") or [],
                        facets=axiom.get("facets") or [],
                        status=axiom.get("status") or AXIOM_STATUS_ACTIVE,
                        source=axiom.get("source") or "imported",
                        origin=axiom.get("origin") or "imported",
                        module=axiom.get("module"),
                        description=axiom.get("description"),
                        content_revision=1,
                        content_hash=axiom.get("content_hash"),
                        created_by=user_id or None,
                        updated_by=user_id or None,
                    )
                    await repo.create(row)
                    written.append({"axiom_key": key, "content_revision": 1})
                else:
                    old_row = _row_dict(existing)
                    old_hash = axiom_content_hash(
                        self._canonical_axiom(old_row, context),
                    )
                    new_hash = axiom.get("content_hash") \
                        or axiom_content_hash(axiom)
                    content_changed = old_hash != new_hash
                    _set_row_field(existing, "kind", axiom["kind"])
                    _set_row_field(existing, "subject", axiom.get("subject") or {})
                    _set_row_field(existing, "object_ref", axiom.get("object"))
                    _set_row_field(existing, "chain", axiom.get("chain") or [])
                    _set_row_field(existing, "facets", axiom.get("facets") or [])
                    _set_row_field(
                        existing, "status",
                        axiom.get("status") or AXIOM_STATUS_ACTIVE,
                    )
                    _set_row_field(existing, "source", axiom.get("source") or "imported")
                    _set_row_field(existing, "origin", axiom.get("origin") or "imported")
                    _set_row_field(existing, "module", axiom.get("module"))
                    _set_row_field(existing, "description", axiom.get("description"))
                    if content_changed:
                        _set_row_field(
                            existing, "content_revision",
                            int(_row_get(existing, "content_revision", 0) or 0) + 1,
                        )
                    _set_row_field(existing, "content_hash", new_hash)
                    _set_row_field(existing, "updated_by", user_id or None)
                    written.append({
                        "axiom_key": key,
                        "content_revision": int(
                            _row_get(existing, "content_revision", 1) or 1
                        ),
                    })
        await self._invalidate_compile_cache(tenant_id, kb_id)
        return {
            "dry_run": False,
            "contract_version": CONTRACT_VERSION,
            "summary": plan["summary"],
            "issues": issues,
            "warnings": warnings,
            "axioms": written,
        }

    @staticmethod
    def _extract_payload(payload: dict) -> tuple[list[dict], list[str], list[str]]:
        payload = payload or {}
        if isinstance(payload.get("axioms"), list):
            return payload["axioms"], [], []
        yaml_text = payload.get("yaml_text")
        if isinstance(yaml_text, str) and yaml_text.strip():
            parsed, errors, warnings = parse_axiom_yaml(yaml_text)
            if parsed is None:
                return [], errors, warnings
            return parsed.get("axioms") or [], [], warnings
        return [], ["缺少 axioms 或 yaml_text"], []

    @staticmethod
    def _build_plan(
        normalized: list[dict],
        existing_by_key: dict[str, Any],
        *,
        mode: str,
        removed: list[str],
        existing_hashes: Optional[dict[str, str]] = None,
        context: Optional[SchemaContext] = None,
    ) -> dict:
        items: list[dict] = []
        summary = {
            "create": 0, "update": 0, "unchanged": 0,
            "reject": 0, "conflict": 0,
        }
        existing_hashes = existing_hashes or {}
        incoming_keys = set()
        for axiom in normalized:
            key = axiom["axiom_key"]
            incoming_keys.add(key)
            existing = existing_by_key.get(key)
            if existing is None:
                action = "create"
            else:
                existing_data = _row_dict(existing)
                old_status = normalize_axiom_status(
                    existing_data.get("status"), default=AXIOM_STATUS_ACTIVE,
                )
                if key in existing_hashes:
                    old_hash = existing_hashes[key]
                else:
                    if context is not None:
                        old_hash = axiom_content_hash(canonicalize_axiom_refs(
                            existing_data, context,
                        ))
                    else:
                        old_hash = str(existing_data.get("content_hash") or "")
                new_hash = str(axiom.get("content_hash") or "")
                new_status = normalize_axiom_status(
                    axiom.get("status"), default=AXIOM_STATUS_ACTIVE,
                )
                if old_hash == new_hash and old_status == new_status:
                    action = "unchanged"
                elif mode == "replace":
                    action = "update"
                else:
                    base = axiom.get("base_revision")
                    current_revision = int(existing_data.get("content_revision") or 0)
                    if base is None or int(base) < current_revision:
                        # 无基线或基线落后：这一条视为双侧编辑冲突，跳过待人工处理。
                        action = "conflict"
                    else:
                        action = "update"
            summary[action] += 1
            items.append({"axiom_key": key, "action": action, "axiom": axiom})

        for key in removed:
            if key in incoming_keys:
                continue
            if key in existing_by_key:
                items.append({"axiom_key": key, "action": "reject"})
                summary["reject"] += 1
            incoming_keys.add(key)

        if mode == "replace":
            for key in existing_by_key:
                if key not in incoming_keys:
                    items.append({"axiom_key": key, "action": "reject"})
                    summary["reject"] += 1
        return {"items": items, "summary": summary}

    async def export_axioms(self, tenant_id: str, kb_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        rows = await self._load_rows(tenant_id, kb_id)
        axioms = [_row_dict(row) for row in rows]
        return {
            "filename": f"{kb_id}_ontology_axioms.yaml",
            "yaml_text": dump_axiom_yaml(axioms, kb_id),
            "count": len(axioms),
            "contract_version": CONTRACT_VERSION,
        }

    async def contract(self) -> dict:
        return contract_payload()


__all__ = ["AxiomService"]
