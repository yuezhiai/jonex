#!/usr/bin/env bash
# ============================================================
# MCP 工具契约闸门（本地单一入口）
# ------------------------------------------------------------
# 三类检查：
#   1) tools/list golden 快照      test_tools_list_snapshot.py
#   2) manifest 漂移 + 描述 lint   test_tool_manifest.py
#   3) 注册工具集与内核公开清单一致 test_registration_parity.py
# 最后再跑一次 tool_manifest.py --check 做独立比对。
#
# 用法：
#   make mcp-contract-check
#   scripts/check-mcp-contract.sh
#
# 前置：闸门测试与 golden 快照均已入库（.gitignore 对 mcp_server/tests/*
#       默认忽略，但显式放行了这些契约文件），新克隆即可直接运行。
#       本仓暂无 CI/CD，暂由本地手工执行。
# ============================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

GATE_TESTS=(
  tests/test_tools_list_snapshot.py
  tests/test_tool_manifest.py
  tests/test_registration_parity.py
)

missing=()
for f in "${GATE_TESTS[@]}"; do
  [ -f "mcp_server/$f" ] || missing+=("mcp_server/$f")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "ERROR 缺少闸门测试文件（应由仓库跟踪，检出可能不完整）：" >&2
  printf '  - %s\n' "${missing[@]}" >&2
  echo "请确认 .gitignore 例外规则未被改动，并恢复缺失文件（git checkout -- <path>）。" >&2
  exit 2
fi

# tool_manifest.py 直跑会触发启动守卫；本地只读检查使用逃生阀。
export ALLOW_INSECURE_MCP_CONFIG="${ALLOW_INSECURE_MCP_CONFIG:-1}"

echo "==> 1/2 运行闸门测试"
uv run --directory mcp_server python -m pytest "${GATE_TESTS[@]}" -q

echo "==> 2/2 校验 manifest 漂移"
uv run --directory mcp_server python tool_manifest.py --check

echo "OK MCP 工具契约检查通过"
