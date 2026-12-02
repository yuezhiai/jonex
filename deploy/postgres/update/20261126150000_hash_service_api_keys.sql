-- 领域服务 API Key 脱敏：明文列改存 sha256 指纹 + 展示用掩码
--
-- 背景：knowledge_base.service_api_keys.key_encrypted 与 services.api_key_encrypted
-- 原先直接存 uuid4().hex 明文，接口原样返回、页面整串渲染并可复制。
-- 本次改为：
--   key_encrypted      -> key_hash   （sha256 hex）
--   （新增）             key_hint    （'****' + 后 6 位，仅供列表展示）
--   api_key_encrypted  -> api_key_hash
--
-- ⚠ 不可逆：执行后无法从库中还原明文 Key。这些 Key 当前不参与任何鉴权链路
--   （Sidecar 只认 yxa_ 开放 API Key），轮换成本仅为重新创建一张。
-- ⚠ 执行顺序：先跑本脚本，再启动新版 knowledge-base 服务；否则 ORM 按新列名
--   读取会报 column does not exist。
-- 幂等：以旧列是否存在为判据，重复执行跳过。
--
-- 用法：make db-migrate-yes
--   或 bash deploy/postgres/update/apply.sh --only 20261126150000_hash_service_api_keys.sql --yes

BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'knowledge_base'
          AND table_name = 'service_api_keys'
          AND column_name = 'key_encrypted'
    ) THEN
        ALTER TABLE knowledge_base.service_api_keys
            RENAME COLUMN key_encrypted TO key_hash;

        ALTER TABLE knowledge_base.service_api_keys
            ADD COLUMN IF NOT EXISTS key_hint character varying(16)
            DEFAULT ''::character varying NOT NULL;

        -- 非 64 位 hex 的一律视为旧明文，换成指纹并补掩码
        UPDATE knowledge_base.service_api_keys
           SET key_hint = '****' || right(key_hash, 6),
               key_hash = encode(sha256(convert_to(key_hash, 'UTF8')), 'hex')
         WHERE key_hash !~ '^[0-9a-f]{64}$';

        ALTER TABLE knowledge_base.service_api_keys
            ALTER COLUMN key_hash TYPE character varying(64);
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'knowledge_base'
          AND table_name = 'services'
          AND column_name = 'api_key_encrypted'
    ) THEN
        ALTER TABLE knowledge_base.services
            RENAME COLUMN api_key_encrypted TO api_key_hash;

        UPDATE knowledge_base.services
           SET api_key_hash = encode(sha256(convert_to(api_key_hash, 'UTF8')), 'hex')
         WHERE api_key_hash IS NOT NULL
           AND api_key_hash !~ '^[0-9a-f]{64}$';

        ALTER TABLE knowledge_base.services
            ALTER COLUMN api_key_hash TYPE character varying(64);
    END IF;
END $$;

COMMIT;
