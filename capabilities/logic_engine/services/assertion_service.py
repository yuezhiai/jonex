"""回归断言集：把「已知应该判成什么」的样本固化成可重跑用例（执行计划 §9 J7）。

断言自带文本，只依赖「领域包 + 已发布规则集」就能复算 —— 改规则后重跑一次，
立刻知道哪条口径动了、动成什么样。不写账本，不改任何历史结论。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import select

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.tenant import require_tenant

from ..clients.knowledge_base_client import KnowledgeBaseClient
from .ontology_fact_catalog_service import resolve_ontology_fact_catalog
from ..models.document_classification import STATUS_CONFIRMED
from ..models.review_assertion import LogicReviewAssertion
from ..reader import read_labeled_text
from ..repository.logic_config_repository import (
    ReviewProfileRepository,
    DomainRepository,
)
from ..repository.resolved_ruleset_repository import ResolvedRulesetRepository
from ..ruleset_eval import evaluate_ruleset
from ..ruleset_ir import RuleSet, load_ruleset
from .applicability_service import compute_applicability_revision
from .classification_service import DocumentClassificationService
from .planning_service import build_entries
from .resolution_service import resolve_for_execution


def diff_expectation(expected: dict, actual: dict) -> list[dict]:
    """期望 vs 实跑：逐项给出差异（overall + 逐规则），空列表 = 通过。"""
    diffs: list[dict] = []
    want_overall = (expected or {}).get("overall")
    if want_overall and want_overall != actual.get("overall"):
        diffs.append({"kind": "overall_changed", "expected": want_overall, "actual": actual.get("overall")})
    want_decisions = (expected or {}).get("decisions") or {}
    actual_decisions = {d.get('rule_id'): d.get('decision') for d in actual.get('decisions') or []}
    want_facts = (expected or {}).get("facts") or {}
    actual_facts = {d.get("rule_id"): list(d.get("used_facts") or []) for d in actual.get("decisions") or []}
    for rule_id, want in want_decisions.items():
        got = actual_decisions.get(rule_id)
        if got != want:
            diffs.append({
                "kind": "decision_changed",
                "rule_id": rule_id,
                "expected": want,
                "actual": got,
            })
            continue
        # 结论相同但依据的事实变了 —— 同样是口径漂移（基线里没存 facts 时跳过，兼容老断言）
        want_used = sorted(want_facts.get(rule_id) or [])
        got_used = sorted(actual_facts.get(rule_id) or [])
        if want_used and want_used != got_used:
            diffs.append({
                "kind": "facts_changed",
                "rule_id": rule_id,
                "expected": ", ".join(want_used),
                "actual": ", ".join(got_used) or "-",
            })
    return diffs


class AssertionService:
    """断言的增删查与重跑。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        kb_client: Optional[KnowledgeBaseClient] = None,
    ) -> None:
        self._session_cm = session_cm
        self._kb = kb_client or KnowledgeBaseClient()
        self._classification = DocumentClassificationService(session_cm=session_cm)

    async def create(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        name: str,
        sample_text: str,
        expected: Optional[dict] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        if not (sample_text or "").strip():
            raise InvalidParameterError(message="断言样本不能为空")
        # 创建断言是**写**动作：允许把当前解析结果落成版本（复算 run 则只读，见 _load_ruleset）
        await self._ensure_published_release(
            tenant_id, knowledge_base_id, await self._resolve_scope(tenant_id, knowledge_base_id),
        )
        ruleset, catalog, constants, scope, _resolved = await self._load_ruleset(
            tenant_id, knowledge_base_id,
        )
        actual = self._evaluate(ruleset, catalog, constants, sample_text)
        baseline = expected or {
            "overall": actual["overall"],
            "decisions": {d["rule_id"]: d["decision"] for d in actual["decisions"]},
            "facts": {d["rule_id"]: d.get("used_facts") or [] for d in actual["decisions"]},
        }
        async with self._session_cm() as session:
            row = LogicReviewAssertion(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                name=(name or "").strip() or "未命名断言",
                sample_text=sample_text,
                expected_json=baseline,
                created_at=datetime.now(),
            )
            session.add(row)
            await session.commit()
            return {**row.to_dict(), "baseline_actual": actual}

    async def list_for_kb(self, tenant_id: str, knowledge_base_id: str) -> list[dict]:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = (
                await session.execute(
                    select(LogicReviewAssertion)
                    .where(
                        LogicReviewAssertion.tenant_id == tenant_id,
                        LogicReviewAssertion.knowledge_base_id == knowledge_base_id,
                    )
                    .order_by(LogicReviewAssertion.created_at.desc()),
                )
            ).scalars().all()
            return [row.to_dict() for row in rows]

    async def delete(self, tenant_id: str, assertion_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await session.get(LogicReviewAssertion, assertion_id)
            if row is None or row.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"断言不存在: {assertion_id}", details={"assertion_id": assertion_id},
                )
            await session.delete(row)
            await session.commit()
            return {"deleted": True, "assertion_id": assertion_id}

    async def get(self, tenant_id: str, assertion_id: str) -> dict:
        """单条断言详情：样本文本 + 基线结论（逐规则 verdict）。界面「查看」用它。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await session.get(LogicReviewAssertion, assertion_id)
            if row is None or row.tenant_id != tenant_id:
                raise ResourceNotFoundError(
                    message=f"断言不存在: {assertion_id}", details={"assertion_id": assertion_id},
                )
            return row.to_dict()

    async def run(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        scope: str = "",
        category_codes: Optional[list[str]] = None,
        include_general: bool = True,
    ) -> dict:
        """用**当前已发布规则集**重跑断言，返回逐条结果与失败汇总。

        口径（R8）：每条断言按**它自己记录的 scope** 取规则集 —— 断言在创建时就把 scope
        冻在行上，跨 scope 的断言各算各的，不用「知识库默认 scope」去猜（多 scope 库上
        猜出来的口径一定和审查对不上）。

        `category_codes` 给定（或 `include_general=False`）时，先按「同 scope + 同分类
        上下文」算出计划，只拿 executed 的规则去跑；不传就是旧口径（全部规则），
        两种默认下创建与重跑一致，历史基线不受影响。
        """
        tenant_id = require_tenant(tenant_id)
        items = await self.list_for_kb(tenant_id, knowledge_base_id)
        if scope:
            items = [item for item in items if (item.get("scope") or "") == scope]

        contexts: dict[str, dict] = {}
        results: list[dict] = []
        assumed_all = category_codes is None
        for item in items:
            item_scope = str(item.get("scope") or "")
            if item_scope not in contexts:
                ruleset, catalog, constants, resolved_scope, resolved = await self._load_ruleset(
                    tenant_id, knowledge_base_id, scope=item_scope,
                )
                executed = await self._executed_rule_ids(
                    tenant_id, knowledge_base_id, resolved_scope, resolved,
                    category_codes=category_codes, include_general=include_general,
                )
                contexts[item_scope] = {
                    "ruleset": ruleset,
                    "catalog": catalog,
                    "constants": constants,
                    "scope": resolved_scope,
                    "executed": executed,
                }
            context = contexts[item_scope]
            active = context["ruleset"]
            if context["executed"] is not None:
                active = RuleSet(
                    id=context["ruleset"].id, version=context["ruleset"].version,
                    status=context["ruleset"].status,
                    rules=tuple(rule for rule in context["ruleset"].rules
                                if rule.id in context["executed"]),
                )
            actual = self._evaluate(
                active, context["catalog"], context["constants"], item.get("sample_text") or "",
            )
            diffs = diff_expectation(item.get("expected") or {}, actual)
            results.append({
                "assertion_id": item["id"],
                "name": item["name"],
                "scope": context["scope"],
                "passed": not diffs,
                "diffs": diffs,
                "actual": {"overall": actual["overall"]},
            })

        # 最近一次复算结果落库：刷新页面后「查看」里仍能看到与基线的差异
        ran_at = datetime.now()
        async with self._session_cm() as session:
            for result in results:
                row = await session.get(LogicReviewAssertion, result["assertion_id"])
                if row is None or row.tenant_id != tenant_id:
                    continue
                row.last_run_json = {
                    "passed": result["passed"],
                    "diffs": result["diffs"],
                    "actualOverall": (result.get("actual") or {}).get("overall"),
                    "ranAt": ran_at.isoformat(),
                }
                row.last_run_at = ran_at
            await session.commit()
        failed = [item for item in results if not item["passed"]]
        return {
            "total": len(results),
            "passed": len(results) - len(failed),
            "failed": len(failed),
            "results": results,
            # 分类是假设值：不传 category_codes 就等于「按全部分类算」
            "classification_assumed_all": assumed_all,
            "include_general": bool(include_general),
            "scopes": sorted({context["scope"] for context in contexts.values() if context["scope"]}),
        }

    async def _resolve_scope(self, tenant_id: str, knowledge_base_id: str) -> str:
        """断言的 scope：KB 只有一个来源 scope 时用它；没有来源时返回空（走旧口径回退）。"""
        from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

        async with self._session_cm() as session:
            scopes = await RuleSourceBindingRepository(session).list_scopes(tenant_id, knowledge_base_id)
        if not scopes:
            return ""
        if len(scopes) > 1:
            raise InvalidParameterError(
                message="该知识库有多个规则 scope，断言必须显式指定 scope",
                details={"scopes": scopes},
            )
        return scopes[0]

    async def _ensure_published_release(
        self, tenant_id: str, knowledge_base_id: str, scope: str,
    ) -> None:
        """没有已发布解析版本时先落一份（只在写动作里调）。

        为什么不在 `run` 里做：`run_logic_assertions` 是读权限动作，而落版本会 supersede
        线上版本 —— 读动作不该有这种副作用。创建断言本身是写动作，在这里固化是诚实的。
        """
        scope = str(scope or "")
        if not scope:
            return
        async with self._session_cm() as session:
            existing = await ResolvedRulesetRepository(session).get_published(
                tenant_id, knowledge_base_id, scope,
            )
        if existing is not None:
            return
        await resolve_for_execution(
            tenant_id, knowledge_base_id, scope=scope,
            session_cm=self._session_cm, operator="logic-assertion",
        )

    async def _load_ruleset(self, tenant_id: str, knowledge_base_id: str, *, scope: str = ""):
        """断言复算用的规则集：读**已发布**的解析版本，不重算。

        `scope` 通常来自断言行自己记录的那一个；只有历史行没记 scope（空串）时才回落到
        「该 KB 唯一的来源 scope」，多 scope 库上直接报错要求调用方指定。

        这里**不能**用 `resolve_for_execution`：它内部 `get_or_create_resolved_release`
        会在内容变化时 supersede 线上版本 —— 跑一次断言把正在执行的规则集换掉，
        而 `run_logic_assertions` 是读权限动作（实测踩到，与计划预览同一类问题）。
        """
        scope = str(scope or "") or await self._resolve_scope(tenant_id, knowledge_base_id)
        if not scope:
            raise InvalidParameterError(
                message="断言缺少 scope，无法确定复算用的规则集",
                details={"knowledge_base_id": knowledge_base_id},
            )
        async with self._session_cm() as session:
            release = await ResolvedRulesetRepository(session).get_published(
                tenant_id, knowledge_base_id, scope,
            )
        if release is None:
            raise InvalidParameterError(
                message=f"scope 下还没有已发布的解析版本，无法复算断言: {scope}",
                details={"knowledge_base_id": knowledge_base_id, "scope": scope},
            )
        payload = release.ruleset_payload or {}
        ruleset = load_ruleset(payload)
        resolved = {
            "payload": payload,
            "scope": scope,
            "resolved_release": {"release": release.to_dict()},
            "resolution_source": "binding",
        }
        async with self._session_cm() as session:
            domain = await DomainRepository(session).get_by_scope(tenant_id, knowledge_base_id, scope)
            package = None
            profile_id = (domain.profile_id or domain.package_id) if domain is not None else None
            if profile_id:
                package = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
            if package is None:
                package = await ReviewProfileRepository(session).latest_for_scope(tenant_id, scope)
            if package is None:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {scope}", details={"scope": scope},
                )
            overrides = (domain.overrides_json or {}) if domain is not None else {}
            kb_constants = overrides.get("constants") if isinstance(overrides, dict) else None
            constants = (
                kb_constants if isinstance(kb_constants, dict)
                else (package.constants_json or {})
            )
        catalog, _semantic = await resolve_ontology_fact_catalog(
            self._kb,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
        )
        return (
            ruleset,
            catalog,
            constants,
            scope,
            resolved,
        )

    async def _executed_rule_ids(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        resolved: dict,
        *,
        category_codes: Optional[list[str]],
        include_general: bool,
    ) -> Optional[set[str]]:
        """同 scope + 同分类上下文下计划里 executed 的规则；不传上下文返回 None（旧口径）。"""
        if category_codes is None and include_general:
            return None
        release = (resolved.get("resolved_release") or {}).get("release") or {}
        computed = await compute_applicability_revision(
            tenant_id, knowledge_base_id, scope,
            session_cm=self._session_cm, resolved_release_id=str(release.get("id") or ""),
        )
        codes = category_codes
        if codes is None:
            categories = await self._classification.list_categories(
                tenant_id, knowledge_base_id, scope,
            )
            codes = [item.get("code") for item in categories if item.get("code")]
        entries = build_entries(
            resolved.get("payload") or {},
            computed.get("applicability_snapshot") or {},
            {"status": STATUS_CONFIRMED, "category_codes": sorted(str(code) for code in codes or [])},
            include_general=include_general,
        )
        return {entry["rule_id"] for entry in entries if entry["status"] == "executed"}

    @staticmethod
    def _evaluate(ruleset, catalog, constants, text: str) -> dict:
        result = read_labeled_text(text, catalog, document_input_id="assertion", content_sha256="")
        observations = {obs.path: obs for obs in result.observations}
        evaluation = evaluate_ruleset(ruleset, observations, constants)
        return {
            "overall": evaluation.overall,
            "observations": len(result.observations),
            "decisions": [
                {
                    "rule_id": d.rule_id,
                    "decision": d.decision,
                    "reason": d.reason,
                    # 依据的事实也记下来：同一结论但依据变了，同样是口径漂移
                    "used_facts": list(getattr(d, "used_facts", ()) or ()),
                }
                for d in evaluation.decisions
            ],
        }
