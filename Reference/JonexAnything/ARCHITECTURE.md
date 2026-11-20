# 架构

```
api/         薄路由：认证 → 解析请求 → 调 service（不含业务规则）
domain/span  extractor.py 是纯函数：content_list → SpanDraft（无 IO / 无 DB / 无网络）
storage/     models.py 三张表 ORM；repository.py 单事务全替换 + 批量反查
infra/       settings.py / db.py
kernel/      errors.py
```

```
domain/chunk/  纯函数切片层（P2）：
  models.py       SpanUnit / ChunkDraft / ChunkStats
  tokenizer.py    tiktoken(o200k_base) + 离线降级
  text_rules.py   标题 / 噪音判据（与旧实现同值，保证 A/B 可比）
  sentence.py     保守分句（自写状态机，不引入分句库）
  boundaries.py   BoundaryProvider / StructuralProvider
  file_source.py  锚点串 + 240 字节降级链
  text_packer.py  文本路径
  table_grid.py   HTML → 网格 + 表头推断
  table_packer.py 表格路径
  chunker.py      build_chunks 总装 + 发号
service/       编排层：rebuild_chunks（读 parsed_spans → 切片 → 连 spans 重提交）
evals/         评估台 L1（A/B 对比），不进 pytest 主套件
```

## 三条不变量值得单独记住

1. **坐标在 span，不在 chunk**。chunk 只持有对 span 的引用（`parsed_chunk_spans`）。
2. **全替换是原子的**。三张表在同一事务里写完；同 `(tenant_id, kb_id, doc_id)` 的替换
   由 `pg_advisory_xact_lock` 串行化。
3. **`span_id` 只是数据库行 ID**，跨重传不稳定。稳定的是 `content_index` 与
   `reading_order`。P3/P5 **不得**把 `span_id` 当业务身份缓存。

## P2 追加的两条不变量

4. **切点只落在句子边界**（不含 `unsplittable` 块）—— 靠把打包单位下沉到**句子**在结构上保证。
5. **表格可重建**：每个 `table_row` chunk 必带 `table_idx` + `table_sig` + `row_start` + `row_end`，
   同表各段按 `(row_start, cell_start)` 字典序连续不重叠。

## 「不跨硬边界」由谁承载（P2 接线须知，动手改边界前先读）

硬边界（表格 / 图片 / 公式 / 代码 / 图表，以及 `list` 等其余契约类）**从不进入 unit 流**：
`text_packer.pack_text_spans` 只对文本路径（`text` / `page_footnote`）句子化，所以
`SpanUnit.span_type` 的取值域里根本没有硬块类型。

于是：

- `boundaries.StructuralProvider` 的 `nxt.span_type in HARD_BOUNDARY_TYPES` 那一支
  在**生产路径上恒为假 —— 它是死代码**。`tests/test_chunk_boundaries.py::test_boundary_before_hard_types`
  手工构造了一个 `span_type="table"` 的 `SpanUnit` 来测它，**那只证明这个纯函数本身自洽，
  不证明生产路径会切**（真实 unit 流里不存在这样的 unit）。
- 真正切断包的是打包器里的 `text_packer._hard_block_cuts`：它按 `reading_order` 区间
  在**全量 spans** 上补判硬块是否落在相邻两个 unit 之间，判据是
  `span_type not in TEXT_PATH_TYPES` 的**全集**（比那五类更宽）。专测：
  `tests/test_chunk_text_packer.py::test_hard_block_between_text_spans_splits_the_pack`。

⚠ **不要为了「激活」那个死分支而把硬块喂进 unit 流**（例如把 `TEXT_PATH_TYPES` 扩到
含 `table`）：硬块会因此既被文本路径当正文打包、又被表格路径产出 `table_row`
——同一份表格在投影里出现两次。硬块要的恰恰是「不成为打包单位」。同理，删掉
`_hard_block_cuts` 等于让包横跨表格：文本与硬块虽各成 chunk，但包的 `page` /
`pspans` 锚点与包头归属会跨过它们，与基线 A 的分包不再可比。

## 依赖方向

`api → storage → domain`，`infra`/`kernel` 被所有层依赖。**不依赖** `jonex_core` /
`raganything` / `lightrag`。
