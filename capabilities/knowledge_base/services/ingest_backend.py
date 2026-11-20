# [jonex] Jonex新增文件 — 入库后端灰度开关（spec §5.8 / D9）
"""入库后端灰度开关（spec §5.8 / D9）。

**提交时决定、写进文档行、查询时读回来** —— 三处调用点共用本模块，
且**只有提交那一处读 env**。

Jonex Wiki 新提交固定使用 Jonex Anything，不受全局开关与旧的库级 RAG 值影响；
不支持其文件读取的存储会报错。旧文档仍按其已记录的后端处理。

为什么查询侧不读 env：一个在旧后端提交、还没跑完的文档，在开关翻转后必须继续
从**旧**后端取状态。查询侧各读一次环境变量的写法，会在翻转那一刻把在途文档
永远卡在 PARSING —— 一个不报错、只是永远不完成的失败形态。

回滚就是切一个值；在途文档不受影响（它们各自按行上的粘性值收尾）。

⚠ **2026-09-28 起，这个开关对 `lightrag`（前端叫「Ontology」的那类库）的含义变了**：
「进不进任务中心」不再由它决定 —— lightrag **一律**进（`document_service.upload_document`
的分叉点无条件走任务中心），它只决定**进去之后走哪条编排**：

    `rag`           → 任务中心链（atomic-rag 解析+推切片 → 编译）
    `jonex_anything`→ 两步链（jonex_anything 引擎一趟干完解析 + 入库 → 编译）

所以对 lightrag 而言**老链路（atomic-rag `insert(execution_mode="full")`）不再是回退口** ——
想退只能 revert 这次接入的改动。

`openkb` 和 `jonex_wiki` 也使用任务中心。OpenKB 仍依全局开关及库级配置选择
atomic-rag 或 Jonex Anything；Jonex Wiki 新提交固定交给 Jonex Anything，交付
`content_list.json` 与图片资源。历史任务继续使用其提交时记录的后端。

⚠ **2026-10-09 起，开关之外多了一层「库级派单值」**：KB 行上的
`knowledge_base.knowledge_info.ingest_backend`（`rag` / `jonex_anything` / `NULL`）。
起因是一次事故：ESWiki 的投放面要 jxa、raganything 要 rag，两个消费方的需求撞在
**同一个全局 env** 上 —— 改谁都伤另一边，还谁都不知道。现在**库上写了就按库上走**
（双向覆盖 env，优先级：存储硬边界 → 库值 → env）；
`NULL` 才回落到这个开关 —— **P3a 2026-10-17 起 env 缺省已翻为 `jonex_anything`**，
该句仅指库级值缺失时的**判据层级**不变（存量库全是 NULL ⇒ 现在 **cos/s3/local
存储**的库未设库值即默认走新链；仅剩的一条存储硬回落不受开关影响，恒走 `rag`）。
库值同样是**提交时读、写进文档行**（粘性），查询侧只读粘性；Jonex Wiki 新提交不受旧库级 RAG 值覆盖。
"""

from __future__ import annotations

import logging
import os
from typing import Any

from jonex_core.common.exceptions import InternalError

# 平台侧是 stdlib `logging`（`structlog` 只属于引擎容器，不是平台依赖）——
# 与同目录的 document_service / reconciliation_service 同口径。
logger = logging.getLogger(__name__)

VALID_BACKENDS = ("rag", "jonex_anything")

# 预签名 URL 的有效期：要覆盖「下载 + 整段解析」（分钟级到十几分钟）。
# ⚠ 不要沿用预览那处的 `expires=300`（`document_service.py:795`）—— 那是「点开就看」
# 的口径，用在解析链路上会让任务中途 403，而 403 看起来像权限问题
# （排查方向会被指到对象存储的凭证上，而不是过期）。
PRESIGNED_URL_TTL_SECONDS = 7200

# 两个消费点各自的「任务还活着」白名单（`normalize_status_info` 的产出必须落在里面）：
#   · `patrol_parsing_timeout`：探活查到的状态不在 `RAG_ALIVE_STATUSES` ⇒ `alive=False`
#     ⇒ 到 HARD 上限把**正在跑**的任务判死成 FAILED；
#   · `_reconcile_one`：不在 `RAG_RECONCILE_ALIVE_STATUSES` ⇒ 不清零判死计数（连续
#     三拍后同样落 FAILED）。
# 两份不是子集关系（`completed` 只在后者、`running`/`extracting` 只在前者），
# 所以这里不合并 —— 合并会在其中一处悄悄放宽 / 收紧判死口径。
RAG_ALIVE_STATUSES = frozenset({"pending", "queued", "processing", "running", "extracting"})
RAG_RECONCILE_ALIVE_STATUSES = frozenset({"created", "queued", "processing", "completed"})

# 引擎（jonex_anything）的大写状态词汇 → 对账循环消费的 atomic-rag 小写词汇。
# 对账/巡检比的都是小写那一套（`_reconcile_one` 的 `completed`/`failed`/`not_found`、
# patrol 的存活白名单），直接透传大写会让**已跑完**的任务一条分支都不命中。
# `PENDING` 落 `queued` 而不是 `created`：两者的差别是**存活白名单的成员资格** ——
# `created` 只在 `_reconcile_one` 的 `_ALIVE_STATES` 里，不在 patrol 的
# `RAG_ALIVE_STATUSES` 里；引擎侧 `PENDING` 是「已建行、等 runner 的空位」，
# 在并发满时会停一会儿。落 `created` 的话，这份「排队中」的任务会被巡检判死成 FAILED。
# ⚠ 表里**不该**出现引擎侧已不存在的状态：`PUSHING` 随推送一起移出引擎
# （2026-09-24）。真收到它只可能是版本不匹配的旧引擎 —— 不映射、落成 `pushing`
# 不在存活白名单里，会被巡检判死，这正是「不认识就别当活的」该有的行为。
_ENGINE_STATUS_TO_RAG: dict[str, str] = {
    "PENDING": "queued",
    "PARSING": "processing",
    "PROJECTING": "processing",
    "SUCCEEDED": "completed",
    "FAILED": "failed",
}


class IngestBackendConfigError(InternalError, ValueError):
    """`KB_INGEST_BACKEND` 取值非法 —— **服务端配置**错误，不是调用方参数错误。

    同时继承 `ValueError`：配置类错误用 `except ValueError` 抓是运维/脚本的自然
    写法（也是 brief 用例钉住的形状）；而本项目**不许裸 `ValueError`** 逃出异常
    体系（`InternalError` 侧负责这条）。两个契约都满足，不是二选一。
    """


def _requested_raw() -> str:
    """开关的原始取值（去过空白）。**不校验** —— 只有 `resolve_backend` 的回落判断
    与日志用它，用来回答「运维是不是打开了新链路」，而不是「这个值合法吗」。"""
    return os.environ.get("KB_INGEST_BACKEND", "").strip()


def current_backend() -> str:
    """读开关并校验。**只允许在提交时调用**（见模块 docstring：查询侧读 env 会把
    在途文档卡死），且只允许在 `resolve_backend` 的存储回落**之后**调用（见该函数）。

    **默认已翻为 `jonex_anything`（P3a 2026-10-17；此前为 `rag`）** ——
    回滚 = 设 `KB_INGEST_BACKEND=rag`（无需改代码）。
    """
    value = _requested_raw() or "jonex_anything"
    if value not in VALID_BACKENDS:
        raise IngestBackendConfigError(
            f"KB_INGEST_BACKEND 取值非法：{value!r}（可选 {VALID_BACKENDS}）"
        )
    return value


def resolve_backend(
    kb_type: str | None,
    storage_backend: str | None,
    kb_backend: str | None = None,
) -> str:
    """**提交时**定后端。Jonex Wiki 新提交固定使用 Jonex Anything；不支持的存储
    明确报错，历史文档继续使用已记录的后端。其他库仍按下列三层判据决定：

    1. **`cos` / `s3` / `local` 之外**的存储既没有预签名 URL、也没有本地共享卷路径，
       而 `jonex_anything` 链的取文件只有这两条路（`local` 由 KB 侧换算成
       `fs_path(storage_key)` 交给引擎），硬切会让它连第一步都过不去。
       （对 `lightrag` 而言这一条只意味着「回落到任务中心链」—— 任务中心链的文件由 KB 自己
       按 `storage_key` 交给 atomic-rag，不经过预签名 URL。所以这里回落得到的 `rag`
       仍然是**任务中心里**的一条编排，不是老链路。）
    2. 库级派单值（`kb_backend`，2026-10-09 起）：KB 行上的 `ingest_backend`，
       库里就地表态「这个库走哪条链」。非 NULL 时**双向覆盖**服务端开关 ——
       ESWiki 与 raganything 的需求曾撞在同一个全局变量上（2026-10-09 事故），
       有了它两边各自的库就地设置、互不挤占；`NULL` = 跟随开关。
       域外值在这条路上照抛 `IngestBackendConfigError`（响亮失败，不静默回落）。
    3. 以上都不适用 ⇒ 读服务端开关（`current_backend()`，**缺省 `jonex_anything`**
       （P3a 2026-10-17 起；回滚 = 设 `KB_INGEST_BACKEND=rag`））。

    唯一一条存储回落打 WARNING：这是本阶段**明确接受的边界**，不是待办 ——
    但静默回落会让「开关/库上明明写了、文档却还是按 `rag` 处理」变成一个查不出原因的谜。
    （库值触发回落时也报：env 与库值两个来源都进日志。）

    ⚠ **读开关（以及库值）必须放在这条回落之后**：它只管真正管辖的那条路。
    放前面的话，`KB_INGEST_BACKEND=jonex_anythng`（ops 笔误）会让**每一次上传**都硬失败，
    包括存储后端根本走不通 jxa 的那些库 —— 一次笔误从「新链路起不来」放大成
    「整个平台传不了文件」。挪到后面，笔误仍然响亮（受影响的那条路照抛），
    但伤害范围与管辖范围一致。库值同理：一条躺着脏值的、存储走不通 jxa 的库，
    不该让它的每一次上传都硬失败。其他库（含 `openkb`）仍受开关与库值管辖；非法值保持原有校验。
    """
    # Jonex Wiki consumes Anything's content_list and image assets. New Wiki
    # submissions must use that parser independently of the global fallback
    # and any legacy KB-level `rag` value. Existing documents keep the backend
    # recorded at submission in backend_for_document.
    if (kb_type or "").strip().lower() == "jonex_wiki":
        if (storage_backend or "").strip().lower() not in ("cos", "s3", "local"):
            raise IngestBackendConfigError(
                "Jonex Wiki 需要 Jonex Anything 支持的文件存储（cos、s3 或 local）"
            )
        if kb_backend is not None and kb_backend not in VALID_BACKENDS:
            raise IngestBackendConfigError(
                f"知识库行的 ingest_backend 取值非法：{kb_backend!r}（可选 {VALID_BACKENDS}）"
            )
        if kb_backend == "rag":
            logger.info("jonex_wiki_ingest_backend_override legacy_kb_backend=rag selected=jonex_anything")
        return "jonex_anything"

    # [P4b 2026-10-17] openkb 不再硬回落：引擎按 `artifact_kind="content_md"` 交付
    # `content.md` + `assets/`，与 jonex_wiki 同受库值/开关管辖。仅剩存储一条硬边界。
    # ⚠ 不要改 `LLM_WIKI_TYPES` 常量本身 —— 它是跨切面语义集合，5+ 处在用。
    # 存储后端按运行期口径归一（历史文档/请求不保证大小写统一，`doc.storage_backend`
    # 的既有读点也都先 `.strip().lower()`）。大小写不一致会把一个 cos 文档判成回落 ——
    # 静默走旧链路，且没有任何日志表明这是「归一没做」而不是「配置就是 rag」。
    # `local` 放行：它没有预签名 URL，但共享卷上有 `fs_path(storage_key)`（P4b）。
    if (storage_backend or "").strip().lower() not in ("cos", "s3", "local"):
        if _requested_raw() == "jonex_anything" or kb_backend == "jonex_anything":
            logger.warning(
                "kb_ingest_backend_override_for_storage storage_backend=%s env=%r kb=%r"
                "（该后端既没有预签名 URL 也没有本地共享卷路径）",
                storage_backend,
                _requested_raw(),
                kb_backend,
            )
        return "rag"
    # [jonex] 库级派单值（2026-10-09）：存储硬边界之上、服务端开关之下。
    # 非 NULL 即**双向覆盖** env；校验只在真正消费它的这条路上做（与 env 同口径）。
    # NULL = 跟随开关（**开关缺省已翻为 `jonex_anything`**，P3a 2026-10-17；
    # 存量库全是 NULL ⇒ **cos/s3/local 存储**的库未设库值即默认走新链；
    # 仅剩的存储硬回落不受开关影响，恒走 `rag`）。
    if kb_backend is not None:
        if kb_backend not in VALID_BACKENDS:
            raise IngestBackendConfigError(
                f"知识库行的 ingest_backend 取值非法：{kb_backend!r}（可选 {VALID_BACKENDS}）"
            )
        return kb_backend
    # 以上都不适用 ⇒ 这才轮到读**并校验**开关。非法值在这条路上照抛
    # `IngestBackendConfigError`（响亮的失败），只是不再殃及上面几条路。
    return current_backend()


def backend_for_document(doc: Any) -> str:
    """**查询时**定后端：读文档行上的**粘性**值；老文档（没有该键）按旧链路口径。

    默认仍是 `rag`，**不要跟着 `current_backend()` 一起翻**：
    - `current_backend()` 是**提交时**的默认 —— 「现在新提交的文档该走哪条链」；
    - 这里是**查询时**的默认 —— 老文档（没有粘性键）当年确实是在 rag 链上跑的，
      翻成 `jonex_anything` 会让在途/历史文档去新后端查状态，永远查不到。

    域外值（人工改库 / 旧版本遗留）同样按旧链路 —— 行上的值只可能由
    `resolve_backend` 写入，出现别的值是数据脏，不是「切到新链路」的信号。
    """
    metadata = getattr(doc, "extra_metadata", None) or {}
    value = metadata.get("ingest_backend")
    return value if value in VALID_BACKENDS else "rag"


def normalize_status_info(backend: str, status_info: dict | None) -> dict | None:
    """把新链路的任务状态翻成对账循环消费的词汇（旧链路原样返回）。

    `None`（取不到状态）原样透传 —— 调用方的降级语义靠它，不许被翻成一个「看起来
    正常」的假状态。未知状态只做大小写归一（**绝不**落进 `completed`），将来引擎加了
    新状态时，最坏是一轮「不认识、继续等」，而不是把在跑的任务当成功收尾。

    **字段名也要归一，不只是状态词**：引擎的诊断字段是 `error_message`，而 KB 的失败
    收尾读的是 `error`（`_handle_failed`：`status_info.get("error") or … or "RAG 解析失败"`）。
    少了这层别名，引擎侧的三种病因会**全部塌成同一句「RAG 解析失败」**：
    `fetch_failed`（预签名 URL 过期 —— spec §9 专门点名「看起来像权限问题」的那个）、
    `upstream_error`（MinerU 挂了）、`validation_error`（载荷被拒）。文档行上留不下任何
    区分信息，排查方向被彻底指错。

    `error_code` 两边**同名**（引擎 `error_code` == 下面要读的那个键），随 `**status_info`
    一起带出即可，不需要别名；但它必须真的到得了 `_handle_failed` —— 那是
    `_DETERMINISTIC_TERMINAL_CODES` 的唯一输入，丢一条就退化成「文本前缀兜底」。

    没有 `status` 的输入**不再原样返回**：别名要照做（失败原因与状态词是两件独立的事），
    状态词缺席时只是不翻它 —— 调用方按「未知状态」继续等，与原来同口径。
    """
    if status_info is None or backend != "jonex_anything":
        return status_info
    normalized = dict(status_info)
    raw = str(status_info.get("status") or "")
    if raw:
        normalized["status"] = _ENGINE_STATUS_TO_RAG.get(raw, raw.lower())
    if not normalized.get("error") and status_info.get("error_message"):
        normalized["error"] = status_info["error_message"]
    return normalized
