"""LLM-Wiki Schema 服务（kb_type=openkb 编译设置权威源）。

方案：docs/llmwiki-schema-settings-execution-plan.md

职责：
- get_schema(auto_create=True)：读 active schema，缺则建默认
- save_schema：校验 → 渲染 → CAS 留档 → apply 投影 → 更新文档 target 版本
- render_agents_md：内置段（AGENTS_MD 快照原样）+ 注入段（§4.1 模板）
- apply_schema_to_engine：按 kb_type 分流 apply（openkb/jonex_wiki，含 sync 回写与补偿）
- update_documents_target_schema_version：schema 变更后文档过期标记
"""
from base64 import b64encode
from datetime import datetime, timezone
import json
import logging
import re
from typing import Any, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceNotFoundError
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ..dtos.llm_wiki_schema import (
    DEFAULT_AGENTS_MD_EXTRA,
    DEFAULT_ENTITY_TYPES,
    SaveLlmWikiSchemaRequest,
    WikiContentComposition,
)
from ..models import LlmWikiSchema, STATUS_ACTIVE, SYNC_APPLY_FAILED, SYNC_SYNCED
from ..repository.llm_wiki_schema_repository import LlmWikiSchemaRepository

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════
# [jonex] AGENTS_MD 快照（同步自 Reference/OpenKB/openkb/schema.py 的
# AGENTS_MD 常量）。knowledge-base-service 容器无法 import vendored
# OpenKB 源码（跨容器），render 在 KB 侧执行需要本快照；
# vendored 升级时对照 schema.py 同步更新（JONEX_CHANGES 重放约定）。
# ══════════════════════════════════════════════════════════════════
AGENTS_MD_SNAPSHOT = """# Wiki Schema

## Directory Structure
- sources/ — Document content. Short docs as .md, long docs as .json (per-page). Do not modify directly.
- sources/images/ — Extracted images from documents, referenced by sources.
- summaries/ — One per source document. Summary of key content.
- concepts/ — Cross-document topic synthesis. Created when a theme spans multiple documents.
- entities/ — Specific named things: people, organizations, places, products, named works, events. One page per entity, accumulated across documents.
- explorations/ — Saved query results, analyses, and comparisons worth keeping.
- reports/ — Lint health check reports. Auto-generated.

## Special Files
- index.md — Content catalog: every page with link, one-line summary, organized by category.
- log.md — Chronological append-only record of operations (ingests, queries, lints).

## Page Types
- **Summary Page** (summaries/): Key content of a single source document.
- **Concept Page** (concepts/): Cross-document topic synthesis with [[wikilinks]].
- **Entity Page** (entities/): A specific named thing (proper noun) — e.g. a person, organization, place, product, named work, or event. Each page has a `type:` frontmatter field; the exact allowed type set is configurable (default: person, organization, place, product, work, event, other) and the authoritative set for this run is given in the compilation prompt. An entity differs from a concept: a concept is an abstract recurring idea; an entity is a specific named thing. Create an entity page only when the entity is central to a document or recurs across sources — do not page passing mentions.
- **Exploration Page** (explorations/): Saved query results — analyses, comparisons, syntheses.
- **Index Page** (index.md): One-liner summary of every page in the wiki. Auto-maintained.

## Index Page Format
index.md lists all documents, concepts, entities, and explorations with metadata:
- Documents: name, one-liner description, type (short|pageindex), detail access path
- Concepts: name, one-liner description
- Entities: name, type, one-liner description
- Explorations: name, one-liner description

## Log Format
Each log entry: `## [YYYY-MM-DD HH:MM:SS] operation | description`
Operations: ingest, query, lint

## Format
- Use [[wikilink]] to link other wiki pages (e.g., [[concepts/attention]])
- Standard Markdown heading hierarchy
- Keep each page focused on a single topic

## Frontmatter (managed by code — do NOT emit it in generated content)
- Every summary/concept/entity page carries a non-empty `type:` — `Summary`,
  `Concept`, or a capitalized entity subtype (e.g. `Organization`). This is the
  one field OKF requires; consumers use it for routing/filtering/presentation.
- `description:` — a single-sentence one-liner (the field formerly named `brief`).
- Do not include YAML frontmatter (---) in generated content; it is managed by code.

## 输出要求（最高优先级，必须严格遵守）

  1. 只输出查询结果的实际值，不输出字段名称、字段定义或任何附加说明。
  2. 禁止输出任何字段元数据，包括但不限于：标签、字段编号、来源、依据。
  3. 禁止在答案前后添加括号注释。
  4. 不重述问题，不说明查询过程，不提供参考来源、解释、注意事项或后续建议。
  5. 输出完成前必须检查：禁止附加括号说明
  6. 输出答案必须简洁明了，禁止添加原因

  示例：
  问题：  七月份的最佳投资公司是什么？
  正确输出：张三投资有限公司

  问题：1+1等于多少？
  正确输出：2
"""

_CODE_RE = re.compile(r"^[a-z0-9 _-]+$")


def render_agents_md(entity_types: list[dict],
                     concept_types: list[dict] | None = None,
                     agents_md_extra: str = "") -> str:
    """渲染 AGENTS.md（方案 §4.1 修订版）。

    内置段（AGENTS_MD 快照英文原样）+ 实体词表段 + 概念词表段（可选，无硬校验
    仅分类引导）+ 用户自定义追加块（多行 markdown 原样拼接——页面规则/编译
    规则等均由该块承载）。同一配置渲染结果 byte 级一致（确定性）。
    """
    parts: list[str] = [AGENTS_MD_SNAPSHOT.rstrip()]

    # ── Entity Types（受控词表）──
    lines = [
        "",
        "## Entity Types (受控词表)",
        "编译时实体页的 `type` 只能取下列值；超出词表的类型会静默回落为 `other`。",
    ]
    for et in entity_types:
        code = str(et.get("code", "")).strip()
        name = str(et.get("name", "")).strip()
        desc = str(et.get("description", "")).strip()
        line = f"- {code} — {name}"
        if desc:
            line += f"：{desc}"
        lines.append(line)
    parts.append("\n".join(lines))

    # ── Concept Types（概念类型词表，分类引导；OpenKB 无硬校验）──
    if concept_types:
        lines = [
            "",
            "## Concept Types (概念类型词表)",
            "概念页的主题分类可参考下列类型（无硬校验，供归类参考）：",
        ]
        for ct in concept_types:
            code = str(ct.get("code", "")).strip()
            name = str(ct.get("name", "")).strip()
            desc = str(ct.get("description", "")).strip()
            line = f"- {code} — {name}"
            if desc:
                line += f"：{desc}"
            lines.append(line)
        parts.append("\n".join(lines))

    # ── 用户自定义追加块（原样拼接，不格式化）──
    extra = (agents_md_extra or "").strip()
    if extra:
        parts.append("")
        parts.append(extra)

    return "\n".join(parts).strip() + "\n"


# [jonex] jonex_wiki 编译设置 = 单个 compile_main prompt（无 openkb 词表）。
# 默认 prompt 语义对齐引擎 DEFAULT_PROMPTS["compile_main"]（platform 不 import
# 引擎，故在此维护等价默认文本；用户可在编译设置里覆盖）。
# jonex_wiki 编译设置 = 用户「编译偏好」suffix 的默认值。
# 引擎 compile_main 由「固定骨架 COMPILE_MAIN_SKELETON（路径/证据/JSON 输出硬约束，
# 代码维护、不可改）+ 用户 suffix（这里，默认空串）」拼接；空串 = 无偏好 = 纯骨架。
DEFAULT_JONEX_WIKI_PROMPT = ""


class LlmWikiSchemaService:
    def __init__(self) -> None:
        self._repo = LlmWikiSchemaRepository()

    @staticmethod
    def _validate_code_uniqueness(entity_types: list, concept_types: list) -> None:
        """词表 code 唯一性校验：entity_types 内部唯一、concept_types 内部唯一，两者互不排斥。"""
        def _check(items: list, kind: str) -> None:
            seen: set[str] = set()
            for item in items:
                code = str((item or {}).get("code") or "").strip()
                if not code:
                    continue
                if code in seen:
                    if kind == "entity":
                        error_key = "err.llm_wiki_schema.entity_type_code_duplicate"
                        error_code = "LLM_WIKI_SCHEMA_ENTITY_TYPE_CODE_DUPLICATE"
                        fallback = f"实体类型编码重复: {code}"
                    else:
                        error_key = "err.llm_wiki_schema.concept_type_code_duplicate"
                        error_code = "LLM_WIKI_SCHEMA_CONCEPT_TYPE_CODE_DUPLICATE"
                        fallback = f"概念类型编码重复: {code}"
                    raise InvalidParameterError(
                        message=translate(error_key, params={"code": code}, fallback=fallback),
                        details={"error_code": error_code, "code": code},
                    )
                seen.add(code)

        _check(entity_types, "entity")
        _check(concept_types, "concept")

    async def _require_llm_wiki_kb(self, tenant_id: str, kb_id: str) -> str:
        """校验 KB 存在且 kb_type ∈ LLM_WIKI_TYPES{openkb, jonex_wiki}（方案 §7 第 1 步）。

        返回 kb_type 供调用方按 openkb/jonex_wiki 分流（save/apply 语义不同）。
        """
        from .kb_type_service import LLM_WIKI_TYPES, get_kb_type

        kb_type = await get_kb_type(tenant_id, kb_id)
        if kb_type is None:
            raise ResourceNotFoundError(
                message=translate("err.kb.not_found", fallback="知识库不存在"),
                details={"knowledge_base_id": kb_id},
            )
        if kb_type not in LLM_WIKI_TYPES:
            raise InvalidParameterError(
                message=translate(
                    "err.llm_wiki_schema.kb_type_mismatch",
                    fallback="LLM-Wiki Schema 仅适用于 llm-wiki（openkb/jonex_wiki）类型知识库",
                ),
                details={"error_code": "LLM_WIKI_SCHEMA_KB_TYPE_MISMATCH", "kb_type": kb_type},
            )
        return kb_type

    async def get_schema(self, tenant_id: str, kb_id: str, *,
                         auto_create: bool = True) -> dict:
        """读 active schema；缺失且 auto_create → 建默认（方案 §15 兜底）。"""
        tenant_id = require_tenant(tenant_id)
        kb_type = await self._require_llm_wiki_kb(tenant_id, kb_id)
        row = await self._repo.get_active(tenant_id, kb_id)
        if row is None and auto_create:
            row = await self._create_default(tenant_id, kb_id, kb_type=kb_type)
        if row is None:
            raise ResourceNotFoundError(
                message=translate("err.llm_wiki_schema.not_found", fallback="LLM-Wiki Schema 不存在"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_FOUND"},
            )
        return row.to_dict()

    async def _create_default(self, tenant_id: str, kb_id: str,
                              kb_type: str = "openkb") -> LlmWikiSchema:
        """创建默认 schema（DB 行 + 同步 apply 失败不阻断）。

        jonex_wiki 编译设置只有 compile_main 的「编译偏好 suffix」（无词表）：
        agents_md 即 suffix（默认空串 DEFAULT_JONEX_WIKI_PROMPT），entity/concept 词表留空。
        """
        if kb_type == "jonex_wiki":
            entity_types: list = []
            concept_types: list = []
            agents_md = DEFAULT_JONEX_WIKI_PROMPT
            agents_md_extra = DEFAULT_JONEX_WIKI_PROMPT  # 前端编辑态 = prompt 全文
            config = {"language": "zh-CN"}
        else:
            entity_types = [dict(t) for t in DEFAULT_ENTITY_TYPES]
            concept_types = []
            agents_md_extra = DEFAULT_AGENTS_MD_EXTRA
            agents_md = render_agents_md(entity_types, concept_types, agents_md_extra)
            config = {"language": "zh-CN", "entity_types": [t["code"] for t in entity_types]}
        row = await self._repo.create_active(
            tenant_id, kb_id,
            schema_version=1, schema_name="default", language="zh-CN",
            model=None, entity_types=entity_types, concept_types=concept_types,
            agents_md_extra=agents_md_extra, agents_md=agents_md,
            config_snapshot=config,
        )
        await self.apply_schema_to_engine(tenant_id, kb_id, row.schema_version)
        return row

    async def preview_composition(self, tenant_id: str, request: dict) -> dict:
        from ..dtos.composition_schema import PreviewComposition
        from jonex_core.capability.atomic.jonex_wiki.client import get_jonex_wiki_client
        from .model_setting_service import resolve_dispatch_models

        tenant_id = require_tenant(tenant_id)
        kb_id = request["knowledge_base_id"]
        if await self._require_llm_wiki_kb(tenant_id, kb_id) != "jonex_wiki":
            raise InvalidParameterError(message="仅 Jonex Wiki 支持内容编排")
        payload = PreviewComposition(**{key: request[key] for key in ("composition", "instruction", "sample", "offset", "trial_path", "revision")
                                        if key in request})
        data = payload.dict(exclude_none=True)
        if payload.instruction.strip() or payload.trial_path:
            models = await resolve_dispatch_models(tenant_id, kb_id, kb_type="jonex_wiki")
            data["model"] = models.get("compile_wiki", "")
        return await get_jonex_wiki_client().preview_composition(tenant_id, kb_id, data)

    async def save_schema(self, tenant_id: str, request: SaveLlmWikiSchemaRequest | dict,
                          *, user_id: Optional[str] = None) -> dict:
        """保存（CAS 留档）→ apply 投影 → 更新文档 target 版本（方案 §7）。"""
        tenant_id = require_tenant(tenant_id)
        req = SaveLlmWikiSchemaRequest(**_payload(request))
        kb_id = req.knowledge_base_id
        kb_type = await self._require_llm_wiki_kb(tenant_id, kb_id)
        is_jonex = kb_type == "jonex_wiki"

        # ① 校验 expected_schema_version（CAS 前置：active 版本必须一致）
        current = await self._repo.get_active(tenant_id, kb_id)
        if current is None:
            raise ResourceNotFoundError(
                message=translate("err.llm_wiki_schema.not_found", fallback="LLM-Wiki Schema 不存在"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_FOUND"},
            )
        if current.schema_version != req.expected_schema_version:
            raise InvalidParameterError(
                message=translate(
                    "err.llm_wiki_schema.version_conflict",
                    fallback="LLM-Wiki Schema 已被更新，请刷新后重试",
                ),
                details={
                    "error_code": "LLM_WIKI_SCHEMA_VERSION_CONFLICT",
                    "current": current.schema_version,
                    "expected": req.expected_schema_version,
                },
            )

        if is_jonex and req.generate and req.composition is None:
            # The owner can generate with unchanged settings, including a legacy preference.
            # Reuse the current schema revision and its existing engine projection.
            projection = await self.apply_schema_to_engine(
                tenant_id, kb_id, current.schema_version, generate=True)
            return {**current.to_dict(), **_generation_result(projection)}

        # ② code 格式强校验（方案 §7 第 3 步，DTO 已做；此处防御性复查 other 存在）
        #    jonex_wiki 无词表语义，跳过 other 校验（entity/concept 不渲染进 prompt）。
        codes = [t.code for t in req.entity_types]
        if not is_jonex and "other" not in codes:
            raise InvalidParameterError(
                message=translate(
                    "err.llm_wiki_schema.invalid_entity_type",
                    fallback="实体类型词表必须包含 other（兜底类型）",
                ),
                details={"error_code": "LLM_WIKI_SCHEMA_INVALID_ENTITY_TYPE"},
            )

        # ②b code 唯一性校验（entity 内部 / concept 内部各自唯一，两者互不排斥）
        self._validate_code_uniqueness(
            [t.dict() for t in req.entity_types],
            [c.dict() for c in req.concept_types],
        )

        # ③ 渲染 + 构建投影
        if is_jonex:
            entity_types: list = []
            concept_types: list = []
            config = {"model": req.model, "language": req.language}
            agents_md_extra = (req.agents_md_extra or "").strip()
            agents_md = agents_md_extra
            if req.composition is not None:
                config["composition"] = req.composition.dict(exclude_none=True)
                agents_md_extra = ""
                if config["composition"] == WikiContentComposition().dict(exclude_none=True):
                    agents_md = ""
                else:
                    encoded = b64encode(json.dumps(
                        config["composition"], ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")).decode("ascii")
                    version = "v2" if req.composition.plan else "v1"
                    agents_md = f"wiki-composition:{version}\n" + encoded
        else:
            entity_types = [t.dict() for t in req.entity_types]
            concept_types = [c.dict() for c in req.concept_types]
            agents_md_extra = req.agents_md_extra
            agents_md = render_agents_md(entity_types, concept_types, agents_md_extra)
            config = {
                "model": req.model,
                "language": req.language,
                "entity_types": codes,
            }

        # ④ CAS 留档（UPDATE 旧行钉 CAS → INSERT 新行，同事务）
        new_version = current.schema_version + 1
        row = await self._repo.save_with_cas(
            tenant_id, kb_id,
            expected_version=current.schema_version, new_version=new_version,
            schema_name=req.schema_name, language=req.language, model=req.model,
            entity_types=entity_types, concept_types=concept_types,
            agents_md_extra=agents_md_extra, agents_md=agents_md,
            config_snapshot=config, edited_by=user_id,
        )

        # ⑤ apply 投影（失败不阻断：sync_status=apply_failed，编译前补偿）
        generation = {"generate": True} if is_jonex and req.generate else {}
        projection = await self.apply_schema_to_engine(tenant_id, kb_id, new_version, **generation)

        # ⑥ 更新文档 target 版本（不复用 stale，方案 §7 第 8 步）
        affected = await self.update_documents_target_schema_version(
            tenant_id, kb_id, new_version)

        result = row.to_dict()
        result["affected_documents"] = affected
        result.update(_generation_result(projection))
        return result

    async def apply_schema_to_engine(self, tenant_id: str, kb_id: str,
                              schema_version: Optional[int] = None, *, generate: bool = False) -> dict:
        """按 kb_type 分流 apply；结果回写 sync_status（方案 §7 第 7 步）。

        openkb → OpenKB apply_schema；jonex_wiki → jonex_wiki apply_schema
        （AGENTS.md → 引擎 compile_main prompt，无词表投影）。
        """
        row = await self._repo.get_active(tenant_id, kb_id)
        if row is None:
            raise ResourceNotFoundError(
                message=translate("err.llm_wiki_schema.not_found", fallback="LLM-Wiki Schema 不存在"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_FOUND"},
            )
        version = schema_version if schema_version is not None else row.schema_version
        if version != row.schema_version:
            # apply 指定历史版本：不允许（只投影 active）
            raise InvalidParameterError(
                message=translate("err.llm_wiki_schema.not_applied", fallback="仅可同步当前 active Schema"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_APPLIED"},
            )

        from .kb_type_service import get_kb_type

        kb_type = await get_kb_type(tenant_id, kb_id)

        try:
            if kb_type == "jonex_wiki":
                from jonex_core.capability.atomic.jonex_wiki.client import get_jonex_wiki_client
                # [jonex] P3b：编译模型**只有一个来源** —— KB 模型配置页那张表
                # （`knowledge_model_settings` 的 compile_wiki）。`llm_wiki_schema.model`
                # 那个旧字段前端从来没有输入框（恒 null），保留它只会让"到底哪个算数"
                # 说不清，所以这里改读统一入口。没配置时结果是空串 ⇒ 这次 apply_schema
                # 建出的重编任务不带模型 ⇒ 回落 env（正是回滚想要的形状）。
                from .model_setting_service import resolve_dispatch_models

                compile_model = (
                    await resolve_dispatch_models(
                        tenant_id, kb_id, kb_type="jonex_wiki",
                    )
                ).get("compile_wiki", "")
                requested_at = datetime.now(timezone.utc).replace(tzinfo=None)
                result = await get_jonex_wiki_client().apply_schema(
                    kb_name=kb_id, tenant_id=tenant_id, kb_id=kb_id,
                    schema_version=version,
                    config={"model": compile_model, "language": row.language, **({"generate": True} if generate else {})},
                    agents_md=row.agents_md,
                )
            else:
                from jonex_core.capability.atomic.openkb.client import get_openkb_client
                result = await get_openkb_client().apply_schema(
                    kb_name=kb_id, tenant_id=tenant_id, kb_id=kb_id,
                    schema_version=version,
                    config={
                        "model": row.model,
                        "language": row.language,
                        "entity_types": [t["code"] for t in (row.entity_types or [])],
                    },
                    agents_md=row.agents_md,
                )
            if result.get("applied") is False:
                await self._repo.mark_sync(tenant_id, kb_id, version, sync_status=SYNC_APPLY_FAILED)
                return result
            await self._repo.mark_sync(tenant_id, kb_id, version,
                                       sync_status=SYNC_SYNCED, applied=True)
            if kb_type == "jonex_wiki":
                from .wiki_generation import request_first_generation, track_schema_compile

                await track_schema_compile(tenant_id, kb_id, version, result.get("prompt") or {}, requested_at)
                if generate and not await request_first_generation(tenant_id, kb_id, version):
                    return {"applied": False, "schema_version": version,
                            "error": "内容编排已更新，请刷新后重新生成"}
            return result
        except Exception as exc:
            logger.warning("LLM-Wiki Schema apply 失败 kb=%s type=%s ver=%s: %s",
                           kb_id, kb_type, version, exc)
            await self._repo.mark_sync(tenant_id, kb_id, version,
                                       sync_status=SYNC_APPLY_FAILED)
            return {"applied": False, "schema_version": version,
                    "error": str(exc)[:500]}

    async def update_documents_target_schema_version(
            self, tenant_id: str, kb_id: str, schema_version: int) -> int:
        """schema 变更后：该 KB ready 文档的 target 版本批量更新（不复用 stale）。"""
        from sqlalchemy import text

        async with get_db_session() as session:
            res = await session.execute(
                text(
                    "UPDATE knowledge_base.knowledge_documents"
                    "   SET llm_wiki_target_schema_version = :ver, updated_at = CURRENT_TIMESTAMP"
                    " WHERE tenant_id = :tid AND knowledge_base_id = :kb"
                    "   AND is_deleted = 0 AND status = 'ready'"
                    "   AND (llm_wiki_target_schema_version IS NULL OR llm_wiki_target_schema_version <= :ver)"
                ),
                {"ver": schema_version, "tid": tenant_id, "kb": kb_id},
            )
            await session.commit()
            return res.rowcount or 0

    # ── YAML 导入导出（方案 §11）──

    async def export_yaml(self, tenant_id: str, kb_id: str) -> dict:
        """导出 YAML（format_version: 1；schema_version 是业务版本，两者不同源）。"""
        import yaml as _yaml

        row = await self._repo.get_active(tenant_id, kb_id)
        if row is None:
            raise ResourceNotFoundError(
                message=translate("err.llm_wiki_schema.not_found", fallback="LLM-Wiki Schema 不存在"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_FOUND"},
            )
        doc = {
            "format_version": 1,
            "schema_name": row.schema_name,
            "language": row.language,
            "model": row.model,
            "entity_types": row.entity_types or [],
            "concept_types": row.concept_types or [],
            "agents_md_extra": row.agents_md_extra or "",
        }
        if (row.config_snapshot or {}).get("composition"):
            doc["composition"] = row.config_snapshot["composition"]
        return {"yaml_text": _yaml.safe_dump(
            doc, allow_unicode=True, sort_keys=False, default_flow_style=False)}

    async def import_yaml(self, tenant_id: str, request: dict,
                          *, user_id: Optional[str] = None) -> dict:
        """YAML 导入（dry-run 校验；非 dry-run 全量替换，走同一 CAS）。"""
        import yaml as _yaml

        from ..dtos.llm_wiki_schema import (
            LlmWikiConceptType, LlmWikiEntityType,
            SaveLlmWikiSchemaRequest,
        )

        yaml_text = str(request.get("yaml_text") or "")
        expected = int(request.get("expected_schema_version") or 0)
        dry_run = bool(request.get("dry_run", False))
        try:
            doc = _yaml.safe_load(yaml_text) or {}
            if not isinstance(doc, dict):
                raise ValueError("YAML 顶层必须是 mapping")
            if int(doc.get("format_version") or 0) != 1:
                raise ValueError("format_version 必须为 1")
        except Exception as exc:
            raise InvalidParameterError(
                message=translate("err.llm_wiki_schema.invalid_yaml", fallback="YAML 解析失败"),
                details={"error_code": "LLM_WIKI_SCHEMA_INVALID_YAML", "error": str(exc)[:200]},
            ) from exc

        try:
            entity_types = [LlmWikiEntityType(**t).dict() for t in (doc.get("entity_types") or [])]
            concept_types = [LlmWikiConceptType(**c).dict() for c in (doc.get("concept_types") or [])]
            composition = (WikiContentComposition.parse_obj(doc["composition"])
                           if doc.get("composition") is not None else None)
            agents_md_extra = str(doc.get("agents_md_extra") or "")
        except Exception as exc:
            raise InvalidParameterError(
                message=translate("err.llm_wiki_schema.invalid_yaml", fallback="YAML 字段校验失败"),
                details={"error_code": "LLM_WIKI_SCHEMA_INVALID_YAML", "error": str(exc)[:200]},
            ) from exc

        kb_id = str(request.get("knowledge_base_id") or "")
        is_jonex = await self._require_llm_wiki_kb(tenant_id, kb_id) == "jonex_wiki"
        if composition and not is_jonex:
            raise InvalidParameterError(message="仅 Jonex Wiki 支持内容编排")
        if not is_jonex and "other" not in [t["code"] for t in entity_types]:
            raise InvalidParameterError(
                message=translate(
                    "err.llm_wiki_schema.invalid_entity_type",
                    fallback="实体类型词表必须包含 other（兜底类型）"),
                details={"error_code": "LLM_WIKI_SCHEMA_INVALID_ENTITY_TYPE"},
            )

        # code 唯一性校验（dry-run 与非 dry-run 都覆盖：非 dry-run 走 save_schema 再次校验）
        self._validate_code_uniqueness(entity_types, concept_types)

        if dry_run:
            return {"valid": True, "entity_types": entity_types,
                    "concept_types": concept_types,
                    "agents_md_extra": agents_md_extra,
                    "composition": composition.dict(exclude_none=True) if composition else None}

        # 非 dry-run：组装 SaveLlmWikiSchemaRequest 走统一保存（CAS + apply + target 更新）
        return await self.save_schema(
            tenant_id,
            SaveLlmWikiSchemaRequest(
                knowledge_base_id=str(request.get("knowledge_base_id") or ""),
                expected_schema_version=expected,
                schema_name=str(doc.get("schema_name") or "default"),
                language=str(doc.get("language") or "zh-CN"),
                model=doc.get("model"),
                entity_types=entity_types,
                concept_types=concept_types,
                agents_md_extra=agents_md_extra, composition=composition,
            ),
            user_id=user_id,
        )

    # ── 全库重编（方案 §9，一次性提交，与批量上传同体验）──

    async def recompile_outdated_documents(self, tenant_id: str,
                                           request: dict) -> dict:
        """扫 `applied < target` 的 openkb 文档 → 逐篇 claim + submit。

        执行模式（方案 §9 定稿）：一次性提交全部匹配文档，不分批不限流——
        与现有「批量上传全部进队、OpenKB 容器 mutation 锁串行消化」体验一致。
        """
        from sqlalchemy import text

        kb_id = str(request.get("knowledge_base_id") or "")
        await self._require_llm_wiki_kb(tenant_id, kb_id)
        only_outdated = bool(request.get("only_outdated", True))

        # 读 active schema（submit 需要版本）
        row = await self._repo.get_active(tenant_id, kb_id)
        if row is None:
            raise ResourceNotFoundError(
                message=translate("err.llm_wiki_schema.not_found", fallback="LLM-Wiki Schema 不存在"),
                details={"error_code": "LLM_WIKI_SCHEMA_NOT_FOUND"},
            )
        target_version = row.schema_version

        # 匹配过期文档（only_outdated：applied IS DISTINCT FROM target；
        # 否则 failed/过期全部——failed 文档 status != ready 需另查，本期只扫 ready）
        async with get_db_session() as session:
            rows = (await session.execute(
                text(
                    "SELECT id FROM knowledge_base.knowledge_documents"
                    " WHERE tenant_id = :tid AND knowledge_base_id = :kb"
                    "   AND is_deleted = 0 AND status = 'ready'"
                    "   AND llm_wiki_applied_schema_version IS DISTINCT FROM"
                    "       llm_wiki_target_schema_version"
                ),
                {"tid": tenant_id, "kb": kb_id},
            )).all()

        from .openkb_service import KnowledgeCompilerService
        compiler = KnowledgeCompilerService()
        submitted = skipped = failed = 0
        for r in rows:
            try:
                result = await compiler.recompile_openkb(
                    tenant_id=tenant_id, document_id=r.id, kb_id=kb_id,
                    doc_status="ready",
                )
                submitted += 1
            except Exception as exc:
                logger.warning("全库重编跳过 doc=%s: %s", r.id, exc)
                if getattr(exc, "message", "") and ("编译中" in str(exc.message)):
                    skipped += 1  # 已在编译中
                else:
                    failed += 1

        return {
            "matched": len(rows),
            "submitted": submitted,
            "skipped": skipped,
            "failed": failed,
            "schema_version": target_version,
        }


def _generation_result(projection: dict) -> dict:
    prompt = projection.get("prompt") or {}
    return {
        "sync_status": SYNC_SYNCED if projection.get("applied", True) else SYNC_APPLY_FAILED,
        "compile_task_id": prompt.get("compile_task_id"),
    }


def _payload(model_or_dict: Any) -> dict[str, Any]:
    if isinstance(model_or_dict, dict):
        return model_or_dict
    if hasattr(model_or_dict, "model_dump"):
        return model_or_dict.model_dump(exclude_none=True)
    return model_or_dict.dict(exclude_none=True)
