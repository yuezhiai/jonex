"""MinerU 解析客户端（spec §5.2 / D3 / D11）。

自建 `mineru-api` 走**异步任务契约**：提交拿 task_id → 轮询到终态 → 取产物。

**本模块的契约是 2026-09-23 对真机探出来的**（不是照文档猜的）：

| 环节 | 实测（`http://127.0.0.1:20490`，`/health` 报 3.4.5 / protocol_version 2） |
| --- | --- |
| 提交 | `POST /tasks`，multipart `files`（+ 可选 `backend` / `profile`）→ **202** + `task_id` |
| 状态 | `GET /tasks/{id}` → 信封（task_id / status / backend / file_names / 三个时间戳 / error / 两个 URL / queued_ahead）——**不含产物** |
| 产物 | `GET /tasks/{id}/result` → **zip 字节**（`response_format_zip=true` 之后；不发那个开关就还是旧信封） |
| 产物形态 | zip 内是 `{顶层目录}/{backend_dir}/` 下的一堆条目：`{stem}_content_list.json`、`images/` 与 `.md`（发 `return_middle_json` 时另有 `{stem}_middle.json`）—— 提交开关见 `_SUBMIT_FLAGS` |
| 终态 | `completed` / `failed`；非终态实测到 `pending`、`processing` |
| 失败 | 任务内失败 = HTTP **200** + `status:"failed"` + `error`；提交期拒绝 = 400 / 422；失败任务的产物端点是 **409** |

四处与「只读过代码」的版本不同，且**都会静默失效、不当场报错**，故各有用例钉住：

1. 产物在**另一个端点**（`/result`），不在状态信封里；
2. `content_list` **与图片**都要显式索取（服务端三个开关默认全 false，缺一个就少一块产物）；
3. 档位字段叫 **`profile`**，传 `preset` 服务端 202 受理、**静默忽略**；
4. `profile` 的**词表是 MinerU 侧的**，与平台 KB 下发的 preset **没有交集** ——
   必须经 `resolve_mineru_profile()` 显式翻译，**不能原样透传**（见该函数的 docstring）。

**`media_kind` 由调用方判定** —— 判据已迁至 `domain/media.py`（2026-10-12 A11
收敛为单源：后缀三表 + 三级判据；本模块只管「拿到 kind 之后的解析」）。
P1 spec §5.0 明说「由调用方（P3）判定，不由提取器猜」。判错会让每次入库稳定报出
一堆假降级（`replace_projection` 的 `degraded_span_count` 只数文档类），故判据写死。

**上传前预处理（不是提交字段）**：`.xlsx` 在提交前做「打印设置归一」（按宽度适页，
见 `infra/office_normalize.py`）—— office 一律先转 PDF（span 支持），未设适页的宽表
会被 LibreOffice 按**列**分页切成多张各带表头的「表」，横向片段超出其跨页合并
（只做纵向）的能力；归一后横向不再分页。开关 `mineru_xlsx_fit_width`（默认 True，
fail-open：归一失败 WARN + 原字节）。
"""

from __future__ import annotations

import asyncio
import io
import json
import mimetypes
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import structlog

from jonex_anything.domain.span.models import MediaKind
from jonex_anything.infra.office_normalize import (
    maybe_fit_xlsx,
    maybe_normalize_zip_names,
    wants_fit,
    wants_zip_normalize,
)
from jonex_anything.kernel.errors import ExternalServiceError

logger = structlog.get_logger(__name__)

# 实测只有 `completed` / `failed` 出现过；多留几个同义字面量是给其它部署（旧机跑的是
# 官方 3.4.5，本次未能探到）留的容差 —— 认错终态会让轮询一直转到超时。
_TERMINAL_STATES = frozenset({"completed", "success", "done", "succeeded"})
_FAILED_STATES = frozenset({"failed", "error"})

_SUBMIT_PATH = "/tasks"
_STATUS_PATH = "/tasks/{task_id}"
_RESULT_PATH = "/tasks/{task_id}/result"

# 提交时**恒发**的开关。缺一不可，逐项有实测对照（spec §6.1）：
#   return_content_list —— 少了 zip 里没有 content_list.json，只剩 .md
#   return_images        —— 少了 zip 里 0 张图。**这就是「MinerU 不给图」那次误判的根因**：
#                           不是对面不给，是我们从没要过
#   response_format_zip  —— 少了 /result 返回 JSON 而不是 zip
#   return_middle_json   —— 少了 zip 里没有 `{stem}_middle.json`（2026-10-14 探针实测：
#                           默认 false，显式发 true 才有）。**它服务的是「观测」、
#                           不是「解析正确性」**：middle.json 供**真页数**
#                           （`len(pdf_info)`，页产出率的唯一可靠分母），md 供证据展示
#                           （md 随 output zip 本来就有，本开关不管它）；两者缺失都是
#                           **正常态**（旧部署不认这个开关 / 对面没发）——
#                           故 `_decode_zip` 对它们的缺失收 None **不报错**，与上面
#                           content_list 那句「漏发就炸」是**两条不同的纪律**，别照搬。
#
# ⚠ 只发一个是**静默少一块**、不报错的那类故障，故 `tests/test_infra_mineru_zip.py`
# 的第一条用例逐个字段钉住它们，而不是只断言 `parse_file` 的返回值。
#
# ⚠ **`convert_office_to_pdf` 不在这里、也永远不要加进来**：它不是恒发的，
#    归 `parse_file(convert_office=…)` 管（默认关，见 `_submit` 的 docstring）。
_SUBMIT_FLAGS: dict[str, str] = {
    "return_content_list": "true",
    "return_images": "true",
    "response_format_zip": "true",
    "return_middle_json": "true",
}


# 平台 KB 解析器 preset（`parser_config_id`）→ MinerU 档位（`profile`）。
#
# **两套词表没有交集**，所以 `preset` 不能原样透传（P3a spec §5.2 的「`preset` 只透传」
# 已被真机推翻）：2026-09-23 实测 `profile=document_parse` →
# `HTTP 400 {"detail":"Unknown profile: document_parse. Available: office-to-pdf, jonex-default"}`，
# 而平台种子库里的 `parser_configs.id` 正是 `document_parse` / `text_parse` / … 这一套
# （`deploy/postgres/migrations/006_seed_data.sql`）。正常 KB 都绑了解析器 ⇒ 不翻译就必然 400。
#
# 判据：**档位的 `file_types` 要覆盖该 preset 声明的后缀**。MinerU 侧唯一的档位注册表是
# `GET /profiles`（实测返回）：
#   jonex-default  file_types: csv epub html image odf ofd office pdf rtf video
#   office-to-pdf  file_types: 同上 + legacy_office
# 两者都锁 `locked_params.backend=pipeline`，但**信封回报的 `backend` 仍是部署默认值**
# （实测发 `profile=jonex-default` 回来的仍是 `hybrid-engine`）—— 即 `profile` 与
# `backend` 是**两个独立字段**，档位不替调用方定载荷后端（后者归
# `JONEX_ANYTHING_MINERU_BACKEND`）。
#
# 值为 `None` = 该 preset **有意不下发** profile：MinerU 两个档位都不声明这类文件
# （text/audio），video/image 则两档位都有、服务端 active 档位即 `jonex-default` ⇒
# 省略与显式下发等价。这类**不打 WARNING**，与「词表里不认识的 preset」区分开。
# MinerU 侧档位名（实测 `GET /profiles` 词表）：office → PDF → pdf_parse 的渲染路。
# 双路分流（`mineru_dual.plan_sheet_legs`）与下面的 preset 翻译表共用**同一个字面量** ——
# 写两处就有「改一处漏一处」的静默分叉（一腿照旧、一腿换档，对齐率无声下跌）。
OFFICE_TO_PDF_PROFILE = "office-to-pdf"

PRESET_TO_MINERU_PROFILE: dict[str, str | None] = {
    # 声明 PDF/DOC/DOCX/PPT/PPTX/XLS/XLSX（含 legacy 三件套）——
    # 只有 `office-to-pdf` 声明了 `legacy_office`，`jonex-default` 会漏掉 .doc/.ppt/.xls
    "document_parse": OFFICE_TO_PDF_PROFILE,
    # TXT/MD：两个档位都不声明
    "text_parse": None,
    # JPG/PNG/…：两档位都声明 image（office-to-pdf 的 Office→PDF 与图片无关）
    "image_parse": None,
    # MP3/WAV/…：两条档位都不声明 audio（音频走 ASR，不经 MinerU 档位）
    "audio_transcribe": None,
    # MP4/MOV/…：两档位都声明 video；video_mps 的差异是引擎侧渲染路径而非 MinerU 档位
    "video_full_pipeline": None,
    "video_mps": None,
}


def resolve_mineru_profile(preset: str | None) -> str | None:
    """把平台 preset 翻成 MinerU 档位；返回 `None` = 本次**不下发** `profile` 字段。

    未在 `PRESET_TO_MINERU_PROFILE` 里的值（租户自建解析器、对面新词表、人手发错的名字）
    一律**不发 + WARNING**：发给对面只会换回 400（见上），而**静默丢弃**又会让日志里
    什么都看不到 —— 平台侧改了解析器命名之后，唯一能指出这一跳断了的证据就是这条日志。
    """
    value = (preset or "").strip()
    if not value:
        # 没选档位（M1 验收形态）：服务端按 active 档位处理，不是异常
        return None
    if value in PRESET_TO_MINERU_PROFILE:
        # 表里显式写 `None` 的那几个＝有意用服务端默认，同「没选档位」
        return PRESET_TO_MINERU_PROFILE[value]
    logger.warning("mineru_profile_unmapped", preset=value)
    return None


def _new_client(
    base_url: str, timeout: float, api_key: str = ""
) -> httpx.AsyncClient:
    """独立工厂（测试用 MockTransport 替换它）。**base_url / timeout 都走构造参数**，
    不靠 `client.base_url = …` 事后赋值 —— 那是靠在实现细节上。

    `api_key`（2026-10-28）：125 的 MinerU 入口改由 nginx auth-proxy 校验
    `Authorization: Bearer <key>`。非空时绑到客户端 headers；空值**不发头**，
    兼容还没加鉴权的旧端点（也不发空 `Bearer `）。

    `timeout` **必须绑在客户端上**，不能只当 `_poll` 的截止时间用：httpx 默认
    connect/read/write 各 **5 秒**，而本客户端存在的理由就是往跨网/代理链路上传
    视频大文件 —— 一次读写超 5 秒就会 `WriteTimeout`/`ReadTimeout`，被收敛成
    502，运维把 `JONEX_ANYTHING_MINERU_TIMEOUT` 调到 600 却**一点用没有**，
    报出来的还只是「请求失败」，看不出是本地超时截断。

    同一个值同时作用于 connect / read / write / pool：对面解析长视频本来就慢，
    「一次网络操作最多等多久」与「整个任务给多少预算」用同一个值，
    `_poll` 另拿它当总截止时间。

    ⚠ 副作用：connect 也一起放宽到 `timeout`（组网不通时不再 5 秒快速失败，
    而是等到预算耗尽）—— 见本任务报告「修复轮 1」的 concern。
    """
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
    return httpx.AsyncClient(
        base_url=base_url, timeout=timeout, headers=headers
    )


@dataclass(frozen=True)
class ParseResult:
    # 形状由 media_kind 定：document 是 `list[dict]`；av 是 **VideoResult（dict）** ——
    # 视频 fork 把 dict 写进同一份 `{stem}_content_list.json`（2026-10-09 对 :20490 实测）。
    content_list: list[dict] | dict
    media_kind: MediaKind
    # `img_path` → 图片字节。键与 content_list 里那一列逐字对应。
    # 空字典是**正常状态**（这份文档没有图 / 对面没发 return_images）。
    images: dict[str, bytes] = field(default_factory=dict)
    # 渲染腿 zip 里 `{顶层}/_converted/{stem}.pdf` 的字节（原生腿 / 非 office 恒 None）。
    # 消费方：编排层的预览段（`service/preview.py`，落平台对象存储 preview.pdf 键）。
    converted_pdf: bytes | None = None
    # 渲染产物 markdown（供**证据展示**：人看「MinerU 到底认出了什么」）。
    # **与 content_list 同源**（同一份 middle.json 的两个 make_mode），故不作判定基准，
    # 只作证据。缺 = None（对面没发 / 没这个产物）。
    md: bytes | None = None
    # MinerU 的 middle.json（`pdf_info` 是**按页的 list**）—— 唯一能拿到**真页数**
    # 的来源（容器里没有 PDF 解析库，`content_list` 的 `page_idx` 推不出末尾空页）。
    # 缺 = None ⇒ 页产出率报 `None`，**不回落**到 `max(page_idx)+1`（那是假数）。
    middle_json: dict | None = None


@dataclass(frozen=True)
class ParseLeg:
    """一次解析提交的**显式腿**（双路提案 §2.1 的分流表由 `mineru_dual.plan_sheet_legs` 落地）。

    - `label`：日志用（`single` / `native` / `render`）。**不做任何逻辑判断** ——
      分支只认 `profile` / `convert_office` 这两个真实提交字段。
    - `profile`：发给 MinerU 的档位；`None` = 不发该字段（服务端按 active 档处理）。
    - `convert_office`：第四提交开关 `convert_office_to_pdf=true`。**旗标分区**见
      `mineru_dual` 模块 docstring：对现代 office 它是「转换」、对 legacy 是「放行」。
    - `fit_xlsx_width`：上传前 `.xlsx` 打印设置归一（只对渲染腿有意义：它保护可对齐性；
      原生腿读的是原始数据流，归一纯属浪费）。
    """

    label: str
    profile: str | None = None
    convert_office: bool = False
    fit_xlsx_width: bool = False


def _json_body(response: httpx.Response, *, what: str) -> dict:
    """把「对面回的压根不是 JSON」收敛成 502。

    网关错误页（HTML）、代理超时页都会走到这里；漏出去就是裸
    `json.JSONDecodeError` —— 编排层只看 `AppError`，会落成 500 且丢掉 task_id。
    与 `infra/fetch.py` 那条「畸形 Content-Length 不许漏裸 ValueError」同一类问题。
    """
    try:
        body = response.json()
    except ValueError as exc:  # json.JSONDecodeError
        raise ExternalServiceError(
            f"MinerU {what}的响应不是 JSON",
            detail={"status": response.status_code, "body": response.text[:200]},
        ) from exc
    if not isinstance(body, dict):
        raise ExternalServiceError(
            f"MinerU {what}的响应不是 JSON 对象",
            detail={"status": response.status_code, "type": type(body).__name__},
        )
    return body


async def _submit(
    client: httpx.AsyncClient,
    path: Path,
    *,
    backend: str,
    profile: str | None,
    convert_office: bool,
    fit_xlsx_width: bool,
) -> str:
    """提交并拿 task_id。实测成功码是 **202**（不是 200），故只按 `>= 400` 判失败。

    `convert_office` 是**第四个**提交开关，但**刻意不进 `_SUBMIT_FLAGS`**（那里是恒发集合）：
    它受 `JONEX_ANYTHING_MINERU_CONVERT_OFFICE` 控、默认关 —— 混进恒发集合等于让它永远开着，
    「默认关」这条契约会无声失效（不会报任何错，只是产物形状从 1436 项变成 1714 项）。
    关态**不发这个字段**（而不是发 `convert_office_to_pdf=false`）：这个字段的对侧语义只在
    开启方向上有实测，发 `false` 字面量的后果没人验过，而省掉它的代价是零。

    `fit_xlsx_width` 是**上传前预处理**开关（不是提交字段）：`.xlsx` 打印设置归一，
    见 `infra/office_normalize.py`。

    **上传路径分两条**（终审 Important #1）：归一**可能生效**（`wants_fit` = `.xlsx`
    且开关开）时才把文件整读进内存（zip 手术必须拿全量字节）→ 上传归一后字节；
    其余一切（非 `.xlsx` / 开关关 / native 腿 / `.xls`）保持**流式** —— 整读会把
    `fetch_max_bytes`（默认 512MiB）以内的任意大文件整份拉进堆、并同步卡事件循环，
    而 `_submit` 是**全媒体类型**的唯一上传路径。「是否适用」的判据单点在
    `office_normalize.wants_fit`（与 `maybe_fit_xlsx` 内部共用，不许两处各写一份）。
    """
    data = dict(_SUBMIT_FLAGS)
    if backend:
        data["backend"] = backend
    if convert_office:
        data["convert_office_to_pdf"] = "true"
    if profile:
        # 参数名保留 `preset`（Task 7 的接口），线上字段是 `profile`：
        # 实测发 `preset` 服务端 202 受理、静默忽略；发 `profile` 才校验（错名 400）。
        data["profile"] = profile
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    # 两条预处理都需要全量字节：
    #   ① `.xlsx` 打印设置归一（fit_xlsx_width）；
    #   ② office→PDF 渲染腿提交前，zip 条目名 `\` → `/`（LibreOffice 对反斜杠
    #      条目名报 `source file could not be loaded`，2026-10-20 真机）。
    #      ⚠ 判据**不能只看 `convert_office`**：渲染腿靠 `profile=office-to-pdf`
    #      触发，提交参数 `convert_office` 实测是 False；两者任一成立才归一，
    #      纯 native 腿保持流式（不整读）。
    needs_zip_names = wants_zip_normalize(path.name) and (
        convert_office or profile == OFFICE_TO_PDF_PROFILE
    )
    if wants_fit(path.name, fit_xlsx_width) or needs_zip_names:
        raw = path.read_bytes()
        if needs_zip_names:
            raw = maybe_normalize_zip_names(path.name, raw)
        payload = maybe_fit_xlsx(path.name, raw, enabled=fit_xlsx_width)
        handle: io.BufferedIOBase = io.BytesIO(payload)
    else:
        handle = path.open("rb")
    try:
        response = await client.post(
            _SUBMIT_PATH,
            files={"files": (path.name, handle, content_type)},
            data=data,
        )
    finally:
        handle.close()
    if response.status_code >= 400:
        raise ExternalServiceError(
            f"MinerU 提交失败：HTTP {response.status_code}",
            detail={"status": response.status_code, "body": response.text[:500]},
        )
    body = _json_body(response, what="提交")
    task_id = body.get("task_id")
    if not task_id:
        raise ExternalServiceError(
            "MinerU 提交响应里没有 task_id", detail={"body": response.text[:500]}
        )
    return str(task_id)


async def _poll(
    client: httpx.AsyncClient, task_id: str, *, timeout: float, poll_interval: float
) -> dict:
    """轮询到终态，返回**状态信封**（产物不在这里，见 `_fetch_result`）。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        response = await client.get(_STATUS_PATH.format(task_id=task_id))
        if response.status_code == 404:
            # 实测：未知 task_id 在状态与产物两个端点上都是 404 `{"detail":"Task not found"}`
            raise ExternalServiceError(
                "MinerU 不认识该 task_id",
                detail={"task_id": task_id, "status": response.status_code},
            )
        if response.status_code >= 400:
            raise ExternalServiceError(
                f"MinerU 状态查询失败：HTTP {response.status_code}",
                detail={"task_id": task_id, "status": response.status_code},
            )
        body = _json_body(response, what="状态查询")
        last_status = str(body.get("status", ""))
        state = last_status.lower()
        if state in _TERMINAL_STATES:
            return body
        if state in _FAILED_STATES:
            error_text = str(body.get("error") or body)[:300]
            raise ExternalServiceError(
                f"MinerU 解析失败：{error_text}" if error_text else "MinerU 解析失败",
                detail={"task_id": task_id, "error": str(body.get("error") or body)[:500]},
            )
        if loop.time() >= deadline:
            # `last_status` 是**排障的分水岭**：`_TERMINAL_STATES` 里只有 `completed`
            # 是真机实测的，其余同义字面量全是自造容差 —— 旧机跑官方 3.4.5，若它用的是
            # 别的字面量（真实历史：`preset` 被静默忽略过），这里会**空转满 600 秒**
            # 再报「超时」，把「状态字面量不认识」误报成「对面太慢」。
            # 不带出最后看到的原值，日志里就只剩一条「超时」，方向被彻底指错。
            raise ExternalServiceError(
                "MinerU 解析超时",
                detail={"task_id": task_id, "timeout": timeout, "last_status": last_status},
            )
        await asyncio.sleep(poll_interval)


async def _fetch_result(client: httpx.AsyncClient, task_id: str) -> bytes:
    """取产物 zip 的字节。

    路径自己拼、**不读**响应里给的绝对 `result_url`：那个 URL 是服务端按自己的
    视角写的（内网 IP/端口），照用会绕过调用方实际连的那个口（nginx `auth-proxy`、
    端口转发都在这条链上）。

    ⚠ **不再解析 JSON**：`response_format_zip=true` 之后这个端点回的是
    `application/zip`。没发那个开关时会回 JSON —— 而那种情况在这里表现为
    `_decode_zip` 的「不是合法 zip」，错误信息要能指向「是不是少发了开关」。
    """
    response = await client.get(_RESULT_PATH.format(task_id=task_id))
    if response.status_code >= 400:
        raise ExternalServiceError(
            f"MinerU 取产物失败：HTTP {response.status_code}",
            detail={
                "task_id": task_id,
                "status": response.status_code,
                "body": response.text[:500],
            },
        )
    return response.content


# zip 内条目形状：`{顶层目录}/{backend_dir}/…`。backend_dir 由服务端定
# （实测见过 `hybrid_auto` 与 `office` 两个值 —— **绝不硬编码**）。
_IMAGES_SEGMENT = "/images/"
_CONTENT_LIST_SUFFIX = "_content_list.json"
# 观测两件套的成员名：`{stem}.md` / `{stem}_middle.json`。探针实测（2026-10-14）形状是
# `{stem}/auto/{stem}_middle.json` —— **带目录前缀**，故一律按**后缀**匹配、
# 不假定 zip 根层（`_decode_zip` 里逐字用 `endswith`）。
_MD_SUFFIX = ".md"
_MIDDLE_SUFFIX = "_middle.json"
# ⚠ `{stem}_content_list_v2.json` 天然不匹配 `_middle.json`，无需额外排除 ——
# 同 `_CONTENT_LIST_SUFFIX` 那条注释的纪律：别把后缀放宽。


def _decode_zip(
    payload: bytes, *, media_kind: MediaKind
) -> tuple[list[dict] | dict, dict[str, bytes], bytes | None, bytes | None, dict | None]:
    """从产物 zip 里解出
    `(content_list, {img_path: bytes}, converted_pdf, md, middle_json)`。

    `content_list` 的**形状由 `media_kind` 定**（实测两套，2026-10-09 对
    `127.0.0.1:20490` 直读 zip 核对过）：

    - `document`：`{顶层}/{backend_dir}/{stem}_content_list.json` 是 **list**；
    - `av`：`{顶层}/video/{stem}_content_list.json` 是 **VideoResult（dict）** ——
      同一次视频解析还伴生 `{stem}_content_list_v2.json`（天然不匹配下面的后缀）。

    交叉出现（av 给 list / document 给 dict）都按「对面契约变了」报 502 不猜：
    修前 av 收到的就是那句「MinerU 产物里没有 content_list 数组」，上传 .mp4 必 FAILED。

    `converted_pdf` 只认 `/_converted/` 段下的 `.pdf`（实测形状
    `{顶层目录}/_converted/{stem}.pdf`，**不在 backend_dir 下**）；没有 = `None`
    （原生腿 zip 就是没有它）。多个 = 502 不猜。成员坏掉 = 502（与 content_list /
    图片两个调用点同一档：裸 `BadZipFile`/`zlib.error` 会绕过错误分类法落成 500）。

    `md` 与 `middle_json` 是**观测两件套**（`ParseResult` 两个新字段）：按后缀
    （`_MD_SUFFIX` / `_MIDDLE_SUFFIX`）在**全 zip** 里匹配 —— 探针实测成员带目录前缀
    （`{stem}/auto/{stem}_middle.json`），**不假定根层**。**缺失 = `None`、不报错**：
    「对面没发」与「旧部署不认 `return_middle_json`」都是正常态（它们是观测物料，
    不是正确性的一部分 —— 与 content_list「漏发就炸」是**两条不同的纪律**）；
    但「对面产物坏了」仍是 502 那一档：多个 = 502 不猜、成员坏 = 502、
    middle.json 不是合法 JSON 对象 = 502（与上面各调用点同一档）。
    页数消费方注意：真页数 = `len(middle_json["pdf_info"])`（**按页的 list**），
    `None` 就报 `None`，不许回落到 `max(page_idx)+1`。

    `img_path` 的键就是 content_list 里那一列的原值（`images/{sha}.jpg`）——
    **不要把顶层目录拼进去**：调用方拿它在同一字典里查图，键形状越简单越难错。

    ⚠ **顶层目录一律从 zip 条目推导，不拿 `path.stem` 去拼**：实测中文文件名经
    multipart 上来会变成 mojibake（`成都宏科电子科技有限公司` →
    `³É¶¼ºê¿Æµç×Ó¿Æ¼¼ÓÐÏÞ¹«Ë¾`），zip 里的目录名是服务端那一份。
    单文件上传恒只有一个顶层目录；多顶层目录 = 对面契约变了，报 502 不猜。
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ExternalServiceError(
            "MinerU 产物不是合法 zip",
            detail={"head": payload[:32].hex()},
        ) from exc

    names = archive.namelist()
    tops = {name.split("/", 1)[0] for name in names if "/" in name}
    if len(tops) != 1:
        raise ExternalServiceError(
            "MinerU zip 的顶层目录不唯一（单文件上传不该如此）",
            detail={"tops": sorted(tops)[:10]},
        )

    # `{stem}_content_list_v2.json` **天然不匹配**这个后缀（它以 `_list_v2.json` 结尾），
    # 不需要额外的排除条件 —— 但别"顺手"把后缀放宽成 `_content_list`。
    cl_names = [n for n in names if n.endswith(_CONTENT_LIST_SUFFIX)]
    if not cl_names:
        # 漏发 `return_content_list=true` 时就是这里炸（键根本不存在）
        raise ExternalServiceError(
            "MinerU 产物 zip 里没有 content_list.json",
            detail={"entries": sorted(names)[:20]},
        )
    try:
        raw = archive.read(cl_names[0])
    except (zipfile.BadZipFile, zlib.error) as exc:
        # **中央目录完好、成员坏掉**的 zip：`ZipFile(...)` 那一步不会报（它只读中央
        # 目录），炸在这一步 —— 而它是真机上传截断 / 对面磁盘写坏时的真实现象。
        # 漏出去就是裸 `BadZipFile` / `zlib.error`：编排层只看 `AppError`，会落成
        # 500 且丢掉 task_id，而它其实是**对面产物坏了**（502 那一档）。
        raise ExternalServiceError(
            "MinerU 产物 zip 里 content_list 读不出来（成员损坏）",
            detail={"entry": cl_names[0], "error": str(exc)},
        ) from exc
    try:
        content_list = json.loads(raw)
    except ValueError as exc:
        raise ExternalServiceError(
            "MinerU 产物的 content_list 不是合法 JSON",
            detail={"head": raw[:200].decode("utf-8", "replace")},
        ) from exc
    if media_kind == "av":
        # 视频 fork 的 VideoResult：键（实测）= type / source / duration /
        # timeline_mode / video_mode / summary / chapters / segments / slides /
        # keyframe_ocr / errors。深一层校验（`type == "video"`、三组齐不齐）
        # 不在这里做 —— 提取器按分组各自容错（缺组跳过、非 list 跳过），
        # 传输层只负责「形状对得上 media_kind」。
        if not isinstance(content_list, dict):
            raise ExternalServiceError(
                "av 产物的 content_list 不是 VideoResult（dict）",
                detail={"type": type(content_list).__name__},
            )
    elif not isinstance(content_list, list):
        raise ExternalServiceError(
            "MinerU 产物里没有 content_list 数组",
            detail={"type": type(content_list).__name__},
        )

    images: dict[str, bytes] = {}
    for name in names:
        if _IMAGES_SEGMENT in name:
            # 键 = `images/{sha}.{ext}`，与 content_list 的 `img_path` 逐字对应
            try:
                images[name[name.index(_IMAGES_SEGMENT) + 1 :]] = archive.read(name)
            except (zipfile.BadZipFile, zlib.error) as exc:
                # 与上面 content_list 同一档：成员坏掉 = 对面产物坏了（502），
                # 不是「我们内部出错」（500）。少一张图不报的话，富化段会给它记一个
                # `no_image`，而那个计数**分不出**「这张图本来就没有」与「图坏了」。
                raise ExternalServiceError(
                    "MinerU 产物 zip 里的图片读不出来（成员损坏）",
                    detail={"entry": name, "error": str(exc)},
                ) from exc

    # **声明的图与解出的图必须对得上**：`content_list` 里有带 `img_path` 的项、
    # 结果一张图都没解出来 ⇒ 对面**漏发了 `return_images`**（或 zip 里没有 images 段）。
    # 不回退、不静默：这种「少一块」的产物会让**每一张图**都在富化段落成 `no_image`，
    # 而任务照样 SUCCEEDED、计数看着像「这份文档本来就没有图」—— 正是 spec §6.1
    # 那四组对照里最难查的一种（四个开关缺哪个都只是"少一块"，没有任何一处报错）。
    # （只对 document 成立：av 的图引用在 `slides[].image` /
    # `keyframe_ocr.keyframes[].image_path`（键名与 `img_path` 不同），且今天没有任何
    # 消费方 —— 资产 / 富化都按 image/chart span 键控，av 三类 span 不在此列。
    # 拿它做判据只会在对面少发图时误杀一份照跑不误的产物。）
    declared = (
        {
            item["img_path"]
            for item in content_list
            if isinstance(item, dict)
            and isinstance(item.get("img_path"), str)
            and item["img_path"]
        }
        if isinstance(content_list, list)
        else set()
    )
    if declared and not images:
        raise ExternalServiceError(
            "MinerU 产物 zip 里有 content_list 声明的图，却一张都没解出来"
            "（漏发 return_images？）",
            detail={
                "declared": sorted(declared)[:10],
                "entries": sorted(names)[:20],
            },
        )

    # `_converted` PDF（双路提案 §5 落地清单 4）：渲染腿产物 —— 落到平台存储供
    # KB 查看器读（`build_preview_key`）；原生腿没有这个条目，None 是正常态。
    pdf_names = [
        name for name in names
        if "/_converted/" in name and name.lower().endswith(".pdf")
    ]
    if len(pdf_names) > 1:
        raise ExternalServiceError(
            "MinerU zip 里有多个 _converted PDF（单文件上传不该如此）",
            detail={"entries": sorted(pdf_names)[:10]},
        )
    converted_pdf: bytes | None = None
    if pdf_names:
        try:
            converted_pdf = archive.read(pdf_names[0])
        except (zipfile.BadZipFile, zlib.error) as exc:
            # 与 content_list / 图片同一档：对面产物坏了 = 502，不是 500。
            raise ExternalServiceError(
                "MinerU 产物 zip 里的 _converted PDF 读不出来（成员损坏）",
                detail={"entry": pdf_names[0], "error": str(exc)},
            ) from exc

    # md（证据展示）与 middle.json（真页数）—— 观测两件套，见 `_SUBMIT_FLAGS` 里
    # `return_middle_json` 的注释与 `ParseResult` 两个字段的注释。
    # **缺失 = None 不报错**（对面没发 / 旧部署不认开关，都是正常态）—— 别把上面
    # content_list 那句「漏发就炸」的纪律复制过来；但**坏成员 / 坏 JSON 仍是 502**：
    # 「对面产物坏了」与「对面没发」是两回事，不许混成一档。
    md: bytes | None = None
    md_names = [name for name in names if name.endswith(_MD_SUFFIX)]
    if len(md_names) > 1:
        raise ExternalServiceError(
            "MinerU zip 里有多个 md（单文件上传不该如此）",
            detail={"entries": sorted(md_names)[:10]},
        )
    if md_names:
        try:
            md = archive.read(md_names[0])
        except (zipfile.BadZipFile, zlib.error) as exc:
            # 与 content_list / 图片 / _converted 同一档（各有独立调用点，分开钉住）。
            raise ExternalServiceError(
                "MinerU 产物 zip 里的 md 读不出来（成员损坏）",
                detail={"entry": md_names[0], "error": str(exc)},
            ) from exc

    middle_json: dict | None = None
    middle_names = [name for name in names if name.endswith(_MIDDLE_SUFFIX)]
    if len(middle_names) > 1:
        raise ExternalServiceError(
            "MinerU zip 里有多个 middle.json（单文件上传不该如此）",
            detail={"entries": sorted(middle_names)[:10]},
        )
    if middle_names:
        try:
            raw_middle = archive.read(middle_names[0])
        except (zipfile.BadZipFile, zlib.error) as exc:
            raise ExternalServiceError(
                "MinerU 产物 zip 里的 middle.json 读不出来（成员损坏）",
                detail={"entry": middle_names[0], "error": str(exc)},
            ) from exc
        try:
            middle_json = json.loads(raw_middle)
        except ValueError as exc:
            raise ExternalServiceError(
                "MinerU 产物的 middle.json 不是合法 JSON",
                detail={"head": raw_middle[:200].decode("utf-8", "replace")},
            ) from exc
        if not isinstance(middle_json, dict):
            # `pdf_info` 的容身处没了 = 对面契约变了（同 content_list 的形状闸：
            # 合法 JSON 但形状不对 —— 报 502 不猜；裸 `.get()` 会落成同型故障）。
            raise ExternalServiceError(
                "MinerU 产物的 middle.json 不是 JSON 对象",
                detail={"type": type(middle_json).__name__},
            )

    return content_list, images, converted_pdf, md, middle_json


async def parse_leg(
    path: Path,
    *,
    leg: ParseLeg,
    media_kind: MediaKind,
    base_url: str,
    timeout: float,
    poll_interval: float,
    backend: str = "",
    preset: str | None = None,
    api_key: str = "",
) -> ParseResult:
    """按一条**显式腿**解析本地文件（双路提案 §2.1 的公共底座）。

    `parse_file` 是它的单腿薄壳（label `single`）；`mineru_dual.parse_sheet` 用
    它并行发两条腿。`leg` 里的 `profile` / `convert_office` / `fit_xlsx_width`
    就是三个真实提交面参数 —— 本函数**不做任何档位翻译**（翻译只发生在
    `parse_file` 那一层；双路两腿的腿参数由 `plan_sheet_legs` 直接定形）。

    `preset` **只进日志**（`mineru_task_submitted` 那条）：双路模式下没有 preset
    可翻，但「这一次提交是按哪套口径跑的」必须能从日志里读出来（同 `_submit`
    的注释：档位被服务端静默忽略是真实发生过的故障）。
    """
    if not base_url.strip():
        raise ExternalServiceError(
            "JONEX_ANYTHING_MINERU_BASE_URL 未配置 —— 无法解析",
            detail={"field": "mineru_base_url"},
        )
    try:
        # `timeout` / `api_key` 一路传到 HTTP 客户端（不只是 `_poll` 的截止时间），
        # 见 `_new_client`
        async with _new_client(
            base_url.rstrip("/"), timeout, api_key=api_key
        ) as client:
            task_id = await _submit(
                client,
                path,
                backend=backend,
                profile=leg.profile,
                convert_office=leg.convert_office,
                fit_xlsx_width=leg.fit_xlsx_width,
            )
            # 实际发出去的档位与腿要落日志：实测「档位被服务端**静默忽略**」是真实发生过的
            # 故障（`preset` 字段名错时 202 受理、不报错、悄悄按默认跑）—— 不记下来，
            # 这类问题在日志里没有任何痕迹，只能靠猜。`preset` 与 `profile` **两个都记**：
            # 只见其一，就分不清「翻译对了」与「翻译没发生」；`leg` 是双路模式下
            # 「这两笔提交分别是谁」的唯一锚点。
            logger.info(
                "mineru_task_submitted",
                task_id=task_id,
                file=path.name,
                backend=backend,
                preset=preset,
                leg=leg.label,
                profile=leg.profile,
                # 「这次解析是按哪套口径跑的」不能只从产物形状倒推：开关开着时
                # item 数/类型分布都变了，事后拿一份产物是分不清「开关开了」与
                # 「对面上新版本了」的。这一行是这类排障唯一的锚点。
                convert_office=leg.convert_office,
                fit_xlsx_width=leg.fit_xlsx_width,
            )
            await _poll(client, task_id, timeout=timeout, poll_interval=poll_interval)
            payload = await _fetch_result(client, task_id)
            content_list, images, converted_pdf, md, middle_json = _decode_zip(
                payload, media_kind=media_kind
            )
    except httpx.HTTPError as exc:
        # 连不上 / 超时 / 传输中断：与 `infra/fetch.py` 同一口径，502 而不是 500
        raise ExternalServiceError(
            f"MinerU 请求失败：{exc}", detail={"base_url": base_url}
        ) from exc
    except OSError as exc:
        # 本地这一侧的问题（文件在两次重试之间被删、权限不够、路径是目录……），
        # 但同样**不该落成 500**：`path.open("rb")` 的裸 `FileNotFoundError` /
        # `PermissionError` 会绕过整套错误分类法（编排层只看 `AppError`），
        # 而它和「对面解析崩了」在排查上是两条完全不同的方向 —— 带出本地路径。
        raise ExternalServiceError(
            "MinerU 客户端读本地文件失败",
            detail={"path": str(path), "error": f"{type(exc).__name__}: {exc}"},
        ) from exc
    logger.info(
        "mineru_task_completed",
        task_id=task_id,
        leg=leg.label,
        # av 产物是 dict：`len()` 会给「11 个键」这种数，把它伪装成「11 项内容」——
        # 数不出项数就记 None（形状另看 `content_list_type`）。
        items=len(content_list) if isinstance(content_list, list) else None,
        content_list_type=type(content_list).__name__,
        images=len(images),
        converted_pdf=converted_pdf is not None,
        # 观测两件套的到达情况：`False` = 对面没发 / 旧部署不认 `return_middle_json`
        # （都是正常态，不是错误）—— 但它决定「页产出率」有没有分母，
        # 静默失效时这是唯一的日志锚点。
        md=md is not None,
        middle_json=middle_json is not None,
        media_kind=media_kind,
    )
    return ParseResult(
        content_list=content_list,
        media_kind=media_kind,
        images=images,
        converted_pdf=converted_pdf,
        md=md,
        middle_json=middle_json,
    )


async def parse_file(
    path: Path,
    *,
    preset: str | None,
    media_kind: MediaKind,
    base_url: str,
    timeout: float,
    poll_interval: float,
    backend: str = "",
    convert_office: bool = False,
    fit_xlsx_width: bool = True,
    api_key: str = "",
) -> ParseResult:
    """解析一份本地文件（**单腿**，leg label `single`）—— `parse_leg` 的薄壳。
    视频按后缀由 MinerU 侧自动分派，本函数不判后端。

    `preset` 是**平台 KB 的解析器档位名**（不是线上字段），经 `resolve_mineru_profile()`
    翻成 MinerU 的 `profile`；`backend` 是载荷后端，与档位**互不相干**。两者都留空
    就是「全用服务端默认」。

    `convert_office`（默认 `False`）＝ Office 先转 PDF 再解析，来源是
    `JONEX_ANYTHING_MINERU_CONVERT_OFFICE`。`fit_xlsx_width`（默认 `True`）＝
    `.xlsx` 上传前「打印设置归一」，来源是 `JONEX_ANYTHING_MINERU_XLSX_FIT_WIDTH`。
    （两段背景的完整原文见 git 历史 —— 薄壳化前的 `parse_file` 注释原样保留在提交 diff 里。）

    行为与薄壳化之前**提交与翻译逐字节相同**：档位翻译、提交字段全在 `parse_leg`
    里原样执行，本函数只负责把「平台档位名 + 两个开关」翻成一条 `single` 腿；
    **日志字段有增**（`mineru_task_submitted` 的 `leg`、`mineru_task_completed` 的
    `leg` / `converted_pdf` —— 双路两腿的归属与产物形状锚点）。
    """

    leg = ParseLeg(
        label="single",
        profile=resolve_mineru_profile(preset),
        convert_office=convert_office,
        fit_xlsx_width=fit_xlsx_width,
    )
    return await parse_leg(
        path,
        leg=leg,
        media_kind=media_kind,
        base_url=base_url,
        timeout=timeout,
        poll_interval=poll_interval,
        backend=backend,
        preset=preset,
        api_key=api_key,
    )
