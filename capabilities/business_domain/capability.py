"""
业务领域 + 生态管理能力包装类 (business.business_domain.v1)
"""
import logging

from jonex_core.capability import BaseCapability
from jonex_core.capability.models import (
    CapabilityMetadata,
    CapabilityRequest,
    CapabilityResponse,
    CapabilityType,
)
from jonex_core.common.exceptions import (
    InvalidParameterError,
    TenantIsolationError,
    JonexException,
    PermissionDeniedError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.security_guards import assert_secure_jwt_secret
from jonex_core.common.tenant import require_tenant

from capabilities.business_domain.services import (
    EngineService,
    AdapterService, SkillService, TemplateService,
)
from capabilities.business_domain.services import catalog_tool_resolver, catalog_tool_runner
from capabilities.business_domain.services.prompt_template_service import PromptTemplateService
from capabilities.business_domain.services.template_publish_service import TemplatePublishService
from capabilities.business_domain.services.template_approval_service import TemplateApprovalService
from capabilities.business_domain.services.template_rollback_service import TemplateRollbackService
from capabilities.business_domain.services.ontology_action_executor import OntologyActionExecutor
from capabilities.business_domain.services.skill_catalog_admin_service import SkillCatalogAdminService
from capabilities.business_domain.open_api_actions import (
    KEY_ID_PATTERN,
    OPEN_API_ACTION_HANDLERS,
    _validate_key_id,
    require_open_api_action_permissions,
)

logger = logging.getLogger(__name__)


_ACTION_PERMISSIONS = {
    "create_access_method": "engine:write",
    "update_access_method": "engine:write",
    "create_parser": "engine:write",
    "update_parser": "engine:write",
    "create_provider": "engine:write",
    "update_provider": "engine:write",
    "test_provider": "engine:write",
    "create_adapter": "adapter:write",
    "update_adapter": "adapter:write",
    "connect_adapter": "adapter:write",
    "disconnect_adapter": "adapter:write",
    "enable_skill": "skill:write",
    "disable_skill": "skill:write",
    # execute_ontology_action 故意不在本表：执行权限只认调用人对该知识库的写权限，
    # 由 knowledge_base 的 prepare_action_execution 判定（执行器带着调用人身份去取计划）；
    # 在这里再叠一个平台权限码会把「有知识库写权限但没有 skill:write」的人挡在外面
    "create_template_domain": "template:write",
    "update_template_domain": "template:write",
    "delete_template_domain": "template:write",
    "create_template_scenario": "template:write",
    "update_template_scenario": "template:write",
    "delete_template_scenario": "template:write",
    "create_template_object": "template:write",
    "update_template_object": "template:write",
    "delete_template_object": "template:write",
    "create_template_relation": "template:write",
    "update_template_relation": "template:write",
    "delete_template_relation": "template:write",
    "list_prompt_templates": "prompt:read",
    "get_prompt_template": "prompt:read",
    "list_prompt_template_versions": "prompt:read",
    "create_prompt_template": "prompt:write",
    "update_prompt_template": "prompt:write",
    "delete_prompt_template": "prompt:write",
    "copy_prompt_template": "prompt:write",
    "check_prompt_template_name": "prompt:read",
    "rollback_prompt_template": "prompt:write",
    "create_template_constraint": "template:write",
    "update_template_constraint": "template:write",
    "delete_template_constraint": "template:write",
    "import_template_ontology_yaml": "template:write",
    "export_template_ontology_yaml": "template:write",
    "publish_template_scenario": "template:write",
    "list_scenario_versions": "template:read",
    "get_scenario_version": "template:read",
    # 审批流：提交/撤回是编辑动作；列表是读动作；通过/驳回另在 service 内查租户管理员。
    "submit_publish_request": "template:write",
    "cancel_publish_request": "template:write",
    "approve_publish_request": "template:write",
    "reject_publish_request": "template:write",
    "list_publish_requests": "template:read",
    "rollback_scenario_version": "template:write",
}


_PROMPT_SPACE_READ_ACTIONS = frozenset({
    "list_prompt_templates", "get_prompt_template",
    "list_prompt_template_versions", "check_prompt_template_name",
})
_PROMPT_SPACE_WRITE_ACTIONS = frozenset({
    "create_prompt_template", "update_prompt_template",
    "delete_prompt_template", "copy_prompt_template",
    "rollback_prompt_template",
})


async def _check_prompt_space_access(request, data: dict) -> None:
    action = (request.payload or {}).get("action")
    if action not in _PROMPT_SPACE_READ_ACTIONS and action not in _PROMPT_SPACE_WRITE_ACTIONS:
        return
    user_id = getattr(request, "user_id", None)
    if not user_id or user_id == "anonymous":
        return
    space_id = str(data.get("domain_space_id") or "").strip()
    write = action in _PROMPT_SPACE_WRITE_ACTIONS
    if not space_id:
        if write:
            raise InvalidParameterError(
                message=translate("err.prompt.space_id_required", fallback="必须指定领域空间ID"),
            )
        return
    from capabilities.business_domain.services.prompt_template_service import (
        require_prompt_space_access,
    )

    await require_prompt_space_access(request.tenant_id, space_id, user_id, write=write)


async def _check_action_permission(request) -> None:
    """invoke dispatch 前置校验：action 映射权限码 → 用户权限集合判定。

    user_id 口径（安全决策，已定案）：
    - CapabilityRequest.user_id 是 Optional[str]（gateway 仅在 JWT 可解时透传 sub；
      测试 token 解不出 JWT → user_id 为 None，不是 "0"）。
    - 无 user_id → 放行（不拦截）：能到达 capability 的请求已过 Sidecar 认证，
      权限码校验是租户内细化授权而非边界防线；测试 token 依赖此口径。
    """
    action = request.payload.get("action")
    code = _ACTION_PERMISSIONS.get(action)
    if not code:
        return
    if not request.user_id:
        return
    from jonex_core.security.permission import has_permission

    if not await has_permission(request.tenant_id, int(request.user_id), code):
        raise PermissionDeniedError(
            message=translate("err.auth.insufficient_permission", params={"required": code}, fallback=f"权限不足：需要权限 {code}")
        )


async def _require_tenant_admin_for_publish(request) -> None:
    """强制审批：直接发布只允许租户管理员（编辑走 submit_publish_request）。

    无 user_id（测试 token / 系统链路）一律拒绝 —— 发布是提权动作，不能匿名。
    """
    if not request.user_id:
        raise PermissionDeniedError(
            message="发布标准需要租户管理员；请提交发布申请",
        )
    try:
        uid = int(request.user_id)
    except (TypeError, ValueError):
        raise PermissionDeniedError(
            message="发布标准需要租户管理员；请提交发布申请",
        )
    from jonex_core.security.permission import has_permission

    if not (
        await has_permission(request.tenant_id, uid, "tenant:admin")
        or await has_permission(request.tenant_id, uid, "platform:admin")
    ):
        raise PermissionDeniedError(
            message="发布标准需要租户管理员；请提交发布申请（审批通过后生效）",
        )


async def _require_internal_only(request) -> None:
    """统一工具解析只给平台内部（Sidecar 无用户身份）调用。

    带用户身份的请求说明来自用户侧链路，一律拒绝 —— 否则用户可以绕过权限直接解析工具。
    """
    actor = getattr(request, "user_id", None)
    if actor and actor != "anonymous":
        raise PermissionDeniedError(message=translate(
            "err.tool_resolve.internal_only",
            fallback="该操作只供平台内部调用",
        ))


async def _is_tenant_admin(request) -> bool:
    """本租户管理员（tenant:admin 或 platform:admin）。工具目录的 tenant 作用域按此判权。"""
    if not request.user_id:
        return False
    try:
        uid = int(request.user_id)
    except (TypeError, ValueError):
        return False
    from jonex_core.security.permission import has_permission

    return bool(
        await has_permission(request.tenant_id, uid, "tenant:admin")
        or await has_permission(request.tenant_id, uid, "platform:admin")
    )


async def _require_tenant_admin(request) -> None:
    if not await _is_tenant_admin(request):
        raise PermissionDeniedError(message=translate(
            "err.skill_catalog.tenant_admin_required",
            fallback="本租户的工具登记需要租户管理员",
        ))


async def _require_platform_admin(request) -> None:
    """平台共享实体（工具目录）的读写只允许平台管理员。

    无 user_id（测试 token / 系统链路）一律拒绝：工具目录对所有租户生效，
    且管理端视图包含运行时地址，不能匿名读写。租户管理员不够。
    """
    msg = translate(
        "err.skill_catalog.platform_admin_required",
        fallback="工具目录管理需要平台管理员",
    )
    if not request.user_id:
        raise PermissionDeniedError(message=msg)
    try:
        uid = int(request.user_id)
    except (TypeError, ValueError):
        raise PermissionDeniedError(message=msg)
    from jonex_core.security.permission import has_permission

    if not await has_permission(request.tenant_id, uid, "platform:admin"):
        raise PermissionDeniedError(message=msg)


class BusinessDomainCapability(BaseCapability):
    """业务领域 + 生态管理能力"""

    def __init__(self):
        self._engine = EngineService()
        self._adapter = AdapterService()
        self._skill = SkillService()
        self._executor = OntologyActionExecutor()
        self._catalog = SkillCatalogAdminService()
        self._template = TemplateService()
        self._prompt_template = PromptTemplateService()
        self._publish = TemplatePublishService()
        self._approval = TemplateApprovalService()
        self._rollback = TemplateRollbackService()
        self._dispatch = self._build_dispatch()
        super().__init__()

    async def initialize(self) -> None:
        # 安全守卫：JWT_SECRET 必须为真实随机值（**生产档 ENV=prod 硬拦**，非生产只告警；
        # 见 jonex_core/common/security_guards.py 约束 2）。本服务校验用户 JWT，
        # 使用公开默认值即可被伪造管理员 token。
        assert_secure_jwt_secret()
        # 开放 API operation 过期物理清理调度器：失败只记日志，不能拖垮服务启动。
        try:
            from capabilities.business_domain.services.open_api_operation_retention_scheduler import (
                start_scheduler as start_open_api_operation_retention_scheduler,
            )

            scheduler = await start_open_api_operation_retention_scheduler()
            if scheduler is None:
                logger.info(
                    "OpenApiOperationRetentionScheduler 已关闭"
                    "（OPEN_API_OPERATION_RETENTION_INTERVAL_SECONDS<=0）"
                )
            else:
                logger.info("OpenApiOperationRetentionScheduler 已启动")
        except Exception:
            logger.exception(
                "OpenApiOperationRetentionScheduler 启动失败（不影响开放 API Key 管理功能）"
            )
        await super().initialize()

    async def shutdown(self) -> None:
        try:
            from capabilities.business_domain.services.open_api_operation_retention_scheduler import (
                stop_scheduler as stop_open_api_operation_retention_scheduler,
            )

            await stop_open_api_operation_retention_scheduler()
            logger.info("OpenApiOperationRetentionScheduler 已停止")
        except Exception:
            logger.exception("OpenApiOperationRetentionScheduler 停止失败")
        await super().shutdown()

    def register_routes(self, app):
        """仅挂载内部服务端点（自省 / platform 内部联动），**不恢复并行用户 REST 层**。

        历史背景（2026-10 渗透测试 RC-A）：business_domain 曾额外挂过一层无鉴权的
        并行业务 REST（`/api/v1/templates` 等 53 条），已于 2026-10 物理删除。这里
        只挂 `api/open_api_*` 两条内部路由，**全部要求内部服务 JWT + 服务名白名单**
        （自省仅 sidecar，内部联动仅 platform），不按 `X-Tenant-ID` 决定租户；
        不对外提供用户业务 REST。

        对外业务动作仍走 Sidecar `/invoke` 的 action 契约：
        - 在 `_build_dispatch` 里加 action（`/invoke` 注册在
          `deploy/start_capability.py`，与本方法无关）
        - 同步 `api_gateway/routes/business_domain.py` 与 Sidecar 契约
        """
        from capabilities.business_domain.api import (
            create_business_domain_internal_router,
        )

        router = create_business_domain_internal_router()
        app.include_router(router, prefix="/api/v1/business-domain")
        return super().register_routes(app)

    def _build_dispatch(self) -> dict:
        e = self._engine
        a = self._adapter
        sk = self._skill
        ex = self._executor
        cat = self._catalog
        t = self._template
        pt = self._prompt_template
        p = self._publish
        ap = self._approval
        rb = self._rollback

        async def _publish_as_admin(r, publish, scenario_id):
            await _require_tenant_admin_for_publish(r)
            return await publish.publish_scenario(
                r.tenant_id, scenario_id,
                published_by=r.username or r.user_id,
            )

        def _platform_admin(fn):
            """包装 handler：先校验平台管理员，再执行（工具目录管理专用）。"""
            async def _wrapped(r, d):
                await _require_platform_admin(r)
                return await fn(r, d)
            return _wrapped

        def _catalog_create(fn):
            """新建目录工具：platform → 平台管理员；tenant → 租户管理员（owner 强制为本租户）。"""
            async def _wrapped(r, d):
                scope = str((d or {}).get("scope") or "platform")
                if scope == "tenant":
                    await _require_tenant_admin(r)
                    d = {**(d or {}), "owner_id": r.tenant_id}
                else:
                    await _require_platform_admin(r)
                return await fn(r, d)
            return _wrapped

        def _catalog_manage(fn):
            """改/读目录工具：平台管理员，或本租户自己的 tenant 工具（租户管理员）。"""
            async def _wrapped(r, d):
                try:
                    await _require_platform_admin(r)
                    return await fn(r, d)
                except PermissionDeniedError:
                    await _require_tenant_admin(r)
                current = await cat.get(d["skill_id"])
                if current.get("scope") != "tenant" or current.get("owner_id") != r.tenant_id:
                    raise PermissionDeniedError(message=translate(
                        "err.skill_catalog.scope_forbidden",
                        fallback="只能管理本租户自己的工具",
                    ))
                return await fn(r, d)
            return _wrapped

        def _catalog_list(fn):
            """列目录：平台管理员看全部；租户管理员只看 platform + 自己的 tenant 工具。"""
            async def _wrapped(r, d):
                try:
                    await _require_platform_admin(r)
                    return await fn(r, d)
                except PermissionDeniedError:
                    await _require_tenant_admin(r)
                return await fn(r, {**(d or {}), "visible_to_tenant": r.tenant_id})
            return _wrapped

        def _internal(fn):
            """包装 handler：只允许无用户身份的内部调用（统一工具解析专用）。"""
            async def _wrapped(r, d):
                await _require_internal_only(r)
                return await fn(r, d)
            return _wrapped

        async def _rollback_as_admin(r, rollback, scenario_id, version):
            await _require_tenant_admin_for_publish(r)
            return await rollback.rollback(
                r.tenant_id, scenario_id, version,
                published_by=r.username or r.user_id,
            )

        return {
            # ── 引擎管理 ──
            "list_access_methods":    lambda r, d: e.list_access_methods(d.get("offset", 0), d.get("limit", 20)),
            "create_access_method":   lambda r, d: e.create_access_method(d),
            "update_access_method":   lambda r, d: e.update_access_method(d["method_id"], d),
            "list_parsers":           lambda r, d: e.list_parsers(d.get("offset", 0), d.get("limit", 20)),
            "create_parser":          lambda r, d: e.create_parser(d),
            "update_parser":          lambda r, d: e.update_parser(d["parser_id"], d),
            "list_providers":         lambda r, d: e.list_providers(d.get("offset", 0), d.get("limit", 20)),
            "create_provider":        lambda r, d: e.create_provider(d),
            "update_provider":        lambda r, d: e.update_provider(d["provider_id"], d),
            "test_provider":          lambda r, d: e.test_provider(d["provider_id"]),
            # ── 生态适配器 ──
            "list_adapters":          lambda r, d: a.list(r.tenant_id, d.get("offset", 0), d.get("limit", 20)),
            "create_adapter":         lambda r, d: a.create(r.tenant_id, d),
            "update_adapter":         lambda r, d: a.update(d["adapter_id"], r.tenant_id, d),
            "connect_adapter":        lambda r, d: a.connect(d["adapter_id"], r.tenant_id),
            "disconnect_adapter":     lambda r, d: a.disconnect(d["adapter_id"], r.tenant_id),
            # ── 技能管理 ──
            "list_skills":            lambda r, d: sk.list(r.tenant_id, d.get("offset", 0), d.get("limit", 20), d.get("category"), d.get("keyword"), d.get("kind")),
            "get_skill":              lambda r, d: sk.get(r.tenant_id, d["skill_id"]),
            "enable_skill":           lambda r, d: sk.enable(r.tenant_id, d["skill_id"]),
            "disable_skill":          lambda r, d: sk.disable(r.tenant_id, d["skill_id"]),
            "list_enabled_mcp_tools": lambda r, d: sk.list_enabled_mcp_tools(r.tenant_id),
            # ── 工具目录管理（平台共享，仅平台管理员；上下架走 update 的 status）──
            "list_skill_catalog": _catalog_list(lambda r, d: cat.list(
                d.get("offset", 0), d.get("limit", 20), d.get("status"), d.get("keyword"),
                visible_to_tenant=d.get("visible_to_tenant"), kind=d.get("kind"),
            )),
            "get_skill_catalog": _catalog_manage(lambda r, d: cat.get(d["skill_id"])),
            "create_skill_catalog": _catalog_create(lambda r, d: cat.create(d)),
            "update_skill_catalog": _catalog_manage(lambda r, d: cat.update(d["skill_id"], d)),
            "test_skill_catalog": _catalog_manage(lambda r, d: cat.test(
                d["skill_id"], d, user_id=r.user_id, username=r.username, request_id=r.request_id,
            )),
            # ── 统一工具注册表：rescatalog 解析（内部；knowledge_base 经 Sidecar 调用）──
            "resolve_catalog_tool": _internal(lambda r, d: catalog_tool_resolver.resolve_catalog_tool(
                r.tenant_id, d["tool_id"],
            )),
            "list_grantable_catalog_tools": _internal(lambda r, d: catalog_tool_resolver.list_grantable_catalog_tools(
                r.tenant_id,
            )),
            # 执行一个目录工具（凭据不出本服务；knowledge_base 侧经 Sidecar 调用）
            "run_catalog_tool": _internal(lambda r, d: catalog_tool_runner.run_catalog_tool(
                r.tenant_id, d["tool_id"], d.get("arguments") or {},
                {**((d.get("context") or {})), "request_id": d.get("request_id") or r.request_id},
            )),
            # ── 本体动作执行（最小执行器：解析 → 判定 → 确认 → 调工具 → 审计）──
            "execute_ontology_action": lambda r, d: ex.execute(
                r.tenant_id, d, user_id=r.user_id, username=r.username, request_id=r.request_id,
            ),
            # ── 业务模板 ──
            "list_template_domains":    lambda r, d: t.list_domains(r.tenant_id, d.get("offset", 0), d.get("limit", 20), d.get("status")),
            "get_template_domain":      lambda r, d: t.get_domain(d["domain_id"], r.tenant_id),
            "create_template_domain":   lambda r, d: t.create_domain(r.tenant_id, d),
            "update_template_domain":   lambda r, d: t.update_domain(d["domain_id"], r.tenant_id, d),
            "delete_template_domain":   lambda r, d: _deleted(t.delete_domain(d["domain_id"], r.tenant_id)),
            "list_template_scenarios":  lambda r, d: t.list_scenarios(r.tenant_id, d.get("domain_id"), d.get("offset", 0), d.get("limit", 20)),
            "get_template_scenario":    lambda r, d: t.get_scenario(d["scenario_id"], r.tenant_id),
            "create_template_scenario": lambda r, d: t.create_scenario(r.tenant_id, d),
            "update_template_scenario": lambda r, d: t.update_scenario(d["scenario_id"], r.tenant_id, d),
            "delete_template_scenario": lambda r, d: _deleted(t.delete_scenario(d["scenario_id"], r.tenant_id)),
            "list_template_objects":    lambda r, d: t.list_objects(r.tenant_id, d["scenario_id"], d.get("offset", 0), d.get("limit", 20)),
            "create_template_object":   lambda r, d: t.create_object(r.tenant_id, d["scenario_id"], d),
            "update_template_object":   lambda r, d: t.update_object(d["object_id"], r.tenant_id, d),
            "delete_template_object":   lambda r, d: _deleted(t.delete_object(d["object_id"], r.tenant_id)),
            "list_template_relations":  lambda r, d: t.list_relations(r.tenant_id, d["scenario_id"], d.get("offset", 0), d.get("limit", 20)),
            "create_template_relation": lambda r, d: t.create_relation(r.tenant_id, d["scenario_id"], d),
            "update_template_relation": lambda r, d: t.update_relation(d["relation_id"], r.tenant_id, d),
            "delete_template_relation": lambda r, d: _deleted(t.delete_relation(d["relation_id"], r.tenant_id)),
            # ── 提示词模板 ──
            "list_prompt_templates":      lambda r, d: pt.list_templates(
                r.tenant_id, d.get("scope"), d.get("category"),
                d.get("keyword"), d.get("offset", 0), d.get("limit", 20),
                domain_space_id=d.get("domain_space_id"),
            ),
            "get_prompt_template":         lambda r, d: pt.get_template(
                d["template_id"], r.tenant_id,
                domain_space_id=d.get("domain_space_id"),
            ),
            "create_prompt_template":      lambda r, d: pt.create_template(
                r.tenant_id, d, r.user_id,
                domain_space_id=d.get("domain_space_id"),
            ),
            "update_prompt_template":      lambda r, d: pt.update_template(
                d["template_id"], r.tenant_id, d, r.user_id,
                domain_space_id=d.get("domain_space_id"),
            ),
            "delete_prompt_template":      lambda r, d: _deleted(
                pt.delete_template(d["template_id"], r.tenant_id,
                                   domain_space_id=d.get("domain_space_id")),
            ),
            "copy_prompt_template":        lambda r, d: pt.copy_template(
                d["template_id"], r.tenant_id, r.user_id,
                domain_space_id=d.get("domain_space_id"),
            ),
            "check_prompt_template_name":  lambda r, d: pt.check_name_exists(
                r.tenant_id, d.get("name"),
                domain_space_id=d.get("domain_space_id"),
                template_id=d.get("template_id"),
            ),
            "list_prompt_template_versions": lambda r, d: pt.list_versions(
                d["template_id"], r.tenant_id,
                domain_space_id=d.get("domain_space_id"),
            ),
            "rollback_prompt_template":    lambda r, d: pt.rollback_version(
                d["template_id"], r.tenant_id, d["target_version"],
                r.user_id, domain_space_id=d.get("domain_space_id"),
            ),
            "list_template_constraints":   lambda r, d: t.list_constraints(r.tenant_id, d["scenario_id"], d.get("offset", 0), d.get("limit", 20)),
            "create_template_constraint":  lambda r, d: t.create_constraint(r.tenant_id, d["scenario_id"], d),
            "update_template_constraint":  lambda r, d: t.update_constraint(d["constraint_id"], r.tenant_id, d),
            "delete_template_constraint":  lambda r, d: _deleted(t.delete_constraint(d["constraint_id"], r.tenant_id)),
            # ── 本体 YAML 导入导出 ──  # [jonex]
            "export_template_ontology_yaml": lambda r, d: t.export_ontology_yaml(r.tenant_id, d["scenario_id"]),
            "import_template_ontology_yaml": lambda r, d: t.import_ontology_yaml(
                r.tenant_id, d["scenario_id"], d["yaml_text"],
                dry_run=d.get("dry_run", True), mode=d.get("mode", "merge"),
            ),
            # ── 模板发布 / 编译预览 / 影响范围 ──
            "publish_template_scenario":     lambda r, d: _publish_as_admin(
                r, p, d["scenario_id"],
            ),
            # ── 发布审批（强制审批） ──
            "submit_publish_request":        lambda r, d: ap.submit(
                r.tenant_id, d["scenario_id"], r.user_id, r.username,
            ),
            "list_publish_requests":         lambda r, d: ap.list_requests(
                r.tenant_id, d["scenario_id"], r.user_id, r.username,
            ),
            "approve_publish_request":       lambda r, d: ap.approve(
                r.tenant_id, d["request_id"], r.user_id, r.username,
                d.get("comment"),
            ),
            "reject_publish_request":        lambda r, d: ap.reject(
                r.tenant_id, d["request_id"], r.user_id, r.username,
                d.get("comment"),
            ),
            "cancel_publish_request":        lambda r, d: ap.cancel(
                r.tenant_id, d["request_id"], r.user_id, r.username,
            ),
            "rollback_scenario_version":     lambda r, d: _rollback_as_admin(
                r, rb, d["scenario_id"], d.get("version"),
            ),
            "list_scenario_versions":        lambda r, d: p.list_versions(
                r.tenant_id, d.get("scenario_id", ""),
                d.get("offset", 0), d.get("limit", 20),
            ),
            "get_scenario_version":          lambda r, d: p.get_version(
                r.tenant_id, d.get("scenario_id", ""), d.get("version", 0),
            ),
            "preview_compiled_schema":       lambda r, d: p.compile_preview(r.tenant_id, d["scenario_id"]),
            "list_impacted_knowledge_bases": lambda r, d: p.list_impacted_kbs(r.tenant_id, d["scenario_id"]),
            # ── 开放 API Key 管理与接入文档（随 business-domain 容器承载）──
            **OPEN_API_ACTION_HANDLERS,
        }

    def _build_metadata(self) -> CapabilityMetadata:
        return CapabilityMetadata(
            capability_id="business_domain",
            capability_name="业务领域与生态管理",
            capability_type=CapabilityType.BUSINESS,
            version="v1",
            description="领域空间、领域服务、引擎管理、生态适配器、Skills、业务模板",
            author="jonex",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": sorted(self._dispatch.keys()),
                        "description": "操作类型",
                    },
                    "data": {"type": "object", "description": "操作数据"},
                },
                "required": ["action"],
            },
            output_schema={"type": "object"},
            tags=["业务领域", "生态管理"],
        )

    async def validate_input(self, request: CapabilityRequest) -> bool:
        return True

    async def execute(self, request: CapabilityRequest) -> CapabilityResponse:
        payload = request.payload if isinstance(request.payload, dict) else {}
        action = payload.get("action")
        data = payload.get("data")
        if data is None:
            data = {}
        if not isinstance(data, dict):
            return CapabilityResponse.error(
                request.request_id,
                InvalidParameterError.code,
                "payload.data 必须是对象",
            )

        handler = self._dispatch.get(action)
        if not handler:
            return CapabilityResponse.error(request.request_id, 400, f"不支持的操作: {action}")

        try:
            request.tenant_id = require_tenant(request.tenant_id)
            await _check_action_permission(request)
            await _check_prompt_space_access(request, data)
            await require_open_api_action_permissions(request, action)
            result = await handler(request, data)
            return CapabilityResponse.ok(request.request_id, result)
        except TenantIsolationError as e:
            return CapabilityResponse.error(request.request_id, 403, str(e))
        except JonexException as e:
            return CapabilityResponse.error(
                request.request_id,
                e.code,
                e.localized_message(),
                details=e.details or None,
                params=e.params or None,
                error_key=e.error_key,
            )
        except Exception as e:
            logger.exception(f"执⾏业务领域能力失败: {e}")
            return CapabilityResponse.error(request.request_id, 500, f"执行失败: {str(e)}")


async def _deleted(coro) -> dict:
    result = await coro
    return {"deleted": result}


async def _updated(coro) -> dict:
    result = await coro
    return {"updated": result}
