#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""
模型提供商 API Key 存量明文迁移脚本。

背景：`business_domain.model_providers.api_key_encrypted` 最早把请求体 `api_key`
原样写入，字段名与实际行为不符。服务侧已改为 `encrypt_secret()` 加密落库；本脚本
处理历史行：把「看起来不是 Fernet 密文」的值加密后写回。

判据：
  - NULL / 空串：跳过；
  - 形如 Fernet 密文（`gAAAAA...`）：视为已加密，跳过（即使当前环境密钥不同，
    也不二次加密 —— 二次加密会得到无法还原的嵌套密文）；
  - 其余：按明文处理，`encrypt_secret()` 后写回。

用法（`make db-migrate` 只执行 SQL，无法做 Fernet，故本迁移是独立脚本）：

  容器内执行（推荐，环境变量随服务注入）::

      docker compose -f deploy/docker-compose.yml cp scripts/migrate_model_provider_api_keys.py \\
          business-domain-service:/tmp/migrate_model_provider_api_keys.py
      docker compose -f deploy/docker-compose.yml exec business-domain-service \\
          python /tmp/migrate_model_provider_api_keys.py          # 仅预览
      docker compose -f deploy/docker-compose.yml exec business-domain-service \\
          python /tmp/migrate_model_provider_api_keys.py --apply  # 执行

  本机执行（连本地 Docker 中间件，读根级 .env.local）::

      ENV_FILE=.env.local .venv/bin/python scripts/migrate_model_provider_api_keys.py [--apply]

⚠ `--apply` 环境必须与写入这些密文的业务服务使用同一把 `DATA_SOURCE_SECRET_KEY`。
"""

import argparse
import logging
import os
import re
import sys

# 添加项目根目录到 sys.path，使 import 能找到 jonex_core
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("migrate_provider_api_keys")

# Fernet token：版本字节 0x80 的 base64 前缀固定为 "gAAAAA"，后接 urlsafe base64
_FERNET_RE = re.compile(r"^gAAAAA[A-Za-z0-9_-]+=*$")


def classify(value: str) -> str:
    """返回 'encrypted' 或 'plaintext'。"""
    return "encrypted" if _FERNET_RE.match(value) else "plaintext"


async def run(args: argparse.Namespace) -> None:
    from sqlalchemy import text

    from jonex_core.common import get_db_session
    from jonex_core.common.crypto import encrypt_secret

    async with get_db_session() as session:
        rows = (
            await session.execute(
                text("""
                    SELECT id, name, api_key_encrypted
                    FROM business_domain.model_providers
                    WHERE api_key_encrypted IS NOT NULL
                      AND api_key_encrypted <> ''
                      AND is_deleted = 0
                    ORDER BY created_at
                """),
            )
        ).all()

        if not rows:
            logger.info("没有需要处理的行（api_key_encrypted 全为空）")
            return

        plan = [
            {
                "id": row.id,
                "name": row.name or "",
                "kind": classify(row.api_key_encrypted),
                "ciphertext": encrypt_secret(row.api_key_encrypted),
            }
            for row in rows
        ]
        to_migrate = [p for p in plan if p["kind"] == "plaintext"]

        logger.info("=" * 60)
        logger.info("扫描 %d 行：已加密 %d，待迁移明文 %d",
                    len(plan), len(plan) - len(to_migrate), len(to_migrate))
        for p in to_migrate:
            logger.info("  - %-36s %s", p["id"], p["name"][:20])
        logger.info("=" * 60)

        if not to_migrate:
            logger.info("全部已是密文，无需迁移")
            return

        if not args.apply:
            logger.info("预览模式：未写入。确认后加 --apply 执行。")
            return

        migrated = 0
        for p in to_migrate:
            result = await session.execute(
                text("""
                    UPDATE business_domain.model_providers
                       SET api_key_encrypted = :ciphertext,
                           updated_at = CURRENT_TIMESTAMP
                     WHERE id = :id
                       AND api_key_encrypted IS NOT NULL
                       AND api_key_encrypted <> ''
                """),
                {"ciphertext": p["ciphertext"], "id": p["id"]},
            )
            migrated += result.rowcount or 0
        await session.commit()
        logger.info("已迁移 %d 行明文。", migrated)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="把 model_providers.api_key_encrypted 的历史明文加密写回",
    )
    parser.add_argument("--apply", action="store_true", help="执行迁移（默认仅预览）")
    args = parser.parse_args()

    import asyncio

    asyncio.run(run(args))


if __name__ == "__main__":
    main()
