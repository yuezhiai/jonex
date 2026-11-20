-- ============================================================
-- 009 jonex_anything 独立数据库（建库，不是建 schema）
--
-- jonex-anything 容器按独立库设计（alembic 迁移 + advisory lock 都建在独立库连接上），
-- 库不存在时容器 CMD 的 `alembic upgrade head` 直接失败 ⇒ 容器崩溃循环。
-- 幂等：库已存在时 SELECT 返回零行，\gexec 无可执行语句。
-- 存量库（数据卷已存在）不会重跑本文件：make db-create-jonex-anything。
-- ============================================================



-- >>> 并入 009_jonex_anything_db.sql

-- 来源：migrations/009_jonex_anything_db.sql
-- ============================================================
-- Jonex平台数据库初始化 - jonex_anything 独立数据库
-- 版本: 008
-- ============================================================
-- jonex-anything 容器（B1：引擎 + Jonex Atomic Capability 同进程）不复用共享的
-- jonex 库，也不走「jonex 库内建 schema」模型（jonex-wiki 是那种）。
-- 引擎（Reference/JonexAnything/）按独立库设计：alembic 迁移与 advisory lock
-- 都建立在独立库的连接上，连接串见 deploy/.env.jonex_anything.example 的
-- JONEX_ANYTHING_DATABASE_URL（postgresql+asyncpg://jonex:change-me@postgres:5432/jonex_anything）。
-- 容器 CMD 为 `alembic upgrade head && python deploy/start_capability.py`，
-- 库不存在时 alembic 直接失败 → 容器硬启动失败（compose restart: unless-stopped
-- 会放大成崩溃循环）。故本库是**必须存在**的前置条件，不是可选优化。
--
-- ⚠ 执行时机：本目录挂载在 /docker-entrypoint-initdb.d，由 postgres 镜像的
--   entrypoint 在「数据卷全新初始化」时按文件名字母序执行一次；此后**永不重跑**。
--   全新部署：本脚本自动建库，无需人工干预。
--   存量部署（数据卷已存在）：本脚本不会生效，必须手工执行一次，见 deploy/README.md
--   「jonex-anything 独立库（jonex_anything）」一节，或直接：
--       make db-create-jonex-anything
-- ============================================================
-- 幂等写法：库已存在时 SELECT 返回零行，\gexec 无语句可执行 —— 不报错、不中断
-- 后续 initdb 脚本。裸 CREATE DATABASE 在库已存在时会报错，而 entrypoint 以
-- ON_ERROR_STOP=1 运行，会直接中断整个首次初始化。
-- （\gexec 是 psql 元命令：把上一条 SELECT 的每一行结果再当 SQL 执行；
--   CREATE DATABASE 不能进事务块，故不能用 DO 块代替。）
-- ============================================================

SELECT 'CREATE DATABASE jonex_anything'
WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = 'jonex_anything')\gexec
