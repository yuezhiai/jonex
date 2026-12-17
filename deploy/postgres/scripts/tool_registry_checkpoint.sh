#!/usr/bin/env bash
# 统一工具注册表 · 阶段 C 前 checkpoint（设计 §11）
#
# 导出「阶段 C 之前必须能完整恢复」的六张表 + 元信息（git HEAD、行数、sha256）。
# 用法：
#   bash deploy/postgres/scripts/tool_registry_checkpoint.sh            # 默认输出到 deploy/postgres/checkpoints/<时间戳>/
#   bash deploy/postgres/scripts/tool_registry_checkpoint.sh /tmp/ckpt  # 指定目录
#
# 环境变量：JONEX_PG_CONTAINER（默认 jonex-postgres）JONEX_PG_USER（jonex）JONEX_PG_DB（jonex）
set -euo pipefail

CONTAINER="${JONEX_PG_CONTAINER:-jonex-postgres}"
PG_USER="${JONEX_PG_USER:-jonex}"
PG_DB="${JONEX_PG_DB:-jonex}"
STAMP="$(date +%Y%m%d%H%M%S)"
OUT="${1:-deploy/postgres/checkpoints/$STAMP}"

mkdir -p "$OUT"

# 六张表：身份与授权（设计 §11）
TABLES=(
  "business_domain.skill_catalog"
  "business_domain.tenant_skills"
  "knowledge_base.kb_tools"
  "knowledge_base.ontology_tool_bindings"
  "knowledge_base.kb_tool_refs"
  "knowledge_base.ontology_compiled_schemas"
)

echo "== checkpoint -> $OUT"
for T in "${TABLES[@]}"; do
  FILE="$OUT/${T//./__}.csv"
  # \copy 需要 psql 本地可写路径（容器内 /tmp），导出后 docker cp 出来
  INNER="/tmp/ckpt_${T//./__}.csv"
  docker exec -e PGPASSWORD= "$CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -q \
    -c "\\copy (SELECT * FROM $T ORDER BY 1) TO '$INNER' WITH (FORMAT csv, HEADER true)"
  docker cp "$CONTAINER:$INNER" "$FILE" >/dev/null
  docker exec "$CONTAINER" rm -f "$INNER"
  echo "  $T -> $(basename "$FILE") ($(wc -l < "$FILE") lines)"
done

# 元信息：git HEAD（代码版本）、各表行数、文件摘要
{
  echo "created_at=$(date -Iseconds)"
  echo "git_head=$(git rev-parse HEAD 2>/dev/null || echo unknown)"
  echo "git_branch=$(git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
  echo "db=$PG_DB user=$PG_USER container=$CONTAINER"
  echo ""
  echo "row_counts:"
  for T in "${TABLES[@]}"; do
    N=$(docker exec "$CONTAINER" psql -U "$PG_USER" -d "$PG_DB" -t -A -c "SELECT count(*) FROM $T")
    echo "  $T = $N"
  done
  echo ""
  echo "sha256:"
  (cd "$OUT" && shasum -a 256 *.csv 2>/dev/null || sha256sum *.csv 2>/dev/null)
} > "$OUT/MANIFEST.txt"

echo "== manifest written: $OUT/MANIFEST.txt"
cat "$OUT/MANIFEST.txt"
