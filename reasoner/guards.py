"""能力守卫的回归契约（2026-10-29）。

这里的判定来自 `poc-boundaries` 的合成边界测试，不是完整 OWL 解析器：
它只负责在编译前把“已知会走错”的构造拦下来。真正的 profile/axiom 解析
仍由引擎和 OWL API 完成。

关键事实（见 docs/konclude-intergred/reasoner-boundary-poc-2026-10-29.md）：

- Konclude 支持 DLSafeRule 的 Class/Object/Data atom；
- Konclude 会忽略 BuiltInAtom，导致过滤条件丢失（过近似），必须拒绝；
- HasKey / DatatypeDefinition / xsd:pattern 不能交给 Konclude；
- rustdl 静默跳过 DLSafeRule，不能作为规则引擎；
- HermiT 可补 HasKey / DatatypeDefinition / pattern / 规则，但 builtin 也报错。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

from .contracts import UnsupportedConstruct

GUARD_VERSION = "2026-10-31.4"

#: OWL 2 EL 不支持的构造：命中即不能路由 ELK（保守起见宁可走 Konclude）。
#: 字符串层同时覆盖 RDF 谓词（`owl:unionOf`）与 OFN/OWX 的裸 token（`UnionOf`）。
_EL_FORBIDDEN_RE = re.compile(
    r"\b(unionof|oneof|complementof|disjointwith|disjointclasses|"
    r"cardinality|mincardinality|maxcardinality|qualifiedcardinality|"
    r"inverseof|hasvalue|hasself|haskey|datatypedefinition|"
    r"allvaluesfrom|symmetricproperty|inversefunctionalproperty|"
    r"functionalobjectproperty|functionaldataproperty|functionalproperty|"
    r"inverseobjectproperties|asymmetricproperty|irreflexiveproperty|"
    r"disjointproperties|propertydisjointwith|disjointunionof)\b",
    re.IGNORECASE,
)
#: 字符串兜底：含属性公理时留给 Konclude（无法解析时 ELK 的覆盖面不确定）。
_EL_PROPERTY_HINTS_RE = re.compile(
    r"objectproperty|dataproperty|propertychain|subobjectpropertyof|"
    r"objectpropertyassertion|datapropertyassertion",
    re.IGNORECASE,
)

#: 超过这个规模不做 RDF 解析（guards 在同步 validate 路径上跑，要控内存/时延）。
_EL_PARSE_MAX_CHARS = 5 * 1024 * 1024


def _rdf_el_profile(text: str) -> Optional[bool]:
    """按 RDF 构造判断是否 OWL 2 EL；无法解析（OFN/OWX/语法错）返回 None。"""
    if len(text) > _EL_PARSE_MAX_CHARS:
        return None
    from rdflib import Graph
    from rdflib.namespace import OWL, RDF

    try:
        graph = Graph().parse(data=text, format="turtle")
    except Exception:  # noqa: BLE001 - 非 TTL 交给字符串兜底
        return None

    forbidden_predicates = (
        OWL.unionOf,
        OWL.complementOf,
        OWL.allValuesFrom,
        OWL.oneOf,
        OWL.cardinality,
        OWL.minCardinality,
        OWL.maxCardinality,
        OWL.qualifiedCardinality,
        OWL.minQualifiedCardinality,
        OWL.maxQualifiedCardinality,
        OWL.inverseOf,
        OWL.hasSelf,
        OWL.disjointUnionOf,
        OWL.onClass,
        OWL.onDataRange,
        OWL.hasKey,
        OWL.propertyDisjointWith,
    )
    for predicate in forbidden_predicates:
        if next(graph.triples((None, predicate, None)), None) is not None:
            return False

    forbidden_types = (
        OWL.FunctionalProperty,
        OWL.SymmetricProperty,
        OWL.AsymmetricProperty,
        OWL.IrreflexiveProperty,
        OWL.InverseFunctionalProperty,
    )
    for owl_type in forbidden_types:
        if next(graph.triples((None, RDF.type, owl_type)), None) is not None:
            return False
    return True


def is_el_profile(text: str) -> bool:
    """判断是否 OWL 2 EL（纯 EL 构造 → 路由 ELK）。

    顺序：先做廉价的字符串排除（DL-only token / OFN 裸关键字），能按 Turtle
    解析时再按 RDF 构造确认（`owl:allValuesFrom`、`FunctionalProperty` 等）；
    解析不了（OFN/OWX）才退回字符串口径（属性公理一律不放行）。
    规则/builtin/hasKey/sameAs 在路由分支里先被排除。
    """
    low = (text or "").lower()
    if _EL_FORBIDDEN_RE.search(low):
        return False
    verdict = _rdf_el_profile(text or "")
    if verdict is not None:
        return verdict
    if _EL_PROPERTY_HINTS_RE.search(low):
        return False
    return bool(
        re.search(r"subclassof|equivalentclass", low)
        or re.search(r"owl:class", low)
    )

#: SWRL builtin 命名空间与 Openllet 白名单。
#:
#: 2026-10-31 在 125 的 Openllet 2.6.5 上逐条实测（真/假参数各跑一次，
#: 只有「真版推断、假版不推断」才视为执行）：
#:
#: - 比较类：lessThan / lessThanOrEqual / greaterThan / greaterThanOrEqual /
#:   equal / notEqual 全部执行（含 `xsd:date` 日期比较）；
#: - 字符串：contains / startsWith / endsWith / matches 执行
#:   （matches 带 `^...$` 锚点的用例未推断，正则语义按 Openllet 实现，锚点不保证）；
#: - add/subtract/multiply/divide/stringConcat/stringLength/upperCase/lowerCase
#:   未证明执行（无推断或加载报错），**不进白名单**——宁缺毋滥，未知 builtin
#:   在 Openllet 侧可能被静默忽略并给出过近似结论。
SWRLB_NAMESPACE = "http://www.w3.org/2003/11/swrlb#"

#: 谓词类 builtin（只返回真假，参数顺序不敏感）。
_OPENLLET_PREDICATE_BUILTINS: tuple[str, ...] = (
    "lessThan",
    "lessThanOrEqual",
    "greaterThan",
    "greaterThanOrEqual",
    "equal",
    "notEqual",
    "contains",
    "containsIgnoreCase",
    "startsWith",
    "endsWith",
    "matches",
    "stringEqualIgnoreCase",
    "anyURI",
)

#: 函数式 builtin：**结果参数在第一位**（SWRL 规范）。
#: 按 Openllet 2.6.5 jar 内 `openllet/core/rules/builtins/` 的实现类映射。
_OPENLLET_FUNCTIONAL_BUILTINS_NAMES: tuple[str, ...] = (
    # NumericOperators
    "add",
    "subtract",
    "multiply",
    "divide",
    "mod",
    "pow",
    "abs",
    "ceiling",
    "floor",
    "round",
    "roundHalfToEven",
    "integerDivide",
    "unaryMinus",
    "unaryPlus",
    "sin",
    "cos",
    "tan",
    # StringOperators（函数式；contains/startsWith 等谓词在上面的集合）
    "stringConcat",
    "stringLength",
    "upperCase",
    "lowerCase",
    "substring",
    "substringBefore",
    "substringAfter",
    "replace",
    "translate",
    "tokenize",
    "normalizeSpace",
    # URI / Boolean
    "resolveURI",
    "booleanNot",
)

#: 结果参数必须在第一位的 builtin 全名集合（写法校验用）。
OPENLLET_FUNCTIONAL_BUILTINS: frozenset[str] = frozenset(
    f"{SWRLB_NAMESPACE}{name}" for name in _OPENLLET_FUNCTIONAL_BUILTINS_NAMES
)

OPENLLET_BUILTIN_WHITELIST: frozenset[str] = frozenset(
    {f"{SWRLB_NAMESPACE}{name}" for name in _OPENLLET_PREDICATE_BUILTINS}
    | OPENLLET_FUNCTIONAL_BUILTINS
)
#: 随请求传给 Openllet 服务，避免客户端/服务端白名单漂移。
OPENLLET_BUILTIN_WHITELIST_VERSION = "2026-10-31.2"

# `swrlb:lessThan`（前缀形式）与完整 IRI 都要能提取。
_SWRLB_PREFIX_RE = re.compile(r"\bswrlb:([A-Za-z][\w-]*)")
_SWRLB_IRI_RE = re.compile(re.escape(SWRLB_NAMESPACE) + r"([A-Za-z][\w-]*)")
# `swrl:builtin` 的对象：不限命名空间（swrlx/自定义 builtin 也必须看见）。
# 只看 swrlb 前缀会漏掉 `swrl:builtin swrlx:xxx` —— Openllet 可能静默忽略
# 未知 builtin，产生过近似的「权威」编译结论。
_SWRL_BUILTIN_IRI_RE = re.compile(
    r"swrl[:#]builtin\s+<([^>\s]+)>", re.IGNORECASE
)
_SWRL_BUILTIN_PREFIX_RE = re.compile(
    r"swrl[:#]builtin\s+([A-Za-z][\w.-]*):([\w.-]+)", re.IGNORECASE
)
_SWRL_BUILTIN_RESOURCE_RE = re.compile(
    r"swrl[:#]builtin\b[^>]*rdf:resource=[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
_BUILTIN_ATOM_RE = re.compile(r"builtinatom")
_RULE_RE = re.compile(r"dlsaferule|swrl:imp|swrl#imp")
_SAME_AS_RE = re.compile(r"\bsameas\b|\bsameindividual\b|sameindividualatom")


def extract_builtin_iris(text: str) -> tuple[str, ...]:
    """从文本里提取 SWRL builtin 的规范 IRI（去重、排序）。

    只做保守的字符串扫描：前缀形式 `swrlb:x` 与完整 IRI 都识别；
    返回的 IRI 用于白名单判定，未知名字由调用方判 reject。
    """
    iris: set[str] = {
        f"{SWRLB_NAMESPACE}{name}"
        for name in _SWRLB_PREFIX_RE.findall(text)
    }
    iris.update(
        f"{SWRLB_NAMESPACE}{name}" for name in _SWRLB_IRI_RE.findall(text)
    )
    # swrl:builtin 的对象 IRI：白名单检查按规范 IRI 进行；未知命名空间
    # 保留原样（不是合法 swrlb IRI，必然落在白名单外 → reject）。
    for iri in _SWRL_BUILTIN_IRI_RE.findall(text):
        iris.add(iri)
    for iri in _SWRL_BUILTIN_RESOURCE_RE.findall(text):
        iris.add(iri)
    for prefix, name in _SWRL_BUILTIN_PREFIX_RE.findall(text):
        if prefix.lower() == "swrlb":
            iris.add(f"{SWRLB_NAMESPACE}{name}")
        else:
            iris.add(f"{prefix}:{name}")
    return tuple(sorted(iris))


def validate_builtin_atom_forms(text: str) -> Optional[dict]:
    """SWRL builtin 的写法校验，返回 `{predicate_form: [...], argument_order: [...]}`。

    两类问题：

    1. **谓词式写法**（`[ a swrl:BuiltinAtom ; swrlb:add ( ... ) ]`）：
       rdflib 能解析，但 OWL API（Openllet/HermiT runner）不认，会直接解析失败
       （HTTP 502）。要求改成对象式 `swrl:builtin` + `swrl:arguments`。
    2. **函数式 builtin 的结果参数位置**：规范是结果在第一位
       （`swrlb:add(?sum, ?x, ?y)`）；写成结果在最后时 Openllet 条件恒假、
       **静默漏推**，平台却把「没推出」当权威结论。首参必须是变量。

    返回 `None` 表示无法按 Turtle 解析（OFN/OWX），调用方自行决定；
    服务端会先用 runner 转 TTL 再校验（见 openllet_service）。
    """
    if len(text) > _EL_PARSE_MAX_CHARS:
        return None
    from rdflib import Graph, Namespace
    from rdflib.namespace import RDF

    swrl = Namespace("http://www.w3.org/2003/11/swrl#")
    try:
        graph = Graph().parse(data=text, format="turtle")
    except Exception:  # noqa: BLE001 - OFN/语法错交给调用方
        return None

    predicate_form: List[str] = []
    argument_order: List[str] = []

    def _short(iri) -> str:
        return str(iri).rsplit("#", 1)[-1]

    # 1) 谓词式：swrlb 命名空间直接作为谓词（对象是 RDF 列表）。
    for _subject, predicate, _obj in graph.triples((None, None, None)):
        if not str(predicate).startswith(SWRLB_NAMESPACE):
            continue
        predicate_form.append(
            f"{_short(predicate)}: 不要用谓词式写法，改用 swrl:builtin + swrl:arguments"
        )

    # 2) 对象式的函数式 builtin：结果参数必须是变量。
    for atom in graph.subjects(RDF.type, swrl.BuiltinAtom):
        builtin = graph.value(atom, swrl.builtin)
        if builtin is None or str(builtin) not in OPENLLET_FUNCTIONAL_BUILTINS:
            continue
        name = _short(builtin)
        arguments = graph.value(atom, swrl.arguments)
        args = list(graph.items(arguments)) if arguments is not None else []
        if not args:
            argument_order.append(f"{name}: 缺少 swrl:arguments")
            continue
        first = args[0]
        is_variable = next(
            graph.triples((first, RDF.type, swrl.Variable)), None
        ) is not None
        if not is_variable:
            argument_order.append(
                f"{name}: 结果参数必须在第一位且为变量（swrlb:{name}(?结果, ...)）"
            )
    return {"predicate_form": predicate_form, "argument_order": argument_order}


def validate_functional_builtin_arguments(text: str) -> Optional[List[str]]:
    """兼容包装：只返回「结果参数位置」违规（openllet_service 使用）。"""
    result = validate_builtin_atom_forms(text)
    if result is None:
        return None
    return result["argument_order"]


@dataclass(frozen=True)
class GuardDecision:
    route: str  # konclude | hermit | elk | openllet | reject
    unsupported: List[UnsupportedConstruct] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)
    #: 命中规则的 SWRL builtin IRI（规范形式，去重排序）。
    builtin_iris: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "route": self.route,
            "guard_version": GUARD_VERSION,
            "unsupported": [item.dict() for item in self.unsupported],
            "reasons": list(self.reasons),
            "builtin_iris": list(self.builtin_iris),
        }


def _note(name: str, severity: str, reason: str) -> UnsupportedConstruct:
    return UnsupportedConstruct(name=name, severity=severity, reason=reason)


@dataclass(frozen=True)
class GuardRoute:
    """守卫路由到实际可用的引擎；`engine=""` 表示必须拒绝。"""

    engine: str
    warnings: tuple[str, ...] = ()
    rejected: bool = False


def openllet_enabled() -> bool:
    """`TBOX_OPENLLET_ENABLED`（设计 §8.1，默认 true）。

    关闭时白名单 builtin TBox 保持 reject，绝不静默降级到 HermiT/Konclude。
    """
    raw = os.getenv("TBOX_OPENLLET_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


def resolve_guard_route(
    decision: GuardDecision,
    *,
    requested: str | None = None,
    available=(),
    default: str = "fake",
) -> GuardRoute:
    """把守卫决策映射到**已注册**的引擎。

    不能把 high 构造降级到 fake：HasKey/DatatypeDefinition 需要 HermiT，
    没有就拒绝（见边界 PoC §4.2）。Konclude 缺失时允许回退 HermiT。
    """
    if decision.route == "reject":
        return GuardRoute("", rejected=True)
    available = tuple(available)
    if decision.route == "openllet":
        # 白名单 builtin 只能由 Openllet 跑：HermiT/Konclude 都不支持 builtin，
        # 未注册/被灰度关闭时必须拒绝，不能静默回退到 fake/hermit。
        if not openllet_enabled():
            return GuardRoute(
                "",
                ("TBOX_OPENLLET_ENABLED 已关闭：白名单 builtin TBox 保持 reject",),
                rejected=True,
            )
        if "openllet" in available:
            return GuardRoute("openllet")
        return GuardRoute(
            "",
            ("守卫要求 Openllet（白名单 SWRL builtin），但 openllet 未注册",),
            rejected=True,
        )
    if requested and not (
        decision.route == "hermit" and requested == "fake"
    ):
        return GuardRoute(requested)
    # HasKey/DatatypeDefinition 必须 HermiT：不允许回退其他引擎（见边界 PoC §4.2）。
    # 其余（konclude/elk）缺失时可按 konclude → hermit 顺序回退。
    order = (
        (decision.route,)
        if decision.route == "hermit"
        else (decision.route, "konclude", "hermit")
    )
    for name in order:
        if name in available:
            warnings = ()
            if name != decision.route:
                warnings = (
                    f"守卫建议 {decision.route}，但未注册；回退 {name}",
                )
            return GuardRoute(name, warnings)
    if decision.route == "hermit":
        return GuardRoute(
            "",
            ("守卫要求 HermiT（HasKey/DatatypeDefinition），但 HermiT 未注册",),
            rejected=True,
        )
    return GuardRoute(
        default,
        (f"守卫建议 {decision.route}，但未注册；回退 {default}",),
    )


def scan_capabilities(text: str) -> GuardDecision:
    """Conservative textual scan of a TBox artifact.

    This is deliberately string-based so it works for TTL, OFN and OWL/XML
    before a full parser runs.  False negatives are possible; the engine
    feature scan remains the second line of defence.
    """
    low = text.lower()
    notes: List[UnsupportedConstruct] = []
    reasons: List[str] = []
    builtin_iris = extract_builtin_iris(text)
    builtin_atom = bool(_BUILTIN_ATOM_RE.search(low))
    has_rule = bool(_RULE_RE.search(low))
    same_as = bool(_SAME_AS_RE.search(low))

    if re.search(r"\bhaskey\b|owl:haskey|has_key", low):
        notes.append(_note(
            "owl:hasKey", "info",
            "Konclude 不执行 HasKey；唯一性/身份语义走 HermiT 或 SHACL/ETL",
        ))
        reasons.append("has-key")

    if re.search(r"datatype\s*definition|datatypedefinition", low):
        notes.append(_note(
            "owl:DatatypeDefinition", "high",
            "Konclude 不支持 DatatypeDefinition；路由 HermiT",
        ))
        reasons.append("datatype-definition")

    if "xsd:pattern" in low or re.search(r"facet\s*=\s*[\"']xsd:pattern", low):
        notes.append(_note(
            "xsd:pattern", "critical",
            "pattern 过滤不能交给 Konclude/HermiT 静默处理；改 SHACL/显式拒绝",
        ))
        reasons.append("pattern")

    if re.search(r"owl:oneof|oneof", low):
        notes.append(_note(
            "owl:oneOf", "medium",
            "nominals/枚举需人工确认；不要静默当成普通类",
        ))
        reasons.append("one-of")

    if same_as:
        notes.append(_note(
            "SWRL:SameAs/SameIndividualAtom", "critical",
            "sameAs/sameIndividual 过滤三引擎都不可靠；必须拒绝或预计算",
        ))
        reasons.append("same-as")

    if builtin_atom or builtin_iris:
        form_errors = validate_builtin_atom_forms(text)
        if form_errors and form_errors["predicate_form"]:
            notes.append(_note(
                "SWRL:BuiltinAtomForm", "critical",
                "谓词式 SWRL builtin 写法无法被 OWL API 解析: "
                + "; ".join(form_errors["predicate_form"]),
            ))
            reasons.append("builtin_predicate_form")
        if form_errors and form_errors["argument_order"]:
            notes.append(_note(
                "SWRL:BuiltinArgument", "critical",
                "函数式 builtin 写法错误（结果参数必须第一位）: "
                + "; ".join(form_errors["argument_order"]),
            ))
            reasons.append("builtin_argument_order")
        unknown = [iri for iri in builtin_iris if iri not in OPENLLET_BUILTIN_WHITELIST]
        if builtin_iris and not unknown:
            notes.append(_note(
                "SWRL:BuiltInAtom", "info",
                "白名单内 SWRL builtin：路由 Openllet，不能交给 HermiT/Konclude",
            ))
            reasons.append("swrl-builtin-whitelisted")
        else:
            notes.append(_note(
                "SWRL:BuiltInAtom", "critical",
                "白名单外或无 IRI 的 SWRL builtin：Openllet 可能静默忽略，必须拒绝",
            ))
            reasons.append("unsupported-builtin")
    elif has_rule:
        notes.append(_note(
            "DLSafeRule", "info",
            "DL-safe rule：HermiT 执行（2026-10-31 实测 ClassAtom 规则推出个体类型）；"
            "Konclude 不执行规则，不能作为权威引擎",
        ))
        reasons.append("dl-safe-rule")

    if re.search(r"objectpropertychain|subobjectpropertyof", low):
        reasons.append("property-chain")

    if same_as:
        # sameAs/sameIndividual 优先于 HasKey/pattern/builtin 判定。
        route = "reject"
    elif builtin_atom or builtin_iris:
        # builtin 判定优先于 HasKey/pattern：全白名单 → Openllet，
        # 否则 reject；不能回退 HermiT 跑 builtin。写法错误也直接 reject
        # （否则 Openllet 静默漏推，平台会把「没推出」当权威结论）。
        if (
            "builtin_argument_order" in reasons
            or "builtin_predicate_form" in reasons
        ):
            route = "reject"
        elif builtin_iris and all(
            iri in OPENLLET_BUILTIN_WHITELIST for iri in builtin_iris
        ):
            route = "openllet"
        else:
            route = "reject"
    elif any(item.severity == "critical" for item in notes):
        route = "reject"
    elif any(item.severity == "high" for item in notes) or "has-key" in reasons:
        # HasKey is a capability note (info) but Konclude must not execute it:
        # route it to HermiT / SHACL instead of silently accepting.
        route = "hermit"
    elif "dl-safe-rule" in reasons:
        # 2026-10-31 实测：Konclude 对 DL-safe rule 不产出任何个体类型断言
        # （静默漏推理且报 complete）；HermiT 正确推出，因此规则类 TBox 走 HermiT。
        route = "hermit"
    elif is_el_profile(low):
        # EL profile（纯类层级/等价）交给 ELK；未注册时 resolve_guard_route
        # 回退 Konclude。
        route = "elk"
    else:
        route = "konclude"

    return GuardDecision(
        route=route, unsupported=notes, reasons=reasons, builtin_iris=builtin_iris
    )


__all__ = [
    "GUARD_VERSION",
    "OPENLLET_BUILTIN_WHITELIST",
    "OPENLLET_BUILTIN_WHITELIST_VERSION",
    "SWRLB_NAMESPACE",
    "GuardDecision",
    "GuardRoute",
    "extract_builtin_iris",
    "openllet_enabled",
    "resolve_guard_route",
    "scan_capabilities",
]
