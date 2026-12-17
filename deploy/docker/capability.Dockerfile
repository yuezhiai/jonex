# syntax=docker/dockerfile:1
# ============================================================
# Jonex Platform - 能力服务 Dockerfile（模板）
# 功能：独立部署单个能力服务
# 说明：本镜像派生自共享基础镜像 Python_Base（jonex/python-base:local），
#       公共前置层（腾讯源替换、apt 公共三件 gcc/libpq-dev/curl、
#       pip 源配置、requirements.txt 安装）均已在 base 中完成，此处
#       仅追加能力服务特有内容（ffmpeg 系统依赖 + 源码/能力代码）。
# 使用示例：
#   docker build -f capability.Dockerfile --build-arg CAPABILITY_NAME=knowledge_base -t jonex/knowledge-base:latest .
# ============================================================

ARG PYTHON_BASE=jonex/python-base:local
ARG CAPABILITY_NAME=knowledge_base

FROM ${PYTHON_BASE} AS base

# 能力名 ARG 必须在 stage 顶部声明，后面的条件 RUN（nodejs / chmod）才看得到它
ARG CAPABILITY_NAME

WORKDIR /app

ARG CAPABILITY_NAME
# PDF 原生文本读取只在知识库服务中使用。
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt,sharing=locked \
    apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg $(if [ "$CAPABILITY_NAME" = "knowledge_base" ]; then echo poppler-utils; fi) \
    && rm -rf /var/lib/apt/lists/*

# 代码工具沙箱（kind=code）：额外装 nodejs 以支持 javascript 脚本
RUN if [ "$CAPABILITY_NAME" = "code_runner" ]; then \
        apt-get update && apt-get install -y --no-install-recommends nodejs \
        && rm -rf /var/lib/apt/lists/*; \
    fi
# code_runner 以非 root 用户运行：宿主文件可能 600，确保源码可读
RUN if [ "$CAPABILITY_NAME" = "code_runner" ]; then chmod -R a+rX /app; fi

# 复制核心框架
COPY jonex_core/ ./jonex_core/

# 复制能力代码（通过构建参数指定）
COPY capabilities/${CAPABILITY_NAME}/ ./capabilities/${CAPABILITY_NAME}/

# W1.6：只有 knowledge-base 需要 Arrow IPC 序列化（查询结果契约 output="arrow"）。
# 三个理由不做进共享 requirements.txt：
#   1. pyarrow 的 wheel 约 30–40MB，会把所有后端镜像一起撑大；
#   2. 它是**可选**能力 —— 没装时契约回明确的 400（kind="format"），不会静默降级；
#   3. 版本跟 uv.lock 对齐（`pyproject.toml` 的 `arrow` extra 解析到同一版本）。
# 升级 pyarrow 时先 `uv lock`，再同步这里的 pin。
# xlrd 同属 KB 表格读取的必需依赖（.xls 语义发布）：requirements.txt 已声明，
# 这里条件补装是「只重建 KB 镜像、没重建 python-base」时的保险，避免再次漏装。
RUN if [ "$CAPABILITY_NAME" = "knowledge_base" ]; then \
        pip install --no-cache-dir --timeout 120 --retries 5 \
            "pyarrow==26.0.1" "xlrd>=2.0.1,<3.0.0"; \
    fi

# 复制能力启动模板
COPY deploy/start_capability.py .

# 健康检查
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# 暴露端口
EXPOSE 8000

# 启动能力服务
CMD ["python", "start_capability.py"]
