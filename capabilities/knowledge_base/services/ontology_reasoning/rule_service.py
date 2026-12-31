"""规则服务：CRUD / 启停 / 校验 / 冲突 / 导入导出（T6）。"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ...models.ontology_reasoning_rule import (
    RULE_MODES,
    RULE_MODE_DSL,
    RULE_STATUS_ACTIVE,
    RULE_STATUS_INACTIVE,
    OntologyReasoningRule,
)
from ...repository.ontology_axiom_repository import OntologyAxiomRepository
from ...repository.ontology_reasoning_rule_repository import (
    OntologyReasoningRuleRepository,
)
from .context import ReasoningContext, resolve_reasoning_context
from .rule_checks import (
    RULE_MODE_CONFLICT_CODE,
    check_rules,
    has_violation,
    normalize_rule,
    normalize_rule_status,
    prepare_import_rule,
    rule_content_hash,
    validation_result_from_issues,
)
from .rule_conflicts import check_rule_conflicts
from .rule_parse import ast_to_structured
from .rule_yaml import dump_rule_yaml, parse_rule_yaml

logger = logging.getLogger(__name__)


def _plan_hash(items: list[dict]) -> str:
    raw = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _issue_signature(issue: dict) -> str:
    return json.dumps(issue, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _dedupe_issues(issues: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for item in issues:
        sig = _issue_signature(item)
        if sig not in seen:
            seen.add(sig)
            out.append(item)
    return out


def _active_axioms(ctx: ReasoningContext) -> list[dict]:
    # 规则引用公理只认 active；旧 rejected 分支已废弃。
    return [
        axiom for axiom in (ctx.axioms or [])
        if str(axiom.get("status") or RULE_STATUS_ACTIVE) == RULE_STATUS_ACTIVE
    ]


def _violations(issues: list[dict]) -> list[dict]:
    return [item for item in issues if item.get("severity") == "Violation"]


def _rule_status(value) -> str:
    return RULE_STATUS_ACTIVE if str(value or "") == RULE_STATUS_ACTIVE else RULE_STATUS_INACTIVE


def _serialize_rule(row_or_dict) -> dict:
    """统一响应形状：canonical 规则字段 + 两态 status，不暴露旧 enabled。"""
    data = row_or_dict.to_dict() if hasattr(row_or_dict, "to_dict") else dict(row_or_dict)
    for legacy_key in ("enabled", "enabled_changed_at", "enabled_changed_by"):
        data.pop(legacy_key, None)
    text = data.get("text")
    if text is None:
        text = data.get("dsl") or ""
    text = str(text or "")
    premises = data.get("premises") or []
    conclusion = data.get("conclusion") or {}
    structured = data.get("structured_rule")
    if not isinstance(structured, dict) or not structured.get("premises") or not structured.get("conclusion"):
        derived = ast_to_structured({"premises": premises, "conclusion": conclusion})
        if derived.get("premises") and derived.get("conclusion"):
            structured = derived
        elif not isinstance(structured, dict):
            structured = derived
    mode = data.get("rule_mode")
    data["rule_mode"] = mode if mode in RULE_MODES else RULE_MODE_DSL
    data["structured_rule"] = structured if isinstance(structured, dict) else {}
    data["text"] = text
    data["dsl"] = text
    data["premises"] = premises
    data["conclusion"] = conclusion
    data["status"] = _rule_status(data.get("status"))
    return data


def _stored_rule_payload(row_or_dict) -> dict:
    """存量规则进入规范化前打标：启用旧版对象编码变量的隐式类型补全。"""
    data = _serialize_rule(row_or_dict)
    data["_infer_legacy_types"] = True
    return data


def _rule_content_matches(
    existing, incoming_hash: Optional[str], context=None,
) -> bool:
    """兼容旧版 content_hash（旧算法把 text/status 纳入哈希）。

    存储哈希与入参哈希相等直接命中；否则按当前算法重算存量内容（有上下文时
    先按存量口径规范化）再比较，避免升级后旧行仅因哈希算法或写法差异被误判
    为内容变更。
    """
    expected = str(incoming_hash or "")
    stored = str((
        existing.get("content_hash") if isinstance(existing, dict)
        else getattr(existing, "content_hash", None)
    ) or "")
    if stored == expected:
        return True
    serialized = _serialize_rule(existing)
    if rule_content_hash(serialized) == expected:
        return True
    # 调用方通常传 ReasoningContext；normalize_rule 需要其中的 SchemaContext。
    schema_context = getattr(context, "schema_context", context)
    if schema_context is not None:
        try:
            active_axioms = (
                _active_axioms(context) if hasattr(context, "axioms") else ()
            )
            normalized, _issues = normalize_rule(
                _stored_rule_payload(existing),
                schema_context,
                existing_active=active_axioms,
            )
            if (
                normalized.get("premises")
                and normalized.get("conclusion")
                and str(normalized.get("content_hash") or "") == expected
            ):
                return True
        except Exception:  # noqa: BLE001 — 兼容比较失败按内容变更处理
            pass
    return False


def _normalized_item(rule: dict) -> dict:
    text = rule.get("text") or rule.get("dsl") or ""
    return {
        "rule_key": rule.get("rule_key"),
        "name": rule.get("name"),
        "description": rule.get("description"),
        "rule_mode": rule.get("rule_mode") or RULE_MODE_DSL,
        "structured_rule": rule.get("structured_rule") or ast_to_structured(rule),
        "dsl": text,
        "text": text,
        "premises": rule.get("premises") or [],
        "conclusion": rule.get("conclusion") or {},
        "status": _rule_status(rule.get("status")),
        "origin": rule.get("origin"),
        "module": rule.get("module"),
        "content_hash": rule.get("content_hash"),
    }


def _issues_by_rule(issues: list[dict]) -> dict[str, list[dict]]:
    by_key: dict[str, list[dict]] = {}
    for item in issues:
        target = item.get("target") or {}
        key = target.get("id")
        if key:
            by_key.setdefault(str(key), []).append(item)
    return by_key


class RuleService:
    def __init__(
        self,
        *,
        context_loader=resolve_reasoning_context,
        session_cm=get_db_session,
        rule_repo_cls=OntologyReasoningRuleRepository,
        axiom_repo_cls=OntologyAxiomRepository,
    ):
        self._context_loader = context_loader
        self._session_cm = session_cm
        self._rule_repo_cls = rule_repo_cls
        self._axiom_repo_cls = axiom_repo_cls

    async def _context(self, tenant_id: str, kb_id: str) -> ReasoningContext:
        return await self._context_loader(tenant_id, kb_id)

    async def _load_rules(self, tenant_id: str, kb_id: str) -> list[OntologyReasoningRule]:
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            return await repo.list_by_kb(tenant_id, kb_id, limit=10_000)

    async def _load_axioms(self, tenant_id: str, kb_id: str) -> list[dict]:
        """保留旧辅助方法；新逻辑统一用上下文里的 active 公理。"""
        async with self._session_cm() as session:
            repo = self._axiom_repo_cls(session)
            rows = await repo.list_by_kb(tenant_id, kb_id, limit=10_000)
        return [row.to_dict() for row in rows]

    @staticmethod
    def _raise_mode_conflict(issues: list[dict]) -> None:
        conflicts = [
            item for item in issues
            if item.get("code") == RULE_MODE_CONFLICT_CODE
        ]
        if conflicts:
            raise InvalidParameterError(
                message="同时提供 structured_rule 与 dsl/text 时必须指定 rule_mode",
                details={"field": "rule_mode", "issues": conflicts},
            )

    @staticmethod
    def _new_conflict_issues(
        others: list[dict], candidate: dict, ctx: ReasoningContext,
    ) -> list[dict]:
        """只返回启用该候选规则新引入的冲突（不误伤其它规则的历史问题）。"""
        if candidate.get("status") != RULE_STATUS_ACTIVE:
            return []
        active_axioms = _active_axioms(ctx)
        # 存量规则必须按与候选同一口径规范化（别名、虚拟逆名、旧类型推断），
        # 否则候选规范化后可能与存量原始形态对不上而漏报/误报冲突。
        normalized_others, _ = check_rules(
            others, ctx.schema_context, active_axioms,
        )
        normalized_others = [
            item for item in normalized_others
            if item.get("rule_key") != candidate.get("rule_key")
        ]
        before = check_rule_conflicts(
            normalized_others, ctx.schema_context, active_axioms=active_axioms,
        )
        after = check_rule_conflicts(
            [*normalized_others, candidate], ctx.schema_context,
            active_axioms=active_axioms,
        )
        before_sigs = {_issue_signature(item) for item in before}
        return [
            item for item in after if _issue_signature(item) not in before_sigs
        ]

    def _validate_candidate(
        self, raw: dict, others: list[dict], ctx: ReasoningContext,
    ) -> tuple[dict, list[dict]]:
        """规范化候选规则并返回单条校验 + 新引入冲突 issues。"""
        normalized, own_issues = check_rules(
            [raw], ctx.schema_context, _active_axioms(ctx),
        )
        rule = normalized[0]
        issues = list(own_issues)
        issues.extend(self._new_conflict_issues(others, rule, ctx))
        return rule, _dedupe_issues(issues)

    async def _collect_rule_report(
        self, tenant_id: str, kb_id: str,
    ) -> tuple[ReasoningContext, list[OntologyReasoningRule], list[dict], list[dict]]:
        """一次计算全部规则的 canonical 表示与校验/冲突 issues。"""
        ctx = await self._context(tenant_id, kb_id)
        rows = await self._load_rules(tenant_id, kb_id)
        raw_rules = [_stored_rule_payload(row) for row in rows]
        active_axioms = _active_axioms(ctx)
        normalized, issues = check_rules(
            raw_rules, ctx.schema_context, active_axioms,
        )
        issues.extend(check_rule_conflicts(
            normalized, ctx.schema_context, active_axioms=active_axioms,
        ))
        return ctx, rows, normalized, _dedupe_issues(issues)

    async def list_rules(
        self,
        tenant_id: str,
        kb_id: str,
        keyword: Optional[str] = None,
        status: Optional[str] = None,
        validation_result: Optional[str] = None,
        rule_mode: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        filter_status: Optional[str] = None
        if status is not None and str(status).strip():
            filter_status = normalize_rule_status({"status": status})
            if filter_status is None:
                raise InvalidParameterError(
                    message="status 只能是 active 或 inactive",
                    details={"field": "status"},
                )
        filter_result: Optional[str] = None
        if validation_result is not None and str(validation_result).strip():
            filter_result = str(validation_result).strip().lower()
            if filter_result not in {"pass", "warning", "error"}:
                raise InvalidParameterError(
                    message="validation_result 只能是 pass / warning / error",
                    details={"field": "validation_result"},
                )
        filter_mode: Optional[str] = None
        if rule_mode is not None and str(rule_mode).strip():
            filter_mode = str(rule_mode).strip().lower()
            if filter_mode not in RULE_MODES:
                raise InvalidParameterError(
                    message="rule_mode 只能是 structured 或 dsl",
                    details={"field": "rule_mode"},
                )

        _, rows, normalized, all_issues = await self._collect_rule_report(tenant_id, kb_id)
        by_key = _issues_by_rule(all_issues)
        normalized_by_key = {rule.get("rule_key"): rule for rule in normalized}

        items: list[dict] = []
        keyword_lower = str(keyword or "").strip().lower()
        for row in rows:
            item = _serialize_rule(row)
            canonical = normalized_by_key.get(row.rule_key)
            if canonical:
                for field in (
                    "rule_mode", "structured_rule", "dsl", "text",
                    "premises", "conclusion", "status", "content_hash",
                ):
                    item[field] = canonical.get(field)
            rule_issues = by_key.get(row.rule_key, [])
            item["issues"] = rule_issues
            item["validation_result"] = validation_result_from_issues(rule_issues)
            if keyword_lower and keyword_lower not in str(item.get("name") or "").lower():
                continue
            if filter_status and item.get("status") != filter_status:
                continue
            if filter_result and item.get("validation_result") != filter_result:
                continue
            if filter_mode and item.get("rule_mode") != filter_mode:
                continue
            items.append(item)

        total = len(items)
        if page is not None or page_size is not None:
            try:
                page_num = int(page if page is not None else 1)
                size_num = int(page_size if page_size is not None else 20)
            except (TypeError, ValueError):
                raise InvalidParameterError(
                    message="page / page_size 必须是正整数",
                    details={"field": "page"},
                )
            if page_num < 1 or size_num < 1:
                raise InvalidParameterError(
                    message="page / page_size 必须是正整数",
                    details={"field": "page"},
                )
            start = (page_num - 1) * size_num
            return {
                "items": items[start:start + size_num],
                "total": total,
                "page": page_num,
                "page_size": size_num,
            }
        return {"items": items, "total": total}

    async def get_rule(self, tenant_id: str, kb_id: str, rule_key: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        _, rows, normalized, all_issues = await self._collect_rule_report(tenant_id, kb_id)
        row = next((r for r in rows if r.rule_key == rule_key), None)
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.reasoning_rule.not_found",
                    params={"rule_key": rule_key},
                    fallback=f"规则不存在: {rule_key}",
                ),
            )
        by_key = _issues_by_rule(all_issues)
        item = _serialize_rule(row)
        canonical = next(
            (rule for rule in normalized if rule.get("rule_key") == rule_key), None,
        )
        if canonical:
            for field in (
                "rule_mode", "structured_rule", "dsl", "text",
                "premises", "conclusion", "status", "content_hash",
            ):
                item[field] = canonical.get(field)
        rule_issues = by_key.get(rule_key, [])
        item["issues"] = rule_issues
        item["validation_result"] = validation_result_from_issues(rule_issues)
        return item

    async def get_rule_conflicts(self, tenant_id: str, kb_id: str) -> dict:
        """冲突报告：只读汇总全部规则 issues，不写库。"""
        tenant_id = require_tenant(tenant_id)
        _, rows, _, all_issues = await self._collect_rule_report(tenant_id, kb_id)
        by_key = _issues_by_rule(all_issues)
        summary = {"error": 0, "warning": 0, "pass": 0, "total": 0}
        ranked: list[tuple[int, int, dict]] = []
        for index, row in enumerate(rows):
            rule_issues = by_key.get(row.rule_key, [])
            result = validation_result_from_issues(rule_issues)
            summary[result] = summary.get(result, 0) + 1
            summary["total"] += 1
            if not rule_issues:
                continue
            ranked.append((
                0 if result == "error" else 1,
                index,
                {
                    "rule_key": row.rule_key,
                    "name": row.name,
                    "status": _rule_status(row.status),
                    "validation_result": result,
                    "issues": rule_issues,
                },
            ))
        ranked.sort(key=lambda entry: (entry[0], entry[1]))
        return {
            "contract_version": 1,
            "summary": summary,
            "items": [entry[2] for entry in ranked],
        }

    async def validate_rules(self, tenant_id: str, kb_id: str, payload: dict) -> dict:
        tenant_id = require_tenant(tenant_id)
        ctx = await self._context(tenant_id, kb_id)
        raw, parse_errors, warnings = self._extract_payload(payload)
        if parse_errors:
            raise InvalidParameterError(
                message=translate(
                    "err.reasoning_rule.invalid_yaml",
                    fallback="规则 YAML 无效",
                ),
                details={"errors": parse_errors},
            )
        active_axioms = _active_axioms(ctx)
        normalized, issues = check_rules(raw, ctx.schema_context, active_axioms)
        self._raise_mode_conflict(issues)
        issues.extend(check_rule_conflicts(
            normalized, ctx.schema_context, active_axioms=active_axioms,
        ))
        issues = _dedupe_issues(issues)
        by_key = _issues_by_rule(issues)
        rule_items: list[dict] = []
        for rule in normalized:
            item = _normalized_item(rule)
            rule_issues = by_key.get(rule.get("rule_key"), [])
            item["issues"] = rule_issues
            item["validation_result"] = validation_result_from_issues(rule_issues)
            rule_items.append(item)
        return {
            "contract_version": 1,
            "rules": rule_items,
            "issues": issues,
            "has_violation": has_violation(issues),
            "warnings": warnings,
        }

    async def create_rule(
        self, tenant_id: str, kb_id: str, payload: dict, *, user_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        ctx = await self._context(tenant_id, kb_id)
        raw = dict(payload or {})
        raw.setdefault("origin", "platform")
        existing_rows = await self._load_rules(tenant_id, kb_id)
        others = [_stored_rule_payload(row) for row in existing_rows]
        rule, issues = self._validate_candidate(raw, others, ctx)
        self._raise_mode_conflict(issues)
        if has_violation(issues):
            raise InvalidParameterError(
                message=translate(
                    "err.reasoning_rule.validation_failed",
                    fallback="规则校验失败，未写入",
                ),
                details={"issues": _violations(issues)[:50]},
            )
        if any(r.rule_key == rule["rule_key"] for r in existing_rows):
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.name_conflict",
                params={"name": rule["rule_key"]},
                fallback=f"规则已存在: {rule['rule_key']}",
            ))
        if any(r.name == rule["name"] for r in existing_rows):
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.name_conflict",
                params={"name": rule["name"]},
                fallback=f"规则名称已存在: {rule['name']}",
            ))
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            row = OntologyReasoningRule(
                tenant_id=tenant_id,
                knowledge_base_id=kb_id,
                rule_key=rule["rule_key"],
                name=rule["name"],
                text=rule["text"],
                premises=rule.get("premises") or [],
                conclusion=rule.get("conclusion") or {},
                rule_mode=rule.get("rule_mode") or RULE_MODE_DSL,
                structured_rule=rule.get("structured_rule") or {},
                status=rule.get("status") or RULE_STATUS_ACTIVE,
                origin=rule.get("origin") or "platform",
                module=rule.get("module"),
                description=rule.get("description"),
                content_revision=1,
                content_hash=rule.get("content_hash"),
                created_by=user_id or None,
            )
            await repo.create(row)
        result = _serialize_rule(row)
        result["issues"] = issues
        result["validation_result"] = validation_result_from_issues(issues)
        return result

    async def update_rule(
        self, tenant_id: str, kb_id: str, rule_key: str, payload: dict,
        *, user_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        ctx = await self._context(tenant_id, kb_id)
        rows = await self._load_rules(tenant_id, kb_id)
        row = next((r for r in rows if r.rule_key == rule_key), None)
        if row is None:
            raise ResourceNotFoundError(
                message=translate(
                    "err.reasoning_rule.not_found",
                    params={"rule_key": rule_key},
                    fallback=f"规则不存在: {rule_key}",
                ),
            )
        payload = dict(payload or {})
        expected = payload.get("expected_content_revision")
        if expected is not None and int(expected) != int(row.content_revision or 0):
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.revision_conflict",
                fallback="规则内容已被修改，请刷新后重试",
            ))

        # 规则内容整体按 payload 归一，避免旧行 text / premises / conclusion 残留。
        existing = _serialize_rule(row)
        content_keys = ("rule_mode", "structured_rule", "dsl", "text", "premises", "conclusion")
        content_payload = {key: payload[key] for key in content_keys if key in payload}
        raw: dict = {}
        if content_payload:
            raw.update(content_payload)
        else:
            raw.update({
                "rule_mode": existing["rule_mode"],
                "structured_rule": existing["structured_rule"],
                "text": existing["text"],
                "premises": existing["premises"],
                "conclusion": existing["conclusion"],
                "_infer_legacy_types": True,
            })
        raw["rule_key"] = rule_key
        raw["name"] = payload["name"] if "name" in payload else row.name
        raw["description"] = payload["description"] if "description" in payload else row.description
        raw["module"] = payload["module"] if "module" in payload else row.module
        raw["origin"] = row.origin
        if payload.get("status") is not None:
            raw["status"] = payload["status"]
        elif "enabled" in payload:
            raw["enabled"] = payload["enabled"]
        else:
            raw["status"] = existing["status"]

        others = [
            _stored_rule_payload(r) for r in rows if r.rule_key != rule_key
        ]
        rule, issues = self._validate_candidate(raw, others, ctx)
        self._raise_mode_conflict(issues)
        if has_violation(issues):
            raise InvalidParameterError(
                message=translate(
                    "err.reasoning_rule.validation_failed",
                    fallback="规则校验失败，未写入",
                ),
                details={"issues": _violations(issues)[:50]},
            )
        if any(r.name == rule["name"] for r in rows if r.rule_key != rule_key):
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.name_conflict",
                params={"name": rule["name"]},
                fallback=f"规则名称已存在: {rule['name']}",
            ))
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            current = await repo.get_by_key(tenant_id, kb_id, rule_key)
            if current is None:
                raise ResourceNotFoundError(message="规则不存在")
            new_hash = rule.get("content_hash")
            content_changed = not _rule_content_matches(current, new_hash, ctx)
            current.name = rule["name"]
            current.text = rule["text"]
            current.premises = rule.get("premises") or []
            current.conclusion = rule.get("conclusion") or {}
            current.rule_mode = rule.get("rule_mode") or RULE_MODE_DSL
            current.structured_rule = rule.get("structured_rule") or {}
            current.status = rule.get("status") or RULE_STATUS_ACTIVE
            current.module = rule.get("module")
            current.description = rule.get("description")
            if content_changed:
                current.content_revision = int(current.content_revision or 0) + 1
            current.content_hash = new_hash
            current.updated_by = user_id or None
        result = _serialize_rule(current)
        result["issues"] = issues
        result["validation_result"] = validation_result_from_issues(issues)
        return result

    async def delete_rule(
        self, tenant_id: str, kb_id: str, rule_key: str,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            current = await repo.get_by_key(tenant_id, kb_id, rule_key)
            if current is None:
                raise ResourceNotFoundError(message="规则不存在")
            await repo.delete_soft(current, tenant_id)
        return {"rule_key": rule_key, "deleted": True}

    async def set_rule_status(
        self, tenant_id: str, kb_id: str, rule_key: str, status: str,
        force: bool = False, user_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        target_status = normalize_rule_status({"status": status})
        if target_status is None:
            raise InvalidParameterError(
                message="status 只能是 active 或 inactive",
                details={"field": "status"},
            )
        ctx = await self._context(tenant_id, kb_id)
        rows = await self._load_rules(tenant_id, kb_id)
        row = next((r for r in rows if r.rule_key == rule_key), None)
        if row is None:
            raise ResourceNotFoundError(message="规则不存在")

        issues: list[dict] = []
        if target_status == RULE_STATUS_ACTIVE:
            candidate_payload = _stored_rule_payload(row)
            candidate_payload["status"] = RULE_STATUS_ACTIVE
            others = [
                _stored_rule_payload(r) for r in rows if r.rule_key != rule_key
            ]
            rule, issues = self._validate_candidate(candidate_payload, others, ctx)
            self._raise_mode_conflict(issues)
            violations = _violations(issues)
            if violations and not force:
                raise ResourceConflictError(
                    message=translate(
                        "err.reasoning_rule.enable_conflict",
                        fallback="启用失败：存在规则冲突",
                    ),
                    details={"issues": issues[:50]},
                )
        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            current = await repo.get_by_key(tenant_id, kb_id, rule_key)
            if current is None:
                raise ResourceNotFoundError(message="规则不存在")
            current.status = target_status
            current.updated_by = user_id or None
        result = _serialize_rule(current)
        result["issues"] = issues
        result["validation_result"] = validation_result_from_issues(issues)
        result["applied"] = True
        result["has_violation"] = bool(_violations(issues))
        return result

    async def set_enabled(
        self, tenant_id: str, kb_id: str, rule_key: str, enabled: bool,
        *, user_id: str = "", force: bool = False,
    ) -> dict:
        """旧启停接口兼容别名：enabled 映射到两态 status。"""
        if not isinstance(enabled, bool):
            raise InvalidParameterError(message="enabled 必须是布尔值")
        return await self.set_rule_status(
            tenant_id, kb_id, rule_key,
            RULE_STATUS_ACTIVE if enabled else RULE_STATUS_INACTIVE,
            force=force, user_id=user_id,
        )

    async def preview_reasoning(
        self, tenant_id: str, kb_id: str, *,
        rule_keys: Optional[list[str]] = None,
        rule_ast: Optional[dict] = None,
        rule: Optional[dict] = None,
        rule_mode: Optional[str] = None,
        structured_rule: Optional[dict] = None,
        dsl: Optional[str] = None,
        text: Optional[str] = None,
        anchor_entity: str = "",
        limit: int = 200,
        timeout: float = 3.0,
    ) -> dict:
        """只执行规则表（B 档）；结果不写回图、不进作答。

        试跑不受进程总闸 / 库级 reasoning_enabled 限制（本方法本就不读取这两个开关）。
        """
        from .executor import execute_rule
        from .view import build_reasoning_view

        tenant_id = require_tenant(tenant_id)
        ctx = await self._context(tenant_id, kb_id)
        view = build_reasoning_view(ctx)
        limit = max(1, min(int(limit or 200), 1000))

        ast_input = rule_ast if rule_ast is not None else rule
        explicit_input = any(
            value is not None
            for value in (rule_mode, structured_rule, dsl, text)
        )
        if ast_input is None and explicit_input:
            raw: dict = {}
            if rule_mode is not None:
                raw["rule_mode"] = rule_mode
            if structured_rule is not None:
                raw["structured_rule"] = structured_rule
            if dsl is not None:
                raw["dsl"] = dsl
            if text is not None:
                raw["text"] = text
            ast_input = raw

        selected: list[dict] = []
        skipped: list[dict] = []
        active_axioms = _active_axioms(ctx)
        if ast_input is not None:
            normalized, issues = check_rules(
                [ast_input], ctx.schema_context, active_axioms,
            )
            self._raise_mode_conflict(issues)
            if has_violation(issues):
                return {
                    "contract_version": 1,
                    "results": [],
                    "issues": issues,
                    "skipped": [],
                }
            selected = normalized
        else:
            rows = await self._load_rules(tenant_id, kb_id)
            raw_rows = [_stored_rule_payload(row) for row in rows]
            normalized, issues = check_rules(
                raw_rows, ctx.schema_context, active_axioms,
            )
            by_key = {rule["rule_key"]: rule for rule in normalized}
            wanted = set(rule_keys or [])
            for row in rows:
                if _rule_status(row.status) != RULE_STATUS_ACTIVE:
                    continue
                if wanted and row.rule_key not in wanted:
                    continue
                rule_issues = [
                    item for item in issues
                    if (item.get("target") or {}).get("id") == row.rule_key
                ]
                if has_violation(rule_issues):
                    skipped.append({
                        "rule_key": row.rule_key,
                        "reason": "validation",
                        "issues": rule_issues,
                    })
                    continue
                rule_item = by_key.get(row.rule_key)
                if rule_item:
                    selected.append(rule_item)

        # T9：按依赖图分层；上游规则结论作为下游规则的额外事实。
        layers = self._rule_layers(selected)
        extra_edges: list[dict] = []
        extra_types: list[dict] = []
        results: list[dict] = []
        for layer_index, layer in enumerate(layers, start=1):
            layer_results = []
            for rule_item in layer:
                out = await execute_rule(
                    rule_item, view,
                    tenant_id=tenant_id, kb_id=kb_id,
                    limit=limit, timeout=timeout,
                    anchor_entity=(anchor_entity or "").strip(),
                    extra_edges=extra_edges,
                    extra_types=extra_types,
                )
                out["layer"] = layer_index
                layer_results.append(out)
                results.append(out)
            for out in layer_results:
                for item in out.get("derived") or []:
                    docs = (item.get("premise") or {}).get("doc_ids") or []
                    if item.get("p") == "type":
                        extra_types.append({
                            "s": item.get("s"),
                            "cls": item.get("o"),
                            "docs": docs,
                        })
                    else:
                        extra_edges.append({
                            "s": item.get("s"),
                            "p": item.get("p"),
                            "o": item.get("o"),
                            "docs": docs,
                        })
            # 去重并给单层输入封顶，防止链式规则把 Cypher 参数撑爆。
            extra_edges = list({
                (e.get("s"), e.get("p"), e.get("o")): e for e in extra_edges
            }.values())[:1000]
            extra_types = list({
                (t.get("s"), t.get("cls")): t for t in extra_types
            }.values())[:1000]
        return {
            "contract_version": 1,
            "results": results,
            "skipped": skipped,
            "issues": [],
        }

    @staticmethod
    def _rule_layers(rules: list[dict]) -> list[list[dict]]:
        """按「结论谓词出现在另一条前提」建依赖图，做拓扑分层；成环时兜底单层。"""
        if not rules:
            return []

        def predicate(atom: dict) -> str:
            if atom.get("kind") == "rel":
                return f"rel:{atom.get('p')}"
            return f"type:{atom.get('cls')}"

        by_key = {rule.get("rule_key"): rule for rule in rules}
        conclusions = {
            key: predicate(rule.get("conclusion") or {})
            for key, rule in by_key.items()
            if rule.get("conclusion")
        }
        deps: dict[str, set[str]] = {}
        for key, rule in by_key.items():
            premise_preds = {
                predicate(atom) for atom in (rule.get("premises") or [])
            }
            deps[key] = {
                other for other, pred in conclusions.items()
                if other != key and pred in premise_preds
            }

        remaining = set(by_key)
        layers: list[list[dict]] = []
        while remaining:
            layer_keys = {
                key for key in remaining
                if not (deps.get(key, set()) & remaining)
            }
            if not layer_keys:
                # 成环：规则校验本应拦截；这里兜底为单层，避免死循环。
                layer_keys = set(remaining)
            layers.append([by_key[key] for key in sorted(layer_keys)])
            remaining -= layer_keys
        return layers

    async def export_rules(self, tenant_id: str, kb_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        rows = await self._load_rules(tenant_id, kb_id)
        try:
            ctx = await self._context(tenant_id, kb_id)
        except Exception as exc:  # noqa: BLE001 — 导出不能因 schema 上下文异常不可用
            logger.warning(
                "export_rules schema context load failed kb=%s: %s", kb_id, exc,
            )
            ctx = None
        active_axioms = _active_axioms(ctx) if ctx is not None else []
        rules: list[dict] = []
        for row in rows:
            item = _serialize_rule(row)
            # 导出与列表/试跑同口径：存量旧结构化规则先应用类型推断再写出，
            # 否则导出→导入会把推断后的展示形态丢掉。
            if ctx is not None:
                normalized, _issues = normalize_rule(
                    _stored_rule_payload(row),
                    ctx.schema_context,
                    existing_active=active_axioms,
                )
                if normalized.get("premises") and normalized.get("conclusion"):
                    item.update({
                        "text": normalized.get("text") or item.get("text") or "",
                        "dsl": normalized.get("text") or item.get("dsl") or "",
                        "premises": normalized.get("premises") or [],
                        "conclusion": normalized.get("conclusion") or {},
                    })
            rules.append(item)
        return {
            "filename": f"{kb_id}_reasoning_rules.yaml",
            "yaml_text": dump_rule_yaml(rules, kb_id),
            "count": len(rules),
            "contract_version": 1,
        }

    async def import_rules(
        self, tenant_id: str, kb_id: str, yaml_text: str, *,
        user_id: str = "", dry_run: bool = False, mode: str = "merge",
        removed_rule_keys: Optional[list[str]] = None,
        plan_hash: Optional[str] = None, override_enabled: bool = False,
    ) -> dict:
        payload, errors, warnings = parse_rule_yaml(yaml_text)
        if errors or payload is None:
            raise InvalidParameterError(
                message=translate(
                    "err.reasoning_rule.invalid_yaml",
                    fallback="规则 YAML 无效",
                ),
                details={"errors": errors},
            )
        removed = list(payload.get("removed_rule_keys") or [])
        for key in removed_rule_keys or []:
            key = str(key or "").strip()
            if key and key not in removed:
                removed.append(key)
        return await self.import_rule_list(
            tenant_id, kb_id, payload.get("rules") or [],
            user_id=user_id, dry_run=dry_run, mode=mode,
            removed_rule_keys=removed, plan_hash=plan_hash,
            override_enabled=override_enabled, warnings=warnings,
        )

    async def import_rule_list(
        self, tenant_id: str, kb_id: str, rules: list[dict], *,
        user_id: str = "", dry_run: bool = False, mode: str = "merge",
        removed_rule_keys: Optional[list[str]] = None,
        plan_hash: Optional[str] = None, override_enabled: bool = False,
        warnings: Optional[list[str]] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        del override_enabled  # status 已是唯一启停字段，YAML 导入直接按 status 落库
        mode = (mode or "merge").strip().lower()
        if mode not in {"merge", "replace"}:
            raise InvalidParameterError(message=f"不支持的导入模式: {mode}")
        ctx = await self._context(tenant_id, kb_id)
        rows = await self._load_rules(tenant_id, kb_id)
        existing_by_key = {row.rule_key: row for row in rows}
        prepared = [prepare_import_rule(raw) for raw in rules]
        active_axioms = _active_axioms(ctx)
        normalized, issues = check_rules(
            prepared, ctx.schema_context, active_axioms,
        )
        incoming_keys = {rule["rule_key"] for rule in normalized}
        if len(incoming_keys) != len(normalized):
            raise InvalidParameterError(
                message="导入规则中存在重复的 rule_key",
                details={"field": "rules", "reason": "duplicate_rule_key"},
            )
        # 只校验/阻断由本次导入规则引入的冲突；库里既有的无关规则冲突不应
        # 让一次无关导入整体失败。
        in_names = {str(rule.get("name") or "") for rule in normalized}
        existing_name_conflict = next(
            (
                str(row.name or "") for row in rows
                if row.rule_key not in incoming_keys and str(row.name or "") in in_names
            ),
            None,
        )
        if existing_name_conflict:
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.name_conflict",
                params={"name": existing_name_conflict},
                fallback=f"规则名称已存在: {existing_name_conflict}",
            ))
        if len(in_names) != len(normalized):
            raise InvalidParameterError(
                message="导入规则中存在重复的规则名称",
                details={"field": "rules", "reason": "duplicate_rule_name"},
            )
        removed_keys = {
            str(key or "").strip()
            for key in (removed_rule_keys or [])
            if str(key or "").strip()
        }
        # replace 模式会把所有未出现在入参里的旧规则 rejected；removed_rule_keys
        # 中的旧规则也会被 rejected（仍保留行但已停用，不应再作为冲突基线）。
        conflict_base = [] if mode == "replace" else [
            _stored_rule_payload(row) for row in rows
            if row.rule_key not in incoming_keys
            and row.rule_key not in removed_keys
        ]
        normalized_base, _ = check_rules(
            conflict_base, ctx.schema_context, active_axioms,
        )
        conflict_issues = check_rule_conflicts(
            normalized_base + normalized, ctx.schema_context,
            active_axioms=active_axioms,
        )
        issues.extend(
            issue for issue in conflict_issues
            if str((issue.get("target") or {}).get("id") or "") in incoming_keys
        )
        issues = _dedupe_issues(issues)
        if has_violation(issues) and not dry_run:
            raise InvalidParameterError(
                message=translate(
                    "err.reasoning_rule.validation_failed",
                    fallback="规则校验失败，未写入",
                ),
                details={"issues": _violations(issues)[:50]},
            )
        plan = self._build_plan(
            normalized, existing_by_key, mode=mode,
            removed=list(removed_rule_keys or []),
            context=ctx,
        )
        digest = _plan_hash(plan["items"])
        if not dry_run and plan_hash and plan_hash != digest:
            raise ResourceConflictError(message=translate(
                "err.reasoning_rule.plan_changed",
                fallback="导入计划已变化，请重新预演",
            ))
        if dry_run:
            return {
                "dry_run": True, "contract_version": 1,
                "summary": plan["summary"], "plan": plan["items"],
                "plan_hash": digest, "issues": issues,
                "warnings": list(warnings or []),
            }

        async with self._session_cm() as session:
            repo = self._rule_repo_cls(session)
            for item in plan["items"]:
                key = item["rule_key"]
                action = item["action"]
                current = existing_by_key.get(key)
                if action in {"update", "reject"}:
                    current = await repo.get_by_key(tenant_id, kb_id, key) or current
                if action == "conflict":
                    continue
                if action == "unchanged":
                    new_hash = (item.get("rule") or {}).get("content_hash")
                    if current is not None and (current.content_hash or "") != (new_hash or ""):
                        current = await repo.get_by_key(tenant_id, kb_id, key) or current
                        if current is not None:
                            current.content_hash = new_hash
                            current.updated_by = user_id or None
                    continue
                if action == "reject":
                    if current is not None:
                        # 旧 rejected 状态并入 inactive；切换状态不递增内容修订。
                        current.status = RULE_STATUS_INACTIVE
                        current.updated_by = user_id or None
                    continue
                rule = item["rule"]
                if current is None:
                    row = OntologyReasoningRule(
                        tenant_id=tenant_id, knowledge_base_id=kb_id,
                        rule_key=key, name=rule["name"], text=rule["text"],
                        premises=rule.get("premises") or [],
                        conclusion=rule.get("conclusion") or {},
                        rule_mode=rule.get("rule_mode") or RULE_MODE_DSL,
                        structured_rule=rule.get("structured_rule") or {},
                        status=rule.get("status") or RULE_STATUS_ACTIVE,
                        origin=rule.get("origin") or "imported",
                        module=rule.get("module"),
                        description=rule.get("description"),
                        content_revision=1,
                        content_hash=rule.get("content_hash"),
                        created_by=user_id or None,
                    )
                    await repo.create(row)
                else:
                    new_hash = rule.get("content_hash")
                    content_changed = not _rule_content_matches(current, new_hash, ctx)
                    current.name = rule["name"]
                    current.text = rule["text"]
                    current.premises = rule.get("premises") or []
                    current.conclusion = rule.get("conclusion") or {}
                    current.rule_mode = rule.get("rule_mode") or RULE_MODE_DSL
                    current.structured_rule = rule.get("structured_rule") or {}
                    current.status = rule.get("status") or RULE_STATUS_ACTIVE
                    current.module = rule.get("module")
                    current.description = rule.get("description")
                    if content_changed:
                        current.content_revision = int(current.content_revision or 0) + 1
                    current.content_hash = new_hash
                    current.updated_by = user_id or None
        return {
            "dry_run": False, "contract_version": 1,
            "summary": plan["summary"], "plan_hash": digest,
            "issues": issues, "warnings": list(warnings or []),
        }

    @staticmethod
    def _extract_payload(payload: dict) -> tuple[list[dict], list[str], list[str]]:
        payload = payload or {}
        if isinstance(payload.get("rules"), list):
            return payload["rules"], [], []
        yaml_text = payload.get("yaml_text")
        if isinstance(yaml_text, str) and yaml_text.strip():
            parsed, errors, warnings = parse_rule_yaml(yaml_text)
            if parsed is None:
                return [], errors, warnings
            raw_rules = [prepare_import_rule(r) for r in (parsed.get("rules") or [])]
            return raw_rules, [], warnings
        return [], ["缺少 rules 或 yaml_text"], []

    @staticmethod
    def _build_plan(
        normalized: list[dict], existing_by_key: dict[str, OntologyReasoningRule],
        *, mode: str, removed: list[str], context=None,
    ) -> dict:
        items: list[dict] = []
        summary = {"create": 0, "update": 0, "unchanged": 0, "reject": 0, "conflict": 0}
        incoming_keys: set[str] = set()
        for rule in normalized:
            key = rule["rule_key"]
            incoming_keys.add(key)
            existing = existing_by_key.get(key)
            incoming_status = rule.get("status") or RULE_STATUS_ACTIVE
            if existing is None:
                action = "create"
            else:
                same_content = _rule_content_matches(
                    existing, rule.get("content_hash"), context,
                )
                same_status = _rule_status(existing.status) == incoming_status
                if same_content and same_status:
                    action = "unchanged"
                elif same_content:
                    # 仅状态变化，无需 base_revision 冲突检查。
                    action = "update"
                elif mode == "replace":
                    action = "update"
                else:
                    base = rule.get("base_revision")
                    if base is None or int(base) < int(existing.content_revision or 0):
                        action = "conflict"
                    else:
                        action = "update"
            summary[action] += 1
            items.append({"rule_key": key, "action": action, "rule": rule})
        for key in removed:
            if key in incoming_keys:
                continue
            if key in existing_by_key:
                items.append({"rule_key": key, "action": "reject"})
                summary["reject"] += 1
            incoming_keys.add(key)
        if mode == "replace":
            for key in existing_by_key:
                if key not in incoming_keys:
                    items.append({"rule_key": key, "action": "reject"})
                    summary["reject"] += 1
        return {"items": items, "summary": summary}


__all__ = ["RuleService"]
