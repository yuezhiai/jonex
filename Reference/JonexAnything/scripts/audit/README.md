# scripts/audit —— 离线判据复核工具（A16 沉淀）

来源：切块评估报告的 I5（离线审计/度量工具沉淀，借鉴 AOC 指标分类法）；2026-10-10
裁定「做·**择要**」。自 `.local-verify/`（不入库，换机/换人即丢）迁入三件**判据复核类**
工具，语料随迁 `corpus/`；`probe_*` 一次性脚本仍留在 `.local-verify/`（不入库）。

都是独立脚本，从引擎根直接跑（**无需 DB / 网络**，纯离线）：

| 工具 | 用途 | 语料 |
| --- | --- | --- |
| `audit_boundaries.py` | 04583dbe 切块边界归因：旧盲切（服务器现状快照）vs 现实现，逐边界分类（行边界/行内/词中） | `corpus/prospectus_04583dbe.txt` + `corpus/chunks_server_04583dbe.csv`（服务器导出快照） |
| `census_piece_cuts.py` | 切片级切点普查：每接缝按 句末符/行界/硬切 分类，违规划出 | 同招股书 |
| `md_structure_check.py` | 真机 wiki md 的 A1+B1 交付面逐条打印 + 4 条病灶断言（PASS/FAIL） | `corpus/不良率分析_WIKI.md` |

跑法：

```bash
cd Reference/JonexAnything
uv run python scripts/audit/md_structure_check.py
uv run python scripts/audit/audit_boundaries.py
uv run python scripts/audit/census_piece_cuts.py
```

维护注意：

- 路径一律**脚本相对**（`Path(__file__).resolve().parent / "corpus"`）—— 任意 CWD 跑结果一致。
- 「修复后」一侧的数值随实现演进（A13 记账、A14 caption 等都动过输出面）；工具是**活的
  复核器**，不是冻结基线 —— 对照基线的语义见各脚本 docstring。
- `census_piece_cuts.py` 引用 `text_parse` 的私有符号（`_TERMINATORS` /
  `_split_long_paragraph`）—— 改动这两个符号时同步本工具。
- bench 类度量（`.local-verify/chunking-bench/scripts/metrics.py`）**未随迁**：它属三臂离线
  评测套件（随 `chunking-bench/` 整目录），是否迁移随 bench 复用时另行裁定（台账 A16 记档）。
