"""04583dbe 切块边界归因：旧盲切（=服务器现状）vs 修复后实现（2026-10-07）。

1) 旧盲切重放，与本机从服务器导出的真实 chunk 逐字节对照；
2) 每个相邻 chunk 边界在源码里的落点分类（行边界 / 行内 / 词中 / 是否恰在 1260 切片上）；
3) 修复后实现走同一条管线，同一套分类；另跑「完全不切片」对照。

A16 迁移（2026-10-10）：源码自 `.local-verify/text-fastpath/` 入库到本目录，语料随迁
`corpus/`（招股书原文 + 服务器导出的 chunk 快照 CSV）。路径改为脚本相对 ⇒
`uv run python scripts/audit/audit_boundaries.py` 直接复跑（任意 CWD）。
「修复后」一侧的数值随实现演进（如 A13 记账、A14 caption）——本工具的对照基线是
2026-10-07 的服务器快照，不是冻结台账。
"""
import csv
import itertools
import re
from pathlib import Path

from jonex_anything.domain.chunk.chunker import build_chunks
from jonex_anything.domain.span.extractor import extract_spans
from jonex_anything.infra.text_parse import parse_text_file

BASE = Path(__file__).resolve().parent / "corpus"
SRC = BASE / "prospectus_04583dbe.txt"

src = SRC.read_text(encoding="utf-8")
src = src.replace("\r\n", "\n").replace("\r", "\n")


def build(items):
    spans = extract_spans(items, media_kind="document")
    chunks, stats = build_chunks(spans, tenant_id="t", kb_id="k", doc_id="d")
    return spans, chunks, stats


def item(text):
    return {"type": "text", "text": text, "page_idx": 0, "bbox": []}


# ---------- 旧盲切（2026-10-07 前实现，用于对照服务器现状） ----------
def parse_old(limit=1260):
    items = []
    for para in src.split("\n\n"):
        p = para.strip()
        if not p:
            continue
        for start in range(0, len(p), limit):
            items.append(item(p[start : start + limit]))
    return items


# 切片边界集（旧实现：段基址 + 1260*k）
slice_bounds = set()
pos = 0
for para in src.split("\n\n"):
    p = para.strip()
    if not p:
        continue
    base = src.find(p, pos)
    pos = base + len(p)
    for k in range(1260, len(p), 1260):
        slice_bounds.add(base + k)

# ---------- 服务器 CSV ----------
server = []
with (BASE / "chunks_server_04583dbe.csv").open(encoding="utf-8", newline="") as fh:
    for row in csv.DictReader(fh):
        server.append((int(row["chunk_index"]), row["content"]))
server.sort()

old_spans, old_chunks, _ = build(parse_old())
same = sum(1 for (i, c), lc in zip(server, old_chunks) if lc.content == c)
print(f"server chunks={len(server)}  旧盲切本机重放 chunks={len(old_chunks)} spans={len(old_spans)}")
print(f"逐字节相同={same}/{len(server)}（旧算法=服务器现状）")

# ---------- 归因 ----------
WORD = re.compile(r"[0-9A-Za-z一-鿿]")


def locate(chunks):
    out = []
    cursor = 0
    for c in chunks:
        content = c.content
        found = None
        for hl in (80, 40, 16):
            head = content[:hl]
            p = cursor
            while True:
                p = src.find(head, p)
                if p < 0:
                    break
                if src[p:p + len(content)] == content:
                    found = p
                    break
                p += 1
            if found is not None:
                break
        if found is None:
            out.append((c.chunk_index, None, False))
        else:
            out.append((c.chunk_index, found, True))
            cursor = found
    return out


def audit(chunks, label, detail_lo=3, detail_hi=14):
    loc = locate(chunks)
    stats = {"行边界(左\\n)": 0, "行边界(右\\n)": 0, "行内": 0, "跨块/包头": 0}
    midword, notline, in_slice = [], [], 0
    n_pair = 0
    details = []
    for (i1, s1, ok1), (i2, s2, ok2) in itertools.pairwise(loc):
        if not (ok1 and ok2) or s1 is None:
            stats["跨块/包头"] += 1
            continue
        e = s1 + len(chunks[i1].content)
        if e != s2:
            stats["跨块/包头"] += 1
            continue
        n_pair += 1
        left, right = src[e - 1], src[e]
        if e in slice_bounds:
            in_slice += 1
        if left == "\n":
            stats["行边界(左\\n)"] += 1
        elif right == "\n":
            stats["行边界(右\\n)"] += 1
        else:
            stats["行内"] += 1
            notline.append((i1, e))
        if WORD.match(left) and WORD.match(right):
            midword.append((i1, e))
        if detail_lo <= i1 < detail_hi:
            details.append(f"   · #{i1}→#{i2} @{e}: ...{src[e-40:e]!r} ⟪CUT⟫ {src[e:e+40]!r}...")
    odd = [(i1, e) for i1, e in notline if src[e - 1] not in "。！？；"]
    print(f"\n== {label} ==")
    print(f"  可归因相邻对={n_pair}  {stats}")
    print(f"  切点恰在 1260 切片上={in_slice}/{n_pair}；行内切={len(notline)}；词中切={len(midword)}")
    print(f"  行内且左字非句末符={len(odd)}")
    for i1, e in odd[:10]:
        print(f"   [可疑] #{i1} @{e}: ...{src[e-30:e]!r} ⟪CUT⟫ {src[e:e+30]!r}...")
    for line in details:
        print(line)
    for i1, e in midword[:10]:
        print(f"   [词中] #{i1} @{e}: ...{src[e-25:e]!r} ⟪CUT⟫ {src[e:e+25]!r}...")
    return loc


audit(old_chunks, "旧盲切（=服务器现状）")

# ---------- 修复后实现 ----------
new_items = parse_text_file(SRC)
new_spans, new_chunks, new_stats = build(new_items)
lens = [len(c.content) for c in new_chunks]
over = sorted((x for x in lens if x > 1260), reverse=True)
print(f"\n#### 修复后：items={len(new_items)} spans={len(new_spans)} chunks={len(new_chunks)} "
      f"len min/avg/max={min(lens)}/{sum(lens)//len(lens)}/{max(lens)} 超预算={len(over)}")
print("   stats:", {k: v for k, v in vars(new_stats).items() if v and k != "noise_gate_hits_by_type"})
audit(new_chunks, "修复后（先退句末符 / 行界）")

# ---------- 对照：完全不切片 ----------
ctl_items = [item(p.strip()) for p in src.split("\n\n") if p.strip()]
ctl_spans, ctl_chunks, ctl_stats = build(ctl_items)
cl = [len(c.content) for c in ctl_chunks]
print(f"\n#### 对照：完全不切片 chunks={len(ctl_chunks)} len max={max(cl)} "
      f"超预算={sorted((x for x in cl if x > 1260), reverse=True)[:5]}")
print("   stats:", {k: v for k, v in vars(ctl_stats).items() if v})
