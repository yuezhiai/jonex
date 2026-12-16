"""开放 API 每资源权限（resource 模型）的纯领域函数。

职责只有一类：把请求 / 存储 / 兼容投影三种形态的每资源权限快照做规范化、
校验与互相转换。不访问数据库、不读环境变量、不做持久化（这些留在
``open_api_key_service``）。

存储形态：每个资源一行，``resource_key`` 规范为
``service:<sid>``、``knowledge_base:<kid>``、``service_kb:<sid>::<kid>``；
``is_custom=true`` 存自定义完整权限数组，``is_custom=false`` 存空数组，
读取时按当前全局权限与资源适用范围推导默认权限。内存/响应形态为规范化字典列表。
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping, Optional

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.open_api_permissions import (
    HIGH_RISK_CONFIRMATION_CODES,
    IMPLEMENTED_PERMISSION_CODES,
    WRITE_CONFIRMATION_CODES,
    applicable_permissions_for_resource_type,
    order_permission_codes,
)

RESOURCE_TYPE_ORDER = {"service": 0, "knowledge_base": 1, "service_kb": 2}

#: 权限模型取值。
MODEL_LEGACY = "legacy"
MODEL_RESOURCE = "resource"


def build_resource_key(
    resource_type: str,
    service_id: Optional[str] = None,
    knowledge_base_id: Optional[str] = None,
) -> str:
    """把资源节点标识编码为稳定存储键（D2 规范格式）。"""
    if resource_type == "service":
        return f"service:{service_id or ''}"
    if resource_type == "knowledge_base":
        return f"knowledge_base:{knowledge_base_id or ''}"
    if resource_type == "service_kb":
        return f"service_kb:{service_id or ''}::{knowledge_base_id or ''}"
    raise InvalidParameterError(
        message=f"无效的资源类型: {resource_type!r}",
        details={"field": "resource_type", "reason": "invalid_resource_type"},
    )


def parse_resource_key(resource_key: str) -> dict:
    """解析存储键为规范化条目骨架（不含权限）。"""
    key = (resource_key or "").strip()
    if key.startswith("service_kb:") and "::" in key:
        service_id, kb_id = key[len("service_kb:"):].split("::", 1)
        return {
            "resource_type": "service_kb",
            "service_id": service_id or None,
            "knowledge_base_id": kb_id or None,
        }
    if key.startswith("service:"):
        return {
            "resource_type": "service",
            "service_id": key[len("service:"):] or None,
            "knowledge_base_id": None,
        }
    if key.startswith("knowledge_base:"):
        return {
            "resource_type": "knowledge_base",
            "service_id": None,
            "knowledge_base_id": key[len("knowledge_base:"):] or None,
        }
    raise InvalidParameterError(
        message=f"非法的资源键: {resource_key!r}",
        details={"field": "resource_key", "reason": "invalid_resource_key"},
    )


def _item_field(item: Any, name: str) -> Any:
    if isinstance(item, Mapping):
        return item.get(name)
    return getattr(item, name, None)


def _sort_snapshot(entries: list[dict]) -> list[dict]:
    return sorted(
        entries,
        key=lambda item: (
            RESOURCE_TYPE_ORDER.get(item["resource_type"], 99),
            item.get("service_id") or "",
            item.get("knowledge_base_id") or "",
        ),
    )


def default_permissions_for_resource_type(
    resource_type: str, global_permissions: Iterable[str]
) -> list[str]:
    """返回某资源类型的默认权限：全局权限与该类型适用范围的交集，按目录排序。"""
    applicable = applicable_permissions_for_resource_type(resource_type)
    return order_permission_codes(set(global_permissions or []) & set(applicable))


def resolve_snapshot(
    snapshot: Iterable[dict], global_permissions: Iterable[str]
) -> list[dict]:
    """把继承态资源的权限解析为当前默认权限；自定义态保持其完整快照。

    存储中的继承行 ``permissions`` 为空数组，读取时按当前全局权限实时推导，
    因此全局权限变化会自动生效；自定义行保留完整生效权限，不随默认变化。
    """
    result: list[dict] = []
    for item in snapshot:
        entry = dict(item)
        if entry.get("custom") is False:
            entry["permissions"] = default_permissions_for_resource_type(
                entry["resource_type"], global_permissions
            )
        else:
            entry["permissions"] = order_permission_codes(
                entry.get("permissions") or []
            )
        result.append(entry)
    return _sort_snapshot(result)


def snapshot_to_rows(snapshot: Iterable[dict]) -> list[tuple[str, list[str], bool]]:
    """规范化快照 → 存储行 ``(resource_key, permissions, is_custom)``。

    继承态不冻结权限码，存储空数组，读取时按当前默认权限推导。
    """
    rows: list[tuple[str, list[str], bool]] = []
    for item in snapshot:
        key = build_resource_key(
            item["resource_type"],
            item.get("service_id"),
            item.get("knowledge_base_id"),
        )
        is_custom = bool(item.get("custom", True))
        permissions = list(item.get("permissions") or []) if is_custom else []
        rows.append((key, permissions, is_custom))
    return rows


def rows_to_snapshot(rows: Iterable[tuple]) -> list[dict]:
    """存储行 → 规范化快照（继承态 permissions 为空数组，等待按全局权限解析）。"""
    entries: list[dict] = []
    for row in rows:
        if len(row) == 3:
            resource_key, permissions, is_custom = row
        else:
            resource_key, permissions = row
            is_custom = True
        entry = parse_resource_key(resource_key)
        entry["permissions"] = order_permission_codes(permissions or [])
        entry["custom"] = bool(is_custom)
        entries.append(entry)
    return _sort_snapshot(entries)


def add_custom_flags(
    snapshot: Iterable[dict], global_permissions: Iterable[str]
) -> list[dict]:
    """解析继承态权限并输出 ``custom`` 标记（响应 / 审计展示口径）。

    - 存储/规范化快照带有显式 ``custom``：继承态推导默认权限并标 ``false``，
      自定义态保持完整权限并标 ``true``；
    - legacy 展开快照不带 ``custom``：沿用与默认权限比较的展示口径。
    """
    result: list[dict] = []
    for item in snapshot:
        rtype = item["resource_type"]
        if "custom" in item:
            is_custom = bool(item["custom"])
            permissions = (
                order_permission_codes(item.get("permissions") or [])
                if is_custom
                else default_permissions_for_resource_type(
                    rtype, global_permissions
                )
            )
        else:
            permissions = order_permission_codes(item.get("permissions") or [])
            default = default_permissions_for_resource_type(
                rtype, global_permissions
            )
            is_custom = set(permissions) != set(default)
        result.append(
            {
                "resource_type": rtype,
                "service_id": item.get("service_id"),
                "knowledge_base_id": item.get("knowledge_base_id"),
                "permissions": permissions,
                "custom": is_custom,
            }
        )
    return result


def snapshot_signature(snapshot: Iterable[dict]) -> tuple:
    """用于幂等指纹 / 前后差异比较的规范化签名（忽略顺序，保留资源模式）。"""
    pairs: set[tuple[str, str]] = set()
    modes: set[tuple[str, bool]] = set()
    for item in snapshot:
        key = build_resource_key(
            item["resource_type"],
            item.get("service_id"),
            item.get("knowledge_base_id"),
        )
        for code in item.get("permissions") or []:
            pairs.add((key, str(code)))
        modes.add((key, bool(item.get("custom", True))))
    return (tuple(sorted(pairs)), tuple(sorted(modes)))


def codes_by_resource(snapshot: Iterable[dict]) -> dict[str, set[str]]:
    """把每资源有效授权快照按资源键归并为权限集合（确认差量算法的唯一口径）。"""
    mapping: dict[str, set[str]] = {}
    for item in snapshot:
        key = build_resource_key(
            item["resource_type"],
            item.get("service_id"),
            item.get("knowledge_base_id"),
        )
        mapping.setdefault(key, set()).update(item.get("permissions") or [])
    return mapping


_codes_by_resource = codes_by_resource


def added_permission_codes(
    before_snapshot: Iterable[dict], after_snapshot: Iterable[dict]
) -> set[str]:
    """按资源键计算「规范化后有效授权快照」相对保存前新增的权限码。

    只统计某资源节点上新出现的权限码：删除、以及仅切换继承/自定义但生效
    权限集合不变均不产生新增。
    """
    before = codes_by_resource(before_snapshot)
    after = codes_by_resource(after_snapshot)
    added: set[str] = set()
    for key, codes in after.items():
        added.update(codes - before.get(key, set()))
    return added


def split_confirmation_codes(
    added_codes: Iterable[str],
) -> tuple[list[str], list[str]]:
    """按目录 ``confirmation_flags`` 元数据分流待确认高风险与写入类权限码。"""
    codes = set(added_codes)
    pending_high_risk = sorted(codes & HIGH_RISK_CONFIRMATION_CODES)
    pending_write = sorted(codes & WRITE_CONFIRMATION_CODES)
    return pending_high_risk, pending_write


def assert_confirmation_required(
    before_snapshot: Iterable[dict],
    after_snapshot: Iterable[dict],
    *,
    confirm_high_risk: bool = False,
    confirm_write: bool = False,
) -> None:
    """管理面统一确认闸门：仅新增高风险/写入类权限要求显式确认（唯一入口）。"""
    pending_high_risk, pending_write = split_confirmation_codes(
        added_permission_codes(before_snapshot, after_snapshot)
    )
    if pending_high_risk and not confirm_high_risk:
        raise InvalidParameterError(
            message=(
                "本次授权新增高风险权限，需要显式确认 confirm_high_risk: "
                f"{', '.join(pending_high_risk)}"
            ),
            details={
                "field": "confirm_high_risk",
                "reason": "high_risk_confirmation_required",
                "pending_high_risk": pending_high_risk,
                "pending_write": pending_write,
            },
        )
    if pending_write and not confirm_write:
        raise InvalidParameterError(
            message=(
                "本次授权新增写入权限，需要显式确认 confirm_write: "
                f"{', '.join(pending_write)}"
            ),
            details={
                "field": "confirm_write",
                "reason": "write_confirmation_required",
                "pending_high_risk": pending_high_risk,
                "pending_write": pending_write,
            },
        )


def normalize_resource_snapshot(
    items: Iterable[Any],
    *,
    normalize_codes: Callable[[Iterable], list[str]],
    global_permissions: Iterable[str],
    existing_snapshot: Optional[Iterable[dict]] = None,
    confirm_high_risk: bool = False,
    confirm_write: bool = False,
) -> list[dict]:
    """规范化并校验每资源权限完整快照（resource 模型唯一请求权威）。

    校验顺序：资源键/权限码规范化 → 去重 → 非空 → 权限 ⊆ 全局权限 →
    权限适用当前资源类型 → 不可新授未实现权限 → 高风险/写入差量确认。
    """
    global_set = set(global_permissions or [])
    existing_codes = codes_by_resource(existing_snapshot or [])
    entries: list[dict] = []
    seen_keys: set[str] = set()

    for raw in items:
        resource_type = _item_field(raw, "resource_type")
        service_id = _item_field(raw, "service_id")
        kb_id = _item_field(raw, "knowledge_base_id")
        if resource_type not in RESOURCE_TYPE_ORDER:
            raise InvalidParameterError(
                message=f"无效的资源类型: {resource_type!r}",
                details={
                    "field": "resource_type",
                    "reason": "invalid_resource_type",
                },
            )
        service_id = (service_id or "").strip() or None
        kb_id = (kb_id or "").strip() or None
        resource_key = build_resource_key(resource_type, service_id, kb_id)
        if resource_key in seen_keys:
            raise InvalidParameterError(
                message=f"每资源权限存在重复资源: {resource_key}",
                details={
                    "field": "resource_permissions",
                    "reason": "duplicate_resource",
                    "resource_key": resource_key,
                },
            )
        seen_keys.add(resource_key)

        raw_permissions = _item_field(raw, "permissions")
        if raw_permissions is None:
            raw_permissions = []
        raw_custom = _item_field(raw, "custom")
        is_custom = True if raw_custom is None else bool(raw_custom)

        if not is_custom:
            default_codes = default_permissions_for_resource_type(
                resource_type, global_permissions
            )
            provided_codes = normalize_codes(raw_permissions)
            if provided_codes and set(provided_codes) != set(default_codes):
                raise InvalidParameterError(
                    message=(
                        f"资源 {resource_key} 选择沿用默认权限时，"
                        "permissions 必须省略或与默认权限一致"
                    ),
                    details={
                        "field": "resource_permissions",
                        "reason": "inherit_permissions_mismatch",
                        "resource_key": resource_key,
                        "expected_permissions": default_codes,
                        "provided_permissions": provided_codes,
                    },
                )
            codes = default_codes
            if not codes:
                raise InvalidParameterError(
                    message=(
                        f"资源 {resource_key} 选择沿用默认权限时"
                        "没有任何可生效权限"
                    ),
                    details={
                        "field": "resource_permissions",
                        "reason": "resource_permission_empty",
                        "resource_key": resource_key,
                    },
                )
            previously_held = existing_codes.get(resource_key, set())
            newly_added = set(codes) - previously_held
            unimplemented = sorted(newly_added - IMPLEMENTED_PERMISSION_CODES)
            if unimplemented:
                raise InvalidParameterError(
                    message=(
                        "暂不可新授予尚未实现的权限: "
                        f"{', '.join(unimplemented)}"
                    ),
                    details={
                        "field": "resource_permissions",
                        "reason": "permission_not_implemented",
                        "resource_key": resource_key,
                        "permissions": unimplemented,
                    },
                )
            entries.append(
                {
                    "resource_type": resource_type,
                    "service_id": service_id,
                    "knowledge_base_id": kb_id,
                    "permissions": codes,
                    "custom": False,
                }
            )
            continue

        codes = normalize_codes(raw_permissions)
        if not codes:
            raise InvalidParameterError(
                message=f"资源 {resource_key} 至少需要保留一项有效权限",
                details={
                    "field": "resource_permissions",
                    "reason": "resource_permission_empty",
                    "resource_key": resource_key,
                },
            )

        over_global = sorted(set(codes) - global_set)
        if over_global:
            raise InvalidParameterError(
                message=(
                    f"资源 {resource_key} 的权限超出全局接口权限: "
                    f"{', '.join(over_global)}"
                ),
                details={
                    "field": "resource_permissions",
                    "reason": "resource_permission_exceeds_global",
                    "resource_key": resource_key,
                    "permissions": over_global,
                },
            )

        applicable = applicable_permissions_for_resource_type(resource_type)
        mismatched = sorted(set(codes) - applicable)
        if mismatched:
            raise InvalidParameterError(
                message=(
                    f"资源 {resource_key} 不支持以下权限: "
                    f"{', '.join(mismatched)}"
                ),
                details={
                    "field": "resource_permissions",
                    "reason": "permission_scope_mismatch",
                    "resource_key": resource_key,
                    "permissions": mismatched,
                },
            )

        previously_held = existing_codes.get(resource_key, set())
        newly_added = set(codes) - previously_held
        unimplemented = sorted(newly_added - IMPLEMENTED_PERMISSION_CODES)
        if unimplemented:
            raise InvalidParameterError(
                message=(
                    "暂不可新授予尚未实现的权限: "
                    f"{', '.join(unimplemented)}"
                ),
                details={
                    "field": "resource_permissions",
                    "reason": "permission_not_implemented",
                    "resource_key": resource_key,
                    "permissions": unimplemented,
                },
            )

        entries.append(
            {
                "resource_type": resource_type,
                "service_id": service_id,
                "knowledge_base_id": kb_id,
                "permissions": codes,
                "custom": True,
            }
        )

    sorted_entries = _sort_snapshot(entries)
    assert_confirmation_required(
        existing_snapshot or (),
        sorted_entries,
        confirm_high_risk=confirm_high_risk,
        confirm_write=confirm_write,
    )
    return sorted_entries


def project_to_legacy(snapshot: Iterable[dict]) -> tuple[list[tuple[str, str]], list[tuple[str, str, int]]]:
    """把每资源权限快照派生为兼容投影（旧 ``service_permissions`` / ``kb_grants``）。

    规则：
    * 服务集合 = ``service`` 节点 ∪ ``service_kb`` 节点引用的服务；
    * 服务档位：有关联 KB 且该 KB 可写，或该服务下含 ``knowledge.search_qa``
      时为 ``call``，否则 ``view``；
    * 知识库行按每个 ``service_kb`` 节点生成，``can_write`` 取对应
      ``knowledge_base`` 节点是否含 ``document.write``（同库跨服务共享）。
    """
    entries = list(snapshot)
    service_ids: set[str] = set()
    call_services: set[str] = set()
    writable_kbs: set[str] = set()
    kb_rows: list[tuple[str, str, int]] = []
    kb_direct: dict[str, set[str]] = {}

    for item in entries:
        rtype = item["resource_type"]
        if rtype == "knowledge_base" and item.get("knowledge_base_id"):
            kb_direct[item["knowledge_base_id"]] = set(
                item.get("permissions") or []
            )
            if "document.write" in (item.get("permissions") or []):
                writable_kbs.add(item["knowledge_base_id"])

    for item in entries:
        rtype = item["resource_type"]
        if rtype == "service" and item.get("service_id"):
            service_ids.add(item["service_id"])
        elif rtype == "service_kb" and item.get("service_id") and item.get(
            "knowledge_base_id"
        ):
            sid = item["service_id"]
            kb_id = item["knowledge_base_id"]
            service_ids.add(sid)
            codes = set(item.get("permissions") or [])
            if "knowledge.search_qa" in codes:
                call_services.add(sid)
            can_write = 1 if kb_id in writable_kbs else 0
            if can_write:
                call_services.add(sid)
            kb_rows.append((sid, kb_id, can_write))

    services = [
        (sid, "call" if sid in call_services else "view")
        for sid in sorted(service_ids)
    ]
    kb_rows = sorted(set(kb_rows), key=lambda row: (row[0], row[1]))
    return services, kb_rows


def validate_resource_members(snapshot: Iterable[dict]) -> None:
    """资源成员关系校验。

    每个 ``knowledge_base`` 直接节点必须至少被一条 ``service_kb`` 组合引用
    （直接库权限通过组合挂到服务，避免出现无服务承载的孤儿库授权）。
    ``service_kb`` 节点本身即隐含服务与服务成员（无需另建 ``service`` 节点）。
    """
    entries = list(snapshot)
    service_kb_pairs = {
        (item.get("service_id"), item.get("knowledge_base_id"))
        for item in entries
        if item["resource_type"] == "service_kb"
    }
    referenced_kbs = {kb for _sid, kb in service_kb_pairs}
    orphan_kbs = sorted(
        {
            item["knowledge_base_id"]
            for item in entries
            if item["resource_type"] == "knowledge_base"
            and item.get("knowledge_base_id")
        }
        - referenced_kbs
    )
    if orphan_kbs:
        raise InvalidParameterError(
            message=(
                "知识库节点未关联任何服务: "
                f"{', '.join(orphan_kbs)}"
            ),
            details={
                "field": "resource_permissions",
                "reason": "resource_kb_orphan",
                "knowledge_base_ids": orphan_kbs,
            },
        )


def filter_snapshot_live_pairs(
    snapshot: Iterable[dict], live_pairs: Iterable[tuple[str, str]]
) -> list[dict]:
    """按实时服务-知识库绑定过滤快照（仅用于管理端只读展示）。

    被解绑的组合节点不展示；失去全部组合引用的 ``knowledge_base`` 直接节点
    一并隐藏（与运行时的实时绑定口径一致，不改变已落库的权威快照）。
    """
    live = set(live_pairs)
    entries = [
        item
        for item in snapshot
        if item["resource_type"] != "service_kb"
        or (
            item.get("service_id"),
            item.get("knowledge_base_id"),
        )
        in live
    ]
    referenced = {
        item.get("knowledge_base_id")
        for item in entries
        if item["resource_type"] == "service_kb"
    }
    kept = [
        item
        for item in entries
        if item["resource_type"] != "knowledge_base"
        or item.get("knowledge_base_id") in referenced
    ]
    return _sort_snapshot(kept)


def expand_legacy_snapshot(
    services: Iterable[tuple[str, str]],
    kb_grants: Iterable[tuple[str, str, int]],
    global_permissions: Iterable[str],
) -> list[dict]:
    """legacy 旧三字段读时展开为每资源权限快照。

    仅映射当前 3 个运行时权限码：
    * ``knowledge.resource_read`` → 服务节点（存在服务授权时）；
    * ``knowledge.search_qa`` → ``service_kb`` 节点（服务 call 档时）；
    * ``document.write`` → ``knowledge_base`` 节点（``can_write=1`` 时）。
    未实现权限不预授；空权限节点不输出（每资源至少一项有效权限）。
    """
    global_set = set(global_permissions or [])
    entries: list[dict] = []
    service_levels = {sid: level for sid, level in services}
    kb_rows = list(kb_grants)

    if (
        "knowledge.resource_read" in global_set
        and "knowledge.resource_read"
        in applicable_permissions_for_resource_type("service")
    ):
        for sid in sorted(service_levels):
            entries.append(
                {
                    "resource_type": "service",
                    "service_id": sid,
                    "knowledge_base_id": None,
                    "permissions": ["knowledge.resource_read"],
                }
            )

    kb_write: set[str] = set()
    if (
        "document.write" in global_set
        and "document.write"
        in applicable_permissions_for_resource_type("knowledge_base")
    ):
        kb_write = {kb for _sid, kb, can_write in kb_rows if int(can_write) == 1}
        for kb_id in sorted(kb_write):
            entries.append(
                {
                    "resource_type": "knowledge_base",
                    "service_id": None,
                    "knowledge_base_id": kb_id,
                    "permissions": ["document.write"],
                }
            )

    if (
        "knowledge.search_qa" in global_set
        and "knowledge.search_qa"
        in applicable_permissions_for_resource_type("service_kb")
    ):
        for sid, kb_id, _can_write in sorted(
            kb_rows, key=lambda row: (row[0], row[1])
        ):
            if service_levels.get(sid) == "call":
                entries.append(
                    {
                        "resource_type": "service_kb",
                        "service_id": sid,
                        "knowledge_base_id": kb_id,
                        "permissions": ["knowledge.search_qa"],
                    }
                )

    # 同一 resource_key 去重（理论上不会重复，防御历史脏数据）。
    deduped: dict[str, dict] = {}
    for item in entries:
        key = build_resource_key(
            item["resource_type"],
            item.get("service_id"),
            item.get("knowledge_base_id"),
        )
        deduped.setdefault(key, item)
    return _sort_snapshot(list(deduped.values()))


__all__ = [
    "MODEL_LEGACY",
    "MODEL_RESOURCE",
    "RESOURCE_TYPE_ORDER",
    "add_custom_flags",
    "added_permission_codes",
    "assert_confirmation_required",
    "build_resource_key",
    "codes_by_resource",
    "default_permissions_for_resource_type",
    "expand_legacy_snapshot",
    "normalize_resource_snapshot",
    "parse_resource_key",
    "project_to_legacy",
    "resolve_snapshot",
    "rows_to_snapshot",
    "snapshot_signature",
    "split_confirmation_codes",
    "snapshot_to_rows",
    "validate_resource_members",
]
