"""开放 API 接口权限目录 —— 唯一事实来源。

6 类 26 项接口权限、「资源范围 → 锚点类型」唯一映射与「运行时动作 → 权限码」
映射集中在这里。本模块必须留在 ``jonex_core/common``：knowledge_base 与
data_governance 镜像都不含 platform 代码，放到能力目录会 ImportError。

权限码用点号命名（如 ``knowledge.search_qa``），与 RBAC 冒号码
（``openapi:key:view``）分属两个命名空间，禁止互相 JOIN。

数据治理 3 项与生态与组件 2 项按产品决策本期移出：不得在本模块出现，
也不得进入授权面。

守卫在 ``tests/unit/test_open_api_permissions.py``：分类计数、权限码清单、
移出项缺席、锚点映射与每个 ``RUNTIME_ACTIONS`` 都有映射逐项钉死。
"""
from __future__ import annotations

from collections.abc import Mapping as MappingABC
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Literal, Mapping, Optional

from jonex_core.common.open_api_contract import (
    RUNTIME_ACTION_SPECS,
    runtime_action_spec,
)


@dataclass(frozen=True)
class PermissionCategory:
    """接口权限分类（6 类）。``name_key`` 供前端 i18n 查文案。"""

    code: str
    name_key: str
    order: int


#: 权限可作用的资源范围值域，按固定顺序输出。
#: 资源树只有领域服务与知识库两层；不存在组合权限(service_kb)范围。
RESOURCE_SCOPE_ORDER: tuple[str, ...] = (
    "space",
    "service",
    "knowledge_base",
    "ontology",
    "data_source",
    "task",
)

#: 资源锚点类型：权限落地到哪类资源节点或 Key 空间。
#: ``key_space`` 不落资源树，按 Key 所属空间判定；其余两类即现有资源树节点。
AnchorKind = Literal["service", "knowledge_base", "key_space"]

#: 资源锚点类型值域（唯一集合）。
ANCHOR_KINDS: tuple[AnchorKind, ...] = (
    "service",
    "knowledge_base",
    "key_space",
)

#: 现有资源树节点对应的锚点类型（``key_space`` 不在资源树中）。
_RESOURCE_TREE_ANCHORS = frozenset({"service", "knowledge_base"})

#: 「资源范围 → 资源锚点」唯一映射：本体与数据源权限锚定知识库节点，
#: 空间/任务权限锚定 Key 空间，不扩展资源树节点。键集合必须与
#: ``RESOURCE_SCOPE_ORDER`` 一一对应，未知范围 fail-closed 返回 ``None``。
SCOPE_ANCHOR_KINDS: Mapping[str, AnchorKind] = MappingProxyType({
    "space": "key_space",
    "service": "service",
    "knowledge_base": "knowledge_base",
    "ontology": "knowledge_base",
    "data_source": "knowledge_base",
    "task": "key_space",
})


#: 管理面确认标记值域（唯一事实源）：前后端与运行时共用。
#: ``high_risk`` 驱动 ``confirm_high_risk``，``write`` 驱动 ``confirm_write``；
#: ``destructive`` 标记不可逆语义的破坏性权限（当前仅文档删除/归档）。
CONFIRMATION_HIGH_RISK = "high_risk"
CONFIRMATION_WRITE = "write"
CONFIRMATION_DESTRUCTIVE = "destructive"
CONFIRMATION_FLAG_ORDER: tuple[str, ...] = (
    CONFIRMATION_HIGH_RISK,
    CONFIRMATION_WRITE,
    CONFIRMATION_DESTRUCTIVE,
)


@dataclass(frozen=True)
class PermissionDefinition:
    """单个接口权限项（26 项之一）。

    ``resource_scopes`` 记录权限允许作用的资源范围；``risk_level`` 取值
    ``normal`` 或 ``high``；``implemented`` 表示当前是否已有可运行的对外动作；
    ``confirmation_flags`` 是管理面确认分类的唯一事实源（``high_risk`` /
    ``write`` / ``destructive``），``risk_level`` 保留作展示兼容。
    所有新增字段均带默认值，以兼容使用位置参数的历史构造方式。
    """

    code: str
    category_code: str
    name_key: str
    order: int
    #: 允许作用的资源范围（值域见 ``RESOURCE_SCOPE_ORDER``）。
    resource_scopes: tuple[str, ...] = ()
    #: 风险级：normal 只读/检索/分析，high 删除/管理/写入/执行/同步等。
    risk_level: str = "normal"
    #: 当前是否已有可运行的对外动作（由运行时动作映射反向印证）。
    implemented: bool = False
    #: 管理面确认分类标记，取值见 ``CONFIRMATION_FLAG_ORDER``。
    confirmation_flags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        invalid = [
            flag
            for flag in self.confirmation_flags
            if flag not in CONFIRMATION_FLAG_ORDER
        ]
        if invalid:
            raise ValueError(
                f"未知的确认标记: {', '.join(sorted(set(invalid)))}"
            )


#: 6 个分类，按展示顺序排列。移出分类不得出现。
CATEGORIES: tuple[PermissionCategory, ...] = (
    PermissionCategory(
        "knowledge_resource", "openApi.permission.category.knowledge_resource", 1,
    ),
    PermissionCategory(
        "knowledge_processing", "openApi.permission.category.knowledge_processing", 2,
    ),
    PermissionCategory(
        "ontology_management", "openApi.permission.category.ontology_management", 3,
    ),
    PermissionCategory(
        "data_access", "openApi.permission.category.data_access", 4,
    ),
    PermissionCategory(
        "knowledge_service", "openApi.permission.category.knowledge_service", 5,
    ),
    PermissionCategory(
        "task_center", "openApi.permission.category.task_center", 6,
    ),
)

#: 26 个权限项，按「分类 order → 项 order」排列。
#: resource_scopes / risk_level / implemented 按资源授权领域模型的元数据表填写。
PERMISSIONS: tuple[PermissionDefinition, ...] = (
    # 知识资源 (6)
    PermissionDefinition(
        "knowledge.resource_read", "knowledge_resource",
        "openApi.permission.knowledge_resource.resource_read", 1,
        resource_scopes=("service", "knowledge_base"),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.kb_create", "knowledge_resource",
        "openApi.permission.knowledge_resource.kb_create", 2,
        resource_scopes=("space",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.kb_manage", "knowledge_resource",
        "openApi.permission.knowledge_resource.kb_manage", 3,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "document.write", "knowledge_resource",
        "openApi.permission.knowledge_resource.document_write", 4,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        implemented=True,
        confirmation_flags=("high_risk", "write"),
    ),
    PermissionDefinition(
        "document.delete", "knowledge_resource",
        "openApi.permission.knowledge_resource.document_delete", 5,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        implemented=True,
        confirmation_flags=("high_risk", "write", "destructive"),
    ),
    PermissionDefinition(
        "document.restore", "knowledge_resource",
        "openApi.permission.knowledge_resource.document_restore", 6,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        implemented=True,
        confirmation_flags=("high_risk", "write"),
    ),
    # 知识处理 (3)
    PermissionDefinition(
        "knowledge.parse", "knowledge_processing",
        "openApi.permission.knowledge_processing.parse", 1,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.compile", "knowledge_processing",
        "openApi.permission.knowledge_processing.compile", 2,
        resource_scopes=("knowledge_base",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.result_read", "knowledge_processing",
        "openApi.permission.knowledge_processing.result_read", 3,
        resource_scopes=("knowledge_base",),
        risk_level="normal",
        implemented=True,
    ),
    # 本体管理 (5)
    PermissionDefinition(
        "ontology.read", "ontology_management",
        "openApi.permission.ontology_management.read", 1,
        resource_scopes=("ontology",),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "ontology.model_manage", "ontology_management",
        "openApi.permission.ontology_management.model_manage", 2,
        resource_scopes=("ontology",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "ontology.instance_manage", "ontology_management",
        "openApi.permission.ontology_management.instance_manage", 3,
        resource_scopes=("ontology",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "ontology.reasoning", "ontology_management",
        "openApi.permission.ontology_management.reasoning", 4,
        resource_scopes=("ontology",),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "ontology.action_execute", "ontology_management",
        "openApi.permission.ontology_management.action_execute", 5,
        resource_scopes=("ontology",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    # 数据接入 (3)
    PermissionDefinition(
        "data_source.read", "data_access",
        "openApi.permission.data_access.read", 1,
        resource_scopes=("knowledge_base", "data_source"),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "data_source.manage", "data_access",
        "openApi.permission.data_access.manage", 2,
        resource_scopes=("knowledge_base", "data_source"),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "data_source.sync", "data_access",
        "openApi.permission.data_access.sync", 3,
        resource_scopes=("data_source", "knowledge_base"),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    # 知识服务 (7)
    PermissionDefinition(
        "service.read", "knowledge_service",
        "openApi.permission.knowledge_service.service_read", 1,
        resource_scopes=("service",),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "service.create", "knowledge_service",
        "openApi.permission.knowledge_service.service_create", 2,
        resource_scopes=("space",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "service.manage", "knowledge_service",
        "openApi.permission.knowledge_service.service_manage", 3,
        resource_scopes=("service",),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.search_qa", "knowledge_service",
        "openApi.permission.knowledge_service.search_qa", 4,
        resource_scopes=("service",),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.review", "knowledge_service",
        "openApi.permission.knowledge_service.review", 5,
        resource_scopes=("knowledge_base",),
        risk_level="normal",
    ),
    PermissionDefinition(
        "knowledge.ask_data", "knowledge_service",
        "openApi.permission.knowledge_service.ask_data", 6,
        resource_scopes=("service",),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "knowledge.tracking", "knowledge_service",
        "openApi.permission.knowledge_service.tracking", 7,
        resource_scopes=("knowledge_base",),
        risk_level="normal",
        implemented=True,
    ),
    # 任务中心 (2)
    PermissionDefinition(
        "task.read", "task_center",
        "openApi.permission.task_center.read", 1,
        resource_scopes=("space", "task"),
        risk_level="normal",
        implemented=True,
    ),
    PermissionDefinition(
        "task.execute", "task_center",
        "openApi.permission.task_center.execute", 2,
        resource_scopes=("space", "task", "service", "knowledge_base"),
        risk_level="high",
        confirmation_flags=("high_risk", "write"),
        implemented=True,
    ),
)

#: 权限码 → 权限项（只读查表）。
PERMISSIONS_BY_CODE: Mapping[str, PermissionDefinition] = MappingProxyType(
    {permission.code: permission for permission in PERMISSIONS}
)

#: 全部 26 个权限码。
PERMISSION_CODES: frozenset[str] = frozenset(PERMISSIONS_BY_CODE)

#: 高风险权限码集合（``risk_level == "high"``）。
HIGH_RISK_PERMISSION_CODES: frozenset[str] = frozenset(
    permission.code for permission in PERMISSIONS if permission.risk_level == "high"
)

#: 当前已实现（有可运行对外动作）的权限码集合。
IMPLEMENTED_PERMISSION_CODES: frozenset[str] = frozenset(
    permission.code for permission in PERMISSIONS if permission.implemented
)


def _codes_with_confirmation_flag(flag: str) -> frozenset[str]:
    return frozenset(
        permission.code
        for permission in PERMISSIONS
        if flag in permission.confirmation_flags
    )


#: 管理面新增高风险确认集合（``confirmation_flags`` 含 ``high_risk``）。
HIGH_RISK_CONFIRMATION_CODES: frozenset[str] = _codes_with_confirmation_flag(
    CONFIRMATION_HIGH_RISK
)

#: 管理面新增写入类确认集合（``confirmation_flags`` 含 ``write``）。
WRITE_CONFIRMATION_CODES: frozenset[str] = _codes_with_confirmation_flag(
    CONFIRMATION_WRITE
)

#: 破坏性权限集合（``confirmation_flags`` 含 ``destructive``）。
DESTRUCTIVE_CONFIRMATION_CODES: frozenset[str] = _codes_with_confirmation_flag(
    CONFIRMATION_DESTRUCTIVE
)


def confirmation_flags_for_permission(
    permission_code: str,
) -> frozenset[str]:
    """返回权限码的确认标记集合；未知权限 fail-closed 返回空集合。"""
    permission = PERMISSIONS_BY_CODE.get(permission_code)
    if permission is None:
        return frozenset()
    return frozenset(permission.confirmation_flags)


def anchor_kind_for_scope(scope: str) -> Optional[AnchorKind]:
    """把 ``resource_scopes`` 取值映射到资源锚点类型；未知范围 fail-closed。"""
    if not isinstance(scope, str):
        return None
    return SCOPE_ANCHOR_KINDS.get(scope)


def anchor_kinds_for_permission(permission_code: str) -> frozenset[AnchorKind]:
    """返回权限码的锚点类型集合；未知权限或未知范围 fail-closed 返回空集合。"""
    permission = PERMISSIONS_BY_CODE.get(permission_code)
    if permission is None:
        return frozenset()
    anchors = {
        anchor_kind_for_scope(scope) for scope in permission.resource_scopes
    }
    return frozenset(anchor for anchor in anchors if anchor is not None)


def applicable_permissions_for_resource_type(resource_type: str) -> frozenset[str]:
    """返回某资源树节点类型适用的权限码集合（复用锚点唯一映射）。

    - ``service`` / ``knowledge_base`` 为现有资源树节点；
    - ``ontology`` / ``data_source`` 范围映射到 ``knowledge_base`` 锚点，
      因此本体/数据源权限自然落入知识库节点适用集合；
    - ``space`` / ``task`` 映射到 ``key_space``，不落资源树；
    - 非资源树节点类型（含 ``ontology`` / ``data_source`` 字面量本身、未知值）
      fail-closed 返回空集合。

    返回集合包含未实现权限，调用方按 ``IMPLEMENTED_PERMISSION_CODES`` 过滤。
    """
    if (
        not isinstance(resource_type, str)
        or resource_type not in _RESOURCE_TREE_ANCHORS
    ):
        return frozenset()
    return frozenset(
        permission.code
        for permission in PERMISSIONS
        if resource_type in anchor_kinds_for_permission(permission.code)
    )


def _resource_key_for_snapshot_item(item: MappingABC) -> Optional[str]:
    """从 resource 模型快照条目构造规范资源键；形状非法返回 ``None``。"""
    resource_type = item.get("resource_type")
    service_id = item.get("service_id")
    knowledge_base_id = item.get("knowledge_base_id")
    if resource_type == "service" and isinstance(service_id, str) and service_id:
        return f"service:{service_id}"
    if (
        resource_type == "knowledge_base"
        and isinstance(knowledge_base_id, str)
        and knowledge_base_id
    ):
        return f"knowledge_base:{knowledge_base_id}"
    return None


def effective_permissions_for_resource(
    grants: Any, resource_key: Any
) -> frozenset[str]:
    """解析 resource 模型 grants 在某资源节点上的生效权限（fail-closed）。

    只读取平台自省输出 ``grants["resource_permissions"]`` 的匹配条目；结构
    异常、未知权限码、非字符串权限码一律忽略，绝不解释成「不限」。
    """
    if (
        not isinstance(grants, MappingABC)
        or not isinstance(resource_key, str)
        or not resource_key
    ):
        return frozenset()
    snapshot = grants.get("resource_permissions")
    if not isinstance(snapshot, list):
        return frozenset()
    codes: set[str] = set()
    for item in snapshot:
        if not isinstance(item, MappingABC):
            continue
        if _resource_key_for_snapshot_item(item) != resource_key:
            continue
        raw = item.get("permissions")
        if not isinstance(raw, list):
            continue
        codes.update(
            code
            for code in raw
            if isinstance(code, str) and code in PERMISSIONS_BY_CODE
        )
    return frozenset(codes)


def _effective_global_permissions(grants: Any) -> frozenset[str]:
    """解析 grants 的全局权限集合（与运行时判定同口径，fail-closed）。"""
    if not isinstance(grants, MappingABC):
        return frozenset()
    if "permissions" not in grants:
        if grants.get("permission_model") == "resource":
            return frozenset()
        return frozenset(RUNTIME_COMPAT_PERMISSION_CODES)
    raw = grants.get("permissions")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(
        code
        for code in raw
        if isinstance(code, str) and code in PERMISSIONS_BY_CODE
    )


def has_permission_on_anchor(
    grants: Any,
    anchor: Any,
    permission_code: Any,
    *,
    resource_key: Optional[str] = None,
) -> bool:
    """运行时按锚点判定权限（KB 与 platform 共享同一口径，fail-closed）。

    - ``key_space`` 锚点：检查 Key 全局 ``permissions`` 含该权限码；
    - 资源树锚点：要求 ``resource_key`` 前缀与锚点类型一致，再查该节点生效
      权限（resource 模型快照）；
    - 权限码语义锚点不含目标锚点时一律拒绝。
    """
    if not isinstance(anchor, str) or anchor not in ANCHOR_KINDS:
        return False
    if not isinstance(permission_code, str):
        return False
    if anchor not in anchor_kinds_for_permission(permission_code):
        return False
    if anchor == "key_space":
        return permission_code in _effective_global_permissions(grants)
    if (
        not isinstance(resource_key, str)
        or not resource_key.startswith(f"{anchor}:")
    ):
        return False
    return permission_code in effective_permissions_for_resource(grants, resource_key)

#: 运行时动作（``open_api_contract.RUNTIME_ACTION_SPECS``）→ 所需权限码。
#: 每个动作有且仅有一个目标权限码；映射从动作契约派生，目标必须在本目录内。
#: ``open_api_issue_intent`` 为 ``None``：其权限按请求里的目标动作动态校验，
#: 自身不新增权限项。
RUNTIME_ACTION_PERMISSIONS: Mapping[str, Optional[str]] = MappingProxyType({
    action: spec.permission_code
    for action, spec in RUNTIME_ACTION_SPECS.items()
})


#: 旧 Key 运行时兼容集合（冻结的旧 3 码）。
#: 存量 Key 回填、旧前端省略 ``permissions`` 的新建、以及滚动升级期旧自省
#: 结果缺失 ``permissions`` 时，都按这份集合解析。**刻意写成显式常量**：
#: 新增运行时动作或权限码不得自动扩大 legacy 权限面，升级须显式保存
#: ``resource_permissions``。空集合表示「显式无权限」（fail-closed），
#: 绝不能解释为「不限」。
RUNTIME_COMPAT_PERMISSION_CODES: tuple[str, ...] = (
    "knowledge.resource_read",
    "document.write",
    "knowledge.search_qa",
)

#: 权限码 → 目录顺序（稳定输出与子集比较都以此为准）。
_PERMISSION_ORDER: Mapping[str, int] = MappingProxyType({
    permission.code: index for index, permission in enumerate(PERMISSIONS)
})


class _ReadOnlyDict(dict):
    """只读字典；继承 ``dict`` 以保持 JSON 可直接序列化（``json.dumps``）。

    目录数据在模块加载后不允许被调用方就地修改。
    """

    def _reject(self, *args, **kwargs):  # noqa: ANN002, ANN003
        raise TypeError("open API permission catalog is read-only")

    __setitem__ = _reject
    __delitem__ = _reject
    clear = _reject
    pop = _reject
    popitem = _reject
    setdefault = _reject
    update = _reject


def _bilingual(zh: str, en: str) -> Mapping[str, str]:
    """构造只读双语展示名映射（键与文档元数据保持一致）。"""
    return _ReadOnlyDict({"zh-CN": zh, "en-US": en})


#: 6 个分类 → 中英文展示名（只读，JSON 友好）。
CATEGORY_DISPLAY_NAMES: Mapping[str, Mapping[str, str]] = _ReadOnlyDict({
    "knowledge_resource": _bilingual("知识资源", "Knowledge Resources"),
    "knowledge_processing": _bilingual("知识处理", "Knowledge Processing"),
    "ontology_management": _bilingual("本体管理", "Ontology Management"),
    "data_access": _bilingual("数据接入", "Data Access"),
    "knowledge_service": _bilingual("知识服务", "Knowledge Service"),
    "task_center": _bilingual("任务中心", "Task Center"),
})

#: 26 个权限项 → 中英文展示名（只读，JSON 友好）。
PERMISSION_DISPLAY_NAMES: Mapping[str, Mapping[str, str]] = _ReadOnlyDict({
    # 知识资源 (6)
    "knowledge.resource_read": _bilingual("知识资源读取", "Knowledge resource read"),
    "knowledge.kb_create": _bilingual("创建知识库", "Create knowledge base"),
    "knowledge.kb_manage": _bilingual("知识库管理", "Knowledge base management"),
    "document.write": _bilingual("文档写入", "Document write"),
    "document.delete": _bilingual("文档删除", "Document delete"),
    "document.restore": _bilingual("文档恢复", "Document restore"),
    # 知识处理 (3)
    "knowledge.parse": _bilingual("多模态解析", "Multimodal parsing"),
    "knowledge.compile": _bilingual("知识编译", "Knowledge compilation"),
    "knowledge.result_read": _bilingual("知识成果读取", "Knowledge result read"),
    # 本体管理 (5)
    "ontology.read": _bilingual("本体读取", "Ontology read"),
    "ontology.model_manage": _bilingual("本体模型管理", "Ontology model management"),
    "ontology.instance_manage": _bilingual("本体实例管理", "Ontology instance management"),
    "ontology.reasoning": _bilingual("本体推理", "Ontology reasoning"),
    "ontology.action_execute": _bilingual("动态本体执行", "Dynamic ontology execution"),
    # 数据接入 (3)
    "data_source.read": _bilingual("数据源读取", "Data source read"),
    "data_source.manage": _bilingual("数据源管理", "Data source management"),
    "data_source.sync": _bilingual("数据接入与同步", "Data ingestion and sync"),
    # 知识服务 (7)
    "service.read": _bilingual("领域服务读取", "Domain service read"),
    "service.create": _bilingual("创建领域服务", "Create domain service"),
    "service.manage": _bilingual("领域服务管理", "Domain service management"),
    "knowledge.search_qa": _bilingual("知识检索与问答", "Knowledge retrieval and Q&A"),
    "knowledge.review": _bilingual("智能审核", "Intelligent review"),
    "knowledge.ask_data": _bilingual("智能问数", "Intelligent data query"),
    "knowledge.tracking": _bilingual("情况追踪", "Situation tracking"),
    # 任务中心 (2)
    "task.read": _bilingual("任务读取", "Task read"),
    "task.execute": _bilingual("任务执行与控制", "Task execution and control"),
})


def order_permission_codes(codes: Iterable[str]) -> list[str]:
    """去重并按目录顺序稳定排列权限码；目录外的码排在末尾按字典序兜底。

    外部调用方提交的权限码已经过 ``PERMISSION_CODES`` 校验，这里仍允许
    未登记码通过是为了兼容历史脏数据读取，排序确定性不依赖输入顺序。
    """
    unique = set(codes)
    known = sorted(
        (code for code in unique if code in _PERMISSION_ORDER),
        key=lambda code: _PERMISSION_ORDER[code],
    )
    unknown = sorted(code for code in unique if code not in _PERMISSION_ORDER)
    return known + unknown


def permission_for_runtime_action(
    action: str, operation: Optional[str] = None
) -> Optional[str]:
    """返回运行时动作所需的权限码；未知动作 fail-closed 抛 ``KeyError``。

    动态权限动作（如 ``open_api_issue_intent``）返回 ``None``，调用方必须
    显式解析目标动作后再校验，不能把它当作「无需权限」。传入 ``operation``
    时优先命中动作契约里的 operation 覆盖表（如 create 走空间级创建权限）；
    未命中或 operation 缺失时回落到动作默认权限码。
    """
    spec = runtime_action_spec(action)
    if isinstance(operation, str):
        normalized = operation.strip().lower()
        for op, code in spec.operation_permission_codes:
            if op == normalized:
                return code
    return spec.permission_code


__all__ = [
    "ANCHOR_KINDS",
    "AnchorKind",
    "CATEGORIES",
    "CATEGORY_DISPLAY_NAMES",
    "CONFIRMATION_DESTRUCTIVE",
    "CONFIRMATION_FLAG_ORDER",
    "CONFIRMATION_HIGH_RISK",
    "CONFIRMATION_WRITE",
    "DESTRUCTIVE_CONFIRMATION_CODES",
    "HIGH_RISK_CONFIRMATION_CODES",
    "HIGH_RISK_PERMISSION_CODES",
    "IMPLEMENTED_PERMISSION_CODES",
    "WRITE_CONFIRMATION_CODES",
    "PERMISSIONS",
    "PERMISSIONS_BY_CODE",
    "PERMISSION_CODES",
    "PERMISSION_DISPLAY_NAMES",
    "PermissionCategory",
    "PermissionDefinition",
    "RESOURCE_SCOPE_ORDER",
    "RUNTIME_ACTION_PERMISSIONS",
    "RUNTIME_COMPAT_PERMISSION_CODES",
    "SCOPE_ANCHOR_KINDS",
    "anchor_kind_for_scope",
    "anchor_kinds_for_permission",
    "applicable_permissions_for_resource_type",
    "confirmation_flags_for_permission",
    "effective_permissions_for_resource",
    "has_permission_on_anchor",
    "order_permission_codes",
    "permission_for_runtime_action",
]
