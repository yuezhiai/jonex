# JONEX_CHANGES —— JonexAnything

本文件记录 JonexAnything 相对其原型的改动点。

> 与 `Reference/LightRAG/JONEX_CHANGES.md`、`Reference/Rag-anything/JONEX_CHANGES.md`
> 的约定一致：改动均以 `# [jonex]` 注释标记。

## 项目定位

JonexAnything 是**Jonex自研**的解析产物消费层，用于替换 `Reference/Rag-anything/`。
它不是第三方 fork —— 整个项目为Jonex新增，因此主要记录**设计决策**而非与上游的差异。

设计依据：`docs/superpowers/specs/2026-09-21-jonex-anything-p1-span-layer-design.md`
（**本地设计文档，未入库** —— 根 `.gitignore` 忽略 `/docs/superpowers/`，
全新 clone 打不开属预期，不是链接写错）

## 外部契约的坑（动手前先读）

- [`docs/file-source-anchor-keys.md`](docs/file-source-anchor-keys.md) —— `file_source` 的**位置锚点键名约定**，
  以及两个已实证的静默缺陷（写错键名 → 锚点永远读不回来；往 `cstart` 里写行号 → 被当成字符偏移）。
  **本项目碰 `file_source` 的产出侧或反解析时，先读这一页。**

## P1 · Span 溯源层（2026-09-21）

- 三张表：`parsed_spans` / `parsed_chunks` / `parsed_chunk_spans`，见设计文档 §5
- `fk_cs_span` 是**复合外键** `(tenant_id, kb_id, doc_id, span_id)` —— 单列 FK 无法约束
  scope，跨租户/跨文档引用会在 DB 层合法
- 写入是**单事务全替换**，并由 `pg_advisory_xact_lock` 按 `(tenant_id, kb_id, doc_id)`
  串行化。**本项目的 `pg_advisory_xact_lock` 是有意引入的**：首次写入时旧行为空、
  `DELETE` 不产生行锁，没有它就没有任何串行化
- `text_start`/`text_end` 的单位是 **Unicode code point**，左闭右开。前端（JS 用 UTF-16）
  必须做转换，不能直接 `String.slice`
- `bbox` 缺失用 `[]` 不用 NULL；`span_type` 是 MinerU 原值，不加 CHECK 约束
- **未采纳**「两阶段写入（解析完成写 span、切片完成写 chunk）」：它会产生
  「新 spans + 旧 chunks」的混合 generation 状态，而 chunk→span 的引用在
  `reading_order` 上恰好能命中，**不报错但语义错误**

## P1 已知限制（验收时确认，动手前先读）

这几条**不是缺陷待办**，而是本阶段明确接受的边界 —— 但它们都属「不报错、
只是行为与直觉不符」那一类，所以写在读者会先看的地方。

1. **`span_id` 跨重传不稳定**。它只是数据库行 ID：同一份文档重新入库（全替换）
   会换来一批全新的 `span_id`。跨版本稳定的身份是 `content_index` 与
   `reading_order`。P3/P5 **不得**把 `span_id` 当业务身份缓存、去重或跨请求比较
   （`ARCHITECTURE.md` 的「三条不变量」第 3 条同此）。
2. **`parsed_spans.text` 及内容快照三列是「只写」字段**。它们落库、DBA 可直接查询，但：
   `/spans:batch` 的响应里**没有**它们（`SpanOut` 不声明）、表上**不建索引**
   （spec §5.1 明令禁止）、不参与 embedding、不进任何 prompt。要取文本请走
   `parsed_chunks.content`。
   rev1.3 起同纪律的还有 `caption` / `footnote` / `list_items` —— 它们是为 **P2 从库读 span
   切片**而加的（表格段首行、`list` 占位块），**不是坐标**，不得长成第二张内容表。
3. **`list` 类型的 span，`text` 恒为 `NULL`** —— 这是刻意的，不是缺陷：list 的文本进
   `list_items`（rev1.3），`text` 的取值规则（spec §6.3）保持不变。
4. **av 契约目前只对着 spec 的转述验证，没有对着 fork 的真实 `VideoResult` 产物核过**。
   要核它需要外部仓库（`Reference/Rag-anything/` 的 video 后端），不在本项目范围内，
   故本轮**不做改动、只记录**。风险与前几条同形：契约一旦漂移**不会报错**，只会
   提取出 0 个 span（此时入口记 `ingest_extracted_zero_spans_from_nonempty_payload`
   告警，可 grep —— 见 `api/routers/spans.py`）。

## P2 · 切片器（2026-09-22）

- **两条独立入口**：文本路径（句子化 → 边界 → 打包）与表格路径（网格化 → 行组切分）不共用中间表示。
  表格的公理是「**行是语义原子，永不从行中间切**」，行内唯一合法边界是 ` | `（单元格）
- **打包单位下沉到句子**（不是 span）：这让「切点永不在句子中间」成为**结构性**性质，
  而不是靠切的时候小心
- **契约类块（image / chart / code / list / equation / av 三类）在 P2 也占 `chunk_index`**：
  P3 只**原地改 content**，不增删不重排 —— 否则「从 0 连续 + 阅读顺序」会变成两阶段各维护一遍。
  ⚠️ 2026-09-28 起射程收窄为「**放行后的**契约类」：产块守卫（`chunker.should_emit_chunk`）
  把版式四类与「空内容且无富化路径」的块挡在 chunk 流之外（`image` / `chart` 的空占位块**例外**，
  它们有富化路径）—— 被挡下的**不产任何 chunk**，见 `chunk_emit_skipped_by_type`
- **`table_sig` 语义变更**：`md5(f"{doc_id}|{table_idx}|{header}")[:8]`。跨文档同名表不再合并 —— 见 README
- **不从行中间切** 与 **`cell_*` 只在单格超预算时退化硬切**（此时相邻两段的格区间**允许重叠**，
  重叠是硬切的本质）
- **`page_end` 是推断值**：用后继空壳 table span 的 `page_idx` 推（实测 6 个空壳全落在被吞并那页的页顶）。
  行级页码仍不可知 —— 那是数据源限制。**没有后继空壳时这个锚点「不写」**（不是写成与
  `page` 同值）：`table_packer._page_end_for` 只在推断末页 ≠ 首页时才产它，消费方回落
  `page`；文本路径同口径（`last_page == page_start` 时同样不写）
- **`reference_id` 由 rebuild 置空（NULL），P2 不产它**：`chunker.build_chunks` 从不设置
  `ChunkInput.reference_id`（该字段默认 `None`），而 rebuild 走的是「整投影全替换」，
  于是**每次重算都把 `parsed_chunks.reference_id` 写成 NULL**（`/spans:ingest` 是另一个
  入口，它**接受**调用方传值 —— 但 rebuild 这条链路不传）。
  **不要试图「把旧值带过去」**：rebuild 会把 `chunk_index` 从 0 重新发号，旧行与新行之间
  **不存在稳定的对应键**，任何「按 chunk_index 对齐旧值」的做法在分包一变就静默错配。
  因此本阶段的口径是：**`reference_id` 的赋值责任在产出方 P3**（它是给 LLM 看的引用序号，
  `[1]`/`[2]` 那种，P3 在把 chunk 推给检索侧之前写）。P2 只保证列存在、`String(16)` 宽度
  已在校验期拦下（超长 → 400 而不是 flush 期的 DataError → 500）。
- **两个「表格没产 chunk」的计数分开**（`table_shells_skipped` = §5.5 步骤 1 空壳表；
  `tables_unparsed` = §8 表格归一化失败）。此前合流进一个计数 —— 那会让 P3 分不清
  「MinerU 没给文字」与「我们没解析出来」，而这两者的修法相反（前者 re-ingest / VLM，
  后者改解析器）。三份语料实测 `tables_unparsed` 恒为 0。
- **未采纳**「让 P3 插入后再全量重发号」：同一套排序规则要在两个阶段各写一遍
- **未采纳**「跨页表按 bbox 触底推断跨度」：是启发式且只能推 1 页
- **rebuild 的 confirm 门（2026-10-10，A12）——契约变更**：`/chunks:rebuild` 对「现有
  投影已含模态块（`ctype ∈ {image, chart}`，富化闸门 `targets.py` 的同集）或坏锚点行」的
  文档**默认拒绝**，须显式带 `"confirm": true` 才放行。防的是重算**静默覆盖**富化/资产
  产物（README 的 ⚠️ 段有实测损失面：168 条 VLM 描述被覆盖、`aext` 283 → 0、重跑富化
  也救不回）。判据是**宽口径**：模态块存在即拦、**不限于带 `aext` 的**（资产段失败不
  阻塞富化、总闸可关 ⇒「无 `aext` 却已富化」是现实状态，只认 `aext` 必漏）；误报面
  只是多一次显式确认。契约：请求新增可选字段 `confirm`（bool，默认 `false`）；新增错误码
  **409 `conflict`**（`kernel/errors.py::ConflictError`），损失面三计数在 `error.detail`
  （`asset_chunks` / `aext_chunks` / `unparsable_chunks`，按该文档动态算）。
- **打包层「一片不超预算」的记账缺口已封（2026-10-10，A13）——行为变更**：两处此前会**静默
  超限**的来源——① 表格续段标记（`（续：…）`）拼在 caption 行尾、未计入段预算 ⇒ 续段可比预算
  多出标记长（真机 `crosspage` 表 +4：1264 = 1260 + 标记 5 − 记账余 1；修复后同语料
  max **1209**）；② 文本包跨 span 接缝的 1 个 `\n` 未计入冲刷判据 ⇒ 贴线包可超 1。
  修复后 **`len(content) ≤ budget` 在「恒定前缀（caption + 表头 + 续段标记；自描述
  形态另按每格 `列名: ` 累加）可容纳」的
  范围内是打包层的不变量**；已知的合法超限出口：① 文本路径的「单超长 unit」豁免
  （`unsplittable_blocks`；crosspage 的 2187 即此，设计内）② 表格片的恒定前缀本身
  贴近吃满预算的极端态（此时任何切分都不可能更小 —— 2026-10-10 构造实证仍超，
  属无解态、非记账缝隙）③ 契约路径长块（`code` 等本就无预算概念，见下条）
  ④ **文本包的超长标题包头**（`_render_head` 超裁限 `max(16, budget×0.08)` 时
  截断显示 + **overflow 回退**：完整标题插正文首行 ⇒ 其后**每个**正文包固带该
  前缀。实测标题 2000 字 ⇒ 每包固带 2104 字、正文 unit 各成单包、**20/20 全部
  超限**且 `unsplittable_blocks`=0 —— 超的既不是 unit 也不是记账，与 ② 同构：
  恒定前缀超预算即无解。切不动标题是设计口径：标题条目要映射源区间，见
  `text_packer` 模块头「零信息损失」）。
  **受影响文档重跑（rebuild / 重传）后，部分 chunk 边界会前移**（此前超限的续段/贴线包
  现在装得更少或提前切开）。
- **stats 新增 `oversize_chars_chunks`（2026-10-10，A13）**：字符口径超限观测 ——
  `chunker.build_chunks` 发号出口统计 `len(content) > budget` 的产出 chunk 数，
  **三路全兜、恒可测**。与 token 口径的 `oversize_text_chunks` 互补（那个只覆盖文本包、
  tokenizer 不可用即恒 0，读它前先看 `tokenizer_available`）。⚠ **非零不全是缺陷**：
  上述豁免与契约路径的长块（`code` 等本就无预算概念）都合法超限 —— 它是区分
  「设计内超限」与「新一轮记账缝隙」的观测面。
- **md 快路径表块 caption 取紧邻上方标题（2026-10-10，A14）——行为变更**：`.md`/`.markdown`
  快路径（`infra/text_parse.py`）此前**不给** `table_caption`（打包器一律缺省渲染
  `表格明细：【表】`）；现在 GFM 表块取**紧邻上方标题**（中间只允许空行）作
  `table_caption`，多级标题链取**最近一级**（后一个标题覆盖前一个）。形状 `[标题原文]`、
  含 `#` 标记（与 A1「文本零改写」一致 —— I7 裁定「先不剥」）；**无紧邻不给键**（行为
  不变）。「紧邻」被任何非空行（正文 / 围栏代码行）或超长标题降级打断；caption 被表
  **一次性消费**，不续给下一张表。消费侧零改动：`extractor` 既有 `table_caption` 读取
  （list → `\n` join）。⚠ 只有 **md 快路径**给 caption —— MinerU 侧 `table_caption`
  仍按原样（三份语料实测全为 `[]` ⇒ 等价缺省）。

### P2 的三条「不报错、只是与直觉不符」

放这里的原因与上一节（P1 已知限制）相同：它们都不会报错，只是行为与读者的直觉不符。

1. **「不跨硬边界」的承载者是打包器，不是 `StructuralProvider`
   （`boundaries.HARD_BOUNDARY_TYPES` 那一支在生产上是死代码）**。硬边界**从不进入 unit 流**
   —— `SpanUnit.span_type` 只可能是 `text` / `page_footnote`，与那五类无交集。于是
   `tests/test_chunk_boundaries.py::test_boundary_before_hard_types` 是靠**手工构造**一个
   `span_type="table"` 的 unit 通过的：它证明这个纯函数自洽，**不证明生产路径会切**。
   真正断包的是 `text_packer._hard_block_cuts`（按 `reading_order` 区间在**全量 spans** 上
   补判，判据是「非文本路径」的**全集**，比那五类宽）。⚠ **不要为了「激活」那个死分支而把
   硬块喂进 unit 流**：硬块会既被文本路径当正文打包、又被表格路径产出 `table_row`，同一份
   表格在投影里出现两次。详见 `ARCHITECTURE.md` 的「不跨硬边界由谁承载」。
2. **空壳表（无 `table_body`）在 P2 被跳过 ⇒ P3 也回填不了它**。P2 已经把发号定稿，P3 只允许
   **原地改 `content`** —— 被跳过的空壳**没有行可以改**。要让 VLM 兜底它只有一条路：
   **重新入库一次**（re-ingest），不是一次原地编辑。旧措辞「VLM 兜底归 P3」请按此理解，
   它**不是**「P3 会把它补上」。
   ⚠ 但**别把它读成「本层唯一的有损动作」**（README 与 `table_packer` 的旧措辞这么写过，是错的）：
   设计文档自己就把 `trailing_headings_dropped` 记作「第二条已知有损路径」，`cells_hard_cut`
   也明写有损。准确的说法是 —— **空壳表与产块守卫挡下的版式类是「有损动作」里「连 chunk 行
   都没产出」的那两条**（2026-09-28 的产块守卫之前只有空壳表一条；守卫之后版式四类同样既不产
   chunk、`parsed_spans.text` 也为 NULL），**这两条** P3 都无法原地补；另两条丢的内容都还在
   投影里（末尾标题的文本仍在 `parsed_spans.text`；硬切的碎片段都产出了 chunk），且都已计数、可观测。
   （`tables_unparsed` 同样不产 chunk 行，但**不在上述四类**：那是**解析失败**、不是「有损动作」，
   且它的 `span.text` 非空 —— 内容还在投影里。）
   ⚠ **这两条的恢复路径不同**：**空壳表**可（尝试）走**既有手段** —— 重新入库一次（re-ingest），
   或让解析侧这次真的给出 `table_body`；**版式类这两条路都不通** —— 守卫规则 ① **无条件按类型挡**
   （`chunker.should_emit_chunk` 里 `span_type in LAYOUT_TYPES` 那一支），
   而富化闸门 `MODALITY_CTYPES = {image, chart}`（`targets.py:42`）
   **不含这四类**（`TEXT_PATH_TYPES` 也不含，`text_packer.py:38`）⇒ **re-ingest 一遍这四类仍一条
   chunk 都不产，VLM 也碰不到它**。要恢复它只能动**产出层**：改守卫（规则 ① 不再按类型挡）或改
   `_text_of`（让四类带上文本）—— 且后者**还要连同守卫一起改**才算数（守卫只看类型，见
   `chunker.py` 里「**与 `_text_of` 修复解耦**」那条声明）⇒ **属另立任务**。
3. **`cells_hard_cut` 数的是硬切产生的「碎片段数」，不是单元格数**：一个 400 字单元格在
   budget=60 下报 11（实测），不是 1。评估台读的就是这个数（`B.stats`），别按「表里有几个
   大格」去理解它。

### P1 遗留（下个分支跟进，本分支**不改 P1 代码**）

- **`evals/corpus/crosspage.json` 第 80 项不是合法的 ingest 载荷**：它的
  `bbox=[166, 84, 831, 1001]`，而 P1 的 `repository.validate_inputs` 要求四点都落在
  `[0, 1000]`，因此把这份语料原样 POST 给 `/spans:ingest` 会**整个批量 400**
  （不是只丢那一个 item）。评估台没暴露它：`evals/run.py` 的 `run_b` 直接调
  `build_chunks`，**不过校验器**。P2 的 rebuild 链路不受影响，但理由不是「它不校验」——
  `replace_projection` 开头**照样**会过同一个 `validate_inputs` —— 而是它读的 span
  来自 DB，库里只可能存有**已经过检**的值（两个写入口径都要过这个校验器）。
  四份语料都是**分析输入，不是 ingest 载荷** —— 实测只有 `crosspage` 触发这一条
  （`genesis_pdf` / `pptx_1436` / `genesis_with_layout` 都能整份过完 `validate_inputs`），
  但它们谁都不是为「能入库」而准备的。
  修法二选一（都属 P1）：`extractor._normalize_bbox` 把越界值**钳到** `1000.0`
  （注意该函数 docstring 明写「只做 shape 归一化，范围归 ingest」，钳位会动这条分工），
  或放宽 `validate_inputs` 的 `_BBOX_MAX`（会连带放宽真实入站数据的守卫）。**未决**。

## A18 · 消费侧接入（引擎侧）（2026-10-10）

- **jxa 全量 chunk 随 compile 任务进引擎（A18，`e7d81664`/`873a40e6`）——新链路**：
  任务模型新增 `engine_chunks`（`[{chunk_index, content, file_source}]`；rag 链恒空
  ⇒ 行为与从前逐字一致）。任务体前置段五步：① 锚校验（doc/tenant/kb 三元与任务
  一致，错锚会静默读回空 ⇒ 抛）② **先合成表格存档并恒写档**（用注入 ns marker 之前
  的原始 content；无表格片覆盖写空档，消「旧档回放 + P0-b 闸门误杀」）③ 逐条灌库
  （`_inject_ns_token` 注入 + 条级重试指数退避）④ 轨道等待（只作结束时机，
  empty/failed 不作真伪结论）⑤ 读回校验（唯一裁决：按提交时 status 分流
  success/duplicated/未知三桶 + canary 条件比对；读回通道剥 ns marker ⇒ 比对一律用
  注入前内容）。
- **表格片聚合存档（A18，`990eaf23`/`897caf2f`）**：7 函数把 `ctype=table_row` 片按
  `table_sig` 聚合回 `_table_ctx` 存档条目（表头锚点法、碎片按 (row_start,row_end)
  键控拼回、同键完整片优先但必留 warning）；写口提炼出无条件写档的
  `_write_table_context`（空档合法），既有三调用点走 wrapper 语义不变。
- **v2 透传与 I3 留声（A18，`77b13d0c`）**：`retry_ontology_extract` 解析并透传
  `engine_chunks`；复用在途任务会静默丢弃本次 chunks（幂等键不含 chunks 指纹与
  content_generation）⇒ warning 留声，跨世代由任务体读回校验 + 下轮对账兜底。
- **两条跨仓契约（任一侧改动必须同步）**：`_sanitize_for_dedupe` 复刻 LightRAG
  `sanitize_text_for_encoding`；表格渲染常量与 caption 前缀同源 jxa
  `table_packer.py:19-22`（`| ` / ` |` / ` | ` / `: ` / `表格明细：【表】`）。
- **import 口径**：`import html` 加在文件顶部；`_inject_ns_token` 为函数内 import
  （顶层导入 `raganything.pipeline.stages` 有循环依赖风险 + 本文件既有先例）——
  对「import 只能在文件顶部」的显式偏离，已记档
  （`Reference/Rag-anything/docs/codes-modified-a18-consume-integration.md`）。

## A11 · 音频输入支持（引擎侧）（2026-10-12）

- **audio 成为第三档 `media_kind`**（`domain/media.py` 判定单源，2026-10-12 收敛）：
  后缀 `.mp3 .wav .m4a .flac .ogg .opus .aac .wma .amr`（9 个，与平台上传配额逐字对齐）
  判 `"audio"`，走**引擎直连 ASR**（OpenAI 兼容 `/v1/audio/transcriptions`，
  `verbose_json` → segments），**不进 MinerU**。MIME 档 `audio/*` 同判（手工
  `spans:ingest` 路径；任务行恒 `mime=None`）。
- **新增错误码 `unsupported_media`（400 系，`UnsupportedMediaError`）**：
  `.avi .flv .wmv .mpg .mpeg` 在 fetch **之前**响亮拒绝（零字节下载、零 MinerU
  调用），消息含转码建议（「请转码为 mp4 后重新上传」）。裁定依据：MinerU 上传门
  是 **magika 内容标签**（非后缀，2026-10-12 实测），非 mp4 系容器的标签必不在
  白名单 ⇒ 不改 fork 前提下永久不支持；旧行为是拿内容标签的错误信息
  （实测 avi → `Unsupported file type: wav`），语义误导。
- **`.m4v` 归视频**（引擎 AV 表补一行，MinerU 侧内容标签恒 `mp4`、实测全通）。
- **产物契约（audio payload → extractor）**：`{language, duration, summary, groups[]}`；
  每组 1 条 `segment` span（时间锚 = 组内首 start / 末 end）、至多 1 条前导
  `chapter` span（`【全局摘要】` + `类型：X` 行，entity_type 可空）。**组摘要内联
  进正文**（`【组摘要】` 前缀）—— JXA 投影只有 content/file_source 两列、消费侧
  只读 `{chunk_index, content, file_source}` 三键，没有 metadata 载体可挂，
  内联是唯一能被消费到的落点。
- **分组口径（用户裁定 2026-10-12）**：~1260 字符预算连续分组（`\n` 分隔符计入
  预算，与 `text_packer` 同源 `DEFAULT_BUDGET`）、无重叠、单段超预算独立成组；
  1 组 = 1 span = 1 chunk；**chunker 零改动**（audio 走契约路径 1:1，同 av 三类）。
- **摘要链**：组级摘要（`vlm.ask_text`，max_tokens 500、并发 = `VLM_CONCURRENCY`）
  + 全局 MapReduce 综合（800）。总闸复用 `MODALITY_ENRICH`（per-task 可关 ⇒
  纯转写链路、零 LLM 调用）。组摘要失败/空回**降级成空 + 计数**
  （`audio_summary_stats`：segments/groups/summary_ok/summary_failed/
  `global_state ∈ {ok,fallback,none}`/enrich），**绝不 fail 任务**；空正文
  （思考没关）计入 `summary_failed`。
- **新配置项（5）**：`ASR_BASE_URL` / `ASR_API_KEY` / `ASR_MODEL`（默认
  `whisper-medium`）/ `ASR_TIMEOUT`（默认 1200s；服务端 180s 分片转写、长音频单
  请求拿全全局时间轴）/ `ASR_MAX_RETRIES`（默认 1，只重试瞬时抖动与 5xx）。
  ASR 未配置 ⇒ 音频任务响亮 FAILED（文档/视频不受影响）。
- **空转写响亮**：0 有效段 → `ValidationError`（防消费侧读空护栏 3 连击把
  「音频确实没内容」误报成「需重传」）。
- **交付面 `doc.media_kind` 增 `"audio"` 值**（`media_kind_for_delivery`，
  与 `decide_media_kind` 同源后缀表）。
- **调试指纹**：任务 `SUCCEEDED` 后去日志看 `audio_summary_stats` ——
  `summary_failed` 非 0 说明组的 LLM 调用失败或空回（空回 = 端点没认
  `thinking.disabled`）；`global_state` 非 `ok` 说明降级路径生效。

## 解析文本控制字符清洗（2026-12-10）

- **症状**：两份 3M 10-K 上传后「解析失败」，错误是
  `invalid byte sequence for encoding "UTF8": 0x00`，SQL 为 `INSERT INTO parsed_spans`。
  PG 的 text/varchar **不允许 NUL**（编码层拒收 0x00），整批 span 插入回滚 ——
  这份文档一条 span 都没写进去。
- **根因**：PDF 的 ToUnicode 映射表把某个字形映射到 U+0000（或用 NUL 做填充），
  MinerU 照实带进抽取结果；抽取器 `_clean_str` 只判空、不清控制字符。
- **修法**：
  - 新增 `domain/text_sanitize.py`（`strip_control_chars` / `clean_text`）：去掉 NUL
    与其余 C0 控制符，保留 `\n` / `\t` / `\r`；
  - `domain/span/extractor.py::_clean_str` 改走 `clean_text` —— **清洗放在抽取阶段**：
    切片器按 span 文本算 `char_start`/`char_end`，先删再算偏移才自洽；
  - `storage/repository.py` 兜底：`_sanitized_span_text` 覆盖 text/caption/footnote/
    list_items，`parsed_chunks.content` 与富化写回同样清洗（rebuild / 内容富化旁路）。
- **验证**：`tests/test_text_nul_sanitize.py`（本地保留，不入库）；既有 extractor /
  repository / ingest 用例 42 通过。
