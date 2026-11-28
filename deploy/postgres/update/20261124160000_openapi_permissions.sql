-- ============================================================================
-- 开放 API Key 权限码（2026-11-24）
--
-- 新增三个租户级权限码：
--   openapi:key:view    查看 Key 列表/详情
--   openapi:key:manage  创建/编辑/启停/撤销/重建
--   openapi:key:grant   变更服务与知识库授权（从 manage 拆出）
--
-- 全新库由 migrations/090_seed_data.sql 播种并按 scope 自动授予租户管理员；
-- 本增量负责存量库：补码 + 给「租户管理员」补授（演示租户的「平台管理员」一并补）。
-- 幂等：权限码 ON CONFLICT (code) DO NOTHING；角色绑定 ON CONFLICT DO NOTHING。
-- ============================================================================

BEGIN;

INSERT INTO platform.permissions (code, name, resource, action, description, scope) VALUES
    ('openapi:key:view', '查看开放 API Key', 'open_api_key', 'view', '本租户开放 API Key 脱敏信息与授权查看', 'tenant'),
    ('openapi:key:manage', '管理开放 API Key', 'open_api_key', 'manage', '本租户开放 API Key 创建/编辑/停用/启用/撤销/重新创建', 'tenant'),
    ('openapi:key:grant', '分配开放 API Key 授权', 'open_api_key', 'grant', '变更开放 API Key 的服务与知识库授权', 'tenant')
ON CONFLICT (code) DO NOTHING;

-- 存量租户：全部租户的「租户管理员」补齐三码
INSERT INTO platform.role_permissions (tenant_id, role_id, permission_id)
SELECT r.tenant_id, r.id, p.id
FROM platform.roles r
JOIN platform.permissions p
  ON p.code IN ('openapi:key:view', 'openapi:key:manage', 'openapi:key:grant')
WHERE r.name = '租户管理员' AND r.is_deleted = 0
ON CONFLICT DO NOTHING;

-- 演示租户的「平台管理员」同样补齐（与 090 种子的兜底口径一致）
INSERT INTO platform.role_permissions (tenant_id, role_id, permission_id)
SELECT r.tenant_id, r.id, p.id
FROM platform.roles r
JOIN platform.permissions p
  ON p.code IN ('openapi:key:view', 'openapi:key:manage', 'openapi:key:grant')
WHERE r.tenant_id = 'tenant_jonex_demo' AND r.name = '平台管理员' AND r.is_deleted = 0
ON CONFLICT DO NOTHING;

COMMIT;
