#!/usr/bin/env bash
# 统一工具注册表 · checkpoint 恢复与回滚演练（设计 §11）
#
# 在**一个空库**上：建库 → 依次应用 deploy/postgres/migrations 全量终态 → 灌回六张表 → 校验行数。
# 用法：
#   bash deploy/postgres/scripts/tool_registry_restore.sh <checkpoint 目录> <目标库名>
#   bash deploy/postgres/scripts/tool_registry_restore.sh deploy/postgres/checkpoints/20261215112813 jonex_drill_toolreg
#
# 环境变量：JONEX_PG_CONTAINER（默认 jonex-postgres）JONEX_PG_USER（jonex）
set -euo pipefail

CONTAINER="${JONEX_PG_CONTAINER:-jonex-postgres}"
PG_USER="${JONEX_PG_USER:-jonex}"
SRC="${1:?checkpoint 目录必填}"
TARGET="${2:?目标库名必填}"

[ -f "$SRC/MANIFEST.txt" ] || { echo "MANIFEST.txt 不在 $SRC" >&2; exit 2; }
case "$TARGET" in jonex|postgres|template*) echo "拒绝写入现有/系统库: $TARGET" >&2; exit 2;; esac

echo "== 建库 $TARGET"
docker exec "$CONTAINER" psql -U "$PG_USER" -d postgres -v ON_ERROR_STOP=1 -q \
  -c "DROP DATABASE IF EXISTS \"$TARGET\"" -c "CREATE DATABASE \"$TARGET\""

echo "== 应用全量终态迁移（deploy/postgres/migrations），顺序执行"
for F in $(ls deploy/postgres/migrations/*.sql | sort); do
  docker exec -i "$CONTAINER" psql -U "$PG_USER" -d "$TARGET" -v ON_ERROR_STOP=1 -q < "$F" >/dev/null
  echo "  applied $(basename "$F")"
done

echo "== 清空六张表（090_seed_data 已灌入种子，先清再恢复 checkpoint 快照）"
docker exec "$CONTAINER" psql -U "$PG_USER" -d "$TARGET" -v ON_ERROR_STOP=1 -q -c   "TRUNCATE business_domain.skill_catalog, business_domain.tenant_skills, knowledge_base.kb_tools, knowledge_base.ontology_tool_bindings, knowledge_base.kb_tool_refs, knowledge_base.ontology_compiled_schemas CASCADE"

echo "== 灌回六张表"
for F in "$SRC"/*.csv; do
  BASE="$(basename "$F" .csv)"
  TABLE="${BASE//__/.}"
  docker cp "$F" "$CONTAINER:/tmp/restore_$BASE.csv" >/dev/null
  docker exec "$CONTAINER" psql -U "$PG_USER" -d "$TARGET" -v ON_ERROR_STOP=1 -q \
    -c "\\copy $TABLE FROM '/tmp/restore_$BASE.csv' WITH (FORMAT csv, HEADER true)"
  docker exec "$CONTAINER" rm -f "/tmp/restore_$BASE.csv"
  echo "  restored $TABLE"
done

echo "== 校验行数（对比 MANIFEST）"
FAIL=0
while IFS= read -r LINE; do
  T="$(echo "$LINE" | awk '{print $1}')"
  N="$(echo "$LINE" | awk '{print $3}')"
  GOT="$(docker exec "$CONTAINER" psql -U "$PG_USER" -d "$TARGET" -t -A -c "SELECT count(*) FROM $T")"
  if [ "$GOT" = "$N" ]; then echo "  OK  $T = $GOT"; else echo "  MISMATCH $T: want $N got $GOT"; FAIL=1; fi
done < <(sed -n '/^row_counts:/,/^$/p' "$SRC/MANIFEST.txt" | grep ' = ')

echo "== 校验阶段 B 约束仍在"
CONSTRAINTS="ontology_tool_bindings_target_ck skill_catalog_owner_ck skill_catalog_kind_ck kb_tools_kind_ck kb_tool_refs_provider_ck"
for C in $CONSTRAINTS; do
  GOT="$(docker exec "$CONTAINER" psql -U "$PG_USER" -d "$TARGET" -t -A -c "SELECT count(*) FROM pg_constraint WHERE conname = '$C'")"
  if [ "$GOT" = "1" ]; then echo "  OK  $C"; else echo "  MISSING $C"; FAIL=1; fi
done

echo "== 回滚演练完成，目标库 $TARGET 保留供人工核对（可 DROP DATABASE 清理）"
exit $FAIL
