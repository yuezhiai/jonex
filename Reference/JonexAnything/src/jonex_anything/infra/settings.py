"""环境配置。

env 前缀 JONEX_ANYTHING_。`api_key` 为空时构造失败 —— 服务不允许无鉴权模式启动。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings

# 占位值：部署模板里常见、**看起来像配了**、实则谁也挡不住 —— 与空值同款 fail-fast。
_PLACEHOLDER_API_KEYS = frozenset({"change-me"})


class Settings(BaseSettings):
    model_config = {
        "env_file": ".env",
        "env_prefix": "JONEX_ANYTHING_",
        "extra": "ignore",
        "populate_by_name": True,
    }

    api_key: str = ""
    database_url: str = (
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/jonex_anything"
    )
    # /spans:batch 单次请求的最大 items 数（防滥用）
    batch_max_items: int = 200
    # 取原始文件的下载上限（spec §5.2）：超限即失败，不把磁盘写满
    fetch_max_bytes: int = 536_870_912
    # 单次下载的请求超时（秒）
    fetch_timeout: float = 60.0
    # 容器内并发摄取的任务数（解析是重活，别把 GPU 排爆）
    ingest_max_concurrency: int = 2
    log_level: str = "INFO"
    # MinerU 自建服务（spec §5.2）。空串 = 未配置，摄取任务会在第一步明确失败
    mineru_base_url: str = ""
    # 入站鉴权（2026-10-28）：125 的 20490 由 nginx auth-proxy 校验 Bearer key。
    # 空串 = 不发 Authorization 头（兼容未加鉴权的旧端点）。
    mineru_api_key: str = ""
    mineru_timeout: float = 600.0
    mineru_poll_interval: float = 3.0
    # 透传给 MinerU 的 backend（空 = 用服务端默认）
    mineru_backend: str = ""

    # ── 乙阶段：语义档（spec §4.4 / §4.5）──────────────────────────────
    # **只控乙（④ 语义档）**。甲（`text_level` 真值判据 + 噪声门修正）**不受任何
    # env 控制** —— 它是正确性修正、不是可选增强；回滚走迁移 `0006` downgrade +
    # 代码回退。⇒ **`SEMANTIC_ENABLED=false` ≠ 「等价于当前行为」**（甲仍在生效）。
    # 共享一个开关会让「语义出问题」的处置动作顺手关掉正确性修正（spec §4.5）。
    semantic_enabled: bool = False
    semantic_base_url: str = ""
    semantic_model: str = ""
    semantic_api_key: str = ""
    # **单批**的网关预算（秒）。总耗时是 `ceil(units / batch_size) × 本项`，所以
    # 它单独一项**界不住整篇** —— 界由下面的 `semantic_total_timeout` 给。
    semantic_timeout: float = 60.0
    semantic_batch_size: int = 256
    # **整篇文档**的总预算（秒）：`semantic_timeout` 是每批的，网关「变慢但没挂」时
    # 整篇耗时随 unit 数线性放大（`semantic_max_units=20000` / `batch_size=256`
    # ⇒ 79 批 ⇒ 最坏 ≈ 79 分钟）。而这两条路都占着别人的资源：rebuild 那条在
    # `pg_advisory_xact_lock` **之内**跑（`service/rebuild.py` 的 docstring 明说有意为之），
    # ingest 那条占着 `ingest_max_concurrency` 的名额。超了整篇弃用
    # （`semantic_embedding_unavailable`，**已有分类**）。初值取 600s = 与
    # `mineru_timeout` 同量级：正常路径远用不到它，它只管「慢而不挂」这一档。
    semantic_total_timeout: float = 600.0
    # 切点阈值 = percentile(scores, P)。初值 25 见 spec §7 未决点 3，**待语料校准**。
    semantic_percentile: float = 25.0
    # 规模上下限，初值见 spec §7 未决点 4，**待实测校正**。
    semantic_min_units: int = 8
    semantic_max_units: int = 20000

    # ── VLM（P3b 富化段，spec §5.12）────────────────────────────────────
    # 富化段（`service/modality.py`）唯一会读的一组配置。
    # `base_url` / `model` 为空时**富化段明确失败**，不静默跳过 ——
    # 「配错了」与「有意不富化」必须在任务行上可区分（后者走 `modality_enrich`）。
    vlm_base_url: str = ""
    vlm_model: str = ""
    vlm_api_key: str = ""
    vlm_timeout: float = 60.0
    vlm_concurrency: int = 4
    # 瞬时抖动重试一次；**不做长退避** —— 富化本身可重跑（spec §5.9）
    vlm_max_retries: int = 1

    # ── ASR（A11，音频转写：spec §4.9）──────────────────────────────────
    # `base_url` / `model` 为空时**音频任务明确失败**（`infra/asr.py` 响亮抛），
    # 文档 / 视频不受影响 —— 同 `mineru_base_url` 的「空 = 未配置」口径；
    # 不做启动期校验（一个没用的端点不该挡住整个服务启动）。
    asr_base_url: str = ""
    asr_api_key: str = ""
    asr_model: str = "whisper-medium"
    # 长音频由服务端按 180s 分片并行、全局时间轴一次返回 ⇒ 预算要覆盖整段音频的
    # 转写时间（P1 实测：220s 音频一次请求拿全）。 [默认 1200s]
    asr_timeout: float = 1200.0
    # 瞬时抖动（网络错误 / 5xx）重试次数；4xx 与本地畸形配置不重试。
    asr_max_retries: int = 1

    # ── P3b 模态层开关（spec §5.12）─────────────────────────────────────
    # 富化段总闸。**资产段不受它控制** —— 否则图就不落对象存储，
    # 富化从此再也重跑不了（富化必须能「不重解析」重跑，spec D3）。
    modality_enrich: bool = True
    # 资产段总闸（与旧链路 RAG_ASSET_UPLOAD_ENABLED 同名同义）
    asset_upload_enabled: bool = True
    # Office 是否先转 PDF 再解析。默认 False = 保持 P3a 既有行为：
    # 开着上线等于把「存量解析形状的改变」混进一次切换（spec §5.11 / D8）。
    mineru_convert_office: bool = False
    # `.xlsx` 提交 MinerU 前做「打印设置归一」（按宽度适页，`infra/office_normalize.py`）。
    # office 一律先转 PDF（span 支持），未设适页的宽表会被 LibreOffice 按**列**分页
    # 切成多张各带表头的「表」—— MinerU 跨页合并只做纵向、合不回来（2026-10-04 实测：
    # TCE 阈值表 96 条目/89 表 → 归一后 30/29，目标 sheet 由 3 张列片段恢复为 1 张完整表）。
    # 默认 True；归一失败 fail-open（WARN + 原字节，不阻断解析）。
    mineru_xlsx_fit_width: bool = True
    # ── 表格双路解析（spec 2026-10-04 提案 §5；落地清单 1/6）───────────────
    # 表格（.xlsx/.xlsm/.xls）解析路由：
    #   dual        原生腿（内容权威）+ 渲染腿（坐标/PDF）并行；合并件回填表级 bbox（默认）
    #   native_only 「省时单路」：跳渲染腿 ⇒ 无 bbox、无 preview.pdf；内容不变
    #   render_only 回退档：现行纯渲染单腿（与历史逐字节同路）
    # ⚠ 旗标分区（实测，务必照此）：xlsx/xlsm 原生腿**不带** convert_office_to_pdf
    #   （对现代 office 它是「转换」）；.xls 原生腿**必须带**（对 legacy 是「放行」，
    #   不带对面 400）。分流落点在 `infra/mineru_dual.plan_sheet_legs`。
    mineru_sheet_parse_mode: Literal["dual", "native_only", "render_only"] = "dual"
    # 渲染腿转换出的 PDF 落平台对象存储 preview.pdf 键
    # （`{prefix}/kb/{t}/{kb}/{doc}/preview.pdf`，KB `document_service.get_raw_location` 读它）。
    # 与资产段同档：best-effort，失败只记日志、不改任务结论。
    preview_upload_enabled: bool = True
    # ⚠ 六项 `vlm_*` 见上面的 VLM 段 —— 它们与上面三项同属 P3b，但由 **Task 7**
    # 落地（Task 7 的 `_vlm_config` 是第一个消费方、排在前面，照原计划由本任务负责
    # 会 `AttributeError`；2026-09-24 实施期订正为「**先落地的那一方负责**」）。
    # 此处不再重复一份，也不做别名。

    @field_validator("api_key")
    @classmethod
    def _require_api_key(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError(
                "JONEX_ANYTHING_API_KEY 未配置 —— 服务不允许无鉴权模式启动"
            )
        # 占位值看起来「配了」，实际与空串同款无人把门（模板照抄即上线）
        if v.strip() in _PLACEHOLDER_API_KEYS:
            raise ValueError(
                f"JONEX_ANYTHING_API_KEY 仍是占位值 {v.strip()!r} —— "
                "它与未配置等价（占位值不构成鉴权），必须先换成真实 key"
            )
        return v

    @model_validator(mode="after")
    def _validate_semantic_when_enabled(self) -> "Settings":
        """开了语义档就必须配齐端点、且参数在合法域内 —— **只在开关打开时**校验。

        「配错了」与「有意不开」必须可区分（`infra/vlm.py:62-67` 的同一条纪律）：
        开着闸却没接网关，语义档会 100% 落到 `semantic_embedding_unavailable`，
        表现为「功能永远不生效」而**没有任何启动期信号**。
        反过来，默认关闭时绝不能校验 —— 否则一个没启用的功能会把整个服务挡住。

        🔧 **`percentile` 的域校验（2026-09-27 补，来自 T2 评审）**：`linear_percentile`
        对**越界 p 不等价于 numpy**：`p < 0` 会取到 `ordered[-3]` 这类负索引、
        **静默返回错值**（照常算出阈值、照常切点，只是切错地方）；`p > 100` 则
        `IndexError`。两者都不该出现在 ingest 的热路径上 —— 在**启动期**响亮拦掉，
        比让它变成一批「看起来正常但位置不对」的切点便宜得多。
        """
        if not self.semantic_enabled:
            return self
        missing = [
            name
            for name, value in (
                ("JONEX_ANYTHING_SEMANTIC_BASE_URL", self.semantic_base_url),
                ("JONEX_ANYTHING_SEMANTIC_MODEL", self.semantic_model),
            )
            if not value.strip()
        ]
        if missing:
            raise ValueError(
                "SEMANTIC_ENABLED=true 但未配置 " + " / ".join(missing)
                + " —— 语义档会 100% 降级且无启动期信号"
            )
        if not (0.0 <= self.semantic_percentile <= 100.0):
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_PERCENTILE={self.semantic_percentile} "
                "超出 [0, 100] —— 越界的百分位会静默切在错误的位置上"
            )
        # 🔧 **上下限的关系也要校验**（2026-09-27 补，T5 实施者自陈缺口）：
        # `min_units > max_units` 时前置步**先撞下界**（`len(units) < min` 恒真于
        # 「低于 max 的所有情形」），语义档**永远不生效**，而所有计数都停在
        # `semantic_skipped_small` 上 —— 现象是「功能开了但没用」，配置错却没有任何启动期信号。
        if self.semantic_min_units > self.semantic_max_units:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_MIN_UNITS={self.semantic_min_units} 大于 "
                f"MAX_UNITS={self.semantic_max_units} —— 语义档会永远撞下界、静默不生效"
            )
        # 🔧 **下界必须 ≥ 1**（2026-09-27 补，T5 评审 Minor 2）：`min_units=0` 时下界那道
        # 闸**恒不成立** —— **空 unit 流**的文档会一路走到打分之后、拿到一个 provider
        # （`score_units([])` 回空 scores、连网络都不算），而 `pack_text_spans` 在
        # `not units` 时**先 `return []`**（`text_packer.py:265`）、从不咨询 provider
        # ⇒ `discarded` 停在 `False`、九项计数全 0：这次「没跑」与「跑了且成功」
        # 在计数上不可区分。挡在启动期，比留一个「只有配成 0 才会踩」的静默洞便宜。
        if self.semantic_min_units < 1:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_MIN_UNITS={self.semantic_min_units} 小于 1 —— "
                "下界那道闸会恒不成立：空 unit 流的文档会静默漏过降级计数"
            )
        # 🔧 **时间/批量三项的域校验**（2026-09-27 补，整支评审 §三）：`percentile` /
        # `min≤max` / `min≥1` 三道闸都在，这三项此前漏了 —— 而缺闸的后果都是
        # 「配置写错了却没有任何启动期信号」：
        #
        #   - `batch_size < 1`：被 `EmbeddingScorer.scores` 的 `max(1, …)` 兜住 ⇒
        #     **静默**按「一条 unit 一批」跑（N 条 unit = N 次网关往返），
        #     配的这个数永远不会生效；
        #   - `timeout <= 0`：httpx **构造期不拒**（实测 `-1.0` 能构造出客户端），
        #     坏值留到**请求期**——每一次调用都当场以超时结束（实测
        #     `httpx.ConnectTimeout`）⇒ 被归成 `semantic_embedding_unavailable`，
        #     与「网关真的连不上」**同一桶**：分不清是配置错还是网关挂了；
        #   - `total_timeout <= 0`：同上，且 `scores` 的预算闸会在第一批之前就判
        #     `budget <= 0` ⇒ 整篇恒降级；
        #   - `total_timeout < timeout`：单批预算被**架空** —— 每批只会拿到
        #     `min(每批, 剩余)` 里的「剩余」，配的 `SEMANTIC_TIMEOUT` 永不生效。
        #     这个组合**不是无意义的**（「每批最多 60s、整篇 30s 封顶」读得通），
        #     但那个「60」永远不生效 ⇒ 仍按配置错拦下，错误信息里给出**改法**。
        if self.semantic_batch_size < 1:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_BATCH_SIZE={self.semantic_batch_size} 小于 1 —— "
                "会被钳成 1（一条 unit 一批）：配置静默失效、网关往返数放大到 unit 数"
            )
        if self.semantic_timeout <= 0:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_TIMEOUT={self.semantic_timeout} 非正 —— "
                "每一次请求都会当场超时，语义档恒落到 semantic_embedding_unavailable"
                "（与「网关连不上」同一桶，分不清是配置错）"
            )
        if self.semantic_total_timeout <= 0:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_TOTAL_TIMEOUT={self.semantic_total_timeout} 非正 —— "
                "整篇的预算在第一批之前就判为用尽，语义档恒降级"
            )
        if self.semantic_total_timeout < self.semantic_timeout:
            raise ValueError(
                f"JONEX_ANYTHING_SEMANTIC_TOTAL_TIMEOUT={self.semantic_total_timeout} 小于 "
                f"SEMANTIC_TIMEOUT={self.semantic_timeout} —— 单批预算被架空："
                "每批只会拿到更小的「剩余预算」，配的每批预算永不生效。"
                "**改法**（两项一起改，改哪一项都行）：把 "
                f"JONEX_ANYTHING_SEMANTIC_TIMEOUT 调到 ≤ {self.semantic_total_timeout}，"
                f"或把 JONEX_ANYTHING_SEMANTIC_TOTAL_TIMEOUT 调到 ≥ "
                f"{self.semantic_timeout}（若本意就是「每批最多 "
                f"{self.semantic_timeout}s」，那要的是后者）"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
