"""输入捕获服务：语义上下文 + 领域包 + 已发布规则集 → 不可变快照 + 输入副本。

两个边界：

- 语义上下文经 Sidecar `/invoke` 取（不 import knowledge_base，见执行计划 §4.4）；
- 输入副本用 review-owned key + 条件写 + **回读 SHA-256 校验**（COS 非原子，不能只信 created）。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceConflictError, ResourceNotFoundError
from jonex_core.common.object_storage import get_object_storage_for

from ..capture_manifest import (
    build_manifest,
    input_object_key,
    manifest_sha256,
    review_profile_fingerprint,
    sha256_bytes,
)
from ..clients.knowledge_base_client import KnowledgeBaseClient
from ..fact_catalog import build_fact_catalog
from .planning_service import build_plans, plan_rows, plan_set_hash_of
from .document_service import LogicDocumentService
from .resolution_service import resolve_for_execution

CONCURRENCY_ENV = "LOGIC_REVIEW_CONCURRENCY"
from ..job_state import assert_fence
from ..repository.logic_config_repository import (
    ReviewProfileRepository,
    DomainRepository,
    RegulationRepository,
)
from ..repository.review_queue_repository import BatchRepository, ReviewJobRepository
from ..repository.review_snapshot_repository import InputRepository, SnapshotRepository


async def load_frozen_context(
    session_cm, snapshot_id: str, *, tenant_id: str,
) -> Optional[dict]:
    """按 id 读已冻结的快照上下文：快照 + manifest + 输入副本。

    capture 的重试复用与执行服务的续跑都走这一处。各写一份时最容易漂的是 ruleset：
    一份补了 scope/payload、另一份没补，读出来的上下文就有两种形状。这里统一成
    「与 capture 返回值同构」，谁先读到都一样。
    """
    async with session_cm() as session:
        snapshot = await SnapshotRepository(session).get_scoped(tenant_id, snapshot_id)
        if snapshot is None:
            return None
        inputs = await InputRepository(session).list_by_snapshot(snapshot.id)
        payload = snapshot.to_dict()
        manifest = snapshot.manifest_json or {}
        frozen_ruleset = manifest.get("ruleset") or {}
        payload["ruleset"] = {
            "id": frozen_ruleset.get("ruleset_id"),
            "hash": frozen_ruleset.get("ruleset_hash"),
            "scope": frozen_ruleset.get("scope") or "",
            "payload": frozen_ruleset.get("payload") or {},
        }
        return {
            "snapshot": payload,
            "manifest": manifest,
            "inputs": [row.to_dict() for row in inputs],
            "issues": [],
            "reused": True,
        }


class ReviewCaptureService:
    """把一次 run 的输入与配置冻成快照。"""

    def __init__(
        self,
        *,
        session_cm=get_db_session,
        kb_client: Optional[KnowledgeBaseClient] = None,
        documents: Optional[LogicDocumentService] = None,
        storage_for=get_object_storage_for,
    ) -> None:
        self._session_cm = session_cm
        self._kb = kb_client or KnowledgeBaseClient()
        self._documents = documents or LogicDocumentService(
            session_cm=session_cm, storage_for=storage_for,
        )
        self._storage_for = storage_for

    async def _freeze_applicability(
        self, tenant_id: str, kb_id: str, scope: str, resolved: dict,
    ) -> dict:
        """把当前适用范围版本冻进快照。

        新计划读 active revision；历史 plan / replay 按 revision id 直读，不看 active 状态。
        解析版本还没落库（旧口径回退）时返回空，由 R7 的 plan 自己去要适用范围。
        """
        release = (resolved.get("resolved_release") or {}).get("release") or {}
        release_id = release.get("id") or ""
        if not release_id or not scope:
            return {}
        from .applicability_service import (
            compute_applicability_revision,
            get_or_create_applicability_revision,
        )

        try:
            computed = await compute_applicability_revision(
                tenant_id, kb_id, scope,
                session_cm=self._session_cm, resolved_release_id=release_id,
            )
            stored = await get_or_create_applicability_revision(
                computed, operator="logic-worker", session_cm=self._session_cm,
            )
        except Exception as exc:  # 适用范围拿不到不该阻断整轮审查，但必须留痕
            logger.warning("冻结适用范围失败: kb=%s scope=%s %s", kb_id, scope, exc)
            return {"error": str(exc)[:200]}
        return {
            "id": (stored.get("revision") or {}).get("id"),
            "hash": (stored.get("revision") or {}).get("applicability_revision_hash"),
            "reused": stored.get("reused"),
            # plan 需要按"每条规则的适用范围"判状态，快照必须一起冻进来
            "snapshot": computed.get("applicability_snapshot") or {},
        }

    async def _classify_inputs(self, tenant_id: str, kb_id: str, scope: str, inputs: list[dict]) -> list[dict]:
        """为快照里的每个文档确定当前分类（R6 生命周期在真实链路上的落点）。

        顺序刻意如此：内容相同 → 复用已确认分类；否则上一版 confirmed → 继承成 suggested；
        再否则 → 跑分类器出候选。**任何一步都不会把"建议"直接变成 confirmed**。
        """
        from ..models.document_classification import STATUS_CONFIRMED
        from .classification_service import DocumentClassificationService

        service = DocumentClassificationService(session_cm=self._session_cm)
        results: list[dict] = []
        for item in inputs or []:
            document_id = str(item.get("document_id") or "")
            if not document_id:
                continue
            version_no = item.get("version_no")
            try:
                inherited = await service.inherit_for_new_version(
                    tenant_id, kb_id, scope, document_id, version_no,
                )
                classification = await service.get_classification(
                    tenant_id, kb_id, scope, document_id, version_no=version_no,
                )
                if classification.get("status") != STATUS_CONFIRMED:
                    classification = await service.suggest_categories(
                        tenant_id, kb_id, scope, document_id,
                        version_no=version_no,
                        file_name=str(item.get("file_name") or ""),
                        content_sha256=str(item.get("content_sha256") or ""),
                    )
            except Exception as exc:  # 分类失败不阻断审查，但要在快照里留痕
                results.append({
                    "document_id": document_id,
                    "version_no": version_no,
                    "status": "error",
                    "error": str(exc)[:200],
                })
                continue
            results.append({
                "document_id": document_id,
                "version_no": version_no,
                "status": classification.get("status"),
                "category_codes": classification.get("category_codes") or [],
                "source": classification.get("source"),
                "inherited": bool(inherited.get("inherited")),
            })
        return results

    async def capture(self, job_id: str, lease_id: str) -> dict:
        async with self._session_cm() as session:
            job = await ReviewJobRepository(session).get_by_id_shared(job_id)
            if job is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            assert_fence(
                job_status=job.status, job_lease=job.lease_id, presented_lease=lease_id, job_id=job_id,
            )
            tenant_id = job.tenant_id
            kb_id = job.knowledge_base_id
            batch_id = job.batch_id
            batch = await BatchRepository(session).get_by_id_shared(batch_id)
            folder_id = batch.folder_id if batch is not None else ""
            # 重试复用：job 上已经记了快照就不要再冻结一遍 —— 重新冻结会重新分类、
            # 重写输入副本、生成新计划，等于同一批次出现两套口径（计划里明确禁止）。
            if getattr(job, "snapshot_id", None):
                reused = await load_frozen_context(
                    self._session_cm, job.snapshot_id, tenant_id=tenant_id,
                )
                if reused is not None:
                    return reused
            # Phase 2（见 docs/ontology/jonex-logic-rule-management-release-design.md）：
            # 捕获必须走唯一的解析入口（合并 KB 下全部已发布规制 + 冲突裁决），
            # 而不是"最近发布的那一份"。未裁决冲突直接阻断起跑，否则结果不可复现。
            # operator 记成 worker：capture 是后台执行方，不是某个用户点的按钮
            resolved = await resolve_for_execution(
                tenant_id, kb_id, scope=job.scope or "",
                session_cm=self._session_cm, operator="logic-worker",
            )
            regulation = await RegulationRepository(session).latest_published(tenant_id, kb_id)
            scope = resolved.get("scope") or (regulation.scope if regulation is not None else "")
            package = None
            domain = None
            if scope:
                domain = await DomainRepository(session).get_by_scope(tenant_id, kb_id, scope)
                if domain is not None and (domain.profile_id or domain.package_id):
                    package = await ReviewProfileRepository(session).get_by_id_shared(domain.profile_id or domain.package_id)
                if package is None:
                    package = await ReviewProfileRepository(session).latest_for_scope(tenant_id, scope)
            # KB 自己的审查常量优先（绑定/首次读取时从方案拷进 overrides.constants），
            # 方案之后发新版本不再影响本库；没有 KB 副本才回落到方案常量。
            kb_overrides = (domain.overrides_json or {}) if domain is not None else {}
            kb_constants = kb_overrides.get("constants") if isinstance(kb_overrides, dict) else None
            constants = (
                kb_constants if isinstance(kb_constants, dict)
                else ((package.constants_json if package else {}) or {})
            )
            package_summary = {
                "id": package.id if package else None,
                "package_version": (package.profile_version if package else None),
                "content_hash": package.content_hash if package else None,
                "constants": constants,
            }
            # 冻结规则集本体：只存 id+hash 时，执行/回放仍要去库里读「当前的」规制，
            # 一旦期间有人改了规制并发布，同一快照就会评出不同结论 —— 那不叫快照。
            # 快照是不可变表（append-only 触发器），把 payload 存进去才是真的冻结。
            ruleset_summary = {
                "id": resolved.get("ruleset_id") or (regulation.id if regulation else None),
                "hash": resolved.get("ruleset_hash") or (regulation.ruleset_hash if regulation else None),
                "payload": resolved.get("payload") or {},
                "scope": scope,
                "applicability_revision": await self._freeze_applicability(
                    tenant_id, kb_id, scope, resolved,
                ),
                "resolved": {
                    "regulation_count": resolved.get("regulation_count"),
                    "rule_count": resolved.get("rule_count"),
                    "sources": resolved.get("sources") or [],
                    # 当时用的解析口径与解析版本：R7 的 plan 与回放都靠这两个字段
                    "resolution_source": resolved.get("resolution_source") or "",
                    "resolved_ruleset_release_id": (
                        (resolved.get("resolved_release") or {}).get("release") or {}
                    ).get("id"),
                    "ignored_sources": resolved.get("ignored") or [],
                    "warnings": resolved.get("warnings") or [],
                },
            }

        # 审核事实目录只能由 KB ontology object schema 生成。缺少语义上下文时
        # 不再降级为领域包 schema，否则会重新引入双事实模型。
        try:
            semantic_payload = await self._kb.semantic_context(kb_id, tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001
            raise ResourceConflictError(
                message="无法读取知识库 ontology object schema，拒绝创建审核快照",
                details={"knowledge_base_id": kb_id, "error": str(exc)[:300]},
            ) from exc
        ontology_schema = semantic_payload.get("effective_compiled_schema") if isinstance(semantic_payload, dict) else None
        catalog = build_fact_catalog(ontology_schema)
        if not catalog.entries:
            raise ResourceConflictError(
                message="知识库 ontology object schema 未定义任何审核事实",
                details={"knowledge_base_id": kb_id},
            )
        # KB 侧返回的是 {"fingerprints": {...}, "counts": ...}；manifest 要的是扁平指纹。
        fingerprints = dict(semantic_payload.get("fingerprints") or {})
        fingerprints["counts"] = semantic_payload.get("counts") or {}
        fingerprints["fact_catalog_hash"] = catalog.hash
        # 文件读规则引擎自己的表（logic_engine.knowledge_documents），不再问 KB 要 ——
        # 独立部署时这条链路必须自洽；解析产物也一样，读的是本表里的 parsed_text。
        documents = await self._documents.list_documents(tenant_id, kb_id, folder_id=folder_id)
        # 图片/PDF 的原始字节没法当文本读，判定要用解析产物（MinerU 文本块 + VLM 图片描述）。
        # 逐张串行取会让 4 张图的捕获慢到分钟级，这里按有界并发预取（默认 4）。
        semaphore = asyncio.Semaphore(max(1, int(os.getenv(CONCURRENCY_ENV, "4") or 4)))

        async def _prefetch(item: dict) -> None:
            mime = str(item.get("mime_type") or "")
            if not mime or mime.startswith("text/"):
                return
            async with semaphore:
                try:
                    row = await self._documents.ensure_parsed(tenant_id, str(item.get("id")))
                    item["parse_status"] = str(row.get("status") or "")
                    # to_dict 不带正文（列表页不需要几十 KB 的正文），正文单独取
                    item["parsed_text"] = (
                        await self._documents.parsed_text(tenant_id, str(item.get("id")))
                        if item["parse_status"] == "parsed" else ""
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("预取解析产物失败: doc=%s %s", item.get("id"), exc)
                    item["parsed_text"] = ""

        await asyncio.gather(*[_prefetch(item) for item in documents])
        document_ids = [str(item.get("id")) for item in documents if item.get("id")]

        # 文档分类按文档清单做（不依赖 inputs 对象：manifest 在 inputs 落库之前就要算完 hash）。
        # R7 的 plan 按它决定每条规则是 executed 还是 not_applicable。
        ruleset_summary["document_classifications"] = await self._classify_inputs(
            tenant_id, kb_id, ruleset_summary.get("scope") or "",
            [
                {
                    "document_id": str(item.get("id") or ""),
                    "version_no": item.get("version_no"),
                    "file_name": str(item.get("file_name") or ""),
                }
                for item in documents
                if item.get("id")
            ],
        )

        # R7：先算计划（内存），再算 plan_set_hash 写进 manifest，最后与 snapshot 同事务落库。
        # 顺序不能反：manifest 里要带 plan_ids/plan_set_hash，而 plan 行必须在同一事务创建。
        snapshot_id = uuid.uuid4().hex
        plans = build_plans(
            snapshot_id=snapshot_id,
            tenant_id=tenant_id,
            knowledge_base_id=kb_id,
            scope=ruleset_summary.get("scope") or "",
            ruleset_payload=ruleset_summary.get("payload") or {},
            applicability_snapshot=(ruleset_summary.get("applicability_revision") or {}).get(
                "snapshot"
            ) or {},
            applicability_revision=ruleset_summary.get("applicability_revision") or {},
            resolved_release=(resolved.get("resolved_release") or {}).get("release") or {},
            classifications=ruleset_summary.get("document_classifications") or [],
        )
        plan_set_hash = plan_set_hash_of(plans)
        ruleset_summary["plan_count"] = len(plans)
        ruleset_summary["plan_set_hash"] = plan_set_hash
        ruleset_summary["plan_ids"] = [plan["id"] for plan in plans]
        ruleset_summary["resolved_ruleset_release_id"] = (
            (resolved.get("resolved_release") or {}).get("release") or {}
        ).get("id")
        ruleset_summary["applicability_revision_id"] = (
            ruleset_summary.get("applicability_revision") or {}
        ).get("id")

        profile_fp = review_profile_fingerprint(
            package=package_summary,
            ruleset=ruleset_summary,
            catalog=catalog.to_dict(),
            reader_profiles=[],
        )
        manifest = build_manifest(
            tenant_id=tenant_id,
            knowledge_base_id=kb_id,
            batch_id=batch_id,
            job_id=job_id,
            semantic=fingerprints,
            catalog=catalog.to_dict(),
            package=package_summary,
            ruleset=ruleset_summary,
            review_profile_fingerprint=profile_fp,
            documents=document_ids,
            runtime={"build": None},
        )
        digest = manifest_sha256(manifest)

        async with self._session_cm() as session:
            snapshot = await SnapshotRepository(session).create(
                id=snapshot_id,
                tenant_id=tenant_id,
                knowledge_base_id=kb_id,
                # 一个 snapshot 只对应一个 scope：从 job 冻结，后续计划与回放都以它为准
                scope=getattr(job, "scope", None),
                batch_id=batch_id,
                job_id=job_id,
                manifest_json=manifest,
                manifest_sha256=digest,
                semantic_fingerprint=fingerprints.get("semantic_fingerprint") or "",
                schema_fingerprint=fingerprints.get("schema_fingerprint") or "",
                axiom_fingerprint=fingerprints.get("axiom_fingerprint") or "",
                rule_fingerprint=fingerprints.get("rule_fingerprint") or "",
                synonym_fingerprint=fingerprints.get("synonym_fingerprint") or "",
                tool_binding_fingerprint=fingerprints.get("tool_binding_fingerprint") or "",
                source_mapping_fingerprint=fingerprints.get("source_mapping_fingerprint") or "",
                fact_catalog_hash=fingerprints.get("fact_catalog_hash") or "",
                package_id=package_summary["id"],
                package_version=package_summary["package_version"],
                package_content_hash=package_summary["content_hash"],
                ruleset_id=ruleset_summary["id"],
                ruleset_hash=ruleset_summary["hash"],
                review_profile_fingerprint=profile_fp,
            )
            # plan 与 snapshot 同一事务：任一失败都不能留下"有快照没计划"的半成品
            for row in plan_rows(plans):
                session.add(row)
            # 快照 id 立刻回写 job（不是等 finish）：重试要靠它判断"是否已经冻结过"
            job_row = await ReviewJobRepository(session).get_by_id_shared(job_id)
            if job_row is not None:
                job_row.snapshot_id = snapshot_id
            await session.commit()
            snapshot_payload = snapshot.to_dict()

        inputs: list[dict] = []
        issues: list[dict] = []
        for document_id in document_ids:
            try:
                detail = await self._documents.get_document(tenant_id, document_id)
                backend = str(detail.get("storage_backend") or "local")
                source_key = str(detail.get("storage_key") or detail.get("file_path") or "")
                file_name = str(detail.get("file_name") or "")
                if not source_key:
                    issues.append({"code": "source_key_missing", "document_id": document_id})
                    continue
                storage = self._storage_for(backend)
                mime = str(detail.get("mime_type") or "")
                if mime and not mime.startswith("text/"):
                    # 图片/PDF：副本存**解析文本**（MinerU 文本块 + VLM 图片描述），
                    # 否则 reader 拿到的是 JPEG 二进制，按 utf-8 解码全是噪声。
                    parsed = str(detail.get("parsed_text") or "")
                    if not parsed.strip():
                        row = await self._documents.ensure_parsed(tenant_id, document_id)
                        if str(row.get("status") or "") == "parsed":
                            parsed = await self._documents.parsed_text(tenant_id, document_id)
                    if not parsed.strip():
                        issues.append({"code": "parse_text_missing", "document_id": document_id})
                        continue
                    data = parsed.encode("utf-8")
                    file_name = f"{file_name}.parsed.txt"
                else:
                    data = await storage.get_bytes(source_key)
                content_sha = sha256_bytes(data)
                target_key = input_object_key(
                    tenant_id=tenant_id,
                    knowledge_base_id=kb_id,
                    snapshot_id=snapshot_id,
                    document_id=document_id,
                    file_name=file_name,
                )
                result = await storage.put_if_absent(target_key, data)
                readback = await storage.get_bytes(target_key)
                if sha256_bytes(readback) != content_sha:
                    issues.append({"code": "integrity_failed", "document_id": document_id})
                    continue
                async with self._session_cm() as session:
                    row = await InputRepository(session).create(
                        id=uuid.uuid4().hex,
                        snapshot_id=snapshot_id,
                        tenant_id=tenant_id,
                        knowledge_base_id=kb_id,
                        document_id=document_id,
                        version_no=detail.get("version_no"),
                        file_name=file_name,
                        mime_type=str(detail.get("mime_type") or ""),
                        size_bytes=int(detail.get("file_size") or len(data)),
                        source_backend=backend,
                        source_key=source_key,
                        content_sha256=content_sha,
                        input_backend=backend,
                        input_key=target_key,
                        input_object_version=result.meta.version,
                    )
                    await session.commit()
                    inputs.append(row.to_dict())
            except Exception as exc:  # 单个文档失败不拖垮整批
                issues.append({
                    "code": "capture_failed",
                    "document_id": document_id,
                    "message": str(exc)[:200],
                })

        # to_dict 只给 id/hash；执行服务要用冻结的 scope 与 payload，这里补上。
        # 冻结正本是 manifest，但返回体也必须自洽：只补 scope 不补 payload 时，
        # execute() 会去按 ruleset id 回查规制（那是 "kb:<kb>" 而不是规制 id）而失败。
        snapshot_payload = {
            **snapshot_payload,
            "ruleset": {
                **snapshot_payload.get("ruleset", {}),
                "scope": ruleset_summary.get("scope") or "",
                "payload": ruleset_summary.get("payload") or {},
            },
        }
        return {
            "snapshot": snapshot_payload,
            "manifest": manifest,
            "inputs": inputs,
            "issues": issues,
            "stats": {"documents": len(document_ids), "captured": len(inputs), "failed": len(issues)},
        }
