# syntax=docker/dockerfile:1
# ============================================================
# Jonex Platform - 规则审查能力服务 Dockerfile
# 功能：独立部署 logic_engine 能力服务（business.logic_engine.v1）
# 说明：派生自共享基础镜像 python-base，只追加 jonex_core 与本能力代码。
#
# ⚠️ 刻意 **不** COPY capabilities/knowledge_base/：
# 知识库包的 __init__ 会聚合 20+ 服务模块，把文档/检索/对象存储整条实现链
# 拉进本镜像；本体语义解析走 knowledge-base 的内部 action（Sidecar /invoke），
# 不在进程内 import。新增依赖前先确认它不属于「知识库实现链」。
# ============================================================

ARG PYTHON_BASE=jonex/python-base:local
ARG CAPABILITY_NAME=logic_engine

FROM ${PYTHON_BASE} AS base

WORKDIR /app

# 复制核心框架
COPY jonex_core/ ./jonex_core/

# 复制能力代码（通过构建参数指定）
ARG CAPABILITY_NAME
COPY capabilities/${CAPABILITY_NAME}/ ./capabilities/${CAPABILITY_NAME}/

# 复制能力启动模板
COPY deploy/start_capability.py .

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# 能力服务统一启动入口：动态加载 capabilities/logic_engine 的能力类
CMD ["python", "start_capability.py"]
