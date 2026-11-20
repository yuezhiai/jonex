"""切片级切点普查（v2）：用 find 精确定位每片，接缝按左/右字符分类。

合法接缝共三类：
  ① 句末符切点：左字符 ∈ {。！？；}
  ② 行界切点：右字符 == "\n"（换行归接缝）或左字符 == "\n"
  ③ 硬切：该窗口内既无句末符也无换行（超长单行，无处可退）
其余一律记为违规。

A16 迁移（2026-10-10）：源码自 `.local-verify/text-fastpath/` 入库到本目录，语料随迁
`corpus/`；跑法 `uv run python scripts/audit/census_piece_cuts.py`（任意 CWD）。
"""
from collections import Counter
from pathlib import Path

from jonex_anything.domain.chunk.text_packer import DEFAULT_BUDGET
from jonex_anything.infra.text_parse import _TERMINATORS, _split_long_paragraph

SRC = Path(__file__).resolve().parent / "corpus" / "prospectus_04583dbe.txt"
src = SRC.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\r", "\n")

cursor = 0
total = 0
cuts = []  # (seam_pos, left_char, right_char)
for para in src.split("\n\n"):
    p = para.strip()
    if not p:
        continue
    pieces = _split_long_paragraph(p, DEFAULT_BUDGET)
    prev_end = None
    for piece in pieces:
        at = src.find(piece, cursor)
        assert at >= 0, f"切片定位失败: {piece[:30]!r}"
        if prev_end is not None:
            left = src[prev_end - 1] if prev_end > 0 else ""
            right = src[prev_end] if prev_end < len(src) else ""
            cuts.append((prev_end, left, right))
        cursor = at + len(piece)
        prev_end = cursor
        total += 1

# 逐接缝判定（窗口有无自然边界需按接缝对重算：直接检查该片起点起的窗口）
# 重排：用「接缝前的片起点」判定硬切 —— 简化：硬切合法当且仅当
# src[seam-limit+1:seam+1] 与 src[seam:seam+limit] 内均无 \n 且无句末符。
kinds = Counter()
viol = []
for seam, left, right in cuts:
    if left in _TERMINATORS:
        kind = "句末符"
    elif right == "\n" or left == "\n":
        kind = "行界"
    else:
        window = src[max(0, seam - DEFAULT_BUDGET + 1):seam + 1]
        if "\n" not in window and not any(t in window for t in _TERMINATORS):
            kind = "硬切(无边界可退)"
        else:
            kind = "!! 违规"
            viol.append((seam, left, right))
    kinds[kind] += 1

print(f"总切片={total} 接缝={len(cuts)}")
print("分类:", dict(kinds))
print(f"违规={len(viol)}")
for seam, left, right in viol[:10]:
    print(f"  @{seam}: ...{src[max(0,seam-30):seam]!r} ⟪CUT⟫ {src[seam:seam+30]!r}...")
