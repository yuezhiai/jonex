#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""
Jonex 平台 - MCP Server 配置管理

从环境变量读取所有配置，不依赖 jonex_core。
使用纯 os.getenv 替代 pydantic Settings（避免 pydantic v1/v2 冲突）。

**单一入口约定**：除 ``crypto.py`` 里刻意独立的四个 env（``ENV`` /
``JWT_SECRET`` / ``MCP_KEY_SECRET`` / ``MCP_KEY_SECRET_LEGACY`` —— 安全守卫需要
在 Settings 存在之前就能独立评估）外，其余环境变量一律经本文件读取：

- 字符串用 ``_env_str``；
- 整数用 ``_env_int``（非法值降级并告警，**不在 import 期崩溃**）；
- 布尔用 ``_env_bool``。

启动期的配置守卫集中在 ``assert_startup_config``，由 ``app.py`` 在 import 期调用。
"""
import logging
import os

from crypto import is_production_env

logger = logging.getLogger("mcp.config")


def _env_str(name: str, default: str) -> str:
    """读取字符串型环境变量；缺失时回落默认值（不告警，空串是合法配置）。"""
    return os.getenv(name, default)


def _env_bool(name: str, default: bool, *, blank: bool | None = None) -> bool:
    """读取布尔型环境变量；缺失、非法时回落默认值并告警。

    接受 1/true/yes/on 与 0/false/no/off（大小写不敏感）。MCP 是入口服务，
    配置错误应降级而不是拒绝启动。

    ``blank`` 指定「显式设置为空串」时的取值；``None`` 表示按未配置处理。
    检索开关历史上的写法是 ``os.getenv(name, "true") in (...)``，空串会关闭
    开关；迁移到本函数时用 ``blank=False`` 保留该语义，避免把「显式留空」
    误判为「未配置」。
    """
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip().lower()
    if not raw:
        return default if blank is None else blank
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    logger.warning("%s=%r 不是布尔值，回落默认值 %s", name, raw, default)
    return default


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    """读取整数型环境变量；缺失、非法或越界时回落默认值并告警。

    MCP 是入口服务，配置错误应降级而不是拒绝启动。
    """
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        logger.warning("%s=%r 不是整数，回落默认值 %d", name, raw, default)
        return default
    if not minimum <= value <= maximum:
        logger.warning(
            "%s=%d 超出范围 %d-%d，回落默认值 %d",
            name, value, minimum, maximum, default,
        )
        return default
    return value


class Settings:
    """MCP Server 环境变量配置（全量单一入口）"""

    # 数据库连接
    DB_HOST: str = _env_str("DB_HOST", "localhost")
    # 端口非法（非整数 / 越界）只降级告警，不再 import 期 ValueError 崩溃。
    DB_PORT: int = _env_int("DB_PORT", 5432, minimum=1, maximum=65535)
    DB_USERNAME: str = _env_str("DB_USERNAME", "jonex")
    DB_PASSWORD: str = _env_str("DB_PASSWORD", "change-me")
    DB_NAME: str = _env_str("DB_NAME", "jonex")

    # 服务配置
    MCP_SERVER_PORT: int = _env_int("MCP_SERVER_PORT", 8002, minimum=1, maximum=65535)
    GATEWAY_URL: str = _env_str("GATEWAY_URL", "http://gateway:8000")
    # 空值会拒绝启动（见 assert_startup_config）；此处保留默认空串供模块独立导入。
    INTERNAL_API_KEY: str = _env_str("INTERNAL_API_KEY", "")
    # crypto.py 直读同名 env；此字段仅供观测/日志，不在鉴权路径上使用。
    JWT_SECRET: str = _env_str("JWT_SECRET", "")

    # 本体列式浏览单次跨库聚合上限：默认 20（与 /search/ontology 默认一致）。
    # 非法值（非整数 / 0 / 负数 / 超过 100）回落 20 并告警。
    ONTOLOGY_MAX_FANOUT_KBS: int = _env_int(
        "ONTOLOGY_MAX_FANOUT_KBS", 20, minimum=1, maximum=100
    )

    # 同 KB 多跳（D11）：深度上限与多 KB 整体截止时间。
    # 深度上限与 Gateway / capability 读取同名 env，部署调大需三处同步。
    ONTOLOGY_NEIGHBOR_DEPTH_MAX: int = _env_int(
        "ONTOLOGY_NEIGHBOR_DEPTH_MAX", 3, minimum=1, maximum=20
    )
    ONTOLOGY_MULTIHOP_DEADLINE_SECONDS: int = _env_int(
        "ONTOLOGY_MULTIHOP_DEADLINE_SECONDS", 25, minimum=1, maximum=120
    )

    # Jonex Wiki 列式浏览（4 个只读工具）
    # 开关只控制 MCP 暴露面：关闭后工具仍注册、参数校验/鉴权照常，但不调上游。
    WIKI_BROWSE_ENABLED: bool = _env_bool("WIKI_BROWSE_ENABLED", True)
    # 深度上限是**独立变量**，不回落 ONTOLOGY_NEIGHBOR_DEPTH_MAX。
    WIKI_BROWSE_DEPTH_MAX: int = _env_int(
        "WIKI_BROWSE_DEPTH_MAX", 3, minimum=1, maximum=20
    )
    # 单库上游调用超时；超时组进 errors。多库整体另有 deadline。
    WIKI_BROWSE_REQUEST_TIMEOUT_SECONDS: int = _env_int(
        "WIKI_BROWSE_REQUEST_TIMEOUT_SECONDS", 30, minimum=1, maximum=120
    )
    WIKI_BROWSE_DEADLINE_SECONDS: int = _env_int(
        "WIKI_BROWSE_DEADLINE_SECONDS", 60, minimum=1, maximum=180
    )

    # 检索原文收口（2026-12-02）：
    # - SEARCH_EXPOSE_RAW_URL=true 才会把对象存储预签名地址直给第三方；默认 false 收口；
    # - VIEW_TICKET_BIND_IP=true 时 read_source 票据绑发起端 IP，换网络即失效；
    # - DOWNLOAD_BASE_URL 为空时按本次请求的 Host/Proto 推导下载地址。
    SEARCH_EXPOSE_RAW_URL: bool = _env_bool("MCP_SEARCH_EXPOSE_RAW_URL", False)
    VIEW_TICKET_BIND_IP: bool = _env_bool("MCP_VIEW_TICKET_BIND_IP", True)
    DOWNLOAD_BASE_URL: str = _env_str("MCP_DOWNLOAD_BASE_URL", "")

    # 置信度收口（2026-12-07）：
    # - confidence 是本体的内部抽取指标，默认不向第三方暴露；
    # - 只作用于本体列式浏览三工具，检索响应（ontology_instances 等）不变；
    # - EXPOSE_CONFIDENCE=true 才恢复旧行为，仅影响展示，不影响检索与排序。
    EXPOSE_CONFIDENCE: bool = _env_bool("MCP_EXPOSE_CONFIDENCE", False)

    # 限流配置
    REDIS_URL: str = _env_str("REDIS_URL", "redis://redis:6379/0")

    # OpenKB 健康检查（Phase 11）
    OPENKB_HEALTH_URL: str = _env_str(
        "OPENKB_HEALTH_URL", "http://openkb:7566/health"
    )
    # jonex_wiki 健康检查（启动时探测；仅观测，不翻转 search_jonex_wiki 开关）
    # ⚠️ 目标是 B1 单容器 `jonex-wiki:8007`（引擎 + 能力同进程，见 deploy/docker-compose.yml）。
    #    旧默认值 `jonex-wiki-adapter:7567` 属已废弃的独立 adapter 架构，Docker DNS 里
    #    没有该别名 —— 用旧值启动必然 3 次重试全失败并持续告警（工具本身不会被禁用）。
    JONEX_WIKI_HEALTH_URL: str = _env_str(
        "JONEX_WIKI_HEALTH_URL", "http://jonex-wiki:8007/health"
    )

    # Wiki 检索 Feature Flag（原本散落在 tools.py 模块级 os.getenv）：
    # 只由环境变量控制，启动健康检查失败**不翻转**；关闭后工具仍注册，
    # 调用直接返回 -32000「暂未开放」，不调上游。
    # 显式留空按关闭处理：旧实现 os.getenv(...) in (...) 对空串即 False。
    SEARCH_LLMWIKI_ENABLED: bool = _env_bool(
        "SEARCH_LLMWIKI_ENABLED", True, blank=False
    )
    SEARCH_JONEX_WIKI_ENABLED: bool = _env_bool(
        "SEARCH_JONEX_WIKI_ENABLED", True, blank=False
    )

    # Wiki 检索链路单次上游超时（秒）：默认 360；原为调用期裸 float()，非法值会抛错。
    MCP_WIKI_SEARCH_TIMEOUT_SEC: int = _env_int(
        "MCP_WIKI_SEARCH_TIMEOUT_SEC", 360, minimum=1, maximum=3600
    )

    # 上传确认时的对象存储后端：跟随平台全局配置（cos / s3 / local）。
    # tools.py 只认 cos/s3，其余一律按 local 处理（业务归一在消费侧）。
    OBJECT_STORAGE_BACKEND: str = (_env_str("OBJECT_STORAGE_BACKEND", "local") or "local").strip().lower()


settings = Settings()


# ── 启动期配置守卫 ────────────────────────────────────────────────────────
# 本地开发逃生阀：显式设置后跳过全部配置校验。与
# ``crypto.ALLOW_INSECURE_JWT_SECRET`` 同理，故意不依赖 ENV 判定——生产严禁设置。
_ESCAPE_HATCH_ENV = "ALLOW_INSECURE_MCP_CONFIG"
_ESCAPE_HATCH_TRUE = frozenset({"1", "true", "yes", "on"})

# 仓库内曾公开过的值（与内核 ``jonex_core/common/security_guards.py`` 同政策）。
# MCP Server 零 jonex_core 依赖，故在此本地维护；内核名单变动时同步这里。
_INSECURE_INTERNAL_API_KEYS = frozenset(
    {
        "change-me-in-production",
        # 历史模板公开过网关键；被误用为 INTERNAL_API_KEY 时同属弱值。
        "jonex_test_gateway",
    }
)
_INSECURE_MCP_KEY_SECRETS = frozenset(
    {
        "your_jwt_secret_key_here_please_change_in_production",
        "your_jwt_secret_key_here_change_in_production_please_use_a_strong_secret",
    }
)
_INSECURE_DB_PASSWORDS = frozenset({"change-me"})


def _escape_hatch_enabled() -> bool:
    """本地开发逃生阀是否开启。"""
    return os.getenv(_ESCAPE_HATCH_ENV, "").strip().lower() in _ESCAPE_HATCH_TRUE


def assert_startup_config() -> None:
    """启动期配置守卫（fail-closed，带本地开发逃生阀）。

    两档判据（与 ``crypto.assert_secure_jwt_secret`` 及内核
    ``security_guards`` 同政策）：

    - **空值**：任何环境都拒绝启动 ——
      · ``INTERNAL_API_KEY`` 为空：所有工具调用在 Gateway ``/internal/*`` 处必然
        401，进程虽在跑但全功能不可用；
      · ``MCP_KEY_SECRET`` 为空：鉴权侧会静默回退 ``JWT_SECRET``，一旦写入侧
        （platform）使用独立盐，所有 ``yxm_`` Key 都验不过，且这种漂移只会在
        首次工具调用时暴露。
      两者都属于「启动即注定不可用」，区分环境没有意义。
    - **仓库内公开的弱默认值**：只有生产档（``ENV=prod`` / ``production``）
      拒绝启动，其余环境告警放行（非生产画像沿用公开值本就是预期；
      与 ``.env.mcp.example`` 的说明一致）。

    Raises:
        RuntimeError: 存在空值（任何环境），或生产档下仍为公开弱默认值。
    """
    if _escape_hatch_enabled():
        logger.warning(
            "%s 已启用，跳过启动期配置校验——仅限本地开发，生产环境严禁设置。",
            _ESCAPE_HATCH_ENV,
        )
        return

    key_secret = os.getenv("MCP_KEY_SECRET", "").strip()

    missing = []
    if not settings.INTERNAL_API_KEY.strip():
        missing.append("INTERNAL_API_KEY 未配置或为空")
    if not key_secret:
        missing.append("MCP_KEY_SECRET 未配置或为空")
    if missing:
        raise RuntimeError(
            "MCP Server 启动配置不安全，拒绝启动："
            + "；".join(missing)
            + "。INTERNAL_API_KEY 为空会让所有工具在 Gateway /internal/* 处 401；"
            "MCP_KEY_SECRET 为空会让鉴权侧静默回退 JWT_SECRET，与写入侧"
            "（platform 服务）盐不一致时所有 yxm_ Key 校验失败。"
            "请在 deploy/.env.mcp 中设置这两个值（MCP_KEY_SECRET 须与 platform 侧"
            "deploy/.env 同值）；若确需在本地开发沿用缺省配置，"
            f"显式设置 {_ESCAPE_HATCH_ENV}=1。"
        )

    weak = []
    if settings.INTERNAL_API_KEY.strip() in _INSECURE_INTERNAL_API_KEYS:
        weak.append("INTERNAL_API_KEY 仍为仓库内公开的默认值")
    if key_secret in _INSECURE_MCP_KEY_SECRETS:
        weak.append("MCP_KEY_SECRET 仍为仓库内公开的默认值")
    if settings.DB_PASSWORD in _INSECURE_DB_PASSWORDS:
        weak.append("DB_PASSWORD 仍为仓库内默认弱口令")
    if not weak:
        return

    message = (
        "；".join(weak)
        + "。请通过 deploy/.env.mcp 覆盖为真实随机值"
        "（生成：python -c \"import secrets;print(secrets.token_urlsafe(48))\"）。"
    )
    if is_production_env():
        raise RuntimeError(f"{message}（生产档 ENV=prod，拒绝启动）")
    logger.warning(
        "启动期配置守卫已跳过（ENV=%s，非生产档，只告警不拦）：%s"
        "⚠️ 若这是对外实例，请显式设置 ENV=prod —— 不设时这一层保护不会生效。",
        os.getenv("ENV", "").strip() or "<未设置>",
        message,
    )
