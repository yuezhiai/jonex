FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

# uv.lock 必须一起 COPY：镜像里的依赖集由锁文件决定，而不是构建时重新解析
COPY pyproject.toml uv.lock ./
COPY src ./src
COPY alembic.ini ./

# 用 `uv sync --frozen` 而不是 `uv pip install .` —— 后者会重新解析依赖，
# 装出来的版本集不必等于测试跑过的那一份（uv.lock）。`--frozen` 只读锁文件。
#
# 刻意不 COPY `.env`：它在 .gitignore 里，全新 clone / CI / 容器都没有它。
# 配置一律走环境变量（见 docker-compose.yml）。
RUN uv sync --frozen --no-dev --no-cache --python python3.12

# 让 `alembic` 与 `python` 直接命中 .venv，CMD 里无需 activate
ENV PATH="/app/.venv/bin:$PATH"

# tiktoken 首次取 o200k_base 需联网下载 BPE。构建期落进固定缓存目录，
# 运行时（可能无外网）就不会再拉 —— 拉不到会降级为字符预算（见 tokenizer.py）。
#
# `test -n "$(ls -A ...)"` 不能省：下载失败时 `get_encoding` 未必非零退出，
# 空缓存目录会让问题拖到运行时才暴露。**构建期必须有一次外网**，这是已知代价。
ENV TIKTOKEN_CACHE_DIR=/opt/tiktoken-cache
RUN python -c "import tiktoken; tiktoken.get_encoding('o200k_base')" \
    && test -n "$(ls -A /opt/tiktoken-cache)"

EXPOSE 8007

# `alembic upgrade head` 先建表再起服务。迁移只读 JONEX_ANYTHING_DATABASE_URL
# 环境变量（storage/migrations/env.py），缺它时才会回落到 Settings ——
# 而 Settings 会因缺 API key 直接抛错。故 compose 必须注入该变量。
CMD ["sh", "-c", "alembic upgrade head && python -m jonex_anything.main"]
