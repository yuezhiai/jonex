# ============================================================
# JonexAnything 单容器（B1）：引擎 + Jonex Atomic Capability 同进程 pydantic v2 共存
# ============================================================
# 构建上下文：仓库根（docker-compose build context: ..）
# 引擎源码：Reference/JonexAnything/src；能力框架：jonex_core/
#
# B1 说明：引擎 jonex_anything 与 JonexAnythingCapability 在同一 pydantic v2 进程内运行，
# 适配器进程内 import jonex_anything 直接调 JonexAnythingApplication，不再有独立 adapter
# 容器 / HTTP 转调。启动的是 Jonex start_capability.py（/invoke + /health + 服务注册），
# 引擎随能力 initialize() 启动。与 jonex-wiki.Dockerfile 同构。
# ============================================================

FROM python:3.12-slim

# 构建源镜像开关：false=国内源（腾讯云 pip），true=国外官方源（pypi.org）
ARG USE_OVERSEAS_MIRROR=false
# 溯源标签（口径同 python-base.Dockerfile）
LABEL org.jonex.build.mirror="${USE_OVERSEAS_MIRROR}"

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DEFAULT_TIMEOUT=120
WORKDIR /app

# pip 源：国内=腾讯云镜像；国外=官方 PyPI
RUN if [ "$USE_OVERSEAS_MIRROR" = "true" ]; then \
        pip config set global.index-url https://pypi.org/simple; \
    else \
        pip config set global.index-url https://mirrors.cloud.tencent.com/pypi/simple \
        && pip config set global.trusted-host mirrors.cloud.tencent.com; \
    fi

# 引擎依赖（pydantic v2 生态）
COPY Reference/JonexAnything/pyproject.toml ./pyproject.toml
COPY Reference/JonexAnything/alembic.ini ./alembic.ini
COPY Reference/JonexAnything/src ./src
RUN pip install --no-cache-dir .

# tiktoken 离线词表 —— 用工程内 vendored 文件，构建期不联网。
#
# 原写法是构建期 `tiktoken.get_encoding('o200k_base')` 联网下载 BPE，并注明
# 「构建期必须有一次外网，这是已知代价」。2026-09-23 实测该代价在本机兑现为故障：
# docker build 容器无代理（~/.docker/config.json 无 proxies 段、宿主无 *_proxy），
# 直连下载源 openaipublic.blob.core.windows.net 在 TLS 握手阶段被 RST
# （ConnectionResetError 104），jonex-anything 镜像构建中断、make build 整体失败。
#
# 改法与 atomic-rag.Dockerfile 第 6.5 层、lightrag-source.Dockerfile builder 阶段一致：
# 文件名 = 源 URL 的 sha1（tiktoken 的缓存查找键，不可改），放进 TIKTOKEN_CACHE_DIR
# 即命中缓存、根本不会发起网络请求。运行时同样受益 —— 不内置时 tiktoken 退回
# /tmp/data-gym-cache，而 /tmp 随容器重建清空，每次启动都要重下 3.6 MB。
# 文件获取/更新与两个哈希的由来见 deploy/resources/tiktoken/README.md。
#
# 这一步不能省（本镜像即该引擎的生产部署形态）：漏了它，切片预算红线会从
# 「实测 token」静默退化为「经验字符系数」（见 tokenizer.py，D19），且只在运行时
# WARNING、构建期毫无提示。故连同 `test -n "$(ls -A ...)"` 一并保留。
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache
COPY deploy/resources/tiktoken/fb374d419588a4632f3f557e76b4b70aebbca790 /opt/tiktoken-cache/
RUN echo "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d  /opt/tiktoken-cache/fb374d419588a4632f3f557e76b4b70aebbca790" \
      | sha256sum -c - \
    && test -n "$(ls -A /opt/tiktoken-cache)"

# Jonex 能力框架最小依赖（不 pin pydantic/fastapi，与引擎 pydantic v2 共存）
COPY deploy/docker/jonex-anything-capability-requirements.txt /tmp/
RUN pip install --no-cache-dir -r /tmp/jonex-anything-capability-requirements.txt

# jonex_core 纯源码 + deploy(start_capability.py 与被 jonex_core 引用的配置)
COPY jonex_core/ ./jonex_core/
# 只搬运行时真正需要的：启动脚本 + 本体 tbox 兜底配置（ONTOLOGY_SCHEMA_FALLBACK_PATH）。
# 不再 `COPY deploy/ ./deploy/` —— 那会把 deploy/env/**（各画像的 DB 密码/JWT_SECRET/云凭据）
# 与各种 compose/env 文件一并烤进镜像层。
COPY deploy/start_capability.py ./deploy/
COPY deploy/config/ ./deploy/config/

# ⚠ SERVICE_ENDPOINT 必须显式写：默认会派生出 `atomic-jonex-anything`，与服务发现打架
# ⚠ SERVICE_PORT 避开 8007（jonex-wiki 与本项目自带的 docker-compose.yml 都占它）
ENV PYTHONPATH=/app \
    CAPABILITY_KIND=atomic \
    CAPABILITY_NAME=jonex_anything \
    JONEX_ANYTHING_INGEST_MAX_CONCURRENCY=15 \
    SERVICE_PORT=8008 \
    SERVICE_ENDPOINT=http://jonex-anything:8008

EXPOSE 8008

# alembic upgrade head：
#   `alembic.ini` 的 script_location = src/jonex_anything/storage/migrations 是**相对 cwd** 的路径，
#   WORKDIR 为 /app，而上一步的 `COPY Reference/JonexAnything/src ./src` 把迁移脚本留在了
#   /app/src/... —— 所以它找得到（`pip install .` 不删源码副本；site-packages 里那份是冗余的）。
#   env.py 只读 JONEX_ANYTHING_DATABASE_URL 环境变量（缺它才回落到 Settings，而 Settings 会
#   因缺 API key 直接抛错），由 compose 的 `env_file: .env.jonex_anything` 提供。
CMD ["sh", "-c", "alembic upgrade head && python deploy/start_capability.py"]
