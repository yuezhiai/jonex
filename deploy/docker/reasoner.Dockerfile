# syntax=docker/dockerfile:1
# ============================================================
# Jonex Reasoner — TBox 权威编译服务（api + worker 同镜像）
# ============================================================
# 设计依据：docs/konclude-intergred/konclude-integration-roadmap.md
#           Phase 4.5.1（2026-10-28 定稿）
#
# 同一镜像两个进程，由 compose 用不同 command 区分：
#   reasoner-api     uvicorn reasoner.api.app:app --port 8020
#   reasoner-worker  python -m reasoner.worker.main
#
# 公共依赖（fastapi / pydantic v1 / sqlalchemy / asyncpg / boto3 / curl）
# 已在 python-base 里，这里只叠源码。
# ============================================================

ARG PYTHON_BASE=jonex/python-base:rebuild
FROM ${PYTHON_BASE} AS base

WORKDIR /app

# HermiT 真机需要 JRE。runner jar 由宿主机构建：
#   reasoner/runners/hermit-runner/build.sh
# 未构建时 registry 不注册 hermit（不会静默退回 fake）。
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    default-jre-headless \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# ABox realize 用 rdflib 合并 TBox/ABox；rebuild 基镜像不含它。
RUN pip install --no-cache-dir "rdflib>=7.0"

# 复用平台内核：Base / get_db_session / 异常处理器 / 响应信封。
COPY jonex_core/ ./jonex_core/
COPY reasoner/ ./reasoner/

# Konclude 官方发行版（49MB 静态二进制，不入库；构建前放到
# reasoner/runners/konclude/，见该目录 README）。
COPY reasoner/runners/konclude/ /opt/konclude/
RUN if [ -f /opt/konclude/Binaries/Konclude ]; then chmod +x /opt/konclude/Binaries/Konclude; fi

# ELK runner 依赖 jar（同样不入库，构建前放入 lib/）。
RUN if [ -f /app/reasoner/runners/elk-runner/target/elk-runner.jar ]; then \
        echo "elk runner present"; else echo "elk runner missing (engine not registered)"; fi

# 宿主 target/ 可能属于别的用户（无法覆盖）；优先使用 dist/ 里新构建的 jar。
RUN if [ -f /app/reasoner/runners/hermit-runner/dist/hermit-runner.jar ]; then \
        cp -f /app/reasoner/runners/hermit-runner/dist/hermit-runner.jar \
              /app/reasoner/runners/hermit-runner/target/hermit-runner.jar; \
        echo "hermit runner refreshed from dist/"; fi

ENV PYTHONPATH=/app \
    REASONER_HERMIT_JAVA_BIN=java \
    REASONER_HERMIT_JAR=/app/reasoner/runners/hermit-runner/target/hermit-runner.jar \
    REASONER_ELK_JAR=/app/reasoner/runners/elk-runner/target/elk-runner.jar \
    REASONER_ELK_CP=/app/reasoner/runners/elk-runner/lib/* \
    REASONER_KONCLUDE_BIN=/opt/konclude/Binaries/Konclude \
    REASONER_KONCLUDE_LIB=/opt/konclude/lib

EXPOSE 8020

# api 进程的健康检查；worker 在 compose 里覆盖为心跳判活
# （同一镜像里 worker 不监听 8020，沿用本检查会永远 unhealthy）。
HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8020/health || exit 1

CMD ["uvicorn", "reasoner.api.app:app", "--host", "0.0.0.0", "--port", "8020"]
