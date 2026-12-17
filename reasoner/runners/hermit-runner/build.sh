#!/usr/bin/env bash
# 构建 HermiT runner（shaded jar，含 OWL API / HermiT / Gson）。
# 依赖：JDK 17+、Maven 3.9+、可访问 Maven Central。
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if ! command -v mvn >/dev/null 2>&1; then
  echo "需要 Maven 3.9+（本机未安装；可下载 apache-maven 到 PATH）" >&2
  exit 1
fi
if [ -n "${JAVA_HOME:-}" ]; then
  export PATH="$JAVA_HOME/bin:$PATH"
fi
cd "$DIR"
mvn -q -DskipTests package
echo "built $DIR/target/hermit-runner.jar"
