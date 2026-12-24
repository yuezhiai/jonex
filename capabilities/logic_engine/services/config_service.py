"""审查配置服务：领域包常量、KB 绑定、规制导入与发布、有效规则集计算。

这层只做配置进库、门禁与合并。审核事实目录只从 KB ontology object schema 读取。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta
import uuid
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import func, select, text

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    UpstreamServiceError,
    InvalidParameterError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.object_storage import get_object_storage
from jonex_core.common.tenant import require_tenant

from ..models.logic_kb import STATUS_PARSED
from .applicability_service import normalize_applicability

logger = logging.getLogger("logic_engine.config")

#: 规制源文件在自家文件表里放的目录（与批次目录隔离，不会混进材料清单）
REGULATION_FOLDER_ID = "__regulations__"


def owns_stored_object(storage_key: str) -> bool:
    """这个对象是不是逻辑引擎自己存的（而不是知识库的）。

    二进制规制走知识库解析时，storage_key 指向知识库文档的对象（Jonex/kb/...），
    那张对象归知识库所有 —— 删规制绝不能连带删它（实际踩过，删掉了一份 PDF）。
    只有 logic/ 前缀下（原文副本、预览暂存）才是我们自己可清理的。
    """
    return bool(storage_key) and storage_key.startswith("logic/")


def _guess_mime(suffix: str) -> str:
    return {
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".html": "text/html",
        ".htm": "text/html",
        ".csv": "text/csv",
        ".pdf": "application/pdf",
        ".doc": "application/msword",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }.get(suffix, "")

from ..domain_package import load_domain_package, load_regulation_yaml
from ..regulation_metadata import (
    DEFAULT_APPLICABILITY,
    append_audit,
    applicability_hash,
    applicability_issues,
    apply_gate_flags,
    baseline_rule_kinds,
    gate_flags_from_issues,
    normalize_rule_metadata,
    reconciliation_record,
    reconcile_rule_metadata,
    rule_metadata_drift,
    rule_metadata_hash,
    validate_rule_metadata,
)
from ..clients.knowledge_base_client import KnowledgeBaseClient
from .ontology_fact_catalog_service import resolve_ontology_fact_catalog
from ..ruleset_ir import ACTIONS, MISSING_POLICIES
from ..sample_synthesis import fill_missing_samples
from ..models.logic_config import (
    LogicReviewProfile,
    LogicReviewProfileRegulation,
)
from ..models.rule_selection import LogicRuleSelection
from ..regulation_merge import OVERRIDE_ACTIONS, apply_overrides
from ..repository.regulation_release_repository import RegulationReleaseRepository
from ..repository.rule_selection_repository import RuleSelectionRepository
from ..repository.logic_config_repository import (
    ReviewProfileRepository,
    DomainRepository,
    RegulationOverrideRepository,
    RegulationRepository,
)
from ..regulation_state import (
    STATUS_DRAFT,
    STATUS_PUBLISHED,
    STATUS_REVIEWED,
    assert_transition,
    next_status_after_edit,
)
from ..ruleset_ir import RuleSet, load_ruleset, ruleset_to_dict, validate_ruleset


#: 抽取审阅阈值：低于它的抽取自评会被标 low_extraction_confidence（只影响审阅提示，不影响求值）
EXTRACTION_REVIEW_THRESHOLD_ENV = "LOGIC_EXTRACTION_REVIEW_THRESHOLD"
DEFAULT_EXTRACTION_REVIEW_THRESHOLD = 0.8


#: 新规则的最低事实置信度默认值：模型没给阈值时写入它，避免阈值默认 0（等于关闭）
DEFAULT_MINIMUM_CONFIDENCE_ENV = "LOGIC_DEFAULT_MINIMUM_CONFIDENCE"
DEFAULT_MINIMUM_CONFIDENCE = 0.6


def _default_minimum_confidence() -> float:
    raw = os.getenv(DEFAULT_MINIMUM_CONFIDENCE_ENV, "")
    try:
        value = float(raw) if str(raw).strip() else DEFAULT_MINIMUM_CONFIDENCE
    except (TypeError, ValueError):
        return DEFAULT_MINIMUM_CONFIDENCE
    return value if 0 <= value <= 1 else DEFAULT_MINIMUM_CONFIDENCE


def _extraction_review_threshold() -> float:
    raw = os.getenv(EXTRACTION_REVIEW_THRESHOLD_ENV, "")
    try:
        value = float(raw) if str(raw).strip() else DEFAULT_EXTRACTION_REVIEW_THRESHOLD
    except (TypeError, ValueError):
        return DEFAULT_EXTRACTION_REVIEW_THRESHOLD
    return value if 0 <= value <= 1 else DEFAULT_EXTRACTION_REVIEW_THRESHOLD


def can_reuse_release(
    previous,
    *,
    ruleset_hash: str,
    rule_metadata_hash_value: str,
    applicability_hash_value: str,
    applicability_value: Optional[dict] = None,
) -> bool:
    """同内容 + 同治理元数据 + 同适用范围时才复用旧 release。

    治理元数据（技术标签/抽取自评/审阅标记）或适用范围变了，即使规则内容一字未改，
    也必须产出新的 release revision —— 否则新元数据不会进入不可变版本，
    执行侧读到的是旧标签，界面上又显示新标签。
    """
    if previous is None:
        return False
    if (previous.ruleset_hash or "") != (ruleset_hash or ""):
        return False
    if (previous.rule_metadata_hash or "") != (rule_metadata_hash_value or ""):
        return False
    if (previous.regulation_applicability_hash or "") != (applicability_hash_value or ""):
        return False
    # hash 一致还不够：历史上出现过"release 的 applicability_json 与它的 hash 各说一套"的行
    # （json=categories+[nutrition_label]，hash 却是 general 的）。只比 hash 会把这种行当成
    # "适用范围没变"复用掉，于是新的适用范围永远进不了活跃版本。这里连 json 一起比。
    if applicability_value is not None:
        if normalize_applicability(previous.applicability_json or DEFAULT_APPLICABILITY) != (
            normalize_applicability(applicability_value)
        ):
            return False
    return True


def _check_payload(check) -> dict:
    """把 IR 的 Check 转成可读 JSON：谓词 + args（fact/literal/ref）+ params + 子检查。"""
    return {
        "predicate": check.predicate,
        "args": [
            {
                key: value
                for key, value in (
                    ("fact", arg.fact),
                    ("literal", arg.literal),
                    ("ref", arg.ref),
                    ("times", arg.times if arg.kind == "literal" else None),
                )
                if value is not None
            }
            for arg in check.args
        ],
        "params": dict(check.params or {}),
        "checks": [_check_payload(child) for child in (check.checks or ())],
    }


#: 重抽取被判「进程中断」的阈值（分钟）。任务挂在进程内 asyncio task 上，重启即丢。
RE_EXTRACT_STALE_ENV = "LOGIC_RE_EXTRACT_STALE_MINUTES"
DEFAULT_RE_EXTRACT_STALE_MINUTES = 10


def _re_extract_stale_minutes() -> int:
    try:
        raw = os.getenv(RE_EXTRACT_STALE_ENV, str(DEFAULT_RE_EXTRACT_STALE_MINUTES))
        return max(1, int(raw or DEFAULT_RE_EXTRACT_STALE_MINUTES))
    except (TypeError, ValueError):
        return DEFAULT_RE_EXTRACT_STALE_MINUTES


def _re_extract_stale(started_at: Optional[datetime]) -> bool:
    """这次「重抽取中」是不是僵尸了（服务重启后没人写回终态）。

    没有开始时间也按僵尸处理：正常路径一定会写 started_at，缺了就是历史脏数据，
    不放行的话这条规制永远不能再抽。
    """
    if started_at is None:
        return True
    cutoff = datetime.now(started_at.tzinfo) - timedelta(minutes=_re_extract_stale_minutes())
    return started_at < cutoff


async def recover_stale_re_extracts(
    *,
    session_cm=None,
) -> int:
    """把僵尸「重抽取中」标成失败并写原因，返回处理的条数。

    触发侧（start_re_extract）只做「允许重新点」，不改状态：任务可能真的还在跑。
    这里的阈值默认比触发侧更松（两倍），避免把正在跑的长任务误判。
    """
    from jonex_core.common.database import get_db_session
    from sqlalchemy import text as sql_text

    session_cm = session_cm or get_db_session
    minutes = _re_extract_stale_minutes() * 2
    async with session_cm() as session:
        result = await session.execute(
            sql_text(
                "UPDATE logic_engine.logic_regulations "
                "SET extract_status = 'failed', "
                "    extract_error = :reason, "
                "    extract_finished_at = now() "
                "WHERE extract_status = 'running' "
                "  AND (extract_started_at IS NULL OR extract_started_at < now() - make_interval(mins => :minutes))"
            ),
            {"reason": "抽取任务因服务重启中断（可用「重新抽取」重跑）", "minutes": int(minutes)},
        )
        await session.commit()
        return int(result.rowcount or 0)


def _profile_baseline_digest(entries: list[dict]) -> list[dict]:
    """基线规则包的内容摘要：名称/分组/规则 YAML 的哈希，顺序按 seq。

    只看摘要不看原文：方案指纹要能反映"基线改了"，但不需要把几万字的 YAML 塞进哈希输入。
    """
    digest: list[dict] = []
    for entry in entries or []:
        digest.append({
            "name": str(entry.get("name") or ""),
            "folder": str(entry.get("folder") or ""),
            "rules_hash": hashlib.sha256(str(entry.get("yaml_text") or "").encode("utf-8")).hexdigest(),
        })
    return digest


def profile_content_hash(scope: str, constants: dict, baseline: list[dict]) -> str:
    """审查方案的指纹：scope + 常量 + 基线规则包，三者共同定义方案。

    为什么把基线算进来：只改基线规则也算方案变更，否则两个基线不同的方案指纹相同，
    版本对照会显示"配置一致"。
    """
    payload = {
        "scope": scope,
        "constants": constants or {},
        "baseline": _profile_baseline_digest(baseline),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8"),
    ).hexdigest()


class LogicConfigService:
    """审查配置的读写与校验。"""

    def __init__(
        self,
        session_cm=get_db_session,
        *,
        kb_client: Optional[KnowledgeBaseClient] = None,
    ) -> None:
        self._session_cm = session_cm
        self._kb = kb_client or KnowledgeBaseClient()

    async def _ontology_catalog(self, tenant_id: str, knowledge_base_id: str):
        catalog, _semantic = await resolve_ontology_fact_catalog(
            self._kb,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
        )
        return catalog

    async def import_domain_package(
        self, tenant_id: str, yaml_text: str, *, scope: str = "", name: str = "",
    ) -> dict:
        """解析 package.yaml 并落库。

        幂等口径按**内容**：同 scope + 同声明版本且内容一致 → 原样返回（不写库）；
        内容变了但声明版本没变 → **自动升一版**并保留旧行（旧的置 enabled=false），
        否则「改完重新导入」会静默覆盖历史，包升级对照（catalog shadow）就无从谈起。
        """
        package = load_domain_package(yaml_text, default_scope=scope, default_name=name)
        async with self._session_cm() as session:
            repo = ReviewProfileRepository(session)
            row = await repo.get_by_scope_version(tenant_id, package.scope, package.package_version)
            values = {
                "content_hash": package.content_hash,
                "constants_json": package.constants,
                "enabled": True,
            }
            # 显示名：YAML 给了就用它；没给就新建时回落 scope，已有行保持原名称
            display_name = package.name or ""
            auto_bumped = False
            from_version = package.package_version
            if row is None:
                row = await repo.create(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    scope=package.scope,
                    name=display_name or package.scope,
                    profile_version=package.package_version,
                    **values,
                )
            elif (row.content_hash or "") == package.content_hash:
                # 内容未变：直接复用，重复导入不产生垃圾版本
                for key, value in values.items():
                    setattr(row, key, value)
                if display_name:
                    row.name = display_name
            else:
                next_version = max(await repo.max_version_for_scope(tenant_id, package.scope), from_version) + 1
                keep_name = display_name or (row.name or package.scope)
                row.enabled = False
                row = await repo.create(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    scope=package.scope,
                    name=keep_name,
                    profile_version=next_version,
                    **values,
                )
                auto_bumped = True
            # 导入即「把这一版置为启用」：同域其它版本（含自动升版前的旧行）一律停用
            await session.execute(
                text("UPDATE logic_engine.logic_review_profiles "
                     "   SET enabled = false "
                     " WHERE tenant_id = :tenant AND scope = :scope AND id <> :pid"),
                {"tenant": tenant_id, "scope": package.scope, "pid": row.id},
            )
            await session.commit()
            return {
                **row.to_dict(),
                "auto_bumped": auto_bumped,
                "declared_version": from_version,
            }

    async def list_domain_packages(self, tenant_id: str, *, include_disabled: bool = False) -> list[dict]:
        """领域包清单。

        `include_disabled=True` 给平台管理页用：新建版本会把旧版本置 enabled=false，
        管理页要是也只看启用的，等于"历史版本在清单里消失"。
        知识库绑定领域仍用默认值（只看启用中的）。
        """
        async with self._session_cm() as session:
            repo = ReviewProfileRepository(session)
            rows = await repo.list_for_tenant(
                tenant_id, include_disabled=include_disabled,
            )
            return [row.to_dict() for row in rows]

    async def list_domain_package_versions(self, tenant_id: str, scope: str) -> list[dict]:
        """某个领域包的全部版本（含已被新版取代的），供升级对照挑选两版。"""
        async with self._session_cm() as session:
            rows = await ReviewProfileRepository(session).list_versions(tenant_id, scope)
            return [row.to_dict() for row in rows]

    async def create_domain_package(
        self,
        tenant_id: str,
        *,
        scope: str,
        constants: dict,
        name: str = "",
    ) -> dict:
        """界面新建领域包：直接落成 v1（等价于上传一份 package.yaml）。

        同一 scope 已有版本时不允许"创建"，应走「另存新版本」——否则会静默改掉
        别人正在用的目录版本。
        """
        tenant_id = require_tenant(tenant_id)
        scope = (scope or "").strip()
        if not scope:
            raise InvalidParameterError(message="领域名不能为空")
        async with self._session_cm() as session:
            existing = (await session.execute(
                text("SELECT count(*) FROM logic_engine.logic_review_profiles "
                     "WHERE tenant_id = :tenant AND scope = :scope"),
                {"tenant": tenant_id, "scope": scope},
            )).scalar() or 0
            if existing:
                raise ResourceConflictError(
                    message=f"领域 {scope} 已存在（{existing} 个版本），请编辑后另存为新版本",
                    details={"scope": scope},
                )
            content_hash = hashlib.sha256(
                json.dumps(
                    {"scope": scope, "constants": constants or {}},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                ).encode("utf-8"),
            ).hexdigest()
            row = await ReviewProfileRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                scope=scope,
                name=(name or "").strip() or scope,
                profile_version=1,
                enabled=True,
                constants_json=constants or {},
                content_hash=content_hash,
            )
            await session.commit()
            return row.to_dict()

    async def set_profile_template(
        self, tenant_id: str, profile_id: str, *,
        template_domain_id: str = "", template_scenario_id: str = "",
    ) -> dict:
        """关联/取消关联本体模板。

        只是「推荐关系」：本体基线在 business_domain.template_domains，方案只记一个引用；
        不复制任何本体内容，因此模板演进不会悄悄改掉方案，反之亦然。
        """
        async with self._session_cm() as session:
            row = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
            if row is None or (row.tenant_id or "") != tenant_id:
                raise ResourceNotFoundError(
                    message=f"审查方案不存在: {profile_id}", details={"profile_id": profile_id},
                )
            row.template_domain_id = (template_domain_id or "").strip() or None
            row.template_scenario_id = (template_scenario_id or "").strip() or None
            await session.commit()
            return row.to_dict()

    async def get_domain_package(self, tenant_id: str, package_id: str) -> dict:
        """领域包详情：常量原样返回，供平台侧编辑。"""
        async with self._session_cm() as session:
            row = await ReviewProfileRepository(session).get_by_id_shared(package_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {package_id}", details={"package_id": package_id},
                )
            # 基线规则包也是方案定义的一部分：详情要带上摘要，版本对照才能比出差异
            rows = await self.list_profile_regulations(row.id)
            return {
                **row.to_dict(),
                "constants": row.constants_json or {},
                "baseline": [
                    {
                        "id": entry["id"],
                        "name": entry["name"],
                        "folder": entry.get("folder") or "",
                        "rules_hash": _profile_baseline_digest([entry])[0]["rules_hash"],
                        "yaml_text": entry.get("yaml_text") or "",
                    }
                    for entry in rows
                ],
            }

    async def set_domain_package_enabled(
        self, tenant_id: str, package_id: str, enabled: bool,
    ) -> dict:
        """启用 / 停用某个领域包版本（停用不影响历史规制对它的引用）。

        启用是独占的：同一个 (tenant, scope) 同时只允许一个启用版本 ——
        启用某版会把同域其它版本一并停用。否则「启用」语义含糊：
        latest_for_scope 只取版本号最大的启用版，旧版开着并不会生效。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await ReviewProfileRepository(session).get_by_id_shared(package_id)
            if row is None or (row.tenant_id or "") != tenant_id:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {package_id}", details={"package_id": package_id},
                )
            row.enabled = bool(enabled)
            if enabled:
                await session.execute(
                    text("UPDATE logic_engine.logic_review_profiles "
                         "   SET enabled = false "
                         " WHERE tenant_id = :tenant AND scope = :scope AND id <> :pid"),
                    {"tenant": tenant_id, "scope": row.scope, "pid": row.id},
                )
            await session.commit()
            return row.to_dict()

    async def save_domain_package_version(
        self,
        tenant_id: str,
        package_id: str,
        *,
        constants: dict,
        scope: Optional[str] = None,
        name: Optional[str] = None,
    ) -> dict:
        """把编辑后的内容**另存为新版本**：版本号 +1，旧版本停用。

        为什么不原地改：已经发布的规制把 ruleset_hash 与 package_id 冻在快照里，
        原地改 schema 会让历史判定无法复算 —— 只能升版。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            old = await ReviewProfileRepository(session).get_by_id_shared(package_id)
            if old is None or (old.tenant_id or "") != tenant_id:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {package_id}", details={"package_id": package_id},
                )
            target_scope = (scope or old.scope).strip() or old.scope
            # 版本号取目标 scope 下的最大版本 +1（复制到新 scope 时从 1 起）
            max_version = (await session.execute(
                text("SELECT max(profile_version) FROM logic_engine.logic_review_profiles "
                     "WHERE tenant_id = :tenant AND scope = :scope"),
                {"tenant": tenant_id, "scope": target_scope},
            )).scalar() or 0
            new_version = int(max_version) + 1
            # 基线规则包是方案定义的一部分：升版要把它一起带走，指纹也要算上
            new_id = uuid.uuid4().hex
            baseline = await self._copy_baseline(
                session, old.id, new_profile_id=new_id, target_scope=target_scope,
            )
            content_hash = profile_content_hash(target_scope, constants or {}, baseline)
            row = await ReviewProfileRepository(session).create(
                id=new_id,
                tenant_id=tenant_id,
                scope=target_scope,
                name=(name or "").strip() or (getattr(old, "name", "") or old.scope),
                profile_version=new_version,
                enabled=True,
                constants_json=constants or {},
                content_hash=content_hash,
            )
            # 同域同时只允许一个启用版本：新版本启用 → 该 scope 下其它版本（含 old）一律停用
            await session.execute(
                text("UPDATE logic_engine.logic_review_profiles "
                     "   SET enabled = false "
                     " WHERE tenant_id = :tenant AND scope = :scope AND id <> :pid"),
                {"tenant": tenant_id, "scope": target_scope, "pid": row.id},
            )
            await session.commit()
            return row.to_dict()

    async def delete_domain_package(self, tenant_id: str, package_id: str) -> dict:
        """删除领域包版本：只允许**已停用且没人引用**的。

        两道闸：
        1. 启用中的包可能正被审查使用 → 先停用；
        2. 被知识库绑定、或被历史快照冻结过的包不能删 —— 删了之后那些绑定与历史判定
           就再也解析不出"当时用的是哪套事实目录"，而快照是 append-only 的，补不回来。
        """
        from sqlalchemy import text as _text

        async with self._session_cm() as session:
            row = await ReviewProfileRepository(session).get_by_id_shared(package_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {package_id}", details={"package_id": package_id},
                )
            if row.enabled:
                raise ResourceConflictError(
                    message="该领域包仍处于启用状态，请先停用再删除",
                    details={"package_id": package_id, "scope": row.scope},
                )
            bindings = int((await session.execute(
                _text(
                    "SELECT count(*) FROM logic_engine.logic_domains WHERE package_id = :pid"
                ),
                {"pid": package_id},
            )).scalar_one() or 0)
            snapshots = int((await session.execute(
                _text(
                    "SELECT count(*) FROM logic_engine.logic_review_snapshots "
                    " WHERE manifest_json->'domain_package'->>'package_id' = :pid"
                ),
                {"pid": package_id},
            )).scalar_one() or 0)
            if bindings or snapshots:
                parts = []
                if bindings:
                    parts.append(f"{bindings} 个知识库仍绑定这个版本")
                if snapshots:
                    parts.append(f"{snapshots} 份历史快照冻结了这个版本")
                raise ResourceConflictError(
                    message="该领域包版本仍被引用，不能删除：" + "；".join(parts),
                    details={
                        "package_id": package_id,
                        "scope": row.scope,
                        "knowledge_base_bindings": bindings,
                        "snapshots": snapshots,
                    },
                )
            await session.delete(row)
            await session.commit()
            return {"deleted": True, "package_id": package_id}

    async def _refresh_profile_hash(self, session, profile_id: str) -> str:
        """基线规则包变更后重算方案指纹：基线属于方案定义，改了就该变。"""
        profile = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
        if profile is None:
            return ""
        rows = (await session.execute(
            select(LogicReviewProfileRegulation)
            .where(LogicReviewProfileRegulation.profile_id == profile_id)
            .order_by(LogicReviewProfileRegulation.seq)
        )).scalars().all()
        profile.content_hash = profile_content_hash(
            profile.scope, profile.constants_json or {},
            [row.to_dict() for row in rows],
        )
        return profile.content_hash

    async def _copy_baseline(
        self, session, source_profile_id: str, *, new_profile_id: str, target_scope: str,
    ) -> list[dict]:
        """把基线规则包复制到新版本上（跨 scope 复制时不带：不同领域的法规不通用）。"""
        rows = (await session.execute(
            select(LogicReviewProfileRegulation)
            .where(LogicReviewProfileRegulation.profile_id == source_profile_id)
            .order_by(LogicReviewProfileRegulation.seq)
        )).scalars().all()
        copied: list[dict] = []
        for row in rows:
            item = LogicReviewProfileRegulation(
                id=uuid.uuid4().hex,
                profile_id=new_profile_id,
                name=row.name,
                folder=row.folder or "",
                yaml_text=row.yaml_text,
                seq=int(row.seq or 0),
            )
            session.add(item)
            copied.append(item.to_dict())
        return copied

    # ── 审查方案的基线规则包（可选）────────────────────────────────────
    async def list_profile_regulations(self, profile_id: str) -> list[dict]:
        """方案自带的基线规制条目（YAML 原文，绑定时生成草稿）。"""
        async with self._session_cm() as session:
            rows = (await session.execute(
                select(LogicReviewProfileRegulation)
                .where(LogicReviewProfileRegulation.profile_id == profile_id)
                .order_by(LogicReviewProfileRegulation.seq)
            )).scalars().all()
            return [row.to_dict() for row in rows]

    async def add_profile_regulation(
        self, profile_id: str, *, name: str, yaml_text: str, folder: str = "",
    ) -> dict:
        """给方案挂一条基线规制（只存 YAML，不解析、不发布）。"""
        if not (name or "").strip():
            raise InvalidParameterError(message="基线规制名称不能为空")
        load_regulation_yaml(yaml_text)  # 结构不合法就别存，省得绑定时才炸
        async with self._session_cm() as session:
            profile = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
            if profile is None:
                raise ResourceNotFoundError(
                    message=f"审查方案不存在: {profile_id}", details={"profile_id": profile_id},
                )
            seq = (await session.execute(
                select(func.max(LogicReviewProfileRegulation.seq)).where(
                    LogicReviewProfileRegulation.profile_id == profile_id,
                )
            )).scalar() or 0
            row = LogicReviewProfileRegulation(
                id=uuid.uuid4().hex,
                profile_id=profile_id,
                name=name.strip(),
                folder=(folder or "").strip(),
                yaml_text=yaml_text,
                seq=int(seq) + 1,
            )
            session.add(row)
            await session.flush()
            await self._refresh_profile_hash(session, profile_id)
            await session.commit()
            return row.to_dict()

    async def delete_profile_regulation(self, entry_id: str) -> dict:
        async with self._session_cm() as session:
            row = await session.get(LogicReviewProfileRegulation, entry_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"基线规制不存在: {entry_id}", details={"entry_id": entry_id},
                )
            profile_id = row.profile_id
            await session.delete(row)
            await session.flush()
            await self._refresh_profile_hash(session, profile_id)
            await session.commit()
            return {"deleted": True, "entry_id": entry_id}

    async def materialize_profile_regulations(
        self, tenant_id: str, knowledge_base_id: str, profile_id: str,
    ) -> dict:
        """把方案的基线规制生成为该库的**草稿**规制（幂等：同名已存在就跳过）。"""
        tenant_id = require_tenant(tenant_id)
        created: list[str] = []
        skipped: list[str] = []
        for entry in await self.list_profile_regulations(profile_id):
            existing = await self.list_regulations(tenant_id, knowledge_base_id)
            if any((row.get("name") or "") == entry["name"] for row in existing):
                skipped.append(entry["name"])
                continue
            await self.import_regulation(
                tenant_id, knowledge_base_id, entry["name"],
                scope=entry.get("folder") and "" or "",
                yaml_text=entry["yaml_text"], folder=entry.get("folder") or "",
            )
            created.append(entry["name"])
        return {"created": created, "skipped": skipped}

    async def get_domain_binding(self, tenant_id: str, knowledge_base_id: str) -> dict:
        """本库当前绑定的领域包与当前 ontology-derived catalog。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            domains = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            if not domains:
                return {"bound": False, "scope": "", "package_id": "", "package_version": None}
            domain = domains[0]
            repo = ReviewProfileRepository(session)
            package = None
            if domain.package_id:
                package = await repo.get_by_id_shared(domain.profile_id or domain.package_id)
            # 显示名取该领域「当前启用的方案」的 name —— 领域级名称不跟绑定的旧版本走
            # （绑定时钉住的可能是历史版本，它的 name 还是回填的 scope）
            current = await repo.latest_for_scope(tenant_id, domain.scope)
            display_name = (
                (getattr(current, "name", "") or "")
                or (getattr(package, "name", "") or "")
                or domain.scope
            )
            package_summary = {
                "package_id": domain.package_id or "",
                "package_version": int(package.profile_version) if package else None,
                "profile_version": int(package.profile_version) if package else None,
                "template_domain_id": (package.template_domain_id or "") if package else "",
                "package_enabled": bool(package.enabled) if package else False,
                "enabled": bool(package.enabled) if package else False,
                "package_content_hash": (package.content_hash or "") if package else "",
                "name": display_name,
            }
        catalog = await self._ontology_catalog(tenant_id, knowledge_base_id)
        return {
            "bound": True,
            "scope": domain.scope,
            **package_summary,
            "catalog_hash": catalog.hash,
        }

    async def get_kb_constants(self, tenant_id: str, knowledge_base_id: str) -> dict:
        """KB 自己的审查常量（绑定后归 KB 所有，不再随审查方案版本变化）。

        存量绑定（overrides 里没有 constants）首次读取时把绑定方案的那份拷进 KB 落库。
        审查执行用快照里冻结的 constants（capture 时从这里读），所以改这里只影响
        **之后新捕获**的快照/批次。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            if not rows:
                raise ResourceNotFoundError(
                    message="知识库未绑定审查领域", details={"knowledge_base_id": knowledge_base_id},
                )
            domain = rows[0]
            overrides = dict(domain.overrides_json or {})
            constants = overrides.get("constants")
            if not isinstance(constants, dict):
                package = None
                profile_id = domain.profile_id or domain.package_id
                if profile_id:
                    package = await ReviewProfileRepository(session).get_by_id_shared(profile_id)
                if package is None:
                    package = await ReviewProfileRepository(session).latest_for_scope(tenant_id, domain.scope)
                constants = copy.deepcopy(package.constants_json or {}) if package is not None else {}
                overrides["constants"] = constants
                domain.overrides_json = overrides
                await session.commit()
            return {"scope": domain.scope, "constants": constants}

    async def save_kb_constants(
        self, tenant_id: str, knowledge_base_id: str, constants: dict,
    ) -> dict:
        """保存 KB 自己的审查常量：只影响之后新捕获的快照（已冻结的快照不变）。"""
        tenant_id = require_tenant(tenant_id)
        if not isinstance(constants, dict):
            raise InvalidParameterError(message="constants 必须是对象")
        async with self._session_cm() as session:
            rows = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            if not rows:
                raise ResourceNotFoundError(
                    message="知识库未绑定审查领域", details={"knowledge_base_id": knowledge_base_id},
                )
            domain = rows[0]
            overrides = dict(domain.overrides_json or {})
            overrides["constants"] = copy.deepcopy(constants)
            domain.overrides_json = overrides
            await session.commit()
            return {"scope": domain.scope, "constants": constants}

    async def bind_domain(
        self, tenant_id: str, knowledge_base_id: str, scope: str, package_id: str = "",
        *, with_baseline: bool = True,
    ) -> dict:
        """给 KB 绑定审查领域包。

        - 领域 = scope，**一个审查库只属于一个领域**：已有别的领域时拒绝（改领域等于换库，
          旧领域的规则集/批次/分类会全部变成按 KB 查得到、按领域用不上的孤儿数据）
        - 同一个领域内换包版本（package_id 指定，或省略取最新）是唯一允许多次的"改绑"：
          scope 不变，规则集/批次/分类都还在；变的是事实目录与快照指纹 → 建议重新审查
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            packages = ReviewProfileRepository(session)
            if package_id:
                package = await packages.get_by_id_shared(package_id)
                if package is None or (package.tenant_id or "") != tenant_id:
                    raise ResourceNotFoundError(
                        message=f"领域包不存在: {package_id}", details={"package_id": package_id},
                    )
                if (package.scope or "") != scope:
                    raise InvalidParameterError(
                        message="领域包与领域不一致：包属于 scope "
                                f"{package.scope}，请求的是 {scope}",
                        details={"package_id": package_id, "scope": scope},
                    )
                if not package.enabled:
                    raise InvalidParameterError(
                        message="该方案版本已停用，不能绑定；请先启用它，或改选启用中的版本",
                        details={"package_id": package_id, "scope": scope},
                    )
            else:
                package = await packages.latest_for_scope(tenant_id, scope)
            if package is None:
                raise ResourceNotFoundError(
                    message=f"领域包不存在: {scope}", details={"scope": scope},
                )

            repo = DomainRepository(session)
            bound = await repo.list_by_kb(tenant_id, knowledge_base_id)
            others = [row for row in bound if (row.scope or "") != scope]
            if others:
                raise ResourceConflictError(
                    message="该知识库已绑定审查领域 "
                            f"{others[0].scope}，一个审查库只能属于一个领域；"
                            "换领域请新建知识库",
                    details={
                        "knowledge_base_id": knowledge_base_id,
                        "bound_scope": others[0].scope,
                        "requested_scope": scope,
                    },
                )
            row = await repo.get_by_scope(tenant_id, knowledge_base_id, scope)
            if row is None:
                row = await repo.create(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    package_id=package.id,
                    overrides_json={},
                    enabled=True,
                )
            # 切换期两边都写：读侧优先 profile_id，老快照仍引用 package_id
            row.package_id = package.id
            row.profile_id = package.id
            # 绑定即把方案常量**拷一份归 KB 所有**：之后本库改常量、方案发新版本互不影响
            overrides = dict(row.overrides_json or {})
            if not isinstance(overrides.get("constants"), dict):
                overrides["constants"] = copy.deepcopy(package.constants_json or {})
                row.overrides_json = overrides
            await session.commit()
        baseline = {"created": [], "skipped": []}
        if with_baseline:
            # 初始化：把方案基线规则**拷贝**成该库的草稿规制。拷贝之后归 KB 所有，
            # 库里改/删都不影响平台方案，也不会影响别的库。
            baseline = await self.materialize_profile_regulations(
                tenant_id, knowledge_base_id, package.id,
            )
        return {**row.to_dict(), "package": package.to_dict(), "baseline": baseline}

    async def list_domains(self, tenant_id: str, knowledge_base_id: str) -> list[dict]:
        async with self._session_cm() as session:
            rows = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            return [row.to_dict() for row in rows]

    async def import_regulation(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        name: str,
        scope: str,
        yaml_text: str,
        user_id: Optional[str] = None,
        folder: str = "",
    ) -> dict:
        """导入 rules.yaml 为草稿（不发布；发布要过门禁）。"""
        tenant_id = require_tenant(tenant_id)
        ruleset = load_regulation_yaml(yaml_text)
        payload = ruleset_to_dict(ruleset)
        # 手工导入的规则也要有基线技术标签：规则页展示/筛选口径必须一致。
        # 但**不写抽取自评** —— 它不是模型抽出来的，伪造 confidence 会污染质量报告。
        metadata = self._extraction_metadata(payload, extractor_version="")
        for entry in metadata.values():
            entry.pop("extraction_assessment", None)
            entry.pop("review_flags", None)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                name=name,
                scope=scope,
                folder=(folder or "").strip(),
                status="draft",
                published=False,
                ruleset=payload,
                ruleset_hash=ruleset.hash(),
                rule_metadata_json=metadata,
                rule_metadata_hash=rule_metadata_hash(metadata),
                applicability_json=copy.deepcopy(DEFAULT_APPLICABILITY),
                regulation_applicability_hash=applicability_hash(DEFAULT_APPLICABILITY),
                rule_source_manifest=[
                    {"kind": "manual_import", "name": name},
                    *[{"rule_id": rule.id, "source": rule.rule_source} for rule in ruleset.rules],
                ],
                # 质量分口径与抽取一致（100 − 10×非法规则数）。手工导入的 YAML 已经过
                # load_regulation_yaml 的结构校验（非法 = 0），按同一口径记 100，
                # 否则「质量均值」在纯手工导入的库里永远是空的。
                quality_score=100,
                quality_issues=[],
            )
            await session.commit()
            return row.to_dict()

    async def list_regulation_releases(
        self, tenant_id: str, regulation_id: str,
    ) -> list[dict]:
        """某份规制的全部发布版本（不可变，倒序）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = await RegulationReleaseRepository(session).list_by_regulation(
                tenant_id, regulation_id,
            )
            return [row.to_dict() for row in rows]

    async def set_regulation_folder(
        self, tenant_id: str, regulation_id: str, folder: str,
    ) -> dict:
        """改规制的分组（自由文本，'' = 未分组）。

        同名即同一组、不做层级、不做重命名级联 —— 分组只是列表聚合用的标签，
        规制本身按 id 引用，改标签不该影响任何执行口径。
        """
        tenant_id = require_tenant(tenant_id)
        label = (folder or "").strip()
        if len(label) > 64:
            raise InvalidParameterError(
                message="分组名过长（最多 64 字符）", details={"folder": label[:64]},
            )
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            row.folder = label
            await session.commit()
            return row.to_dict()

    async def list_regulations(self, tenant_id: str, knowledge_base_id: str) -> list[dict]:
        """列表带 rule_count：前端要显示「几条规则」，否则每行都得再点一次详情。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = await RegulationRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            items = []
            for row in rows:
                payload = row.to_dict()
                try:
                    payload["rule_count"] = len(load_ruleset(row.ruleset or {}).rules)
                except Exception:
                    # 规则集坏了也要能列出这一行（否则一条坏数据能让整页报错）
                    payload["rule_count"] = None
                items.append(payload)
            return items

    async def _parse_with_own_files(
        self,
        *,
        tenant_id: str,
        knowledge_base_id: str,
        storage_key: str,
        file_name: str,
        mime_type: str,
        content: bytes,
        timeout_seconds: int = 300,
    ) -> tuple[str, str, str, str]:
        """规制文件走规则引擎自己的文件表解析（jonex-anything），不再经过知识库。

        返回 (正文, document_id, storage_key, storage_backend)，与调用方原来的契约一致。

        为什么不再借 KB：KB 要求键由它自己的 generate-upload-url 生成、解析器也由它排队，
        这条路一断独立部署就跑不通；改成本表登记 + 自家解析之后，同一份文件在材料与规制
        两种用途下走的是同一条链路。去重按 content_hash：同内容重复导入复用已解析的那份。
        """
        import hashlib

        from .document_service import LogicDocumentService

        digest = hashlib.sha256(content or b"").hexdigest()
        backend = (os.getenv("OBJECT_STORAGE_BACKEND", "local") or "local").strip().lower()
        service = LogicDocumentService()
        existing = await service.find_by_content_hash(tenant_id, knowledge_base_id, digest)
        if existing and existing.get("status") == "parsed":
            parsed = await service.parsed_text(tenant_id, existing["id"])
            return parsed, existing["id"], storage_key or existing.get("storage_key") or "", backend

        row = await service.register(
            tenant_id, knowledge_base_id,
            file_name=file_name,
            file_size=len(content or b""),
            mime_type=mime_type,
            storage_backend=backend,
            storage_key=storage_key,
            content_hash=digest,
            folder_id=REGULATION_FOLDER_ID,
        )
        row = await service.ensure_parsed(tenant_id, row["id"], timeout_seconds=timeout_seconds)
        if row.get("status") != STATUS_PARSED:
            raise InvalidParameterError(
                message="规制文件解析失败",
                details={
                    "document_id": row.get("id"),
                    "error": row.get("parse_error") or "解析未完成",
                },
            )
        parsed = await service.parsed_text(tenant_id, row["id"])
        return parsed, row["id"], storage_key, backend

    def _preview_key(self, tenant_id: str, token: str) -> str:
        return f"logic/regulation-previews/{tenant_id}/{token}.json"

    async def _write_preview(self, tenant_id: str, token: str, payload: dict) -> None:
        storage = get_object_storage()
        key = self._preview_key(tenant_id, token)
        await storage.put_if_absent(
            key,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
        )

    async def _read_preview(self, tenant_id: str, token: str) -> dict:
        storage = get_object_storage()
        try:
            raw = await storage.get_bytes(self._preview_key(tenant_id, token))
        except Exception:
            raise InvalidParameterError(
                message="预览结果不存在或已失效（可能已保存或过期），请重新上传文件",
                details={"preview_token": token},
            )
        return json.loads(raw.decode("utf-8"))

    async def _overwrite_preview(self, tenant_id: str, token: str, payload: dict) -> None:
        """覆盖已存在的预览记录（状态推进）。put_if_absent 只建不改，所以先删再写。"""
        storage = get_object_storage()
        key = self._preview_key(tenant_id, token)
        try:
            await storage.delete(key)
        except Exception:
            pass
        await storage.put_if_absent(
            key,
            json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
        )

    async def start_regulation_preview(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        *,
        file_name: str,
        content: bytes,
        name: Optional[str] = None,
    ) -> dict:
        """上传文件并**立刻返回**，解析与抽取在后台跑；进度靠 preview 状态轮询。

        为什么异步：PDF/图片解析 1-3 分钟 + 逐块抽取，同步等必然撞前端超时。
        """
        tenant_id = require_tenant(tenant_id)
        if not content:
            raise InvalidParameterError(message="文件内容为空")
        digest = hashlib.sha256(content).hexdigest()
        async with self._session_cm() as session:
            duplicated = (await session.execute(
                text(
                    "SELECT id, name FROM logic_engine.logic_regulations "
                    "WHERE tenant_id = :tenant AND knowledge_base_id = :kb AND content_hash = :hash "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"tenant": tenant_id, "kb": knowledge_base_id, "hash": digest},
            )).first()
        if duplicated is not None:
            raise ResourceConflictError(
                message=f"这份文件已经生成过规制：{duplicated[1]}",
                details={"regulation_id": duplicated[0], "content_hash": digest},
            )

        suffix = Path(file_name or "").suffix.lower()
        mime = _guess_mime(suffix)
        storage = get_object_storage()
        storage_key = f"logic/regulations/{tenant_id}/{digest[:2]}/{digest}{suffix}"
        await storage.put_if_absent(storage_key, content, content_type=mime or "application/octet-stream")

        token = uuid.uuid4().hex
        payload = {
            "preview_token": token,
            "tenant_id": tenant_id,
            "knowledge_base_id": knowledge_base_id,
            "scope": scope,
            "name": name or file_name,
            "status": "parsing",
            "stage": "parsing",
            "attempts": 0,
            "error": "",
            "file_meta": {
                "file_name": file_name,
                "file_size": len(content),
                "mime_type": mime,
                "content_hash": digest,
                "storage_key": storage_key,
            },
            "parsed_text": "",
            "ruleset": {},
            "stats": {},
            "issues": [],
            "quality_score": None,
            "extractor_version": "reg-extract-v1",
        }
        await self._write_preview(tenant_id, token, payload)

        import asyncio

        asyncio.create_task(self._run_preview(tenant_id, token, content))
        return {"preview_token": token, "status": "parsing", "stage": "parsing", "attempts": 0}

    async def get_regulation_preview(self, tenant_id: str, preview_token: str) -> dict:
        try:
            payload = await self._read_preview(require_tenant(tenant_id), preview_token)
        except InvalidParameterError:
            # 刚点完上传就轮询时，预览 JSON 可能还没落盘（对象存储写后读偶发延迟）——
            # 之前这里直接抛"已失效"，用户看到一次假失败。落盘前一律报"还在准备"，
            # 由前端自己的轮询上限兜底（真过期的 token 会在那之后停）。
            return {
                "preview_token": preview_token,
                "status": "parsing",
                "stage": "preparing",
                "attempts": 0,
                "error": "",
                "rule_count": 0,
                "quality_score": None,
                "issues": [],
                "stats": {},
                "file_meta": {},
            }
        return {
            "preview_token": payload.get("preview_token"),
            "status": payload.get("status"),
            "stage": payload.get("stage"),
            "attempts": payload.get("attempts", 0),
            "error": payload.get("error") or "",
            "rule_count": len((payload.get("ruleset") or {}).get("rules") or []),
            "quality_score": payload.get("quality_score"),
            "issues": (payload.get("issues") or [])[:50],
            "stats": payload.get("stats") or {},
            "file_meta": payload.get("file_meta") or {},
        }

    async def retry_regulation_preview(self, tenant_id: str, preview_token: str) -> dict:
        """失败的预览可重试：保留已解析正文（若有），只重跑失败的那一段。"""
        tenant_id = require_tenant(tenant_id)
        payload = await self._read_preview(tenant_id, preview_token)
        if payload.get("status") not in ("failed",):
            return {"preview_token": preview_token, "status": payload.get("status")}
        storage = get_object_storage()
        storage_key = (payload.get("file_meta") or {}).get("storage_key") or ""
        content = b""
        if storage_key:
            try:
                content = await storage.get_bytes(storage_key)
            except Exception:
                content = b""
        payload.update({"status": "parsing", "stage": "parsing", "error": "",
                        "attempts": int(payload.get("attempts") or 0) + 1})
        await self._overwrite_preview(tenant_id, preview_token, payload)
        import asyncio

        asyncio.create_task(
            self._run_preview(
                tenant_id, preview_token, content,
                resume=bool(payload.get("parsed_text")),
            )
        )
        return {"preview_token": preview_token, "status": "parsing", "attempts": payload["attempts"]}

    async def _run_preview(self, tenant_id: str, token: str, content: bytes, *, resume: bool = False) -> None:
        """后台执行体：解析 → 抽取，逐步推进状态；失败写 failed 并保留已完成的部分。"""
        try:
            payload = await self._read_preview(tenant_id, token)
            file_meta = payload.get("file_meta") or {}
            parsed = (payload.get("parsed_text") or "") if resume else ""
            mime = file_meta.get("mime_type") or ""

            if not parsed:
                payload.update({"status": "parsing", "stage": "parsing", "error": ""})
                await self._overwrite_preview(tenant_id, token, payload)
                # 所有格式统一登记到自家文件表（文本类在服务里直接读字节，不再走 KB）
                parsed, _doc, _key, _backend = await self._parse_with_own_files(
                    tenant_id=tenant_id,
                    knowledge_base_id=payload["knowledge_base_id"],
                    storage_key=file_meta.get("storage_key") or "",
                    file_name=file_meta.get("file_name") or "",
                    mime_type=mime,
                    content=content or b"",
                )
                payload["parsed_text"] = parsed
                await self._overwrite_preview(tenant_id, token, payload)

            if not (parsed or "").strip():
                raise InvalidParameterError(
                    message="文件解析不出正文（可能是纯图片且未开启 VLM 描述）",
                    details={"file_name": file_meta.get("file_name")},
                )

            payload.update({"status": "extracting", "stage": "extracting"})
            await self._overwrite_preview(tenant_id, token, payload)

            from .extraction_service import RegulationExtractionService

            extraction = await RegulationExtractionService().extract_draft(
                tenant_id, payload["knowledge_base_id"], payload["scope"], parsed,
                name=payload.get("name"), persist=False,
            )
            ruleset_payload = extraction.get("ruleset") or {}
            stats = extraction.get("stats") or {}
            if not ruleset_payload:
                raise InvalidParameterError(
                    message="该文件没有抽取出任何规则",
                    details={"issues": (extraction.get("issues") or [])[:20]},
                )
            payload.update({
                "ruleset": ruleset_payload,
                "confidences": extraction.get("confidences") or {},
                "stats": stats,
                "issues": (extraction.get("issues") or [])[:50],
                "quality_score": max(0, 100 - 10 * int(stats.get("invalid") or 0)),
                "status": "succeeded",
                "stage": "done",
                "error": "",
            })
            await self._overwrite_preview(tenant_id, token, payload)
        except Exception as exc:
            try:
                payload = await self._read_preview(tenant_id, token)
                payload.update({"status": "failed", "error": str(exc)[:500]})
                await self._overwrite_preview(tenant_id, token, payload)
            except Exception:
                pass

    async def persist_preview(
        self,
        tenant_id: str,
        preview_token: str,
        name: Optional[str] = None,
        folder: str = "",
    ) -> dict:
        """用向导第一阶段的暂存结果落成 draft 规制（不重跑解析与抽取）。"""
        tenant_id = require_tenant(tenant_id)
        storage = get_object_storage()
        key = f"logic/regulation-previews/{tenant_id}/{preview_token}.json"
        try:
            raw = await storage.get_bytes(key)
        except Exception as exc:
            raise InvalidParameterError(
                message="预览结果已失效（可能已保存或超时），请重新上传文件",
                details={"preview_token": preview_token, "error": str(exc)[:120]},
            )
        payload = json.loads(raw.decode("utf-8"))
        if payload.get("tenant_id") != tenant_id:
            raise InvalidParameterError(message="预览结果不属于当前租户")
        file_meta = payload.get("file_meta") or {}
        ruleset_payload = payload.get("ruleset") or {}
        status = (payload.get("status") or "").lower()
        if status and status != "succeeded":
            raise ResourceConflictError(
                message=f"预览还没完成（当前 {status}），请等解析与抽取结束再确认保存",
                details={"preview_token": preview_token, "status": status, "stage": payload.get("stage")},
            )
        if not ruleset_payload:
            raise InvalidParameterError(message="预览结果缺少规则集，请重新上传文件")

        # 与 persist_extracted_draft 对齐：预览落库同样要写治理元数据。
        # 之前这里漏了 —— 结果每条规则都没有技术标签/抽取自评，元数据漂移列对**全部**规则
        # 报漂移（基线有、存的是空），发布门禁也因为没有元数据而少校验了一层。
        self._apply_default_minimum_confidence(ruleset_payload)
        metadata = self._extraction_metadata(
            ruleset_payload,
            extractor_version=payload.get("extractor_version") or "",
            confidence=(payload.get("stats") or {}).get("confidence"),
            confidences=payload.get("confidences") or {},
        )
        applicability = copy.deepcopy(DEFAULT_APPLICABILITY)

        async with self._session_cm() as session:
            row = await RegulationRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=payload["knowledge_base_id"],
                name=name or payload.get("name") or file_meta.get("file_name") or "未命名规制",
                scope=payload["scope"],
                folder=(folder or "").strip(),
                status="draft",
                published=False,
                ruleset=ruleset_payload,
                ruleset_hash=load_ruleset(ruleset_payload).hash(),
                rule_metadata_json=metadata,
                rule_metadata_hash=rule_metadata_hash(metadata),
                applicability_json=applicability,
                regulation_applicability_hash=applicability_hash(applicability),
                rule_source_manifest=payload.get("source_manifest") or [],
                file_name=file_meta.get("file_name") or "",
                file_size=int(file_meta.get("file_size") or 0),
                mime_type=file_meta.get("mime_type") or "",
                content_hash=file_meta.get("content_hash") or "",
                storage_backend="",
                storage_key=file_meta.get("storage_key") or "",
                has_content=True,
                parsed_text=payload.get("parsed_text") or "",
                extractor_version=payload.get("extractor_version") or "",
                quality_score=payload.get("quality_score"),
                quality_issues=payload.get("issues") or [],
            )
            await session.commit()
            result = row.to_dict()
        preview_rules = len((ruleset_payload or {}).get("rules") or [])
        persisted_rules = int(result.get("rule_count") or 0)
        if preview_rules != persisted_rules:
            logger.warning(
                "预览与落库的规则数不一致: preview=%s persisted=%s regulation=%s token=%s",
                preview_rules, persisted_rules, result.get("id"), preview_token,
            )
        else:
            logger.info(
                "预览落库规则数一致: rules=%s regulation=%s", persisted_rules, result.get("id"),
            )
        # 落库后删除暂存，避免重复保存出两条规制
        try:
            await storage.delete(key)
        except Exception:
            pass
        return {
            **result,
            "rule_count_preview": preview_rules,
            "rule_count_persisted": persisted_rules,
            "stats": payload.get("stats") or {},
        }

    async def create_from_file(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        *,
        file_name: str,
        content: bytes,
        name: Optional[str] = None,
        folder: str = "",
        extractor_version: str = "",
        persist: bool = True,
    ) -> dict:
        """上传一份规则说明文件 → 原文入库 → 抽成规则集 → 落成 draft 规制。

        `persist=False` 时只返回预览（抽取统计 + 规则数 + 质量分），不创建规制行 ——
        给「导入向导」的第二步用：先让人看清会抽出什么，再决定落库。

        文件优先：原文由 logic_engine 自己存（storage_key），不挂知识库文档 ——
        删掉 KB 里的某份文档不该让历史规制失去原文。
        """
        tenant_id = require_tenant(tenant_id)
        if not content:
            raise InvalidParameterError(message="文件内容为空")
        digest = hashlib.sha256(content).hexdigest()
        # 同一份文件在本库已经生成过规制时，直接告诉他/她已存在的那条 ——
        # 不要走一遍解析（几分钟）再在知识库判重上失败（实测报 5003）。
        async with self._session_cm() as session:
            duplicated = (await session.execute(
                text(
                    "SELECT id, name FROM logic_engine.logic_regulations "
                    "WHERE tenant_id = :tenant AND knowledge_base_id = :kb AND content_hash = :hash "
                    "ORDER BY created_at DESC LIMIT 1"
                ),
                {"tenant": tenant_id, "kb": knowledge_base_id, "hash": digest},
            )).first()
        if duplicated is not None:
            raise ResourceConflictError(
                message=f"这份文件已经生成过规制：{duplicated[1]}",
                details={"regulation_id": duplicated[0], "content_hash": digest},
            )
        suffix = Path(file_name or "").suffix.lower()
        mime = _guess_mime(suffix)

        storage = get_object_storage()
        key = f"logic/regulations/{tenant_id}/{digest[:2]}/{digest}{suffix}"
        await storage.put_if_absent(key, content, content_type=mime or "application/octet-stream")

        # 规制源文件统一登记到规则引擎自己的文件表（文本类直接读字节；PDF/图片交
        # jonex-anything 解析），不再经过知识库，独立部署时这条链同样成立。
        parsed_text, kb_document_id, key, kb_backend = await self._parse_with_own_files(
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            storage_key=key,
            file_name=file_name,
            mime_type=mime,
            content=content,
        )
        if not (parsed_text or "").strip():
            raise InvalidParameterError(
                message="文件解析不出正文（可能是纯图片且未开启 VLM 描述）",
                details={"file_name": file_name, "mime_type": mime},
            )

        from .extraction_service import RegulationExtractionService

        extraction = await RegulationExtractionService().extract_draft(
            tenant_id, knowledge_base_id, scope, parsed_text,
            name=name or file_name, persist=False,
        )
        draft_payload = extraction.get("ruleset")
        if not draft_payload:
            raise InvalidParameterError(
                message="该文件没有抽取出任何规则",
                details={"issues": extraction.get("issues") or []},
            )
        # extract_draft(persist=False) 返回的是**已 dict 化**的 ruleset，用 load_ruleset 还原
        draft = load_ruleset(draft_payload)
        stats = extraction.get("stats") or {}
        quality_issues = list(extraction.get("issues") or [])[:50]
        quality_score = max(0, 100 - 10 * int(stats.get("invalid") or 0))

        file_meta = {
            "file_name": file_name,
            "file_size": len(content),
            "mime_type": mime,
            "content_hash": digest,
            "storage_key": key,
            "has_content": True,
            "quality_score": quality_score,
            "rule_count": len(draft.rules),
        }
        if not persist:
            # 预览也要留痕：把「解析正文 + 抽取结果」暂存成对象，
            # 确认保存时直接用这份结果落库 —— 否则抽取（LLM）要白跑第二遍。
            preview_token = uuid.uuid4().hex
            preview_key = f"logic/regulation-previews/{tenant_id}/{preview_token}.json"
            await storage.put_if_absent(
                preview_key,
                json.dumps({
                    "tenant_id": tenant_id,
                    "knowledge_base_id": knowledge_base_id,
                    "scope": scope,
                    "name": name or file_name,
                    "file_meta": file_meta,
                    "stats": stats,
                    "issues": (extraction.get("issues") or [])[:50],
                    "ruleset": ruleset_to_dict(draft),
                    "parsed_text": parsed_text,
                    "extractor_version": extractor_version,
                    "source_manifest": [
                        {"kind": "file_upload", "file_name": file_name, "content_hash": digest},
                    ],
                }, ensure_ascii=False).encode("utf-8"),
                content_type="application/json",
            )
            return {
                "preview": True,
                "preview_token": preview_token,
                "stats": stats,
                "issues": (extraction.get("issues") or [])[:50],
                "rule_count": len(draft.rules),
                "quality_score": quality_score,
                **file_meta,
            }

        async with self._session_cm() as session:
            row = await RegulationRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                name=name or file_name,
                scope=scope,
                folder=(folder or "").strip(),
                status="draft",
                published=False,
                ruleset=ruleset_to_dict(draft),
                ruleset_hash=draft.hash(),
                rule_source_manifest=[
                    {"kind": "file_upload", "file_name": file_name, "content_hash": digest},
                ],
                file_name=file_name,
                file_size=len(content),
                mime_type=mime,
                content_hash=digest,
                storage_backend="",
                storage_key=key,
                has_content=True,
                parsed_text=parsed_text,
                extractor_version=extractor_version,
                quality_score=quality_score,
                quality_issues=quality_issues,
            )
            await session.commit()
            return {**row.to_dict(), "stats": stats}

    async def list_rules(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        action: Optional[str] = None,
        published_only: bool = False,
        scope: str = "",
    ) -> list[dict]:
        """把本库所有规制里的规则平铺出来（审规则的人需要一个清单视图，而不是逐个点进去）。

        `scope` 给定时会带出「来源规制 release」：release 归属在 binding 上
        （同一份规制在不同 scope 可以指向不同 release），跨 scope 平铺时这一列没有唯一答案。
        """
        tenant_id = require_tenant(tenant_id)
        release_map: dict[str, str] = {}
        async with self._session_cm() as session:
            rows = await RegulationRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            regulations = [(row, row.to_dict()) for row in rows]
            if scope:
                from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

                bindings = await RuleSourceBindingRepository(session).list_by_scope(
                    tenant_id, knowledge_base_id, scope, enabled_only=False,
                )
                release_map = {
                    str(binding.regulation_id): str(binding.regulation_release_id)
                    for binding in bindings
                }
        items: list[dict] = []
        for row, payload in regulations:
            if published_only and not payload.get("published"):
                continue
            try:
                ruleset = load_ruleset(row.ruleset or {})
            except Exception:
                continue
            # 平铺清单也要能看出"元数据与规则本体对不上"（R9 规则页的 metadata drift 列）
            drift_map = rule_metadata_drift(row.ruleset or {}, row.rule_metadata_json or {})
            for rule in ruleset.rules:
                if action and rule.action != action:
                    continue
                metadata = (row.rule_metadata_json or {}).get(rule.id) or {}
                items.append({
                    "regulation_id": payload["id"],
                    "regulation_name": payload["name"],
                    "regulation_status": payload["status"],
                    "published": payload.get("published", False),
                    # scope 给定才有：这个 scope 的 binding 指向的规制 release
                    "regulation_release_id": release_map.get(str(payload["id"]), ""),
                    "extraction_assessment": metadata.get("extraction_assessment") or {},
                    "rule_id": rule.id,
                    "title": rule.title,
                    # 平铺清单也要能按技术标签/抽取质量看（与规则抽屉同一套元数据）
                    "metadata": metadata,
                    "metadata_drift": drift_map.get(rule.id),
                    "action": rule.action,
                    "missing_fact": rule.missing_fact,
                    "predicate": rule.check.predicate,
                    "evidence": list(rule.evidence),
                    "samples": len(rule.samples),
                })
        items.sort(key=lambda item: (item["regulation_name"], item["rule_id"]))
        return items

    async def get_regulation_content(self, tenant_id: str, regulation_id: str) -> dict:
        """查看规制文件的内容：原文元信息 + 解析出的正文（截断返回，避免拖垮响应）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            text = row.parsed_text or ""
            return {
                "regulation_id": row.id,
                "name": row.name,
                "file_name": row.file_name or "",
                "file_size": int(row.file_size or 0),
                "mime_type": row.mime_type or "",
                "content_hash": row.content_hash or "",
                "storage_key": row.storage_key or "",
                "has_content": bool(row.has_content),
                "extractor_version": row.extractor_version or "",
                "char_count": len(text),
                "text": text[:20000],
                "truncated": len(text) > 20000,
            }

    async def start_re_extract(self, tenant_id: str, regulation_id: str) -> dict:
        """异步触发重抽取：立刻返回 running，后台任务跑完写回状态与规则集。

        为什么异步：一次重抽取要逐块调 LLM，实测 GB7718（359KB）需要 44 秒。
        同步调用会让前端 axios 先超时（显示"网络异常"），而后端其实已经成功。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以重新抽取，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            if (row.extract_status or "") == "running" and not _re_extract_stale(row.extract_started_at):
                return row.to_dict()
            if not (row.parsed_text or "").strip():
                raise InvalidParameterError(
                    message="该规制没有已保存的解析正文，无法重新抽取（请重新上传文件）",
                    details={"regulation_id": regulation_id},
                )
            row.extract_status = "running"
            row.extract_error = ""
            row.extract_started_at = datetime.now()
            row.extract_finished_at = None
            await session.commit()
            payload = row.to_dict()

        import asyncio

        asyncio.create_task(self._run_re_extract(tenant_id, regulation_id))
        return payload

    async def _run_re_extract(self, tenant_id: str, regulation_id: str) -> None:
        """后台执行体：跑完写回规则集或错误；异常只落库不外抛（没有调用方在等）。"""
        try:
            await self.re_extract_regulation(tenant_id, regulation_id)
            async with self._session_cm() as session:
                row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
                if row is not None:
                    row.extract_status = "succeeded"
                    row.extract_error = ""
                    row.extract_finished_at = datetime.now()
                    await session.commit()
        except Exception as exc:
            async with self._session_cm() as session:
                row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
                if row is not None:
                    row.extract_status = "failed"
                    row.extract_error = str(exc)[:500]
                    row.extract_finished_at = datetime.now()
                    await session.commit()

    async def re_extract_regulation(self, tenant_id: str, regulation_id: str) -> dict:
        """重新抽规则：拿已存的解析正文重跑抽取，覆盖草稿的规则集。

        只允许 draft —— 已送审/已发布的规制改内容要重新走一遍门禁与人审，
        不能靠"重新抽取"偷偷换掉判定口径。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以重新抽取，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            parsed_text = row.parsed_text or ""
            scope = row.scope
            kb_id = row.knowledge_base_id
            name = row.name
        if not parsed_text.strip():
            raise InvalidParameterError(
                message="该规制没有已保存的解析正文，无法重新抽取（请重新上传文件）",
                details={"regulation_id": regulation_id},
            )

        from .extraction_service import RegulationExtractionService

        extraction = await RegulationExtractionService().extract_draft(
            tenant_id, kb_id, scope, parsed_text, name=name, persist=False,
        )
        payload = extraction.get("ruleset")
        if not payload:
            raise InvalidParameterError(
                message="重新抽取没有产出规则",
                details={"issues": extraction.get("issues") or []},
            )
        self._apply_default_minimum_confidence(payload)
        draft = load_ruleset(payload)
        stats = extraction.get("stats") or {}
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            # 重抽取会换掉整套规则：元数据必须按"指纹未变才保留"重新对齐，
            # 否则旧规则的质量评分会被贴到新规则上。
            await self._sync_rule_metadata(
                row,
                ruleset_to_dict(draft),
                extractor_version=str(stats.get("prompt_version") or ""),
            )
            row.ruleset = ruleset_to_dict(draft)
            row.ruleset_hash = draft.hash()
            row.quality_score = max(0, 100 - 10 * int(stats.get("invalid") or 0))
            row.quality_issues = list(extraction.get("issues") or [])[:50]
            row.extractor_version = str(stats.get("prompt_version") or "")
            await session.commit()
            return {**row.to_dict(), "stats": stats}

    async def update_rule_settings(
        self,
        tenant_id: str,
        regulation_id: str,
        rule_id: str,
        *,
        action: Optional[str] = None,
        missing_fact: Optional[str] = None,
        enabled: Optional[bool] = None,
        minimum_confidence: Optional[float] = None,
    ) -> dict:
        """草稿规则的局部编辑：只允许改 action / missing_fact / enabled / minimum_confidence。

        为什么只放这几个字段：它们是"结论口径"（含运行时门槛），抽歪了要能就地修正；
        而 check / evidence 属于条款语义，改它们等于改规则含义，应该重新抽取。
        只允许草稿 —— 已发布规则集的判定口径不能被暗改。

        人工一改口径，这条规则的抽取自评就不再成立（模型说的已经不是你保存的了），
        所以 `extraction_assessment` 转成 `source=manual, confidence=null`，
        并摘掉 `low_extraction_confidence` 标记 —— 模型自评不能替人工口径背书。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以改规则口径，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            if action is not None and action not in ACTIONS:
                raise InvalidParameterError(
                    message=f"action 非法: {action}", details={"allowed": list(ACTIONS)},
                )
            if missing_fact is not None and missing_fact not in MISSING_POLICIES:
                raise InvalidParameterError(
                    message=f"missing_fact 非法: {missing_fact}",
                    details={"allowed": list(MISSING_POLICIES)},
                )
            # 深拷贝：就地改嵌套 dict 会让 SQLAlchemy 认为值没变而不发 UPDATE
            payload = copy.deepcopy(row.ruleset or {})
            rules = list(payload.get("rules") or [])
            target = next((item for item in rules if item.get("id") == rule_id), None)
            if target is None:
                raise ResourceNotFoundError(
                    message=f"规则不存在: {rule_id}", details={"rule_id": rule_id},
                )
            if action is not None:
                target["action"] = action
            if missing_fact is not None:
                target["missing_fact"] = missing_fact
            if enabled is not None:
                target["enabled"] = bool(enabled)
            confidence_changed = False
            if minimum_confidence is not None:
                if not (0 <= float(minimum_confidence) <= 1):
                    raise InvalidParameterError(
                        message="minimum_confidence 必须在 [0,1] 之间",
                        details={"minimum_confidence": minimum_confidence},
                    )
                target["minimum_confidence"] = float(minimum_confidence)
                confidence_changed = True
            payload["rules"] = rules
            updated = load_ruleset(payload)
            row.ruleset = payload
            row.ruleset_hash = updated.hash()
            if action is not None or missing_fact is not None or confidence_changed:
                metadata = copy.deepcopy(row.rule_metadata_json or {})
                entry = dict(metadata.get(rule_id) or {})
                entry["extraction_assessment"] = {
                    "source": "manual",
                    "confidence": None,
                    "extractor_version": None,
                }
                flags = [flag for flag in entry.get("review_flags") or [] if flag != "low_extraction_confidence"]
                if flags:
                    entry["review_flags"] = flags
                else:
                    entry.pop("review_flags", None)
                metadata[rule_id] = entry
                row.rule_metadata_json = metadata
                row.rule_metadata_hash = rule_metadata_hash(metadata)
            await session.commit()
            return row.to_dict()

    @staticmethod
    def _rescore_rule_quality(payload: dict) -> tuple[int, list[dict]]:
        """按抽取同一口径重算质量分：100 − 10 × 非法规则数。

        抽取链路按逐条探针统计 rule_invalid（extraction_service）；手工新增/删除
        规则后也按同一口径重算一遍，否则 quality_score 会停在旧值（甚至一直是空）。
        规则集整体已经过 load_ruleset，逐条探针只是让「规范」保持一致。
        """
        invalid = 0
        issues: list[dict] = []
        for item in (payload or {}).get("rules") or []:
            try:
                load_ruleset({"id": "probe", "rules": [item]})
            except Exception as exc:  # noqa: BLE001 - 与 extraction_service 的逐条校验同款
                invalid += 1
                issues.append({
                    "code": "rule_invalid",
                    "rule_id": (item or {}).get("id") if isinstance(item, dict) else "",
                    "message": getattr(exc, "message", str(exc)),
                })
        return max(0, 100 - 10 * invalid), issues[:50]

    async def delete_rule(
        self, tenant_id: str, regulation_id: str, rule_id: str,
    ) -> dict:
        """删除一条规则（草稿）：从规则集里摘掉，其余规则原样保留。

        与 update_rule_settings 同口径：只有草稿可以改规则集口径（已发布规则集
        的判定口径不能被暗改）。规则集至少保留一条 —— 要整份删空请删整条规制
        （delete_logic_regulation）。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以删除规则，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            ruleset = load_ruleset(row.ruleset or {})
            if not any(rule.id == rule_id for rule in ruleset.rules):
                raise ResourceNotFoundError(
                    message=f"规则不存在: {rule_id}", details={"rule_id": rule_id},
                )
            remaining = tuple(rule for rule in ruleset.rules if rule.id != rule_id)
            if not remaining:
                raise InvalidParameterError(
                    message="规则集至少需要保留一条规则，最后一条不能删除",
                    details={"rule_id": rule_id},
                )
            updated = RuleSet(
                id=ruleset.id, rules=remaining, version=ruleset.version, status=ruleset.status,
            )
            payload = ruleset_to_dict(updated)
            # 与整份替换同一口径：元数据随规则集重对齐（消失的规则丢弃），
            # 内容一改就回 draft，已发布版本（release）不会被就地改掉。
            await self._sync_rule_metadata(row, payload)
            row.ruleset = payload
            row.ruleset_hash = updated.hash()
            row.status = next_status_after_edit(row.status)
            row.published = False
            row.quality_score, row.quality_issues = self._rescore_rule_quality(payload)
            await session.commit()
            return row.to_dict()

    async def create_rule(
        self, tenant_id: str, regulation_id: str, *, rule: dict,
    ) -> dict:
        """给草稿规制新增一条规则（追加到规则集末尾）。

        只允许草稿（与 update_rule_settings / delete_rule 同口径）；规则 id 在
        同一份规制内不能重复。新规则结构合法性仍由 load_ruleset 校验。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以新增规则，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            payload = copy.deepcopy(row.ruleset or {})
            rules = list(payload.get("rules") or [])
            rule_id = str((rule or {}).get("id") or "").strip()
            if any(str(item.get("id") or "") == rule_id for item in rules):
                raise ResourceConflictError(
                    message=f"规则 id 已存在: {rule_id}", details={"rule_id": rule_id},
                )
            rules.append(rule)
            payload["rules"] = rules
            updated = load_ruleset(payload)
            await self._sync_rule_metadata(row, payload)
            row.ruleset = payload
            row.ruleset_hash = updated.hash()
            row.status = next_status_after_edit(row.status)
            row.published = False
            row.quality_score, row.quality_issues = self._rescore_rule_quality(payload)
            await session.commit()
            return row.to_dict()

    async def suggest_rule_samples(self, tenant_id: str, regulation_id: str) -> dict:
        """列出缺样例的规则：缺哪种期望 + 为什么合成不出来 + 预填建议值（供手工补）。

        建议值即使**没有通过求值验证**也会给出 —— 那是给人改的起点，不是"已验证样例"。
        每条都带 `verified` 标记，界面必须如实展示：未验证的建议值不能直接当样例用。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            ruleset = load_ruleset(row.ruleset or {})
            _domain, package = await self._package_for(
                session, tenant_id, row.knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)

        from ..sample_synthesis import (
            _candidate_values,
            _collect_fact_paths,
            _decide,
            fill_missing_samples,
        )

        _updated, stats = fill_missing_samples(ruleset, catalog)
        pending: list[dict] = []
        for rule in ruleset.rules:
            expected_kinds = {
                str(item.get("expected"))
                for item in rule.samples
                if isinstance(item, dict) and item.get("expected") is not None
            }
            # 口径必须与发布门禁一致：门禁只要求「至少一条样例」（samples_incomplete），
            # 这里原按旧的「pass 与 fail 都要」判定，导致已经有样例的规则仍被列进「待补」，
            # 而它永远补不上（例如恒真规则造不出 fail）—— 抽屉里就会出现点了保存还在的死循环。
            if expected_kinds:
                continue
            missing = ["sample"]

            paths: list[str] = []
            _collect_fact_paths(rule.check, paths)
            paths = [path for path in dict.fromkeys(paths) if catalog.get(path) is not None]
            suggestion = [
                {
                    "path": path,
                    "value": _candidate_values(catalog.get(path).value_type)[0],
                    "valueType": catalog.get(path).value_type,
                }
                for path in paths
            ]
            verified = _decide(
                rule, ruleset, [{"path": item["path"], "value": item["value"]} for item in suggestion],
            )
            reason = next(
                (item["reason"] for item in stats["skipped"] if item["rule_id"] == rule.id),
                "",
            ) or ("样例依赖否定/例外语义，或缺失策略决定了取走事实也到不了期望结论")
            pending.append({
                "rule_id": rule.id,
                "check_facts": paths,
                "title": rule.title,
                "action": rule.action,
                "predicate": rule.check.predicate,
                "missing": missing,
                "reason": reason,
                # 响应其余键都是 snake_case，这里两个曾写成 camelCase，前端按 snake 取不到 →
                # 「期望结论」永远默认成 fail（与「缺失: pass」自相矛盾）。统一回 snake_case。
                "suggestion_facts": suggestion,
                "suggestion_verdict": verified,
                "verified": False,
            })
        return {"regulation_id": regulation_id, "pending": pending, "auto_fillable": len(stats["filled"])}

    async def clean_rule_evidence(
        self, tenant_id: str, regulation_id: str, rule_id: Optional[str] = None,
    ) -> dict:
        """删除「未被 check 引用」的 evidence（只减不增）。

        evidence 是审查依据，必须与 check 实际用到的事实一致；
        抽出来的规则常多写一条，门禁就会拦 evidence_unreferenced。
        这里只允许**删**未被引用的条目，不允许新增 —— 不扩权、不留漏洞。
        仅草稿可改。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以清理证据，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            payload = copy.deepcopy(row.ruleset or {})
            rules = list(payload.get("rules") or [])

            from ..sample_synthesis import _collect_fact_paths
            from ..ruleset_ir import load_ruleset as _load

            removed: list[dict] = []
            for item in rules:
                if rule_id and item.get("id") != rule_id:
                    continue
                try:
                    parsed = _load({"id": "probe", "version": 1, "status": "draft", "rules": [item]}).rules[0]
                except Exception:
                    continue
                referenced: list[str] = []
                _collect_fact_paths(parsed.check, referenced)
                allowed = set(referenced)
                kept, dropped = [], []
                for path in item.get("evidence") or []:
                    if path in allowed:
                        kept.append(path)
                    else:
                        dropped.append(path)
                if dropped:
                    item["evidence"] = kept
                    removed.extend({"rule_id": item.get("id"), "path": path} for path in dropped)
            if not removed:
                return {"removed": [], "regulation": row.to_dict()}
            payload["rules"] = rules
            # evidence 变化会改执行指纹 → 相关规则的抽取自评必须重置。
            # 必须在 payload["rules"] 更新**之后**同步，否则 reconcile 看到的是旧规则集。
            await self._sync_rule_metadata(row, payload)
            updated = load_ruleset(payload)
            row.ruleset = payload
            row.ruleset_hash = updated.hash()
            await session.commit()
            return {"removed": removed, "regulation": row.to_dict()}

    async def fill_rule_samples(self, tenant_id: str, regulation_id: str) -> dict:
        """一键补样例：为缺样例的自动规则合成并**求值验证** pass / 非通过样例。

        只写草稿——已发布的规则集不能悄悄改样例（那是发布门禁的凭据）。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以补样例，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            ruleset = load_ruleset(row.ruleset or {})
            _domain, package = await self._package_for(
                session, tenant_id, row.knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)
            updated, stats = fill_missing_samples(ruleset, catalog)
            if stats["filled"]:
                row.ruleset = ruleset_to_dict(updated)
                row.ruleset_hash = updated.hash()
                await session.commit()
            return {"regulation": row.to_dict(), **stats}

    async def delete_regulation(self, tenant_id: str, regulation_id: str) -> dict:
        """删除规制。**只有 draft 可删**：已送审/已发布的规制是审查结论的依据，删不得。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以删除，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            storage_key = row.storage_key or ""
            # 删规制必须同时收掉来源 binding：release 是 append-only（删不掉），
            # binding 留着就会让"已删除的规制"继续被解析当成 enabled 来源。
            from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

            await RuleSourceBindingRepository(session).delete_by_regulation(tenant_id, regulation_id)
            await session.delete(row)
            await session.commit()

        # 原文是内容寻址的（同租户同内容共用一份对象）：只有没别的规制引用时才删，
        # 否则删一条草稿会把另一条正在用的规制原文一起删掉。
        # 更关键：二进制规制走知识库解析，storage_key 指向的是**知识库文档的对象**
        # （Jonex/kb/...），那张对象归知识库所有，删规制绝不能连带删掉它（实测踩过）。
        object_deleted = False
        owns_object = owns_stored_object(storage_key)
        if storage_key and owns_object:
            async with self._session_cm() as session:
                still_used = (await session.execute(
                    text(
                        "SELECT count(*) FROM logic_engine.logic_regulations "
                        "WHERE tenant_id = :tenant AND storage_key = :key"
                    ),
                    {"tenant": tenant_id, "key": storage_key},
                )).scalar() or 0
            if not still_used:
                try:
                    await get_object_storage().delete(storage_key)
                    object_deleted = True
                except Exception:
                    object_deleted = False
        return {"deleted": True, "regulation_id": regulation_id, "object_deleted": object_deleted}

    async def _package_for(self, session, tenant_id: str, knowledge_base_id: str, scope: str):
        domain = await DomainRepository(session).get_by_scope(tenant_id, knowledge_base_id, scope)
        package_repo = ReviewProfileRepository(session)
        package: Optional[LogicReviewProfile] = None
        # 读优先 profile_id：切换期老的绑定行只有 package_id
        profile_id = (domain.profile_id or domain.package_id) if domain is not None else None
        if profile_id:
            package = await package_repo.get_by_id_shared(profile_id)
        if package is None:
            package = await package_repo.latest_for_scope(tenant_id, scope)
        if package is None:
            raise ResourceNotFoundError(
                message=f"知识库未绑定领域包: scope={scope}",
                details={"scope": scope, "knowledge_base_id": knowledge_base_id},
            )
        return domain, package

    async def catalog_for(self, tenant_id: str, knowledge_base_id: str, scope: str):
        """取该 KB 该 scope 的 fact catalog 与常量（供抽取与门禁共用）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            _domain, package = await self._package_for(
                session, tenant_id, knowledge_base_id, scope,
            )
            constants = package.constants_json or {}
        catalog = await self._ontology_catalog(tenant_id, knowledge_base_id)
        return catalog, constants

    # ── R2：抽取产物的治理元数据 ───────────────────────────────────────

    @staticmethod
    def _apply_default_minimum_confidence(payload: dict) -> int:
        """给没显式声明阈值的新规则写入部署默认值，返回被写入的条数。

        历史规则不受影响：只在"字段缺失"时补，不覆盖已存值（改口径要人审）。
        """
        default = _default_minimum_confidence()
        patched = 0
        for rule in (payload or {}).get("rules") or []:
            if rule.get("minimum_confidence") is None:
                rule["minimum_confidence"] = default
                patched += 1
        return patched

    @staticmethod
    def _extraction_metadata(
        payload: dict,
        *,
        extractor_version: str,
        confidence: float | None = None,
        confidences: dict[str, float] | None = None,
    ) -> dict:
        """抽取产物 → 元数据：基线技术标签 + 抽取自评 + 审阅标记。

        抽取自评只驱动审阅提示，不参与求值；`confidence` 为 None 表示"模型没自评"，
        不能伪造成某个数值。
        """
        threshold = _extraction_review_threshold()
        metadata: dict[str, dict] = {}
        for rule in (payload or {}).get("rules") or []:
            rule_id = str(rule.get("id") or "")
            if not rule_id:
                continue
            entry: dict[str, Any] = {"rule_kinds": baseline_rule_kinds(rule.get("check") or {})}
            # 逐条自评优先；模型没给这一条就留 null（不拿整批自评去冒充单条）
            rule_confidence = (confidences or {}).get(rule_id, confidence)
            assessment = {
                "source": "llm",
                "confidence": rule_confidence,
                "extractor_version": extractor_version or "",
            }
            entry["extraction_assessment"] = assessment
            flags: list[str] = []
            if rule_confidence is not None and rule_confidence < threshold:
                flags.append("low_extraction_confidence")
            if not (rule.get("evidence") or []):
                flags.append("evidence_contract_incomplete")
            if not entry["rule_kinds"]:
                # 谓词表里没有的类型（例如抽取器自造谓词）：技术标签无从推导，必须人看
                flags.append("rule_kind_requires_review")
            if flags:
                entry["review_flags"] = sorted(flags)
            metadata[rule_id] = entry
        return metadata

    async def _sync_rule_metadata(
        self,
        row,
        new_payload: dict,
        *,
        extractor_version: str = "",
        confidence: float | None = None,
    ) -> list[dict]:
        """规则集变化后同步元数据（含 reconcile），并把两个 hash 写回草稿行。

        - 指纹未变的规则保留原元数据（含人工备注与抽取自评）；
        - 指纹变了 → 重置自评与自动标签并打 reconciliation 标记；
        - 新规则 → 基线标签 + 本次抽取自评。
        """
        old_payload = copy.deepcopy(row.ruleset or {})
        old_metadata = copy.deepcopy(row.rule_metadata_json or {})
        reconciled, changes = reconcile_rule_metadata(old_payload, new_payload, old_metadata)
        for rule in (new_payload or {}).get("rules") or []:
            rule_id = str(rule.get("id") or "")
            if not rule_id:
                continue
            entry = reconciled.setdefault(rule_id, {})
            if "rule_kinds" not in entry:
                entry["rule_kinds"] = baseline_rule_kinds(rule.get("check") or {})
            if "extraction_assessment" not in entry:
                # 新增/重置的规则：补本次抽取的自评（指纹未变的规则不动）
                rebuilt = self._extraction_metadata(
                    {"rules": [rule]}, extractor_version=extractor_version, confidence=confidence,
                ).get(rule_id) or {}
                entry.setdefault("extraction_assessment", rebuilt.get("extraction_assessment"))
                if rebuilt.get("review_flags"):
                    entry["review_flags"] = sorted(set(entry.get("review_flags") or []) | set(rebuilt["review_flags"]))
        if changes:
            # 审计：规则集变化导致的元数据重对齐必须留痕（谁被重置、谁被丢弃、谁新增），
            # 否则"这条规则的质量评分为什么清零"事后无从解释。同类只留最近 10 条。
            row.quality_issues = append_audit(
                row.quality_issues or [],
                reconciliation_record(changes, at=datetime.now().isoformat(timespec="seconds")),
            )
        row.rule_metadata_json = reconciled
        row.rule_metadata_hash = rule_metadata_hash(reconciled)
        if not (row.applicability_json or {}).get("mode"):
            row.applicability_json = copy.deepcopy(DEFAULT_APPLICABILITY)
        row.regulation_applicability_hash = applicability_hash(row.applicability_json)
        return changes

    async def persist_extracted_draft(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        ruleset,
        *,
        name: Optional[str] = None,
        source: Optional[dict] = None,
    ) -> dict:
        """把抽取出的草稿落成规制行（status=draft，未发布）。

        `source` 记「从哪来」：{document_id, document_name, prompt_version}。
        """
        tenant_id = require_tenant(tenant_id)
        extractor_version = str((source or {}).get("prompt_version") or "")
        confidence = (source or {}).get("confidence")
        confidences = (source or {}).get("confidences") or {}
        payload = ruleset_to_dict(ruleset)
        # 模型没给阈值时写入部署默认值（默认 0 等于"阈值关闭"，新规则不该继承这个状态）
        self._apply_default_minimum_confidence(payload)
        draft = load_ruleset(payload)
        metadata = self._extraction_metadata(
            payload, extractor_version=extractor_version, confidence=confidence,
            confidences=confidences,
        )
        async with self._session_cm() as session:
            row = await RegulationRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                name=name or draft.id,
                scope=scope,
                status="draft",
                published=False,
                ruleset=ruleset_to_dict(draft),
                ruleset_hash=draft.hash(),
                rule_metadata_json=metadata,
                rule_metadata_hash=rule_metadata_hash(metadata),
                applicability_json=copy.deepcopy(DEFAULT_APPLICABILITY),
                regulation_applicability_hash=applicability_hash(DEFAULT_APPLICABILITY),
                rule_source_manifest=[
                    {"kind": "extraction", **(source or {})},
                    *[{"rule_id": rule.id, "source": rule.rule_source} for rule in draft.rules],
                ],
            )
            await session.commit()
            return row.to_dict()

    async def update_rule_metadata(
        self,
        tenant_id: str,
        regulation_id: str,
        rule_id: str,
        *,
        rule_kinds: Optional[list[str]] = None,
        rule_kind_overrides: Optional[list[dict]] = None,
        note: Optional[str] = None,
        operator: str = "",
    ) -> dict:
        """人工调整技术标签（只改元数据，不动规则内容、不产生新 release）。

        - 只允许草稿：已发布规则的元数据已随 release 冻结，改它要重新发布；
        - 抽取自评不允许通过这里伪造（模型自評只由抽取器写入）。
        """
        from datetime import datetime as _dt

        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以调整规则元数据，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            ruleset = load_ruleset(row.ruleset or {})
            rule = next((item for item in ruleset.rules if item.id == rule_id), None)
            if rule is None:
                raise ResourceNotFoundError(
                    message=f"规则不存在: {rule_id}", details={"rule_id": rule_id},
                )
            metadata = copy.deepcopy(row.rule_metadata_json or {})
            entry = dict(metadata.get(rule_id) or {})
            baseline = baseline_rule_kinds(rule.check)
            if rule_kinds is not None:
                entry["rule_kinds"] = sorted({str(kind) for kind in rule_kinds if str(kind)})
            if rule_kind_overrides is not None:
                overrides = []
                for override in rule_kind_overrides:
                    if not isinstance(override, dict):
                        continue
                    overrides.append({
                        "kind": str(override.get("kind") or ""),
                        "reason": str(override.get("reason") or ""),
                        "by": operator or str(override.get("by") or ""),
                        "at": str(override.get("at") or _dt.now().isoformat(timespec="seconds")),
                    })
                entry["rule_kind_overrides"] = overrides
            if note is not None:
                entry["note"] = str(note)[:500]
            entry.setdefault("rule_kinds", baseline)
            issues = validate_rule_metadata(
                {rule_id: entry}, row.ruleset or {}, review_threshold=_extraction_review_threshold(),
            )
            if issues:
                return {"updated": False, "issues": issues}
            metadata[rule_id] = entry
            row.rule_metadata_json = metadata
            row.rule_metadata_hash = rule_metadata_hash(metadata)
            await session.commit()
            return {
                "updated": True,
                "rule_id": rule_id,
                "metadata": entry,
                "rule_metadata_hash": row.rule_metadata_hash,
            }

    async def get_rule_extraction_assessment(
        self, tenant_id: str, regulation_id: str, rule_id: Optional[str] = None,
    ) -> dict:
        """读抽取质量与审阅标记（只读；质量不是运行真值）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            metadata = normalize_rule_metadata(row.rule_metadata_json or {})
            metadata_hash = row.rule_metadata_hash or rule_metadata_hash(metadata)
        items = {
            key: {
                "extraction_assessment": value.get("extraction_assessment") or {},
                "review_flags": value.get("review_flags") or [],
                "rule_kinds": value.get("rule_kinds") or [],
            }
            for key, value in metadata.items()
            if rule_id is None or key == rule_id
        }
        return {
            "regulation_id": regulation_id,
            "review_threshold": _extraction_review_threshold(),
            "rule_metadata_hash": metadata_hash,
            "rules": items,
        }

    async def update_regulation_applicability(
        self,
        tenant_id: str,
        regulation_id: str,
        applicability: dict,
        *,
        operator: str = "",
    ) -> dict:
        """改规制的默认文档适用范围（仅草稿）。

        适用范围是治理输入，改了它不该改规则内容，所以只动 `applicability_json`，
        不碰 ruleset / ruleset_hash；已发布规制要改必须回退草稿重新发布。
        """
        from ..regulation_metadata import applicability_issues

        tenant_id = require_tenant(tenant_id)
        payload = applicability or {}
        issues = applicability_issues(payload)
        if issues:
            raise InvalidParameterError(message="适用范围非法", details={"issues": issues})
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以改适用范围，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            row.applicability_json = {
                "mode": str(payload.get("mode") or "general"),
                "document_category_codes": sorted(
                    {str(code) for code in payload.get("document_category_codes") or [] if str(code)}
                ),
            }
            row.regulation_applicability_hash = applicability_hash(row.applicability_json)
            await session.commit()
            return {
                "regulation": row.to_dict(),
                "applicability": row.applicability_json,
                "operator": operator,
            }

    async def set_rule_applicability(
        self,
        tenant_id: str,
        regulation_id: str,
        rule_id: str,
        applicability: dict,
        *,
        operator: str = "",
    ) -> dict:
        """改单条规则的适用范围（仅草稿）。`inherit_regulation=True` 表示跟随规制级。"""
        tenant_id = require_tenant(tenant_id)
        data = applicability or {}
        inherit = bool(data.get("inherit_regulation", True))
        codes = sorted({str(code) for code in data.get("document_category_codes") or [] if str(code)})
        if not inherit and not codes:
            raise InvalidParameterError(
                message="规则级适用范围要么继承规制级，要么给出至少一个文档分类",
                details={"rule_id": rule_id},
            )
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            if (row.status or "") != "draft":
                raise ResourceConflictError(
                    message=f"只有草稿可以改规则适用范围，当前状态 {row.status}",
                    details={"regulation_id": regulation_id, "status": row.status},
                )
            ruleset = load_ruleset(row.ruleset or {})
            if not any(rule.id == rule_id for rule in ruleset.rules):
                raise ResourceNotFoundError(
                    message=f"规则不存在: {rule_id}", details={"rule_id": rule_id},
                )
            metadata = copy.deepcopy(row.rule_metadata_json or {})
            entry = dict(metadata.get(rule_id) or {})
            entry["applicability"] = {
                "inherit_regulation": inherit,
                "document_category_codes": codes,
            }
            metadata[rule_id] = entry
            row.rule_metadata_json = metadata
            row.rule_metadata_hash = rule_metadata_hash(metadata)
            await session.commit()
            return {
                "rule_id": rule_id,
                "applicability": entry["applicability"],
                "rule_metadata_hash": row.rule_metadata_hash,
            }

    async def resolve_kb_ruleset(
        self, tenant_id: str, knowledge_base_id: str, *, scope: str, operator: str = "",
    ) -> dict:
        """按 scope 解析规则集（裁决工作台用）：冲突一并返回，不抛异常，供人工裁决。

        只走 binding 解析这一条路：跨 scope 合并的旧口径已删除（那种口径下同一 rule_id
        在不同 scope 会有两套候选，裁决记录没有意义）。
        """
        tenant_id = require_tenant(tenant_id)
        scope = str(scope or "").strip()
        if not scope:
            raise InvalidParameterError(
                message="规则集预览必须指定 scope（不再按跨 scope 合并的旧口径解析）",
                details={"knowledge_base_id": knowledge_base_id},
            )
        from .resolution_service import compute_ruleset_resolution

        def _payload_of(result: dict) -> dict:
            """裁决工作台要的四样：冲突、未裁决、来源分布、规则数。"""
            by_source: dict[str, int] = {}
            for source in result.get("sources") or result.get("source_manifest") or []:
                regulation_id = str(source.get("regulation_id") or "")
                by_source[regulation_id] = by_source.get(regulation_id, 0) + 1
            return {
                "knowledge_base_id": knowledge_base_id,
                "regulation_count": int(result.get("regulation_count") or 0),
                "rule_count": int(result.get("rule_count") or 0),
                "conflicts": result.get("conflicts") or [],
                "unresolved": result.get("unresolved") or [],
                "source_summary": [
                    {"regulation_id": regulation_id, "rule_count": count}
                    for regulation_id, count in by_source.items()
                ],
            }

        scoped = await compute_ruleset_resolution(
            tenant_id, knowledge_base_id, scope,
            session_cm=self._session_cm, operator=operator,
        )
        return {
            **_payload_of(scoped),
            "scoped": {
                "status": scoped.get("status"),
                "scope": scoped.get("scope"),
                "ruleset_hash": scoped.get("ruleset_hash"),
                "source_manifest_hash": scoped.get("source_manifest_hash"),
                "resolution_hash": scoped.get("resolution_hash"),
                "rule_count": scoped.get("rule_count"),
                "regulation_count": scoped.get("regulation_count"),
                "reason": scoped.get("reason"),
                "rejected": (scoped.get("resolution_manifest") or {}).get("rejected") or [],
            },
        }

    async def set_rule_selection(
        self, tenant_id: str, knowledge_base_id: str, rule_id: str, regulation_id: str,
        user_id: Optional[str] = None, *, scope: str,
    ) -> dict:
        """人工裁决：指定某条规则以哪份规制为准，并绑定当时的候选集与所选指纹。

        Phase 4 / D4：只记 regulation_id 不够 —— 来源内容变了裁决仍生效会错判，
        所以这里同时写入 candidate_set_hash 与 selected_fingerprint，
        解析时两者对不上就判定"裁决失效"，重新要求人工选择。
        """
        tenant_id = require_tenant(tenant_id)
        from ..ruleset_resolution import (
            candidates_hash,
            execution_fingerprint,
            fingerprint_hash,
        )

        resolved = await self.resolve_kb_ruleset(tenant_id, knowledge_base_id, scope=scope)
        conflict = next(
            (item for item in resolved.get("conflicts") or [] if item.get("rule_id") == rule_id),
            None,
        )
        if conflict is None:
            raise InvalidParameterError(
                message=f"规则 {rule_id} 当前没有冲突，无需裁决",
                details={"knowledge_base_id": knowledge_base_id, "rule_id": rule_id},
            )
        candidate = next(
            (item for item in conflict["candidates"] if item["regulation_id"] == regulation_id),
            None,
        )
        if candidate is None:
            raise InvalidParameterError(
                message=f"所选规制的候选里没有规则 {rule_id}",
                details={"regulation_id": regulation_id},
            )

        async with self._session_cm() as session:
            row = await RuleSelectionRepository(session).get_one(
                tenant_id, knowledge_base_id, rule_id, scope=scope,
            )
            if row is None:
                row = LogicRuleSelection(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    scope=scope,
                    rule_id=rule_id,
                    regulation_id=regulation_id,
                )
                session.add(row)
            row.regulation_id = regulation_id
            row.candidate_set_hash = conflict.get("candidates_hash") or ""
            row.selected_fingerprint = fingerprint_hash(candidate.get("fingerprint_full") or "")
            row.decided_by = str(user_id or "")
            row.decided_at = datetime.now()
            await session.commit()
            return row.to_dict()

    async def check_regulation_publishable(self, tenant_id: str, regulation_id: str) -> dict:
        """只跑发布门禁并返回问题清单，**不改状态**（publish 没有 dry-run，容易误发）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            ruleset = load_ruleset(row.ruleset or {})
            _domain, package = await self._package_for(
                session, tenant_id, row.knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)
            issues = validate_ruleset(ruleset, catalog, constants=package.constants_json or {})
            return {
                "regulation_id": regulation_id,
                "publishable": not issues,
                "status": row.status or "",
                "rule_count": len(ruleset.rules),
                "issues": issues,
            }

    async def publish_regulation(
        self, tenant_id: str, regulation_id: str, user_id: Optional[str] = None,
    ) -> dict:
        """门禁通过才发布；有问题时原样返回问题，不写发布状态。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            assert_transition(row.status or STATUS_DRAFT, STATUS_PUBLISHED, regulation_id=regulation_id)
            ruleset = load_ruleset(row.ruleset or {})
            _domain, package = await self._package_for(
                session, tenant_id, row.knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)
            issues = validate_ruleset(ruleset, catalog, constants=package.constants_json or {})
            issues = list(issues) + validate_rule_metadata(
                normalize_rule_metadata(row.rule_metadata_json or {}),
                row.ruleset or {},
                review_threshold=_extraction_review_threshold(),
            ) + applicability_issues(row.applicability_json or DEFAULT_APPLICABILITY)
            await self._refresh_gate_flags(row, issues)
            if issues:
                # 拒绝发布也要把"为什么过不了"写进规则标记并提交，否则规则页看不到原因
                await session.commit()
                return {"published": False, "regulation": row.to_dict(), "issues": issues}

            # Phase 3（D2）：发布产物是一条**不可变 release**，草稿行上只留"当前已发布"标记。
            # 审查/断言/预览都引用 release 的 payload，所以草稿后续被编辑不会影响已发布语义。
            previous = await RegulationReleaseRepository(session).latest_for_regulation(
                tenant_id, regulation_id,
            )
            current_hash = ruleset.hash()
            # 内容与上一版一字不差 → 复用那一版，不生成新 release。
            # 新 release = 新行 id，而决议/快照会引用版本；同内容重复发布只会白白多一版，
            # 历史上真发生过（同一规制 10 秒内发了两版同内容，把三条人工裁决全作废）。
            # 复用旧 release 的条件必须是"内容 + 治理元数据 + 适用范围"三者全同：
            # 只比 ruleset_hash 时，回退草稿改完技术标签/适用范围再发布会复用到旧 release，
            # 新元数据不进任何不可变版本（执行口径与界面看到的标签静默不一致）。
            if previous is not None and can_reuse_release(
                previous,
                ruleset_hash=current_hash,
                rule_metadata_hash_value=rule_metadata_hash(row.rule_metadata_json or {}),
                applicability_hash_value=applicability_hash(
                    row.applicability_json or DEFAULT_APPLICABILITY
                ),
                applicability_value=row.applicability_json or DEFAULT_APPLICABILITY,
            ):
                # 复用旧 release（回退草稿后重新发布同内容走这条）也要切 binding：
                # 不切的话，binding 可能还停在别的版本上，执行口径与"已发布"不一致。
                await self._point_binding_to_release(
                    session,
                    tenant_id=tenant_id,
                    knowledge_base_id=row.knowledge_base_id,
                    scope=row.scope or "",
                    regulation_id=regulation_id,
                    release_id=previous.id,
                    activated_by=str(user_id or ""),
                )
                row.published = True
                row.status = STATUS_PUBLISHED
                row.ruleset_hash = current_hash
                await session.commit()
                return {
                    "published": True,
                    "regulation": row.to_dict(),
                    "release": previous.to_dict(),
                    "reused_release": True,
                    "issues": [],
                }
            _frozen_applicability = normalize_applicability(
                row.applicability_json or DEFAULT_APPLICABILITY
            )
            release = await RegulationReleaseRepository(session).create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=row.knowledge_base_id,
                scope=row.scope or "",
                regulation_id=regulation_id,
                release_version=int(previous.release_version or 0) + 1 if previous else 1,
                ruleset_payload=copy.deepcopy(row.ruleset or {}),
                ruleset_hash=current_hash,
                source_manifest=copy.deepcopy(row.rule_source_manifest or []),
                # 治理元数据随 release 冻结：release 不可变，元数据也不再被草稿编辑影响
                rule_metadata_json=copy.deepcopy(row.rule_metadata_json or {}),
                applicability_json=_frozen_applicability,
                rule_metadata_hash=(
                    row.rule_metadata_hash
                    or rule_metadata_hash(row.rule_metadata_json or {})
                ),
                # hash 必须由"这次真正冻进 release 的那份 applicability"算出来，
                # **不能**信任草稿行上的列：草稿被任何一条只改 json、没重算 hash 的
                # 写入碰过之后，release 就会出现"json 与 hash 各说一套"（实测踩过：
                # release json=categories+[nutrition_label] 而 hash 是 general 的，
                # 于是适用范围快照与复用判断一起跑偏）。
                regulation_applicability_hash=applicability_hash(_frozen_applicability),
                released_by=str(user_id or ""),
                released_at=datetime.now(),
            )
            if previous is not None:
                previous.superseded_by = release.id
            # 发布必须同时把该 scope 的 binding 指向新 release：只写 release 不改 binding，
            # 执行仍会用旧 release，而且不会报错（规则静默不生效）。
            await self._point_binding_to_release(
                session,
                tenant_id=tenant_id,
                knowledge_base_id=row.knowledge_base_id,
                scope=row.scope or "",
                regulation_id=regulation_id,
                release_id=release.id,
                activated_by=str(user_id or ""),
            )
            row.published = True
            row.status = STATUS_PUBLISHED
            row.ruleset_hash = current_hash
            await session.commit()
            return {
                "published": True,
                "regulation": row.to_dict(),
                "release": release.to_dict(),
                "issues": [],
            }

    async def set_override_status(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        regulation_id: str,
        rule_id: str,
        target: str,
        *,
        operator: Optional[str] = None,
        reason: str = "",
    ) -> dict:
        """覆盖审批状态机：draft/pending_approval → approved | rejected。

        Phase 4 / D6：放宽类覆盖必须走审批；这里只做状态流转与审计字段，
        角色权限由调用方（平台 RBAC）保证。
        """
        tenant_id = require_tenant(tenant_id)
        if target not in ("pending_approval", "approved", "rejected", "superseded"):
            raise InvalidParameterError(message=f"未知的覆盖状态: {target}")
        async with self._session_cm() as session:
            repo = RegulationOverrideRepository(session)
            row = await repo.get_by_rule(tenant_id, regulation_id, rule_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"覆盖不存在: {rule_id}", details={"rule_id": rule_id},
                )
            row.status = target
            if target == "pending_approval":
                row.submitted_by = str(operator or "")
            if target in ("approved", "rejected"):
                row.approved_by = str(operator or "")
                row.approved_at = datetime.now()
                row.reason = reason or ""
            await session.commit()
            return row.to_dict()

    async def upsert_override(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        regulation_id: str,
        rule_id: str,
        action: str,
        patch_json: Optional[dict] = None,
        user_id: Optional[str] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        if action not in OVERRIDE_ACTIONS:
            raise InvalidParameterError(message=f"覆盖动作必须是 {OVERRIDE_ACTIONS}")
        async with self._session_cm() as session:
            repo = RegulationOverrideRepository(session)
            row = await repo.get_by_rule(tenant_id, regulation_id, rule_id)
            if row is None:
                row = await repo.create(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    regulation_id=regulation_id,
                    rule_id=rule_id,
                    action=action,
                    patch_json=patch_json or {},
                    created_by=user_id,
                )
            else:
                row.action = action
                row.patch_json = patch_json or {}
            await session.commit()
            return row.to_dict()

    async def get_regulation(self, tenant_id: str, regulation_id: str) -> dict:
        """单条规制详情：规则清单 + 每条现有样例（前端补样例用）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            ruleset = load_ruleset(row.ruleset or {})
            return {
                "regulation": row.to_dict(),
                "rules": [
                    {
                        "id": rule.id,
                        "title": rule.title,
                        "action": rule.action,
                        "missing_fact": rule.missing_fact,
                        # enabled 必须回传：编辑弹窗以前把它写死成"开"，
                        # 于是改别的字段保存时会顺手把已停用的规则重新启用
                        "enabled": rule.enabled,
                        "minimum_confidence": rule.minimum_confidence,
                        "evidence": list(rule.evidence),
                        "samples": list(rule.samples),
                        "predicate": rule.check.predicate,
                        # 抽取时命中的条款原文（{quote, locator}）：审核要能回看"这条规则
                        # 是从哪句话来的"。手工 YAML 导入的规制没有这一段，返回空对象。
                        "rule_source": rule.rule_source or {},
                        # 完整检查条件：详情抽屉要能看清"到底比了什么"（args 里的 fact/literal）
                        "check": _check_payload(rule.check),
                        # when 是 tuple[Check]（附加条件），不是 dict；按 dict 序列化会让
                        # "带 when 的规则"整条 get_logic_regulation 直接 500
                        # （前端表现：规制页报"规制加载失败"、规则抽屉 0 条）
                        "when": [_check_payload(item) for item in (rule.when or ())],
                        # 治理元数据（技术标签 / 抽取自评 / 审阅标记 / 规则级适用范围）：
                        # 只读展示与筛选用，不参与求值
                        "metadata": (row.rule_metadata_json or {}).get(rule.id) or {},
                    }
                    for rule in ruleset.rules
                ],
            }

    async def update_regulation_ruleset(
        self, tenant_id: str, regulation_id: str, ruleset_payload: dict,
    ) -> dict:
        """整份替换规则集；内容一改就回 draft（published 版本不会被就地改掉）。"""
        tenant_id = require_tenant(tenant_id)
        ruleset = load_ruleset(ruleset_payload or {})
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            # 整份替换同样要重对齐元数据（新规则补基线标签，消失的规则丢弃）
            await self._sync_rule_metadata(row, ruleset_to_dict(ruleset))
            row.ruleset = ruleset_to_dict(ruleset)
            row.ruleset_hash = ruleset.hash()
            row.status = next_status_after_edit(row.status)
            row.published = False
            await session.commit()
            return row.to_dict()

    async def list_source_scopes(self, tenant_id: str, knowledge_base_id: str) -> dict:
        """该 KB 可用的审查 scope：优先来源 binding，其次领域绑定。

        前端建批次时用它决定"自动预填 / 必须选 / 先发布规制"。
        """
        from ..repository.logic_config_repository import DomainRepository
        from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            scopes = await RuleSourceBindingRepository(session).list_scopes(tenant_id, knowledge_base_id)
            if not scopes:
                domains = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
                scopes = sorted({row.scope for row in domains if getattr(row, "scope", "")})
            # 可选领域（还没绑定时用来挑）：只看**本租户里已经有已发布规制**的 scope。
            # 平台包里会积压一堆被别人/测试建过的 scope（iso_domain / it_domain / probe_scope …），
            # 全列出来等于让用户在垃圾里挑；「有已发布规制」说明它是真在用的领域。
            from sqlalchemy import text as _text

            rows = (await session.execute(
                _text(
                    "SELECT DISTINCT r.scope AS scope "
                    "  FROM logic_engine.logic_regulations r "
                    " WHERE r.tenant_id = :tenant AND r.published AND coalesce(r.scope, '') <> '' "
                    " ORDER BY r.scope"
                ),
                {"tenant": tenant_id},
            )).all()
            selectable = [str(row[0]) for row in rows]
        return {
            "knowledge_base_id": knowledge_base_id,
            "scopes": scopes,
            "selectable_domains": selectable,
            "default_scope": scopes[0] if len(scopes) == 1 else "",
        }

    @staticmethod
    async def _refresh_gate_flags(row, issues: list[dict]) -> None:
        """用本次门禁结果刷新规则的 review_flags（门禁类整片替换，其余保留）。"""
        updated = apply_gate_flags(row.rule_metadata_json or {}, issues)
        if updated != (row.rule_metadata_json or {}):
            row.rule_metadata_json = updated
            row.rule_metadata_hash = rule_metadata_hash(updated)

    @staticmethod
    async def _point_binding_to_release(
        session, *, tenant_id: str, knowledge_base_id: str, scope: str,
        regulation_id: str, release_id: str, activated_by: str = "",
    ) -> None:
        """把「该 scope 下这份规制」的来源 binding 指向给定 release（幂等）。

        发布事务里必须调用：只写 release 不改 binding 时，解析仍读旧 release，
        而且不报错 —— 表现是"发布了新版本但审查结果没变"。
        """
        from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

        await RuleSourceBindingRepository(session).point_to_release(
            binding_id=uuid.uuid4().hex,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            scope=scope or "",
            regulation_id=regulation_id,
            regulation_release_id=release_id,
            activated_by=activated_by,
        )

    @staticmethod
    def _verify_samples(ruleset: Any, rule_id: str, samples: list[dict]) -> list[dict]:
        """逐条用求值器复算期望结论；返回不一致的样例（空列表表示全部通过）。"""
        from dataclasses import replace

        from ..ruleset_eval import FactObservation, evaluate_ruleset

        rule = next((item for item in ruleset.rules if item.id == rule_id), None)
        if rule is None:
            return []
        single = replace(ruleset, rules=(rule,))
        mismatches: list[dict] = []
        for index, sample in enumerate(samples):
            if not isinstance(sample, dict):
                continue
            facts = sample.get("facts") or []
            expected = str(sample.get("expected") or "")
            if not expected:
                continue
            observations = {
                str(item.get("path")): FactObservation(
                    path=str(item.get("path")),
                    value=item.get("value"),
                    confidence=1.0,
                    qualified=True,
                )
                for item in facts
                if isinstance(item, dict) and item.get("path")
            }
            try:
                evaluation = evaluate_ruleset(single, observations, {})
                actual = next(
                    (item.decision for item in evaluation.decisions if item.rule_id == rule_id),
                    "",
                )
            except Exception:  # 求值器自己炸了也不能当成"验证通过"
                actual = ""
            if actual != expected:
                mismatches.append({
                    "index": index,
                    "expected": expected,
                    "actual": actual,
                    "facts": facts,
                })
        return mismatches

    async def set_rule_samples(
        self, tenant_id: str, regulation_id: str, rule_id: str, samples: list[dict],
    ) -> dict:
        """给某条规则设置样例（发布门禁只要求「至少一条样例」）。

        保存前必须用求值器验证：样例是「一组事实取值 + 一条期望结论」，期望结论必须
        真能算出来。界面一直写着「保存时会用规则求值器验证；不一致会提示」，但本方法
        以前只写库 —— 于是恒真规则被存进了 imported=false / expected=fail 这种
        实际会算出 pass 的假样例。现在不一致直接拒（details 里给 expected/actual）。
        """
        tenant_id = require_tenant(tenant_id)
        if not isinstance(samples, list):
            raise InvalidParameterError(message="samples 必须是数组")
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            # 必须深拷贝：就地改 row.ruleset 里的嵌套 dict 会让 SQLAlchemy 认为
            # 新旧值相同而不发 UPDATE（实测：接口返回成功、库里还是旧值）。
            payload = copy.deepcopy(row.ruleset or {})
            rules = list(payload.get("rules") or [])
            target = next((item for item in rules if item.get("id") == rule_id), None)
            if target is None:
                raise ResourceNotFoundError(
                    message=f"规则不存在: {rule_id}", details={"rule_id": rule_id},
                )
            target["samples"] = samples
            payload["rules"] = rules
            ruleset = load_ruleset(payload)
            mismatches = self._verify_samples(ruleset, rule_id, samples)
            if mismatches:
                raise InvalidParameterError(
                    message=(
                        f"样例与规则求值结果不一致：期望 {mismatches[0]['expected']}，"
                        f"实际算出 {mismatches[0]['actual'] or '（无法求值）'}"
                    ),
                    details={"rule_id": rule_id, "mismatches": mismatches},
                )
            row.ruleset = ruleset_to_dict(ruleset)
            row.ruleset_hash = ruleset.hash()
            row.status = next_status_after_edit(row.status)
            row.published = False
            await session.commit()
            return row.to_dict()

    async def submit_regulation_review(self, tenant_id: str, regulation_id: str) -> dict:
        """门禁自检（不推进状态）。

        以前这里把 draft → reviewed 当成"人审"一步，但系统里没有第二个角色来复核，
        而 publish 又会把同一套门禁再跑一遍 —— 等于让用户多点一次什么都不会发生的按钮。
        现在只做检查并返回问题清单；真正生效统一走 publish。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            ruleset = load_ruleset(row.ruleset or {})
            _domain, package = await self._package_for(
                session, tenant_id, row.knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)
            issues = validate_ruleset(ruleset, catalog, constants=package.constants_json or {})
            if issues:
                return {"submitted": False, "regulation": row.to_dict(), "issues": issues}
            return {"submitted": True, "regulation": row.to_dict(), "issues": []}

    async def revert_regulation_to_draft(self, tenant_id: str, regulation_id: str) -> dict:
        """已发布 / 待审的规制回退成草稿，之后才能继续改。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            assert_transition(row.status or STATUS_DRAFT, STATUS_DRAFT, regulation_id=regulation_id)
            row.status = STATUS_DRAFT
            row.published = False
            await session.commit()
            return row.to_dict()

    async def effective_ruleset(
        self, tenant_id: str, knowledge_base_id: str, regulation_id: str,
    ) -> dict:
        """基线 + KB 覆盖；返回 hash、规则数与问题（含放宽提示）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await RegulationRepository(session).get_scoped(tenant_id, regulation_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"规制不存在: {regulation_id}", details={"regulation_id": regulation_id},
                )
            overrides = await RegulationOverrideRepository(session).list_by_regulation(
                tenant_id, knowledge_base_id, regulation_id,
            )
            # Phase 4 / D6：只有 approved 的覆盖能进入生效规则集；
            # pending_approval / rejected 一律不生效（放宽类覆盖不得静默生效）。
            overrides = [item for item in overrides if (item.status or "approved") == "approved"]
            _domain, package = await self._package_for(
                session, tenant_id, knowledge_base_id, row.scope,
            )
            catalog = await self._ontology_catalog(tenant_id, row.knowledge_base_id)
            base = load_ruleset(row.ruleset or {})
            result = apply_overrides(
                base,
                [
                    {"rule_id": item.rule_id, "action": item.action, "patch_json": item.patch_json}
                    for item in overrides
                ],
                catalog=catalog,
                constants=package.constants_json or {},
            )
            return {
                **result.to_dict(),
                "scope": row.scope,
                "package": {
                    "id": package.id,
                    "package_version": package.package_version,
                    "content_hash": package.content_hash,
                },
            }
