#!/usr/bin/env bash
# 构建 ELK runner（shaded/可执行 class 目录）。
#
# 依赖（二选一）：
#  1) ELK_LIB_DIR 指向已解压的 ELK 0.6.0 OWLAPI 发行版（含
#     elk-owlapi-library-0.6.0.jar 与 lib/*.jar），以及 owlapi/slf4j/gson jar；
#  2) 手动设置 ELK_JAR / OWLAPI_JAR / SLF4J_JAR / GSON_JAR。
#
# 125 上已有现成发行版：
#   /opt/jonex-reasoner-lab/tools/... 或 runners/elk-runner/lib
# 本仓库不提交 jar（见 .gitignore）；构建产物在 target/。
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="${ELK_LIB_DIR:-$DIR/lib}"

ELK_JAR="${ELK_JAR:-$LIB/elk-owlapi-library-0.6.0.jar}"
OWLAPI_JAR="${OWLAPI_JAR:-$LIB/owlapi-distribution-5.5.1.jar}"
SLF4J_JAR="${SLF4J_JAR:-$LIB/slf4j-simple-2.0.13.jar}"
GSON_JAR="${GSON_JAR:-$LIB/gson-2.11.0.jar}"

for jar in "$ELK_JAR" "$OWLAPI_JAR" "$SLF4J_JAR" "$GSON_JAR"; do
  if [ ! -f "$jar" ]; then
    echo "缺少依赖 jar: $jar" >&2
    echo "请设置 ELK_LIB_DIR 指向 ELK 0.6.0 OWLAPI 发行版所在目录" >&2
    exit 1
  fi
done

# lib/ 下（含 ELK 发行版解压后的 lib/）的所有 jar 都进 classpath；
# 显式列出的四个 jar 必须存在，其余用于 ELK 的传递依赖。
CP="$ELK_JAR:$OWLAPI_JAR:$SLF4J_JAR:$GSON_JAR"
EXTRA="$(find "$LIB" -name '*.jar' ! -name '*-sources.jar' 2>/dev/null | tr '\n' ':')"
if [ -n "$EXTRA" ]; then
  CP="$CP:$EXTRA"
fi

mkdir -p "$DIR/target"
javac -cp "$CP" -d "$DIR/target" \
  "$DIR/src/main/java/local/jonex/lab/ElkRunner.java"
# 可执行 jar（classpath 由调用方通过 java -cp 提供，避免 shade 依赖）
cat > "$DIR/target/manifest.txt" <<EOF
Manifest-Version: 1.0
Main-Class: local.jonex.lab.ElkRunner
EOF
jar cfm "$DIR/target/elk-runner.jar" "$DIR/target/manifest.txt" \
  -C "$DIR/target" local
echo "built $DIR/target/elk-runner.jar"
echo "运行：java -cp '$DIR/target/elk-runner.jar:$CP' local.jonex.lab.ElkRunner --out=... <file>"
