"""Jonex Logic 规则审查能力（business.logic_engine.v1）。

对外只有 Gateway → Sidecar `/invoke` 一条链路，本能力不注册 REST 路由。
J0 阶段仅有 `ping` 与 `capability_info`；业务 action 后续按 `_build_dispatch` 逐个加入，
每个 action 都必须进显式权限分组（`require_tenant` + action 级校验）。
"""

from __future__ import annotations

import base64
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from jonex_core.capability import BaseCapability
from jonex_core.capability.models import (
    CapabilityMetadata,
    CapabilityRequest,
    CapabilityResponse,
    CapabilityType,
)
from jonex_core.common.exceptions import JonexException
from jonex_core.common.tenant import require_tenant

from .access_control import enforce_action_access
from .services.classification_service import DocumentClassificationService
from .services.applicability_service import (
    get_applicability_revision,
    get_current_ruleset_state,
    list_applicability_revision_events,
    publish_applicability_revision,
)

logger = logging.getLogger(__name__)

ActionHandler = Callable[[CapabilityRequest, dict], Awaitable[Any]]

#: 进程 build 标识：冻结进审查 snapshot，用于判断实现是否变过
BUILD_SHA_ENV = "JONEX_BUILD_SHA"
#: parser 侧 build 标识：与分析流水线身份绑定，缺失时不得启用输入 v2
PARSER_BUILD_ENV = "LOGIC_MINERU_BUILD_ID"


#: action → 必填 data 字段（缺字段直接 400，不进服务层）
REQUIRED_FIELDS: dict[str, tuple[str, ...]] = {
    "import_logic_domain_package": ("yaml_text",),
    "list_logic_domain_packages": (),
    # 审查方案（领域包的改名）：动作名与参数都保留 package_id 别名，切换期两边都能调
    "list_logic_review_profiles": (),
    "list_logic_review_profile_versions": ("scope",),
    "get_logic_review_profile": (),
    "create_logic_review_profile": ("scope",),
    "save_logic_review_profile_version": (),
    "list_logic_review_profile_regulations": ("profile_id",),
    "add_logic_review_profile_regulation": ("profile_id", "name", "yaml_text"),
    "delete_logic_review_profile_regulation": ("entry_id",),
    "materialize_logic_review_profile_regulations": ("knowledge_base_id", "profile_id"),
    "set_logic_review_profile_template": ("profile_id",),
    "list_logic_domain_package_versions": ("scope",),
    "bind_logic_domain_package": ("knowledge_base_id", "scope"),
    "get_logic_domain_binding": ("knowledge_base_id",),
    "get_logic_kb_constants": ("knowledge_base_id",),
    "save_logic_kb_constants": ("knowledge_base_id", "constants"),
    "create_logic_domain_package": ("scope",),
    "get_logic_domain_package": ("package_id",),
    # 注意：必填校验把 falsy 当缺失，enabled=False 会被判成缺参，所以这里只要求 package_id
    "set_logic_domain_package_enabled": ("package_id",),
    "save_logic_domain_package_version": ("package_id",),
    "delete_logic_domain_package": ("package_id",),
    "list_logic_domains": ("knowledge_base_id",),
    "import_logic_regulation": ("knowledge_base_id", "name", "scope", "yaml_text"),
    "list_logic_regulations": ("knowledge_base_id",),
    # 规制分组（自由文本）：'' = 未分组，同名即同一组
    "set_logic_regulation_folder": ("regulation_id",),
    "get_logic_regulation": ("regulation_id",),
    "delete_logic_regulation": ("regulation_id",),
    "upload_logic_regulation": ("knowledge_base_id", "scope", "file_name", "content_base64"),
    "list_logic_rules": ("knowledge_base_id",),
    "get_logic_regulation_content": ("regulation_id",),
    "re_extract_logic_regulation": ("regulation_id",),
    "fill_logic_rule_samples": ("regulation_id",),
    "clean_logic_rule_evidence": ("regulation_id",),
    # 预览对象存在对象存储里、按 token 取；但权限门要靠 knowledge_base_id 反查空间，
    # 只给 token 会被判 space_not_found（实测 3006），所以这两样一起要。
    "persist_logic_regulation_preview": ("preview_token", "knowledge_base_id"),
    "check_logic_regulation_publishable": ("regulation_id",),
    # 多份规则文件并存：合并后的生效规则集 + 冲突清单
    "list_logic_regulation_releases": ("regulation_id",),
    "get_logic_kb_ruleset": ("knowledge_base_id", "scope"),
    "set_logic_rule_selection": ("knowledge_base_id", "scope", "rule_id", "regulation_id"),
    "set_logic_rule_override_status": (
        "knowledge_base_id", "regulation_id", "rule_id", "status",
    ),
    "start_logic_regulation_preview": ("knowledge_base_id", "scope", "file_name", "content_base64"),
    "get_logic_regulation_preview": ("preview_token", "knowledge_base_id"),
    "retry_logic_regulation_preview": ("preview_token", "knowledge_base_id"),
    "suggest_logic_rule_samples": ("regulation_id",),
    "update_logic_rule_metadata": ("regulation_id", "rule_id"),
    "get_logic_rule_extraction_assessment": ("regulation_id",),
    "update_logic_rule_settings": ("regulation_id", "rule_id"),
    "delete_logic_rule": ("regulation_id", "rule_id"),
    "create_logic_rule": ("regulation_id", "rule"),
    "publish_logic_regulation": ("regulation_id",),
    "upsert_logic_regulation_override": ("knowledge_base_id", "regulation_id", "rule_id", "action"),
    "get_logic_effective_ruleset": ("knowledge_base_id", "regulation_id"),
    "extract_logic_regulation_draft": ("knowledge_base_id", "scope"),
    "update_logic_regulation_ruleset": ("regulation_id", "ruleset"),
    "set_logic_rule_samples": ("regulation_id", "rule_id", "samples"),
    "submit_logic_regulation_review": ("regulation_id",),
    "revert_logic_regulation_to_draft": ("regulation_id",),
    # scope 必填：一个批次只属于一个 (tenant, KB, scope)；单 scope KB 由服务端自动预填
    "create_logic_batch": ("knowledge_base_id", "scope"),
    "list_logic_batches": ("knowledge_base_id",),
    "rename_logic_batch": ("batch_id", "name"),
    "delete_logic_batch": ("batch_id",),
    "refresh_logic_batch_facts": ("batch_id",),
    # 工作台顶部统计条 + 批次卡片上的计数（与材料列表同一出处）
    "get_logic_materials_summary": ("knowledge_base_id",),
    "list_logic_source_scopes": ("knowledge_base_id",),
    "update_logic_regulation_applicability": ("regulation_id", "applicability"),
    "set_logic_rule_applicability": ("regulation_id", "rule_id", "applicability"),
    "publish_logic_applicability_revision": ("knowledge_base_id", "scope"),
    "get_logic_current_ruleset_state": ("knowledge_base_id", "scope"),
    "get_logic_applicability_revision": ("revision_id",),
    "list_logic_applicability_revision_events": ("knowledge_base_id", "scope"),
    "list_logic_document_categories": ("knowledge_base_id", "scope"),
    "create_logic_document_category": ("knowledge_base_id", "scope", "code"),
    "update_logic_document_category": ("knowledge_base_id", "scope", "code"),
    "set_logic_document_categories": ("knowledge_base_id", "scope", "categories"),
    "suggest_logic_document_categories": ("knowledge_base_id", "scope", "document_id"),
    "confirm_logic_document_categories": (
        "knowledge_base_id", "scope", "document_id", "category_codes",
    ),
    "get_logic_document_classification": ("knowledge_base_id", "scope", "document_id"),
    "invalidate_logic_document_classifications": ("knowledge_base_id", "document_id"),
    "run_logic_batch": ("batch_id",),
    "get_logic_review_job": ("job_id",),
    "claim_logic_review_job": ("worker_id",),
    "heartbeat_logic_review_job": ("job_id", "lease_id"),
    "finish_logic_review_job": ("job_id", "lease_id"),
    "capture_logic_review_snapshot": ("job_id", "lease_id"),
    "get_logic_snapshot": ("snapshot_id",),
    "execute_logic_review_job": ("job_id", "lease_id"),
    "list_logic_review_jobs": ("batch_id",),
    "preview_logic_document_rule_plan": ("knowledge_base_id", "scope"),
    "list_logic_document_plan_states": ("knowledge_base_id", "scope"),
    "get_logic_document_plan_state": ("knowledge_base_id", "scope", "document_id"),
    "get_logic_resolved_ruleset_release": ("release_id",),
    # R11：审核后的可选 OWL 语义增强。
    "get_logic_ontology_enrichment_config": ("knowledge_base_id", "scope"),
    "set_logic_ontology_enrichment_config": ("knowledge_base_id", "scope", "mode"),
    "list_logic_ontology_enrichments": ("snapshot_id",),
    "list_logic_rule_sources": ("knowledge_base_id", "scope"),
    # 规则引擎自己的文件表（R11）：上传由网关按 kb_type 分发到这里
    "upload_logic_document": ("knowledge_base_id", "file_name"),
    "list_logic_documents": ("knowledge_base_id",),
    "get_logic_document": ("doc_id",),
    "refresh_logic_document_parse": ("doc_id",),
    "delete_logic_document": ("doc_id",),
    "preview_logic_resolved_release_update": ("knowledge_base_id", "scope"),
    "set_logic_rule_source_enabled": ("knowledge_base_id", "scope", "regulation_id"),
    "switch_logic_rule_source_release": (
        "knowledge_base_id", "scope", "regulation_id", "release_id",
    ),
    "publish_logic_resolved_release": ("knowledge_base_id", "scope"),
    "rollback_logic_resolved_release": ("knowledge_base_id", "scope", "target_release_id"),
    "get_logic_batch_report": ("batch_id",),
    "replay_logic_review_run": ("run_id",),
    "create_logic_assertion": ("knowledge_base_id", "sample_text"),
    "list_logic_assertions": ("knowledge_base_id",),
    "run_logic_assertions": ("knowledge_base_id",),
    "delete_logic_assertion": ("assertion_id",),
    "get_logic_assertion": ("assertion_id",),
    "record_logic_decision": ("run_id", "target_type", "target_key", "decision"),
    "list_logic_decisions": ("run_id",),
    "get_logic_run_report": ("run_id",),
    "list_logic_review_runs": ("batch_id",),
    "get_logic_document_text": ("doc_id",),
    "get_logic_document_file": ("doc_id",),
    "get_logic_document_spans": ("doc_id",),
    "compare_logic_graph_projection": ("run_id",),
    "apply_logic_snapshot_retention": (),
}


async def _kb_ruleset_summary(
    config, tenant_id: str, knowledge_base_id: str, *, scope: str, operator: str = "",
) -> dict:
    """合并后的生效规则集摘要（规则明细不返回，只给数量与冲突清单）。

    摘要字段由 `resolve_kb_ruleset` 一处产出（它已经按 scope 解析并算好来源分布），
    这里不再二次拼装 —— 两处各拼一次的结果是口径一改就有一处忘改（刚踩过）。
    """
    return await config.resolve_kb_ruleset(
        tenant_id, knowledge_base_id, scope=scope, operator=operator,
    )


class LogicEngineCapability(BaseCapability):
    """规则审查能力。"""

    def __init__(self) -> None:
        super().__init__()
        self._dispatch: dict[str, ActionHandler] = self._build_dispatch()

    def _build_metadata(self) -> CapabilityMetadata:
        return CapabilityMetadata(
            capability_id="logic_engine",
            capability_name="Jonex Logic 规则审查",
            capability_type=CapabilityType.BUSINESS,
            version="v1",
            description="规制审查：事实提取、规则判定与审查报告",
            tags=["logic", "review"],
        )

    def _build_dispatch(self) -> dict[str, ActionHandler]:
        # 新增 action 只能加在这里：能力不注册独立 REST 路由。
        return {
            "ping": self._ping,
            "capability_info": self._capability_info,
            "import_logic_domain_package": lambda r, d: self._config().import_domain_package(
                r.tenant_id, d["yaml_text"],
                scope=d.get("scope") or "",
                name=d.get("name") or "",
            ),
            "list_logic_domain_packages": lambda r, d: self._config().list_domain_packages(
                r.tenant_id, include_disabled=bool(d.get("include_disabled")),
            ),
            "list_logic_domain_package_versions": lambda r, d: (
                self._config().list_domain_package_versions(r.tenant_id, d["scope"])
            ),
            "bind_logic_domain_package": lambda r, d: self._config().bind_domain(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                package_id=d.get("package_id") or "",
            ),
            "list_logic_domains": lambda r, d: self._config().list_domains(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "import_logic_regulation": lambda r, d: self._config().import_regulation(
                r.tenant_id, d["knowledge_base_id"], d["name"], d["scope"], d["yaml_text"],
                folder=d.get("folder") or "",
                user_id=r.user_id,
            ),
            "list_logic_regulations": lambda r, d: self._config().list_regulations(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "set_logic_regulation_folder": lambda r, d: self._config().set_regulation_folder(
                r.tenant_id, d["regulation_id"], d.get("folder") or "",
            ),
            "get_logic_regulation": lambda r, d: self._config().get_regulation(
                r.tenant_id, d["regulation_id"],
            ),
            "delete_logic_regulation": lambda r, d: self._config().delete_regulation(
                r.tenant_id, d["regulation_id"],
            ),
            "get_logic_domain_binding": lambda r, d: self._config().get_domain_binding(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "get_logic_kb_constants": lambda r, d: self._config().get_kb_constants(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "save_logic_kb_constants": lambda r, d: self._config().save_kb_constants(
                r.tenant_id, d["knowledge_base_id"], d.get("constants") or {},
            ),
            "create_logic_domain_package": lambda r, d: self._config().create_domain_package(
                r.tenant_id, scope=d["scope"],
                constants=d.get("constants") or {},
                name=d.get("name") or "",
            ),
            "get_logic_domain_package": lambda r, d: self._config().get_domain_package(
                r.tenant_id, d["package_id"],
            ),
            "set_logic_domain_package_enabled": lambda r, d: self._config().set_domain_package_enabled(
                r.tenant_id, d["package_id"], bool(d.get("enabled", True)),
            ),
            "save_logic_domain_package_version": lambda r, d: self._config().save_domain_package_version(
                r.tenant_id, d["package_id"],
                constants=d.get("constants") or {},
                scope=d.get("scope"),
                name=d.get("name"),
            ),
            "delete_logic_domain_package": lambda r, d: self._config().delete_domain_package(
                r.tenant_id, d["package_id"],
            ),
            # ── 审查方案（与上面的包动作等价，命名切到新口径） ──────────────
            "list_logic_review_profiles": lambda r, d: self._config().list_domain_packages(
                r.tenant_id, include_disabled=bool(d.get("include_disabled")),
            ),
            "list_logic_review_profile_versions": lambda r, d: (
                self._config().list_domain_package_versions(r.tenant_id, d["scope"])
            ),
            "get_logic_review_profile": lambda r, d: self._config().get_domain_package(
                r.tenant_id, d.get("profile_id") or d.get("package_id") or "",
            ),
            "create_logic_review_profile": lambda r, d: self._config().create_domain_package(
                r.tenant_id, scope=d["scope"],
                constants=d.get("constants") or {},
                name=d.get("name") or "",
            ),
            "save_logic_review_profile_version": lambda r, d: self._config().save_domain_package_version(
                r.tenant_id, d.get("profile_id") or d.get("package_id") or "",
                constants=d.get("constants") or {},
                scope=d.get("scope"),
                name=d.get("name"),
            ),
            "list_logic_review_profile_regulations": lambda r, d: (
                self._config().list_profile_regulations(d["profile_id"])
            ),
            "add_logic_review_profile_regulation": lambda r, d: (
                self._config().add_profile_regulation(
                    d["profile_id"], name=d["name"], yaml_text=d["yaml_text"],
                    folder=d.get("folder") or "",
                )
            ),
            "delete_logic_review_profile_regulation": lambda r, d: (
                self._config().delete_profile_regulation(d["entry_id"])
            ),
            "materialize_logic_review_profile_regulations": lambda r, d: (
                self._config().materialize_profile_regulations(
                    r.tenant_id, d["knowledge_base_id"], d["profile_id"],
                )
            ),
            "set_logic_review_profile_template": lambda r, d: (
                self._config().set_profile_template(
                    r.tenant_id, d["profile_id"],
                    template_domain_id=d.get("template_domain_id") or "",
                    template_scenario_id=d.get("template_scenario_id") or "",
                )
            ),
            "list_logic_rules": lambda r, d: self._config().list_rules(
                r.tenant_id, d["knowledge_base_id"],
                action=d.get("action"), published_only=bool(d.get("published_only")),
                scope=d.get("scope") or "",
            ),
            # 查看内容 / 重新抽取（对齐 dev_xgb 的「查看内容」「抽取规则」）
            "get_logic_regulation_content": lambda r, d: self._config().get_regulation_content(
                r.tenant_id, d["regulation_id"],
            ),
            # 草稿规则局部编辑：只允许 action / missing_fact / enabled / minimum_confidence
            "update_logic_rule_settings": lambda r, d: self._config().update_rule_settings(
                r.tenant_id, d["regulation_id"], d["rule_id"],
                action=d.get("action"),
                missing_fact=d.get("missing_fact"),
                enabled=d.get("enabled"),
                minimum_confidence=d.get("minimum_confidence"),
            ),
            "delete_logic_rule": lambda r, d: self._config().delete_rule(
                r.tenant_id, d["regulation_id"], d["rule_id"],
            ),
            "create_logic_rule": lambda r, d: self._config().create_rule(
                r.tenant_id, d["regulation_id"], rule=d["rule"],
            ),
            "suggest_logic_rule_samples": lambda r, d: self._config().suggest_rule_samples(
                r.tenant_id, d["regulation_id"],
            ),
            # 向导：异步预览（解析 → 抽取），状态可轮询、失败可重试
            "start_logic_regulation_preview": lambda r, d: self._config().start_regulation_preview(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                file_name=d["file_name"],
                content=base64.b64decode(d["content_base64"]),
                name=d.get("name"),
            ),
            "get_logic_regulation_preview": lambda r, d: self._config().get_regulation_preview(
                r.tenant_id, d["preview_token"],
            ),
            "retry_logic_regulation_preview": lambda r, d: self._config().retry_regulation_preview(
                r.tenant_id, d["preview_token"],
            ),
            # 向导第二步：用预览结果落库，不重跑解析与抽取
            "list_logic_regulation_releases": lambda r, d: self._config().list_regulation_releases(
                r.tenant_id, d["regulation_id"],
            ),
            "get_logic_kb_ruleset": lambda r, d: _kb_ruleset_summary(
                self._config(), r.tenant_id, d["knowledge_base_id"],
                scope=d.get("scope") or "", operator=str(r.user_id or ""),
            ),
            "set_logic_rule_override_status": lambda r, d: self._config().set_override_status(
                r.tenant_id, d["knowledge_base_id"], d["regulation_id"], d["rule_id"],
                d["status"], operator=r.user_id, reason=d.get("reason") or "",
            ),
            "set_logic_rule_selection": lambda r, d: self._config().set_rule_selection(
                r.tenant_id, d["knowledge_base_id"], d["rule_id"], d["regulation_id"],
                r.user_id, scope=d.get("scope") or "",
            ),
            # 只读门禁检查（publish 没有 dry-run，核对时用这个）
            "check_logic_regulation_publishable": lambda r, d: self._config().check_regulation_publishable(
                r.tenant_id, d["regulation_id"],
            ),
            "persist_logic_regulation_preview": lambda r, d: self._config().persist_preview(
                r.tenant_id, d["preview_token"], name=d.get("name"),
                folder=d.get("folder") or "",
            ),
            "clean_logic_rule_evidence": lambda r, d: self._config().clean_rule_evidence(
                r.tenant_id, d["regulation_id"], d.get("rule_id"),
            ),
            "fill_logic_rule_samples": lambda r, d: self._config().fill_rule_samples(
                r.tenant_id, d["regulation_id"],
            ),
            # 异步：立刻返回 running，前端轮询 extract_status
            "re_extract_logic_regulation": lambda r, d: self._config().start_re_extract(
                r.tenant_id, d["regulation_id"],
            ),
            # 文件优先：一次动作完成「原文入库 → 抽取 → 落草稿」
            "upload_logic_regulation": lambda r, d: self._config().create_from_file(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                file_name=d["file_name"],
                folder=d.get("folder") or "",
                content=base64.b64decode(d["content_base64"]),
                name=d.get("name"),
                extractor_version=d.get("extractor_version") or "reg-extract-v1",
                persist=bool(d.get("persist", True)),
            ),
            "publish_logic_regulation": lambda r, d: self._config().publish_regulation(
                r.tenant_id, d["regulation_id"], user_id=r.user_id,
            ),
            "upsert_logic_regulation_override": lambda r, d: self._config().upsert_override(
                r.tenant_id, d["knowledge_base_id"], d["regulation_id"], d["rule_id"],
                d["action"], patch_json=d.get("patch_json"), user_id=r.user_id,
            ),
            "get_logic_effective_ruleset": lambda r, d: self._config().effective_ruleset(
                r.tenant_id, d["knowledge_base_id"], d["regulation_id"],
            ),
            # source_text 与 document_id 二选一：给 document_id 时正文取自 KB 的解析结果
            "extract_logic_regulation_draft": lambda r, d: self._extract().extract_draft(
                r.tenant_id, d["knowledge_base_id"], d["scope"], d.get("source_text") or "",
                document_id=d.get("document_id"),
                name=d.get("name"), persist=bool(d.get("persist", True)),
            ),
            "update_logic_regulation_ruleset": lambda r, d: self._config().update_regulation_ruleset(
                r.tenant_id, d["regulation_id"], d["ruleset"],
            ),
            "set_logic_rule_samples": lambda r, d: self._config().set_rule_samples(
                r.tenant_id, d["regulation_id"], d["rule_id"], d["samples"],
            ),
            "submit_logic_regulation_review": lambda r, d: self._config().submit_regulation_review(
                r.tenant_id, d["regulation_id"],
            ),
            "revert_logic_regulation_to_draft": lambda r, d: self._config().revert_regulation_to_draft(
                r.tenant_id, d["regulation_id"],
            ),
            "update_logic_rule_metadata": lambda r, d: self._config().update_rule_metadata(
                r.tenant_id, d["regulation_id"], d["rule_id"],
                rule_kinds=d.get("rule_kinds"),
                rule_kind_overrides=d.get("rule_kind_overrides"),
                note=d.get("note"),
                operator=str(r.user_id or ""),
            ),
            "get_logic_rule_extraction_assessment": lambda r, d: self._config().get_rule_extraction_assessment(
                r.tenant_id, d["regulation_id"], d.get("rule_id"),
            ),
            # 适用范围：草稿侧写入 + 版本化发布（R5）
            "update_logic_regulation_applicability": lambda r, d: self._config().update_regulation_applicability(
                r.tenant_id, d["regulation_id"], d.get("applicability") or {},
                operator=str(r.user_id or ""),
            ),
            "set_logic_rule_applicability": lambda r, d: self._config().set_rule_applicability(
                r.tenant_id, d["regulation_id"], d["rule_id"], d.get("applicability") or {},
                operator=str(r.user_id or ""),
            ),
            "publish_logic_applicability_revision": lambda r, d: publish_applicability_revision(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                operator=str(r.user_id or ""),
                expected_resolved_release_id=d.get("expected_resolved_release_id"),
                expected_active_applicability_revision_id=d.get(
                    "expected_active_applicability_revision_id"
                ),
            ),
            "get_logic_current_ruleset_state": lambda r, d: get_current_ruleset_state(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
            ),
            # 历史 plan / replay 按 id 直读（不看 active 状态）
            "get_logic_applicability_revision": lambda r, d: get_applicability_revision(
                r.tenant_id, d["revision_id"],
            ),
            # 文档分类（R6）：字典维护 + 候选 + 人工确认 + 版本继承
            "list_logic_document_categories": lambda r, d: self._classification().list_categories(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                enabled_only=bool(d.get("enabled_only", False)),
            ),
            "create_logic_document_category": lambda r, d: self._classification().upsert_category(
                r.tenant_id, d["knowledge_base_id"], d["scope"], d["code"],
                name=d.get("name") or "", description=d.get("description") or "",
                enabled=d.get("enabled", True),
            ),
            "update_logic_document_category": lambda r, d: self._classification().upsert_category(
                r.tenant_id, d["knowledge_base_id"], d["scope"], d["code"],
                name=d.get("name") or "", description=d.get("description") or "",
                enabled=d.get("enabled", True),
            ),
            "set_logic_document_categories": lambda r, d: self._classification().set_categories(
                r.tenant_id, d["knowledge_base_id"], d["scope"], d.get("categories") or [],
            ),
            "suggest_logic_document_categories": lambda r, d: (
                self._classification().suggest_categories(
                    r.tenant_id, d["knowledge_base_id"], d["scope"], d["document_id"],
                    version_no=d.get("version_no"), file_name=d.get("file_name") or "",
                    content_sha256=d.get("content_sha256") or "",
                )
            ),
            # 确认分类：权限门要求「空间管理 AND logic:classification:confirm」
            "confirm_logic_document_categories": lambda r, d: (
                self._classification().confirm_categories(
                    r.tenant_id, d["knowledge_base_id"], d["scope"], d["document_id"],
                    d.get("category_codes") or [],
                    version_no=d.get("version_no"), operator=str(r.user_id or ""),
                    content_sha256=d.get("content_sha256") or "",
                )
            ),
            "invalidate_logic_document_classifications": lambda r, d: (
                self._classification().invalidate_document(
                    r.tenant_id, d["knowledge_base_id"], d["document_id"],
                )
            ),
            "get_logic_document_classification": lambda r, d: (
                self._classification().get_classification(
                    r.tenant_id, d["knowledge_base_id"], d["scope"], d["document_id"],
                    version_no=d.get("version_no"),
                )
            ),
            "list_logic_applicability_revision_events": lambda r, d: (
                list_applicability_revision_events(
                    r.tenant_id, d["knowledge_base_id"], d["scope"], limit=int(d.get("limit") or 20),
                )
            ),
            "list_logic_source_scopes": lambda r, d: self._config().list_source_scopes(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "create_logic_batch": lambda r, d: self._queue().create_batch(
                r.tenant_id, d["knowledge_base_id"],
                scope=d.get("scope", ""),
                folder_id=d.get("folder_id", ""), name=d.get("name", ""),
            ),
            "get_logic_materials_summary": lambda r, d: self._queue().material_summary(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "list_logic_batches": lambda r, d: self._queue().list_batches(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "rename_logic_batch": lambda r, d: self._queue().rename_batch(
                r.tenant_id, d["batch_id"], d["name"],
            ),
            "delete_logic_batch": lambda r, d: self._queue().delete_batch(
                r.tenant_id, d["batch_id"],
            ),
            "refresh_logic_batch_facts": lambda r, d: self._queue().refresh_facts(
                r.tenant_id, d["batch_id"],
            ),
            "run_logic_batch": lambda r, d: self._queue().enqueue(r.tenant_id, d["batch_id"]),
            "get_logic_review_job": lambda r, d: self._queue().get_job(r.tenant_id, d["job_id"]),
            "claim_logic_review_job": lambda r, d: self._queue().claim_next(d["worker_id"]),
            "heartbeat_logic_review_job": lambda r, d: self._queue().heartbeat(
                d["job_id"], d["lease_id"],
            ),
            "finish_logic_review_job": lambda r, d: self._queue().finish(
                d["job_id"], d["lease_id"], ok=bool(d.get("ok", True)),
                error_code=d.get("error_code"), error_message=d.get("error_message"),
            ),
            "capture_logic_review_snapshot": lambda r, d: self._capture().capture(
                d["job_id"], d["lease_id"],
            ),
            "get_logic_snapshot": lambda r, d: self._get_snapshot(r.tenant_id, d["snapshot_id"]),
            "execute_logic_review_job": lambda r, d: self._execution().execute(
                d["job_id"], d["lease_id"],
            ),
            "list_logic_review_jobs": lambda r, d: self._queue().list_jobs(
                r.tenant_id, d["batch_id"],
            ),
            "get_logic_batch_report": lambda r, d: self._queue().latest_report(
                r.tenant_id, d["batch_id"],
            ),
            "preview_logic_document_rule_plan": lambda r, d: self._plan_preview().preview(
                r.tenant_id, d["knowledge_base_id"],
                scope=d["scope"],
                document_ids=d.get("document_ids"),
                category_codes=d.get("category_codes"),
                include_general=bool(d.get("include_general", True)),
            ),
            "list_logic_document_plan_states": lambda r, d: self._plan_state().list_documents(
                r.tenant_id, d["knowledge_base_id"],
                scope=d["scope"], folder_id=d.get("folder_id") or "",
            ),
            "get_logic_document_plan_state": lambda r, d: self._plan_state().get_document(
                r.tenant_id, d["knowledge_base_id"],
                scope=d["scope"], document_id=d["document_id"],
            ),
            "get_logic_resolved_ruleset_release": lambda r, d: self._get_resolved_release(
                r.tenant_id, d["release_id"],
            ),
            "get_logic_ontology_enrichment_config": lambda r, d: self._ontology_enrichment().get_config(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
            ),
            "set_logic_ontology_enrichment_config": lambda r, d: self._ontology_enrichment().set_config(
                r.tenant_id, d["knowledge_base_id"], d["scope"],
                mode=d["mode"],
                min_confidence=d.get("min_confidence"),
                enabled_conflict_codes=d.get("enabled_conflict_codes"),
                mappings=d.get("mappings"), operator=str(r.user_id or ""),
            ),
            "list_logic_ontology_enrichments": lambda r, d: self._ontology_enrichment().list_by_snapshot(
                r.tenant_id, d["snapshot_id"],
            ),
            "upload_logic_document": lambda r, d: self._documents().register(
                r.tenant_id, d["knowledge_base_id"],
                doc_id=d.get("doc_id") or "",
                file_name=d["file_name"],
                file_size=int(d.get("file_size") or 0),
                mime_type=d.get("mime_type") or "",
                storage_backend=d.get("storage_backend") or "local",
                storage_key=d.get("storage_key") or "",
                content_hash=d.get("content_hash") or "",
                folder_id=d.get("folder_id") or "",
                metadata=d.get("metadata") or {},
            ),
            "list_logic_documents": lambda r, d: self._documents().list_documents(
                r.tenant_id, d["knowledge_base_id"], folder_id=d.get("folder_id") or "",
            ),
            "get_logic_document": lambda r, d: self._documents().get_document(
                r.tenant_id, d["doc_id"],
            ),
            "get_logic_document_text": self._document_text,
            "get_logic_document_file": lambda r, d: self._documents().file_data_url(
                r.tenant_id, d["doc_id"],
            ),
            "get_logic_document_spans": lambda r, d: self._documents().chunk_spans(
                r.tenant_id, d["doc_id"],
            ),
            "refresh_logic_document_parse": lambda r, d: self._documents().refresh(
                r.tenant_id, d["doc_id"], retry_failed=True,
            ),
            "delete_logic_document": lambda r, d: self._documents().soft_delete(
                r.tenant_id, d["doc_id"],
            ),
            "list_logic_rule_sources": lambda r, d: self._releases().list_sources(
                r.tenant_id, d["knowledge_base_id"], scope=d["scope"],
            ),
            "preview_logic_resolved_release_update": lambda r, d: self._releases().preview_update(
                r.tenant_id, d["knowledge_base_id"], scope=d["scope"],
            ),
            "set_logic_rule_source_enabled": lambda r, d: self._releases().set_source_enabled(
                r.tenant_id, d["knowledge_base_id"],
                scope=d["scope"], regulation_id=d["regulation_id"],
                enabled=bool(d.get("enabled", True)),
                operator=f"user:{r.user_id}" if getattr(r, "user_id", None) else "logic-capability",
            ),
            "switch_logic_rule_source_release": lambda r, d: self._releases().switch_source_release(
                r.tenant_id, d["knowledge_base_id"],
                scope=d["scope"], regulation_id=d["regulation_id"], release_id=d["release_id"],
                operator=f"user:{r.user_id}" if getattr(r, "user_id", None) else "logic-capability",
            ),
            "publish_logic_resolved_release": lambda r, d: self._releases().publish(
                r.tenant_id, d["knowledge_base_id"], scope=d["scope"],
                expected_release_id=d.get("expected_release_id") or "",
                operator=f"user:{r.user_id}" if getattr(r, "user_id", None) else "logic-capability",
            ),
            "rollback_logic_resolved_release": lambda r, d: self._releases().rollback(
                r.tenant_id, d["knowledge_base_id"], scope=d["scope"],
                target_release_id=d["target_release_id"],
                expected_release_id=d.get("expected_release_id") or "",
                operator=f"user:{r.user_id}" if getattr(r, "user_id", None) else "logic-capability",
            ),
            "replay_logic_review_run": lambda r, d: self._replay().replay(
                r.tenant_id, d["run_id"],
            ),
            "create_logic_assertion": lambda r, d: self._assertions().create(
                r.tenant_id, d["knowledge_base_id"],
                name=d.get("name") or "", sample_text=d["sample_text"],
                expected=d.get("expected"),
            ),
            "list_logic_assertions": lambda r, d: self._assertions().list_for_kb(
                r.tenant_id, d["knowledge_base_id"],
            ),
            "run_logic_assertions": lambda r, d: self._assertions().run(
                r.tenant_id, d["knowledge_base_id"],
                scope=d.get("scope") or "",
                category_codes=d.get("category_codes"),
                include_general=bool(d.get("include_general", True)),
            ),
            "get_logic_assertion": lambda r, d: self._assertions().get(
                r.tenant_id, d["assertion_id"],
            ),
            "delete_logic_assertion": lambda r, d: self._assertions().delete(
                r.tenant_id, d["assertion_id"],
            ),
            "record_logic_decision": lambda r, d: self._decisions().record(
                r.tenant_id,
                run_id=d["run_id"],
                target_type=d["target_type"],
                target_key=d["target_key"],
                decision=d["decision"],
                reason=d.get("reason") or "",
                decided_by=d.get("decided_by") or getattr(r, "user_id", "") or "",
            ),
            "list_logic_decisions": lambda r, d: self._decisions().list_for_run(
                r.tenant_id, d["run_id"],
            ),
            "get_logic_run_report": lambda r, d: self._decisions().report(
                r.tenant_id, d["run_id"],
            ),
            "list_logic_review_runs": lambda r, d: self._queue().list_runs(
                r.tenant_id, d["batch_id"],
            ),
            "compare_logic_graph_projection": lambda r, d: self._graph().compare(
                r.tenant_id, d["run_id"],
            ),
            "apply_logic_snapshot_retention": lambda r, d: self._retention().apply(
                d.get("tenant_scope") or None,
                days=d.get("days"), operator=d.get("operator") or "manual",
            ),
        }

    def _config(self):
        from .services.config_service import LogicConfigService

        return LogicConfigService()

    def _extract(self):
        from .services.extraction_service import RegulationExtractionService

        return RegulationExtractionService(self._config())

    def _queue(self):
        from .services.review_queue_service import ReviewQueueService

        return ReviewQueueService()

    async def _document_text(self, request, data) -> dict:
        """文档正文（解析产物）：审核结果页的原文预览 + 引文高亮用。"""
        text = await self._documents().parsed_text(request.tenant_id, data["doc_id"])
        return {"document_id": data["doc_id"], "text": text or ""}

    def _capture(self):
        from .services.capture_service import ReviewCaptureService

        return ReviewCaptureService()

    def _retention(self):
        from .services.retention_service import SnapshotRetentionService

        return SnapshotRetentionService()

    def _graph(self):
        from .services.graph_projection_service import GraphProjectionService

        return GraphProjectionService()

    def _decisions(self):
        from .services.fact_decision_service import FactDecisionService

        return FactDecisionService()

    def _assertions(self):
        from .services.assertion_service import AssertionService

        return AssertionService()

    def _replay(self):
        from .services.replay_service import ReviewReplayService

        return ReviewReplayService()

    def _plan_preview(self):
        from .services.document_rule_plan_service import DocumentRulePlanService

        return DocumentRulePlanService()

    def _documents(self):
        from .services.document_service import LogicDocumentService

        return LogicDocumentService()

    def _releases(self):
        from .services.ruleset_release_service import RulesetReleaseService

        return RulesetReleaseService()

    def _plan_state(self):
        from .services.document_plan_state_service import DocumentPlanStateService

        return DocumentPlanStateService()

    def _ontology_enrichment(self):
        from .services.ontology_enrichment_service import OntologyEnrichmentService

        return OntologyEnrichmentService()

    async def _get_resolved_release(self, tenant_id: str, release_id: str) -> dict:
        """只读历史 resolved release（R9 规则集页看历史摘要用）。

        superseded 的也要能读出来 —— 历史 plan 引用的就是它，按 active 过滤等于把
        历史结论的口径藏起来。
        """
        from jonex_core.common.database import get_db_session
        from jonex_core.common.exceptions import ResourceNotFoundError
        from jonex_core.common.tenant import require_tenant

        from .repository.resolved_ruleset_repository import ResolvedRulesetRepository

        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            row = await ResolvedRulesetRepository(session).get_by_id(release_id)
        if row is None or row.tenant_id != tenant_id:
            raise ResourceNotFoundError(
                message=f"解析版本不存在: {release_id}", details={"release_id": release_id},
            )
        return row.to_dict(with_payload=True)

    def _execution(self):
        from .services.review_execution_service import ReviewExecutionService

        return ReviewExecutionService(capture=self._capture())

    async def _get_snapshot(self, tenant_id: str, snapshot_id: str) -> dict:
        from jonex_core.common.database import get_db_session

        from .repository.review_snapshot_repository import InputRepository, SnapshotRepository

        async with get_db_session() as session:
            snapshot = await SnapshotRepository(session).get_scoped(tenant_id, snapshot_id)
            if snapshot is None:
                from jonex_core.common.exceptions import ResourceNotFoundError

                raise ResourceNotFoundError(
                    message=f"快照不存在: {snapshot_id}", details={"snapshot_id": snapshot_id},
                )
            inputs = await InputRepository(session).list_by_snapshot(snapshot_id)
            return {
                "snapshot": snapshot.to_dict(),
                "manifest": snapshot.manifest_json or {},
                "inputs": [row.to_dict() for row in inputs],
            }

    def _classification(self) -> DocumentClassificationService:
        return DocumentClassificationService()

    async def validate_input(self, request: CapabilityRequest) -> bool:
        """最小校验：payload 必须是带非空 action 的映射。"""
        payload = request.payload
        if not isinstance(payload, dict):
            return False
        action = payload.get("action")
        return isinstance(action, str) and bool(action.strip())

    async def execute(self, request: CapabilityRequest) -> CapabilityResponse:
        action = request.payload.get("action")
        data = request.payload.get("data") or {}
        if not isinstance(data, dict):
            data = {}

        handler = self._dispatch.get(action)
        if handler is None:
            return CapabilityResponse.error(request.request_id, 400, f"不支持的操作: {action}")

        missing = [field for field in REQUIRED_FIELDS.get(action, ()) if not data.get(field)]
        if missing:
            return CapabilityResponse.error(
                request.request_id, 400, f"缺少必要参数: {", ".join(missing)}",
            )

        try:
            if action != "ping":
                # 审查方案是**租户级**数据（每个租户自己的判定口径与基线），
                # 所以和 KB 动作一样要求合法业务租户；SHARED_ACTIONS 只表示
                # "不需要 KB 空间权限"，不代表可以没有租户。
                request.tenant_id = require_tenant(request.tenant_id)
                # 能力层权限门：读要空间可见、写要空间管理（灰度期只做 shadow 记录）。
                # 前端 canWrite 只影响按钮可见性，不能当鉴权用。
                await enforce_action_access(
                    request.tenant_id, getattr(request, "user_id", None), action, data,
                )
            result = await handler(request, data)
            return CapabilityResponse.ok(request.request_id, result)
        except JonexException as exc:
            # details 要一起回：冲突/校验类错误（409、1004）里带的是"当前值/期望值"，
            # 前端靠它给出"刷新后重试"这类可操作提示，丢了就只能显示一句话
            return CapabilityResponse.error(
                request.request_id, exc.code, exc.message, details=exc.details or None,
            )
        except Exception:
            logger.exception("执行 logic_engine 失败: action=%s", action)
            return CapabilityResponse.error(request.request_id, 500, "执行审查能力失败")

    async def initialize(self) -> None:
        """启动后台审查 worker（`LOGIC_WORKER_ENABLED=true` 时生效）。"""
        from .worker import ReviewWorkerLoop, worker_enabled

        if not worker_enabled():
            return
        self._worker = ReviewWorkerLoop()
        await self._worker.start()

    async def shutdown(self) -> None:
        worker = getattr(self, "_worker", None)
        if worker is not None:
            await worker.stop()

    async def _ping(self, request: CapabilityRequest, data: dict) -> dict:
        return {
            "pong": True,
            "capability_id": "business.logic_engine.v1",
            "build": os.getenv(BUILD_SHA_ENV) or "dev",
            "parser_build": os.getenv(PARSER_BUILD_ENV) or None,
        }

    async def _capability_info(self, request: CapabilityRequest, data: dict) -> dict:
        return {
            "capability_id": "business.logic_engine.v1",
            "actions": sorted(self._dispatch),
        }

    def register_routes(self, app) -> None:
        """刻意留空：本能力没有并行 REST 层。"""
        return None
