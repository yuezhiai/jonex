"""真机 `不良率分析_WIKI.md` 离线对照（A1+B1 后）。

基线 = 提案 `docs/superpowers/specs/2026-10-07-md-structure-and-table-proposal.md` §0
（旧版：32 spans / 11 chunks；16 个真标题漏 15；`**未产出/在制**…：` 误收进包头；
表块普通文本 ⇒ 不重发表头、chunk#8 以裸数据行开头）。本脚本逐条打印新交付面。

跑法（A16 迁移 2026-10-10：入库自 `.local-verify/`、样本随迁 `corpus/`）：
    cd Reference/JonexAnything && uv run python scripts/audit/md_structure_check.py
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from jonex_anything.domain.chunk.chunker import build_chunks
from jonex_anything.domain.span.extractor import extract_spans
from jonex_anything.infra.text_parse import parse_text_file
from jonex_anything.service.ingest import drafts_to_records

HERE = Path(__file__).resolve().parent


def main() -> None:
    md = HERE / "corpus" / "不良率分析_WIKI.md"
    items = parse_text_file(md)
    types = Counter(i["type"] for i in items)
    heads_items = [i for i in items if "text_level" in i]
    print(f"== items: {len(items)}  {dict(types)}")
    print(
        f"   标题 item: {len(heads_items)}  "
        f"level 分布 {dict(sorted(Counter(i['text_level'] for i in heads_items).items()))}"
    )
    for i in heads_items:
        print(f"   L{i['text_level']} {i['text'][:52]}")

    drafts = extract_spans(items, media_kind="document")
    chunks, stats = build_chunks(
        drafts_to_records(drafts), tenant_id="t", kb_id="k", doc_id="d"
    )
    print(f"\n== spans: {len(drafts)}   chunks: {len(chunks)}")
    tbl = [c for c in chunks if c.content.startswith("表格明细：【表】")]
    print(f"   表格 chunk: {len(tbl)}")
    for k, c in enumerate(chunks):
        first = c.content.split("\n", 1)[0]
        print(f"   [{k:02d}] len={len(c.content):4d} {first[:74]}")

    # —— 病灶断言（对照提案 §0 的旧版实测）——
    print("\n== 断言（旧版病灶逐条）")
    ok1 = len(heads_items) == 16
    print(f"   {'PASS' if ok1 else 'FAIL'} 16 个真标题全挂 text_level（旧版 15 个漏判）")
    heads = [c.content.split("\n", 1)[0] for c in chunks if c.content.startswith("【")]
    ok2 = bool(heads) and all("未产出" not in h for h in heads)
    print(f"   {'PASS' if ok2 else 'FAIL'} 非标题短串不再进包头（旧版误收）")
    ok3 = len(tbl) >= 12
    print(f"   {'PASS' if ok3 else 'FAIL'} 表块走 table 路径（12 张表 ≥12 个表格 chunk）")
    ok4 = not any(c.content.startswith("|") for c in chunks)
    print(f"   {'PASS' if ok4 else 'FAIL'} 无 chunk 以裸数据行开头（旧版 chunk#8）")
    cont = [c for c in tbl if "（续：" in c.content]
    print(f"   INFO 续段（含「（续：」）= {len(cont)} 段")
    print(f"   INFO 表格 stats: shells_skipped={stats.table_shells_skipped} "
          f"unparsed={stats.tables_unparsed} cells_hard_cut={stats.cells_hard_cut}")
    # 表头重发人工核：打印每个表格 chunk 的第 2 行（表头行）
    print("\n== 表格 chunk 第 2 行（表头重发人工核）")
    seen: set[str] = set()
    for c in tbl:
        line2 = c.content.split("\n")[1] if "\n" in c.content else ""
        tag = " | ".join(line2.split("|")[:3])[:60]
        print(f"   {tag}{'   ←同表头' if tag in seen else ''}")
        seen.add(tag)


if __name__ == "__main__":
    main()
