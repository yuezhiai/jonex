# syntax=docker/dockerfile:1
# ============================================================
# Jonex Reasoner-Openllet — 独立 AGPL-3.0 推理服务（端口 8021）
# ============================================================
# 设计依据：docs/superpowers/specs/2026-10-30-tbox-reasoner-abox-design.md §6.12
#
# 多阶段：
#   1. Maven 阶段把 `reasoner/runners/openllet-runner` 打成 shaded jar；
#   2. Python 阶段复用平台 python-base + JRE，只装 openllet_service。
#
# AGPL 边界：Openllet 只存在于本镜像/本服务的 JVM 内；主 reasoner 只走
# HTTP，不链接 Openllet。镜像分发必须随附 runner 源码（见 runner LICENSE）。
# 只挂内网，compose 不发布宿主端口。
# ============================================================

ARG MAVEN_IMAGE=maven:3.9-eclipse-temurin-17
ARG PYTHON_BASE=jonex/python-base:local
FROM ${MAVEN_IMAGE} AS build

WORKDIR /build

COPY reasoner/runners/openllet-runner/pom.xml ./pom.xml
COPY reasoner/runners/openllet-runner/settings.xml ./settings.xml
COPY reasoner/runners/openllet-runner/src ./src

# 固定 Openllet 2.6.5 + OWL API 5.1.20（Maven Central）。产物固定命名
# `openllet-runner.jar`，运行期由 OPENLLET_RUNNER_JAR 指向它。
RUN --mount=type=cache,target=/root/.m2 \
    mvn -s /build/settings.xml -q -B -DskipTests package


FROM ${PYTHON_BASE} AS runtime

LABEL org.opencontainers.image.title="jonex-reasoner-openllet" \
      org.opencontainers.image.description="Openllet 2.6.5 runner service (AGPL-3.0)" \
      org.opencontainers.image.licenses="AGPL-3.0"

WORKDIR /app

# runner 是 JVM 进程；python-base 不含 JRE。
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    default-jre-headless \
    && rm -rf /var/lib/apt/lists/*

# 服务只需要平台内核（异常/响应/i18n 处理器）+ 本服务包。
COPY jonex_core/ ./jonex_core/
COPY reasoner/__init__.py ./reasoner/__init__.py
COPY reasoner/openllet_service/ ./reasoner/openllet_service/
# 与主 reasoner 共用 builtin 白名单（守卫第二道防线的唯一真源）
COPY reasoner/guards.py ./reasoner/guards.py
COPY reasoner/contracts.py ./reasoner/contracts.py
COPY reasoner/errors.py ./reasoner/errors.py
COPY --from=build /build/target/openllet-runner.jar /app/openllet-runner.jar

ENV PYTHONPATH=/app \
    OPENLLET_RUNNER_JAR=/app/openllet-runner.jar \
    OPENLLET_JAVA_BIN=java

EXPOSE 8021

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8021/health || exit 1

CMD ["uvicorn", "reasoner.openllet_service.app:app", "--host", "0.0.0.0", "--port", "8021"]
