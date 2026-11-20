# JonexAnything

Jonex平台的**解析产物溯源层（span projection）**。把 MinerU 的 content_list 落成带坐标的
span 表，让检索命中的 chunk 能反查到源文件上的精确位置。

## 定位

JonexAnything 是Jonex自研项目，用于替换 `Reference/Rag-anything/`。它**不是**第三方 fork。

- 设计依据与实施计划为内部文档，未随公开仓库发布。
- 公开仓库仅包含引擎源码与部署资产；`tests/`、`evals/`、`docs/` 与审计语料不对外发布。

> 仓库内可读的等价记录：
> [ARCHITECTURE.md](ARCHITECTURE.md)（架构与三条不变量）、
> [JONEX_CHANGES.md](JONEX_CHANGES.md)（决策、外部契约的坑、**已知限制**）。

## 当前阶段（P1 + P2）

- **P1 · span 层**：三张表 + 提取器 + 单事务全替换写入 + 反查接口。
- **P2 · 切片器**：`domain/chunk/` 的纯函数切片层 + 编排入口 `service.rebuild` +
  内部端点 `/chunks:rebuild` + 评估台 L1（见下方「切片（P2）」「评估台（L1）」）。

入库编排（P3）、任务服务与 `/invoke` 契约面（P4）、前端渲染（P5）**不在本阶段**。

## 快速开始

**前置：一个 PostgreSQL，且目标库已存在。** `uv run alembic upgrade head` 只建表、
**不建库** —— 库不存在时它会直接报 `database "jonex_anything" does not exist`。
本地起一个（与 `tests/conftest.py` 给测试库的写法一致）：

```bash
docker run -d --name jonex-anything-pg \
  -e POSTGRES_PASSWORD=postgres -e POSTGRES_DB=jonex_anything \
  -p 5432:5432 postgres:16-alpine
```

然后：

```bash
uv sync --extra test

export JONEX_ANYTHING_API_KEY=dev-key
export JONEX_ANYTHING_DATABASE_URL=postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/jonex_anything

uv run alembic upgrade head
uv run jonex-anything-api        # 监听 :8007
```

## 测试

```bash
cd Reference/JonexAnything
export JONEX_ANYTHING_API_KEY="dev-test-key"     # ← 缺它 → 10 条用例报「不可无鉴权启动」，看着像回归
export JONEX_ANYTHING_TEST_DATABASE_URL="postgresql+asyncpg://jonex:change-me@172.30.2.57:5432/jonex_anything_test"
export JONEX_ANYTHING_REQUIRE_PG=1               # ← 缺它 → 连不上库会静默 skip 成假绿
uv run pytest -q
```

判据：**794 passed / 0 skipped**（`skipped` 非 0 说明 `REQUIRE_PG` 没生效，属假绿）。

后两个变量都是 `tests/conftest.py` 的开关：库不可达时默认整批 `skip`（本地开发友好），
`JONEX_ANYTHING_REQUIRE_PG=1` 把它翻成 `pytest.fail` —— 所以「全绿」只能在设了它的前提下读。
`evals/` 不在本套件内（见「评估台（L1）」）。

## 接口

三个内部接口，认证走 `X-API-Key`，业务租户走 `X-Tenant-ID`（禁用值见平台的「禁止默认租户」：
空串 / `default` / `default_tenant` / `system` → 400）。

### `POST /spans:batch` —— 按 chunk 反查 span 位置

```bash
curl -X POST http://127.0.0.1:8007/spans:batch \
  -H 'X-API-Key: dev-key' -H 'X-Tenant-ID: tenant_jonex_demo' \
  -H 'Content-Type: application/json' \
  -d '{"kb_id":"kb_1","items":[{"doc_id":"doc_1","chunk_index":0}]}'
```

响应 `items` 与请求 `items` **逐位对应**（含重复项），`spans` 按 `ordinal` 升序。

### `POST /spans:ingest` —— 写入（全替换）

`chunks` **必填**（可为 `[]`）。全替换恒覆盖三张表。

## 切片（P2）

```bash
# 重算一个文档的 chunk 层（读 parsed_spans → build_chunks → 连 spans 重提交）
curl -X POST localhost:8007/chunks:rebuild \
  -H "X-API-Key: $JONEX_ANYTHING_API_KEY" -H "X-Tenant-ID: tenant_jonex_demo" \
  -H 'Content-Type: application/json' \
  -d '{"kb_id":"kb_x","doc_id":"doc_x","media_kind":"document"}'

# 投影已含模态块（image/chart）或坏锚点行时，上面这条会 409（A12 confirm 门：
# 重切会覆盖富化/资产产物，见下方 ⚠️）—— 损失面计数在 error.detail
# （asset_chunks / aext_chunks / unparsable_chunks），确认覆盖需显式带上 confirm：
curl -X POST localhost:8007/chunks:rebuild \
  -H "X-API-Key: $JONEX_ANYTHING_API_KEY" -H "X-Tenant-ID: tenant_jonex_demo" \
  -H 'Content-Type: application/json' \
  -d '{"kb_id":"kb_x","doc_id":"doc_x","media_kind":"document","confirm":true}'
```

`span_id` 每次重算都会换一批（P1 已知限制 #1）；跨版本稳定的身份是 `content_index` 与 `reading_order`。

**为什么要连 spans 一起重提交**：P1 的 ingest 是单事务全替换且 `chunks` 必填，不存在
「只换 chunks」的模式 —— 副作用正是上面那句「`span_id` 换一批」，本阶段明确接受。

响应比 `/spans:ingest` 多一个 `stats`：切片器自己的观测计数（`ChunkStats` 的**全量**转储）。
评估台读的就是这些数，其中四处口径容易读错：

- **`cells_hard_cut` 数的是硬切产生的「碎片段数」，不是单元格数**（一个 400 字单元格在
  budget=60 下报 11，不是 1 —— 实测值，见「评估台（L1）」）。
- **`table_shells_skipped` 与 `tables_unparsed` 分开计，别再合成一个读**：前者是
  MinerU 没给出文字（§5.5 步骤 1 的空壳表），后者是给了非空 `table_body` 但解析不出行
  （§8 的表格归一化失败，是解析器缺陷）。两者对 P3 的诊断含义相反，合在一起会盖掉
  真正的解析失败。三份语料实测 `tables_unparsed` 恒为 0（6 个跳过的表**全是**键缺失）。
- **有损动作不止一个；其中有两条 P3 原地补不回来。** 下表列出的**四条**有损路径
  **都已计数、可观测**，可按「丢的内容还在不在投影里」区分（⚠️ **本表不声称穷举**：
  `file_source_degraded` 的 240 字节降级链另有产地，见 `domain/chunk/file_source.py` 的「四级降级链」）：

  | 有损路径 | 计数 | 丢的内容还在投影里吗 |
  | --- | --- | --- |
  | 空壳表跳过 | `table_shells_skipped` | **不在**（`parsed_spans.text` 为空，且没产出任何 chunk） |
  | 产块守卫挡下的**块**（版式类 / 空内容且无富化路径，即规则 ② 挡下的 `code` / `list` / `equation` / av 三类等） | `chunk_emit_skipped_by_type` | **不在**（`parsed_spans.text` 为空，且没产出任何 chunk） |
  | 末尾标题丢弃 | `trailing_headings_dropped` | 在（该标题的 span 行仍持有 `text`，可被读出） |
  | 单元格硬切 | `cells_hard_cut` | 在（每个碎片段都产出了 chunk，只是按锚点无法无损重建） |

  上表按**同一个判据**分档，「**不在**」那两行的共同形状是「**上游没给出文字 + 本层没产出
  chunk 行**」：空壳表是 MinerU 没给 `table_body`；版式类（`header` / `footer` /
  `page_number` / `aside_text`）是 `extractor._text_of` 不给这四类放行文本（实测那份 200 页
  PDF：758 条版式 span 的 `parsed_spans.text` **全为 NULL**），而 2026-09-28 的产块守卫
  （`chunker.should_emit_chunk`）**只看类型** —— 将来 `_text_of` 修好也仍不产块。而 P3 只允许
  **原地改 content**（不增删、不重排）—— **没有行可以改就没有修法**。⇒ **上表四条里
  「行都不存在」的是这两条**（`tables_unparsed` 不在此列：它是**解析失败**、不是本表的
  「有损动作」，且它的 `span.text` 非空 —— 内容还在投影里）。**但这两条的恢复路径不同**：

  - **空壳表**：可（尝试）走**既有手段** —— 重新入库一次（re-ingest），或让解析侧这次真的
    给出 `table_body`；
  - **版式类**：**这两条路都不通** —— 守卫规则 ① **无条件按类型挡**
    （`chunker.should_emit_chunk` 里 `span_type in LAYOUT_TYPES` 那一支），而富化闸门
    `targets.MODALITY_CTYPES = {image, chart}`（`targets.py:42`）**不含这四类**、
    `TEXT_PATH_TYPES`（`text_packer.py:38`）也不含 ⇒ **re-ingest 一遍这四类仍一条 chunk 都不产，
    VLM 也碰不到它**。要恢复它只能动**产出层**：改守卫（规则 ① 不再按类型挡）或改 `_text_of`
    （让四类带上文本）—— 且后者**还要连同守卫一起改**才算数（守卫只看类型，见
    `chunker.py` 里「**与 `_text_of` 修复解耦**」那条声明）⇒ **属另立任务**。

  另两行丢的内容也都还在投影里（可读、可重建），只是形态受损，且都有计数可查。
  旧措辞「空壳表是本层唯一的有损动作」「空壳表是唯一一条连 chunk 行都没产出的」**都已不成立**
  —— 设计文档自己就把 `trailing_headings_dropped` 记作「第二条已知有损路径」、`cells_hard_cut`
  也明写有损；而产块守卫之后，版式类同样「连 chunk 行都没产出」。

- **`chunk_emit_skipped_by_type`（与同形状的 `noise_gate_hits_by_type`）是**三态字段** ——
  判的是 `is None`、不是真值**：`None` = 这一步没跑（老快照 / 从别的入口构造的 `ChunkStats`）、
  `{}` = 跑过且**零丢弃**、`{type: n}` = 跑过的分列数。⚠️ `{}` 是 **falsy** ⇒
  写成 `if stats.chunk_emit_skipped_by_type:` 会把「跑过、零丢弃」重新塌回「没跑」——
  那正是立三态要防的坑（同契约的字段注释在 `domain/chunk/models.py`）。

P2 只做「重算既有投影」；**入库链路不走它**（P1 的 ingest 是「chunks 必填的全替换」，理由见
`service/ingest.py` 的模块说明），`rebuild_chunks` 在**生产代码里的唯一调用点**是 HTTP 端点
`POST /chunks:rebuild`（`api/routers/chunks.py`）。硬边界由谁承载、P2 追加的两条不变量，见
[ARCHITECTURE.md](ARCHITECTURE.md)。

⚠️ **重算会覆盖 P3 写入的 `content`，并抹掉 `aext` 锚点。** `/chunks:rebuild` 按 `parsed_spans`
**重新生成**每个 chunk 的 `content` 与 `file_source`；而富化（P3）是**原地替换**
`parsed_chunks.content`、资产上传段是往 `file_source` 里**补** `aext` 的 —— 两者的产物落在
**同一批列**上。⇒ 对**已富化**的文档跑一次重算：VLM 生成的 `image` / `chart` 描述被**覆盖回
空占位**、`aext` 锚点**消失**。实测（一份 200 页 PDF，306 个 image/chart 块）：
空块 `image` 23 → 164、`chart` 0 → 27（**共 168 条** VLM 描述被覆盖：`image` 141 + `chart` 27）；
带 `aext=` 的锚点 **283 → 0**。
🔴 此时 `POST /chunks:enrich`（**重跑富化**）**也救不回来** —— 它靠 `aext` 去对象存储定位
资产，锚点没了就整批空转（实测 `skipped_no_aext: 306`、`written: 0`）
⇒ **恢复只能重新入库**（走 ingest 管线：投影 → 资产上传 → 富化）。

🛡️ **A12 confirm 门：上面的损失不会「不报错」地发生。** 重算前会先扫描现有投影，发现
模态块（`ctype ∈ {image, chart}`）或坏锚点行时，**未带 `"confirm": true` 一律 409**
（`error.code: "conflict"`）—— 损失面计数在 `error.detail`（`asset_chunks` / `aext_chunks` /
`unparsable_chunks`），解除方式是显式确认（见上方 curl 示例第二条）。判据是**宽口径**：
模态块**存在即拦**，不限于带 `aext` 的（资产段失败不阻塞富化、总闸可关 ⇒「无 `aext` 却已
富化」是现实状态，只认 `aext` 必漏）；误报面只是多一次显式确认。

## 视觉块的 VLM 判据（P2 钉契约，P3 实现）

| 块类型 | MinerU 的解析文字 | 判据 |
| --- | --- | --- |
| `table` | `table_body` | 非空且能解析出行即用，不调 VLM（解析不出行 → `tables_unparsed`，见上） |
| `image` | `img_caption` / `img_footnote` | **一律调 VLM**（caption 是标题不是内容；作上下文喂给它，失败时作兜底正文） |
| `chart` | `content`（实测恒为空） | **必调 VLM**，prompt 抽结构化数据 |

⚠ 「图表样本」目前在仓库里**不存在**（全仓 1119 个 JSON 搜不到 `chart` item）——
`evals/corpus/chart_sample.json` 需要重新产一份，产不出前 §7.1 的结论按「待复现」对待。

⚠ **空壳表（`table_body` 缺失）在 P2 被跳过、不产 chunk，且 P3 也回填不了它**：P2 已把
发号定稿，P3 只允许**原地改 `content`** —— 被跳过的空壳**没有行可以改**。要让 VLM 兜底
它只有一条路：**重新入库一次**（re-ingest），不是一次原地编辑。旧措辞「VLM 兜底归 P3」
请按此理解 —— 它不是「P3 会把它补上」。

（同样是「没产 chunk」，但**解析失败**的空表（`table_body` 非空、解析不出行）走的是
另一个计数 `tables_unparsed`：那是解析器的缺陷，不是数据源限制，不能按本节的口径
当成「MinerU 没给文字」处理。）

## 已知行为变更（需同步本体 / 检索侧）

`table_sig` 不再是纯粹的表头指纹：现在是 `md5(f"{doc_id}|{table_idx}|{header}")[:8]`。
**跨文档同名表不再合并到同一个 Neo4j 节点**（本体侧 `table_node_name` 只用 sig 造节点名）。
这是有意的（跨文档碰撞被 `search_service.py:3340` 记为缺陷，且有过 29433 实体写不进去的
实证事故），但属**行为变更**，接线方需知悉。

## 不变量

以设计文档 §13「P1 数据不变量」那张表为准；该文档**未入库**（见上方说明），
clone 后请读 [ARCHITECTURE.md](ARCHITECTURE.md) 的「三条不变量」+「P2 追加的两条不变量」
（另见同页的「不跨硬边界由谁承载」——那里记着一条**死代码**与一个容易修错的方向）与
[JONEX_CHANGES.md](JONEX_CHANGES.md) 的 P1 / P2 小节，并在 `tests/` 里逐条对照。

本阶段**已知限制**（`span_id` 不稳定、`parsed_spans.text` 只写、`list` 类型 `text`
恒为 NULL 等）另见 [JONEX_CHANGES.md](JONEX_CHANGES.md) 的「已知限制」。

## 评估台（L1）

同一份真实 MinerU `content_list` 上跑两遍切片，出并排指标表：

- **A** = 旧 `pack_text_blocks` 的**冻结快照**（[`evals/baseline_text_packing.py`](evals/baseline_text_packing.py)，
  出处 `Reference/Rag-anything/raganything/utils.py:1063-1322`；**只用于对比，任何生产代码都不得 import**）
- **B** = 新切片器（`jonex_anything.domain.chunk.chunker.build_chunks`）
- **`B_semantic`** = **同一个新切片器、只把语义档打开**（乙阶段 T7a；**只在给 `--semantic`
  时出现**）—— 是 `B` 的**内部**对照，不是 A 的第二个对手（见「乙阶段 T7a」一节）

`evals/` **故意不进 pytest 主套件**（`pyproject.toml` 的 `testpaths = ["tests"]` 已排除）：
它含一份故意保留的旧实现拷贝，混进测试目录容易被当死代码清掉。

⚠ **但「不进主套件」的边界要说准**：`testpaths` 挡的是「把 `evals/` 当**测试目录**去
collect」，**不挡** `tests/` 里的用例 `import evals.*` —— `tests/test_evals_metrics.py`
就在 `from evals.metrics import content_coverage, output_char_ratio`。故实际覆盖是
**`content_coverage` / `output_char_ratio` 两个指标有用例；`run.py`（A/B 两条链路、
报告结构、CLI）与其余 8 个指标零覆盖**。⇒ 改 `run.py` **不会有用例变红**，唯一的保险是
不带 `--semantic` 重跑四份语料、与改之前的产物**逐字节**对照（做法见「乙阶段 T7a」）。

```bash
cd Reference/JonexAnything
uv run python -m evals.run --corpus evals/corpus/genesis_pdf.json --out evals/report_genesis.json
uv run python -m evals.run --corpus evals/corpus/pptx_1436.json  --out evals/report_pptx.json
uv run python -m evals.run --corpus evals/corpus/crosspage.json  --out evals/report_crosspage.json
uv run python -m evals.run --corpus evals/corpus/genesis_with_layout.json --out evals/report_genesis_with_layout.json
```

⚠ **`evals/corpus/` 里的四份 JSON 是「分析输入」，不是 ingest 载荷。** 它们按
MinerU `content_list` 原样落盘，**没有**按 P1 的范围守卫清洗过。实测只有 `crosspage`
触发这一条：第 80 项 `bbox=[166, 84, 831, 1001]`，`1001 > 1000` 会被
`repository.validate_inputs` 拒掉，原样 POST 给 `/spans:ingest` 是**整个批量 400**
（不是只丢那一个 item）；`genesis_pdf` / `pptx_1436` / `genesis_with_layout` 能整份过完
校验，但同样不是为「能入库」而准备的。别拿它们跑入库链路；本台不过校验器（`run_b`
直接调 `build_chunks`），所以这件事在本台里看不见。修法（钳位 / 放宽守卫）属 **P1**，
已记进 [JONEX_CHANGES.md](JONEX_CHANGES.md) 的「P1 遗留」，**本分支不动 P1 代码**。

**第四份 `genesis_with_layout`（121 项）= `genesis_pdf` 原样 + 4 项**（`header` / `footer` /
`aside_text` 各 1，外加 1 条 `code_body` 为空的 `code`）—— 它是**产块守卫的减量判据**
（spec 2026-09-28 产块守卫）：前三份一条版式类都没有 ⇒ 它们的
`B.stats.chunk_emit_skipped_by_type` 恒为 `{}`，只能证明「守卫零副作用」，
**证明不了「守卫在减量」**。这份语料的 4 项**全部**被守卫挡下
（`chunk_emit_skipped_by_type = {header: 1, footer: 1, aside_text: 1, code: 1}`，
而 `B.chunks` / `text_chunks` 与前一份**逐值不变** —— 46 / 14）；把守卫整个短接掉，
它会变成 `B.chunks = 50`、该计数回到 `{}`（= 那 4 条空占位块），
即「守卫废掉」在产物上可见。⚠ 它锁的是**结果**不是**规则**：单独删掉规则 ①
（类型闸）、只留规则 ②（空内容闸），报告**逐值不变** —— 版式类的文本在提取阶段
就被 `_text_of` 丢空，两条规则都拦得住同一批 span；规则 ① 自己的覆盖在
`tests/test_chunk_chunker.py`（直调谓词、以及带文本的 `header` span 过 `build_chunks`）。
⚠ **本 README 下文所有「三份语料」的实测数字仍只指** `genesis_pdf` / `pptx_1436` /
`crosspage` **那三份**（甲 / 乙阶段的度量表按那三份出、未重算）；
`genesis_with_layout` 只作守卫判据，**不进那些表**。

**对比范围是「文本路径」**：A 只喂文本块 —— 冻结函数自己的契约就是「输入是 stages 侧
分派后的纯文本块序列（硬边界 table/image/equation 已由调用方在进本函数前冲刷）」；
表格在旧管线里走 `pack_rows`、图片/公式/代码是不产 chunk 的硬边界，都不在本台范围内。
故 `A.chunks` 与 `B.chunks` 口径不同，报告里另给 `text_chunks`（五条指标只对文本路径的
chunk 计，见下）。

### 报告的形状：每个数都带**样本量**

报告 JSON 里**没有裸数字** —— 每条指标是 `{"value": …, "checked": …, "total": …}`：

- **空样本 `value = None`**，不是 1.0 / 0.0。「没东西可测」与「测了且全过」在报告里
  必须长得不一样（旧实现里 ③ 空样本返回 1.0、④ 返回 0.0，两个都是「完美默认值」）。
- ① 另报 `n_discriminating`（**真正能判出违规**的样本：源块被更靠后的 chunk 继续）；
  ④ 的 `n_discriminating` 是「确实混了 ≥2 个标题」的 chunk 数；⑤ 报「带偏移的引用 /
  全部引用」（表格行与契约占位行的引用**刻意不带偏移**，那是「还没有」不是「对不上」）。
- ② 报 `n_chunks` / `n_tokens`；没有 token 计数时 `oversize_ratio = None`。
- ③④ 各有**两列标题真值**（见下）；⑤ 有三项（偏移 / 切片对源文本 / 正文覆盖率）；
  A / B 两侧各另报 **`content_coverage` / `output_char_ratio`**（甲阶段 T6 接进来的两项
  **源侧**指标，口径见「甲阶段 T6」一节 —— 其中只有 `content_coverage` 读 `source_refs`
  那条独立通道；`output_char_ratio` **不读它**，只看传入 chunk 的 `content` 长度与
  `source_lengths`）；
  `B.stats` 是切片器自己的 `ChunkStats` 全量转储。

### 实测（2026-09-22 首测；**B 侧行 / ⑤ 列于 2026-09-27 甲阶段 T6 复跑更新**，`tiktoken` o200k_base 可用）

**样本量**（`genesis`/`crosspage`/`pptx` 三份语料的 B 侧合计 **277** 个文本 chunk，
A 侧合计 34）：

> ⚠️ **B 侧各行是 2026-09-27（甲阶段 T6）复跑值**。原表（2026-09-22）的 B 侧是 **T3/T4 之前**
> 的切片器 —— 噪声门与标题判据两处改动都落在文本路径上，B 侧的 chunk 划分随之改变，
> **A 侧逐值未变**（老打包器一行没动）。B 侧旧值：`43 / 11 / 161 / 12 / 44 / 12`（chunks /
> text_chunks，`genesis`、`pptx`、`crosspage`）。

| 语料 | 侧 | chunks | text_chunks | ① 样本（checked/total） | ① **可判** | ③ 样本（regex_rule / text_level） | ④ **可判**（regex_rule / text_level） | ⑤ 引用（带偏移/全部） | ⑤ 覆盖样本 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `genesis_pdf`（117 项） | A | 11 | 11 | 11 / 11 | 0 | 11 / 11 | 0 / 0 | — | — |
| | B | 46 | 14 | 14 / 14 | **0** | 13 / 13 | **2 / 0** | 60 / 92 | 14 |
| `pptx_1436`（1436 项） | A | 12 | 12 | 12 / 12 | 0 | 12 / 12 | 0 / 1 | — | — |
| | B | 397 | 248 | 248 / 248 | **0** | 248 / 248 | **89 / 0** | 1566 / 1715 | 248 |
| `crosspage`（117 项） | A | 11 | 11 | 11 / 11 | 0 | 11 / 11 | 0 / 0 | — | — |
| | B | 47 | 15 | 15 / 15 | **1** | 14 / 14 | **2 / 0** | 62 / 94 | 15 |

**三份语料上「几乎没有可判样本」的指标**（说清楚，免得把默认读数当结论）：

- **① 只有 1 个可判样本**（277 个文本 chunk 里只有 `crosspage` 的 1 个其源块被更靠后的
  chunk 继续；A 侧三份全为 0）。`0.0` 因此是**弱证据**：它说明「已发生的切点都在块边界上」，
  不是「切点从不出错」。
- **④ 在独立真值列（`text_level`）上 B 侧三份都是 0 个可判样本**（0 个 chunk 跨了 ≥2 个
  标题）；旧规则列（`regex_rule`）上 B 侧 `pptx` 有 **89** 个（`n_max = 41`）—— 那是**旧判据**
  把大片正文短行数成标题的结果（A 侧 `pptx` 在独立列上是 1 个、`n_max = 2`），**不是**
  「一个 chunk 混了多个主题」。🔴 **`text_level` 那一列的 `0.0` 不是「默认读数」，是该列在本设计下
  恒为 0** —— 它的真值集合与切片器的切点规则**同源**（标题恰好都是切点、又恰好都不进
  `block_indexes`），详见下文「语义档」一节的判据作废说明与 spec §7.0。
- **⑤ 的失配分类没被这三份语料触发**：60 / 1566 / 62 条带偏移引用**全部**既是合法区间、
  又是源文本的连续子串（`mismatch_classes` 为空）。这些分类是**手工构造的 ChunkView**
  逐个触发验证的（指标层：`out_of_bounds` / `source_missing` / `not_substring`；
  分类函数层：`whitespace_differs` / `whitespace_only_differs`），**不是**从这三份
  真实语料上观察到过一次的东西。
- ③ 的样本在 B 侧是 13 / 248 / 14 个 chunk（A 侧 11–12），**都不是统计结论**。

**指标值**：

| 语料 | 侧 | ① 句中切断率（判/样） | ② tokens p50/p95/max（n） | ② 超限比 | ③ regex_rule（ok/n） | ③ text_level（ok/n） | ④ regex_rule | ④ text_level | ⑤ 偏移 | ⑤ 切片↔源文本 | ⑤ 正文覆盖率 |
| --- | --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `genesis_pdf` | A | 0.0（0/11） | 49 / 510 / 510（11） | 0.0 | 1.0（11） | 0.727（8） | 0.0 | 0.0 | N/A | N/A | N/A |
| | B | **0.0**（0/14） | 55 / 517 / 517（14） | 0.0 | **0.846**（11） | **1.0**（13） | **0.714** | **0.0** | **1.0**（60/92） | **1.0**（60/60） | **0.9903** |
| `pptx_1436` | A | 0.0（0/12） | 52 / 65 / 65（12） | 0.0 | 1.0（12） | 0.167（2） | 0.0 | 0.75 | N/A | N/A | N/A |
| | B | **0.0**（0/248） | 34 / 107 / 354（248） | 0.0 | **0.060**（15） | **1.0**（248） | **2.024** | **0.0** | **1.0**（1566/1715） | **1.0**（1566/1566） | **0.9043** |
| `crosspage` | A | 0.0（0/11） | 49 / 595 / 595（11） | 0.0 | 1.0（11） | 0.727（8） | 0.0 | 0.0 | N/A | N/A | N/A |
| | B | **0.0**（0/15） | 55 / 501 / 501（15） | 0.0 | **0.786**（11） | **1.0**（14） | **0.667** | **0.0** | **1.0**（62/94） | **1.0**（62/62） | **0.9954** |

**先说这份台子到底证明了什么。** 三条验收判据（设计文档 §9.2）在三份语料上**仍然成立**，
但 ⚠️ **读法在 T3/T4 之后变了 —— A 与 B 在文本路径上不再是同一个打包器**：

- ① 三份都是 `0.0`；可判样本只在 `crosspage` 的 B 侧出现 1 个（A 侧三份全为 0）。
- ③ 保留的标题**条数** `n_ok(B) >= n_ok(A)`：**两列真值下都成立**（`regex_rule` 列
  `11/15/11` 对 `11/12/11`；`text_level` 列 `13/248/14` 对 `8/2/8`）。
- ④ `B <= A`：**在独立真值列（`text_level`）上成立**（`0.0` 对 `0.0 / 0.75 / 0.0`）；
  **在旧规则列（`regex_rule`）上 `pptx` 不成立**（B `2.024` 对 A `0.0`）—— 那不是退步，
  是旧判据把 502 项正文短行当成了「应有的标题」（见「③④ 的两列标题真值」一节的 ⚠️）。
  ⚠️ **但这条在 `text_level` 列上是「空真」**：B 侧该列恒为 0（见下文「语义档」一节的判据作废说明），
  而 0 ≤ 任何非负数 —— **它不构成「B 不劣于 A」的证据**，只是一条恒真式。

**B 侧的分包结果已与 A 侧分道**：文本 chunk 数 `14 / 248 / 15`（A 侧 `11 / 12 / 11`），
② 的分布随之不同（`pptx`：B `34/107/354` 对 A `52/65/65`）。成因是两处**落在文本路径上**的
改动：**噪声门在 T4 之后不再作用 `text` / `page_footnote`**（671 项回到正文）、
**标题判据在 T3 之后由 `text_level` 真值派生**（`pptx` 217 项标题 ⇒ 标题处起新包）。
⚠ 旧措辞「在文本路径上 A 与 B 就是同一个打包器」「唯一一处真实差异在 `crosspage`」
**自 T3/T4 起是错的**（那是 2026-09-22、两处改动之前的读数），已按此改写。

**那「本期到底修好了没有」的证据在哪？** 不在上面这两个表里 —— 它们在文本路径上量的是
「切点 / 包头 / 跨主题」的形状，**都不问「源内容丢了没有」**。答案是 **T6 接进报告的
`content_coverage`（源侧覆盖率）**：`pptx_1436` 的 A 侧把 11279 字符的源压成 1063 字符
（`output_char_ratio` **0.094**，即「丢了约 91%」那个说法），B 侧源覆盖率 **0.970**、
产出 **1.63**。详见下一节。

**P2 的新增内容不在这五项指标的射程内。** 表格路径（行组切分 / 分组边界 / 可重建锚点）、
契约占位行、以及「按锚点无损重建」这件事，A 侧**根本没有对应物** —— 五条指标里没有
任何一条会因表格打包器写错而变红（表格 chunk 在 ③④ 里不计入，在 ⑤ 里只贡献
「不带偏移的引用」那部分分母）。它们的证据在别处：**单测**
（`tests/test_chunk_table_packer.py` 等，每条断言都写明它杀死的变异）+ **结构论证**
（行是语义原子 ⇒ 永不在行中间切；发号在 P2 定稿 ⇒ P3 只改 `content`）。评估台在这里
只承担一件事：**钉住「改表格路径没有把文本路径改坏」**。② 的 `oversize_ratio` 三份
都是 0（上限 1200）。
**A 侧无 span 引用**，故 ⑤ 对它是 N/A，③④ 对它是**近似**（用包自带的 `block_count`
做「块 → 包」的单调指针对映），不是等价数据。

② 一列取的是 `length_text`（**文本路径**，与 A 同口径）；报告 JSON 里另有 `length`
（B 的**全量** chunk，含表格 / 契约类占位行）—— 那一列 A 侧没有对应物，混着比会失真
（`pptx_1436`：B 的 132 个契约占位行等非文本 chunk 把**全量列** `chars_p50` 拉到 **40**，
而**文本路径那一列**是 **63**；两值都从 `report_pptx.json` 的 `B.length` / `B.length_text`
实读）。两者 `oversize_ratio` 都是 0。

### 甲阶段 T6：源侧覆盖率与输出膨胀率（本期基线）

`content_coverage` 与 `output_char_ratio` 是 **D12 新增**的两个指标（`evals/metrics.py`），
回答的是**源侧**的问题 —— 与 ⑤ 的 `body_coverage`（问「输出的每个字溯源得到吗」）
**方向相反**：「**源内容有没有丢**」。这正是甲阶段的病灶所在（spec §2.2：切片器在 PPTX 上
丢弃约 91% 的内容）。

**口径（读这两个数之前先看这里）**：

- **分母 = `is_text_path`**（引擎侧同值常量 `TEXT_PATH_TYPES`：`text` + `page_footnote`），
  `pptx_1436` 上是 **1288 项 / 11279 字符**。**不是** `span_type == "text"` 那套
  （1282 项 / 11237 字符，差的 6 项是 `page_footnote`）—— 两个数按各自口径都能复现，别混着核。
- **分子 = 源 span 上被至少一个 chunk 引用到的字符**（区间取**并集**，重叠引用不重复计；
  区间先夹到源长度内再并集 —— 越界引用不能靠「伸到源之外」把覆盖率抬过 1）。
- 引用通道是 `ChunkView.source_refs`（**源 span 文本坐标**，跨包**不**重置）—— 与 ⑤ 读的
  `span_refs`（`content` 坐标、每包从包头之后的 `body_base` 重起）是**两条不可互换的通道**。
  喂错**不报错**、只给貌似合理的数：同一份 B 侧 `pptx`，源坐标 **0.970** vs content 坐标
  **0.243**。`evals/run.py::compare` 为此加了一道硬断言：**B 侧 `checked == 0` 直接
  `AssertionError` 退出**（漏接线时 `content_coverage` 返回 `value = 0.0` 且 `checked = 0`，
  报告读起来正好是反的 —— 「源 97% 全丢」）。

**实测（2026-09-27，甲阶段 T6 复跑）**：

| 语料 | 侧 | `content_coverage` | 样本（checked/total） | `output_char_ratio` | 产出 / 源字符 |
| --- | --- | ---: | ---: | ---: | ---: |
| `genesis_pdf` | A | 0.0 | 0 / 83 | 0.805 | 2227 / 2765 |
| | B | **0.867** | 57 / 83 | **0.918** | 2537 / 2765 |
| `pptx_1436` | A | 0.0 | 0 / 1288 | 0.094 | 1063 / 11279 |
| | B | **0.970** | 1254 / 1288 | **1.627** | 18348 / 11279 |
| `crosspage` | A | 0.0 | 0 / 83 | 0.892 | 4446 / 4985 |
| | B | **0.926** | 56 / 83 | **0.960** | 4786 / 4985 |

- **PPTX 的病灶修掉了**：A 侧把 11279 字符的源压成 1063 字符（0.094），B 侧源覆盖率
  **0.970**。这是本期对外的那一个数。
- 🔴 **A 侧的 `0.0` 成因要读准**：`content_coverage` 在「`checked == 0` 而源非空」时返回
  `0.0` 而非 `None`（**这不是空样本档** —— 空样本给的是 `None`；这一档表达的是
  「源在、一个字都没被覆盖 = 真·全丢」，报 `None` 反而会把病灶藏起来）。
  A 的读数**字面命中这一档，但成因不同**：A（老打包器）**不产任何 span 偏移** ⇒
  `source_refs` 恒空、一个可追踪引用都没有。所以它的含义是「**没有任何可追踪引用**」，
  **不是**「打包器把源内容丢了」，**也不是**一条「B 不劣于 A」的验收证据 ——
  那条比较恒真、无信息量（B 的证据是它自己的绝对值 + 两侧的 `output_char_ratio`：
  0.094 → 1.627）。A 侧真正有意义的只有 `output_char_ratio`（源 11279 → 产出 1063）。
- `output_char_ratio` 的**分子分母必须同范围**：它的分子**不按 `kind` 过滤**、分母只含
  文本路径 ⇒ `run.py` 传进去的是**滤过 `kind == "text"` 的 chunk 列表**。不滤会让表格 /
  契约 chunk 的输出只进分子：`pptx` 上是 **2.99**（虚高约 83%）而不是 1.63，且
  「pptx 明显 > PDF」这个预期照样成立 —— 报告里看不出来。
- **未覆盖的是什么**（`uncovered_chars` 的构成，逐条核过，非估计）：三份语料未覆盖的
  **全部**字符（`pptx` 338 / `genesis` 368 / `crosspage` 368）都落在**从未进过任何包头行**
  的 `text_level` 标题 span 上（`pptx` 34 条 / `genesis` 26 条 / `crosspage` 26 条 ——
  与「未覆盖字符集」逐条相等；`crosspage` 另有一条**空文本** span 从未被引用，
  0 字符、不进分子分母。把 `text_packer._render_head` 换成一版记账的即可复现）。
  🔴 **主成因是两级窗口裁剪**（`heads[-HEAD_LEVELS:]`，`HEAD_LEVELS = 2`），它解释
  **34 条里的 30 条**（**338 字符里的 306**）；**与「后面是不是硬块」无关** ——
  夹具实测：`[标题一, 表格, 正文甲。]` 与 `[标题一, 代码块, 正文甲。]` 里 `标题一`
  **照常进包头**（`【标题一】`，未被丢），只有标题串长于窗口时才整条消失
  （`[标题一,标题二,标题三,正文]` 与 `[标题一,标题二,代码块,标题三,正文]` 都是
  `【标题二 / 标题三】`、`标题一` 整条不见）。
  🔴 **剩下 4 条 / 32 字符是另一条独立成因，窗口收不回来**：`pptx` 的 `ro 1431–1434`
  （`**一級功能**` / `**二級功能**` / `**三級功能**` / `**功能说明**`，level 3，紧挨文档
  最后一个表格）是**文末的连续标题串** —— 它们在窗口里，但**后面再没有任何正文包来收留**，
  故一条都没渲染。**实测（决定性）**：把 `HEAD_LEVELS` 置 99 重跑 ⇒ `genesis` /
  `crosspage` **`1.0000`**（窗口确是它们唯一的成因）、`pptx` **`0.9972`**，残余正是这
  4 条 —— 与 `B.stats.trailing_headings_dropped = 4` 是同一个 4（上文「度量诚实性」第 1 条
  印的就是它）。占缺口 **9.5%**（32 / 338）。
  ⚠️ **别把这条读成「想再往上就得动 `HEAD_LEVELS`」**：窗口开到 99 的**上限就是 `0.9972`**，
  最后那 `0.28%` 要动的是**文末标题的处置**（「末尾标题串该不该产出」本身是个独立议题，
  比动 `HEAD_LEVELS` 更该单独立项）—— 照「调大 `HEAD_LEVELS` 拿 1.0」去改，只会从
  `0.9700` 走到 `0.9972`，然后困惑于为什么拿不到 1.0。
  **一条页眉页脚都不在其中**（那类走 `page_footnote`、属文本路径、正常被覆盖）——
  原先猜的「该丢的页眉页脚」实测**不成立**。
- ⚠️ **一条既有静默丢失（不属本期范围、D13 有意不动）**：连续 ≥3 个标题 span 时，两级窗口
  把较早那个**整条挤掉**，而 `trailing_headings_dropped` **抓不到**（`pending_heads` 会被
  下一次成功出包清零）。两行夹具可复现：`[标题一, 标题二, 标题三, 正文甲。]` → **1 个
  draft**、content 为 `【标题二 / 标题三】\n正文甲。`、`reading_order 0` 整条消失，
  而计数器 `trailing_headings_dropped = 0`。`content_coverage` 会（**正确地**）把这几个
  字符算成未覆盖 —— **读报告时别把它当成打包器的缺陷**，它是 `HEAD_LEVELS` 的既有取舍
  （老 `_render_pack_head` 同款）。
- ⚠️ **门禁 ②（文本包 `p50`）在 `pptx_1436` 上未达 —— 已裁定：接受并记档（2026-09-27）**。
  **两个参照物下的判决都是「未达」**：

  | 语料 | A（原口径参照） | B₀（新口径参照 = 修复前的同一打包器） | B（本期） | 判决 |
  | --- | --- | --- | --- | --- |
  | `pptx_1436` | `93 字符 / 52 tok` | `93 / 52` | **`63 / 34`** | 🔴 **未达** |
  | `genesis_pdf` | `140 / 49` | `140 / 49` | `149 / 55` | 达标 |
  | `crosspage` | `140 / 49` | `145 / 50` | `149 / 55` | 达标 |

  B₀ = **甲阶段开始前的提交 `818c6b3b` 的 B 侧**（把那份代码整树 `git archive` 到仓外、
  用**它对版的评估台**在三份语料上实跑；**同一个打包器，只差本期的标题判据与噪声门**）。
  **原口径（`p50 >= A 的 p50`）的事实与数照录在此，不删** —— A 的 p50 来自一个**丢弃了
  91% 内容的退化基线**（它只留 12 个「大块」），拿它当标杆等于**把「丢弃内容」奖励成
  「切得好」**，故参照物改写为 B₀。
  ⚠️ **注意：`pptx` / `genesis` 上 `B₀ ≡ A`（逐值相同）** —— 因为修复前的 B 与 A 在文本
  路径上**本来就是同一个行为**（`text_rules.py` 模块头：「与旧实现同值，保证 A/B 可比」）。
  **所以改写参照物在数值上是空操作**：它解决的是**归因**（把变化归到本期的判据 / 噪声门，
  而不是「换了个打包器」），**不解决判决**。**别读成「换了参照物 ⇒ 门禁过了」。**
  **成因**：包确实变碎了 —— **判据换成真值 + 噪声门收窄后，`pptx` 有 217 项由非标题变成
  标题，而 `boundaries.py` 的「标题处起新包」随之生效** ⇒ 文本包数 `12 → 248`、
  p50 `93 → 63`。**这是「内容不再被丢」的直接结果**：A / B₀ 的 p50 之所以大，恰恰因为它们
  各只留了 12 个包、丢了绝大部分内容。
  **裁定：接受（用户 2026-09-27）** —— 理由：① 粒度变细是**正确识别标题**的直接结果，
  不是缺陷；② **下游 LightRAG 目前不消费**（引擎已不再写 LightRAG）；③ 要「调回更粗」就得
  改边界策略（不因每个标题都起新包），那是**行为变更**、会作废评估台基线，属独立议题。
  **若将来重接 LightRAG，需连同粒度一并重新评估。**
  （背景，不是门禁）另量的「源单元天然尺度」：`pptx` 的源单元 p50 只有 **6 字符**，B 的包
  p50 `63` 字符、每包仍聚合 **~5.2 个源单元** —— 它比任何打包器基线都松，拿它做门禁等于
  没有门禁，故只作背景。
- ⚠️ **本期起切片粒度显著变细，下游展示面跟着变（已裁定：接受，不改代码）**：
  `pptx_1436` 的**文本 chunk 数 `12 → 248`**（成因：标题判据换成真值后 `boundaries.py:47`
  的「标题处起新包」生效，`pptx` 有 217 项由非标题变成标题）。**这是「内容不再被丢」的
  直接结果，不是回归** —— 旧行为只显示 12 行，恰恰因为它丢了 91% 的内容。
  **具体影响面**：**平台文档详情页**走 `capabilities/knowledge_base/services/document_service.py`
  → 引擎适配器 `jonex_core/capability/atomic/jonex_anything/jonex_anything_adapter.py`
  的 `_list_chunks`（`limit` 缺省 ⇒ `page = rows`，**不截断**）—— 同一份 PPTX 的详情页会
  从 **12 行变 248 行**，**248 条会完整呈现**。
  ⚠️ **别与另一条路混淆**：引擎的 **HTTP** 端点 `GET /chunks`
  （`api/routers/chunks.py::list_chunks_endpoint`）**默认封顶 200、上限 1000**（它自己的
  docstring 就写着「不传 `limit` 不是全量」）—— **平台不走那条**，详情页读的是上面那个
  in-process 适配器口。两条路的 `limit` 语义相反，认错一条就会把「248」误算成「200」。
  用户已裁定**接受**该变化（不改接口、不加分页）。
  注：**下游 LightRAG 目前不受影响** —— 引擎已不再写 LightRAG（chunk-only 边界收缩；
  `src/` 内无推送路径，迁移 `0004_drop_push_columns` 已删掉推送计数与 LightRAG 文档 ID
  三列）。**若将来重接 LightRAG，需重新评估粒度。**
- **没有为了对上任何目标值调过参**：计划里的「PPTX 的 B 侧 ≥ 0.80」是**工程目标、不是硬
  门禁**，且写在口径未定时。上表是原样跑出来的数（`pptx` 0.970 高于它，`genesis` 0.867
  也高于它，`crosspage` 0.926 高于它 —— 未覆盖部分见上一条）。

### 乙阶段 T7a：语义档开 / 关对照列（`B_semantic`）

乙阶段给切片器加了**第四档判据**（语义边界，spec §4）。本台的回答是加一列
`B_semantic`：**同一份语料、同一套 `SpanRecord`、同一个切片器，只把语义档打开**，
与 `B` 并排。它**不是** A 的第二个对手 —— A 是冻结的旧实现快照，连 `span_refs` 都不产，
与「语义切点加得对不对」没有可比性；要回答的是 spec §8 那一问：**在甲已修好的基线上，
语义档有没有让 ④ 更好**。

```bash
cd Reference/JonexAnything
export JONEX_ANYTHING_API_KEY=test        # ⚠ 构造 Settings 要它（服务没有无鉴权模式）
export JONEX_ANYTHING_SEMANTIC_BASE_URL=http://127.0.0.1:20487   # 不带 /v1，见下
export JONEX_ANYTHING_SEMANTIC_MODEL=Qwen3-Embedding-8B
export JONEX_ANYTHING_SEMANTIC_API_KEY=<your-api-key>   # 由部署环境提供
uv run python -m evals.run --corpus evals/corpus/genesis_pdf.json --semantic --out "$TEMP/sem_genesis.json"
```

- `--semantic` **自己把开关打开**（不必再设 `JONEX_ANYTHING_SEMANTIC_ENABLED`）；端点配齐
  交给 `Settings` 的**启动期校验**把关 —— 开了却没配 `BASE_URL` / `MODEL` 会当场抛错，
  而不是每次运行都静默落到 `semantic_embedding_unavailable`。
  ⚠️ 它是**覆盖**、不是「缺省打开」：`evals/run.py` 把它写死在 `overrides` 里
  （`{"semantic_enabled": True}`，显式关键字优先于 env）⇒ 就算环境里显式设了
  `JONEX_ANYTHING_SEMANTIC_ENABLED=false`，给了 `--semantic` 照样**开档**。
  要关就**别给这个参数** —— 那条路上连 `B_semantic` 这个键都不出现（见下）。
- `--semantic-percentile` / `--semantic-max-units` 覆盖这两项参数（校准 P ∈ {10,25,50} 用）；
  **没给 `--semantic` 就给它们会当场报错**，不静默忽略。
- `BASE_URL` **不带 `/v1`**：`EmbeddingScorer` 拿它当 httpx 的 base、自己拼相对路径
  `/v1/embeddings`（`service/semantic_scoring.py` 构造 `EmbeddingConfig` 那一处）。

🔴 **不给 `--semantic` 时，报告里连 `B_semantic` 这个键都不出现**，产物与乙阶段之前
**逐字节相同** —— 本台是「量 A/B 的尺子」，尺子自己动了就量不准。这条是 T7a 的验收核心，
也是 `run.py` 唯一的回归保险（它零用例覆盖，见上文「不进主套件」那段）。

**原判据（spec §8）**：`B_semantic.topic_mix_rate.text_level.value` **≤** `B` 的同名列
（④ 下降），且 `B_semantic.length_text` 相对 `B` **不劣化**（② 的 p50 / p95 不塌）。

🔴 **这条 ④ 判据已于 2026-09-27 作废：它在 `text_level` 口径下结构性不可判，换任何语料都不会变**
（完整取证见 spec §7.0）。机制两条 —— ① 甲之后**结构档的切点**（「下一个 unit 是标题 unit」）
与 **④ 的真值列**（`text_level is not None`）**是同一个集合**；② `ChunkView.block_indexes`
**只收正文块**，标题恒被渲染进包头行、其 `reading_order` 永远不在里面。⇒ 每个文本包的区间
**严格落在两个标题之间**，`n ≡ 0`。**`n ≥ 1` 只可能意味着「切片器没在该切的标题前切」——
那是 bug，不是「混了主题」**，故这一列量的是「切片器有没有遵守自己的切点规则」（同义反复）。
而语义档**只增切点**（`UnionProvider` 取并集），加切点只会让区间更小 ⇒ `B_semantic ≤ B` **恒真**。

**交叉验证（证明这不是坐标系错配）**：同一份报告、同一个函数下，`regex_rule` 列在 `pptx_1436`
上是 `n_max=41 / n_discriminating=89` —— 坐标系是对的，`text_level` 的 0 是**真实的 0**；
差别恰在那一列自 T3 起与切片器**不同源**。**⇒ 它不是「样本不够」，补语料没用。**

**收窄后的验收（用户裁定 2026-09-27）**：压到四条**已全部有证据**的不变量 ——
① 切点只增不减；② 九项分类降级计数全 0；③ ② 长度分布不塌（**按字面口径如实报，不为凑指标调参**）；
④ 默认路径逐字节中立。**乙的收益无法用现有指标度量**；要证明它有价值，得造一个
**不由切片器切点规则派生**的真值（另立任务）。

**实测（2026-09-27，GPU `:20487` 真跑）**：

| 语料 | `text_chunks` B → `B_semantic` | 语义档**新增**切点 | ④ `text_level` value（B / sem） | ④ 可判样本 | ② `length_text` chars p50 / p95（B → sem） | ② tokens p50 / p95 | 九项语义计数 |
| --- | --- | ---: | --- | ---: | --- | --- | --- |
| `genesis_pdf` | 14 → 15 | 11 | 0.0 / 0.0 | 0 / 0 | 149 / 795 → 149 / 795 | 55 / 517 → 55 / 517 | 全 0 |
| `pptx_1436` | 248 → 315 | 145 | 0.0 / 0.0 | 0 / 0 | **63 / 141 → 61 / 219** | 34 / 107 → 33 / 107 | 全 0 |
| `crosspage` | 15 → 16 | 10 | 0.0 / 0.0 | 0 / 0 | 149 / 2187 → 155 / 2187 | 55 / 501 → 56 / 501 | 全 0 |

（「语义档新增切点」= unit 索引层 `len(union_provider.boundaries(units) - struct 档切点)`，
即这一档**真的多切了几刀**；不是包数差，包数差是 `text_chunks` 那一列。）

- **「接线真的接上了」的证据就是这张表**：三份的 `B_semantic` 与 `B` 在 `chunks` /
  `text_chunks` / `length_text` / `output_char_ratio` 上**确有差异**（语义档确实加了切点：
  11 / 145 / 10 条），且**九项语义计数全 0** ⇒ 没有一路降级（既不是 `semantic_skipped_small`
  也不是 `semantic_embedding_unavailable`）。**反向对照（实测）**：把
  `_run_b_chunks` 里 `build_chunks(…, provider=provider)` 的转发删掉，同一份语料再跑
  `--semantic`，这一列在八个共有键上**逐值退回与 `B` 相同** —— 那正是本列要防的
  「参数传了但被忽略」。⚠️ 而这个变异在**关档**那侧是**抓不住**的（没有 `--semantic` 时
  `provider` 本就是 `None`，删转发是空操作，逐字节对照照样 `IDENTICAL`）—— 所以两件事要
  分别证：逐字节对照证「关档没被改动」，真跑证「开档真的接上了」。
- ⚠️ **`pptx_1436` 的 ② `chars_p50` 掉了 2 个字符（63 → 61）**：按 spec §8「不劣化」的字面
  口径这**不算达标**，但也别据此判语义档有问题 —— ① 这一档的判决本来就欠 7b 的语料；
  ② 同列的 `chars_p95` 反而 141 → 219、`tokens_p95` 持平，「包单调变碎」这个论断不成立。
  如实记录，**不调参**。
- **`content_coverage` 三份逐值不变**（`genesis` 0.8669 / `pptx` 0.9700 / `crosspage` 0.9262）：
  语义档与结构档**取并集、只加切点**，切开已被覆盖的源区间不改变覆盖的并集。
- ⚠️ `output_char_ratio` 随之上升（`pptx` 1.63 → 2.08）—— 包变多、包头模板变多，是**切点
  带来的模板开销**，不是源内容变了（源侧覆盖率同上、逐值不变）。
- 本列的键比 `B` **少三个**（`sentence_cut_rate` / `heading_retention` / `traceability_rate`
  不进这条对照列）：它要回答的是「④ 有没有变好、② 有没有塌」，三个键不在这两个问题的
  射程内 —— 而多报的键在这条对照里**没有消费方**（读这一列的人只看那两问），
  将来口径一变还得跟着 `B` 一起维护。

⚠️ **`evals/report_*.json` 已于 2026-09-28 被 `5a07e623` 刷新到当前代**（补上原先缺的九个
`semantic_*` 计数字段、`noise_dropped_by_type` 换成 `noise_gate_hits_by_type`）⇒ 更新前那条
「落后一代、逐字节差异非空」的理由已不存在，**现在可以拿它们当改前的基线**。
⚠️ 但刷新时**没带 `--semantic`**（三份都没有 `B_semantic` 键）⇒ 里面那九个 `semantic_*` 是
`ChunkStats` 的**默认值 0**、**不是**「跑了没降级」（`evals/run.py` 里唯一的写入点
`record_semantic_counters` 只在 `--semantic` 分支被调，本次一次都没执行），**别当降级证据**
—— 降级证据是上面 2026-09-27 真跑 `--semantic` 的那张表。
T7a 当时的基线是**改动前手工跑出来的那三份**（`$TEMP/b7_before_*.json`），不是仓库里这三份。
⚠️ **`noise_gate_hits_by_type` 与同一 `stats` 里的 `blocks_dropped_noise` 别混读**（名字只差一个词、
语义一真一假）：前者是**假想命中**（「**若**施加噪声门**本会**被判为噪声的块数」），后者才是
**噪声门的真实丢弃**（三份均 `0`）。
⚠️ 但**别把「`blocks_dropped_noise = 0`」读成「本层没有任何块真的被丢」**：噪声门确实没有丢弃点
（它只观测），而**本层另有一个真的丢弃点** —— 产块守卫（`chunker.should_emit_chunk`），
它的数记在**另一个字段** `chunk_emit_skipped_by_type` 里，与这个字段既不同源、**也不可相加**
（⚠️ 该字段是**三态**：`{}` 也是「跑过」的一个合法取值，判 `is None`、别判真值 —— 见上文
「口径容易读错」那一段）。
⚠️ 而且当前这些命中**全部来自空串分支**（`is_noise_block` 的 `if not t: return True`）：`_text_of`
只对 `{text, page_footnote, equation}` / `code` / `table` / `image` / `chart` 放行文本，`list`
与版式类**都没有分支** ⇒ 它们的 `SpanRecord.text` 恒为 `None`、**每个 span 都被判「命中」**。
三份实测：genesis `6/6`、pptx `132/132`、crosspage `6/6` 的命中块文本全空，**非空文本命中 0**
（C2/C3 一次都没触发）；`{'list': 132}` 就是「132 个 list span 的普查」。⇒ **不能拿它判
「哪些类型该丢」**（对「逐页重复的页眉」与「只出现一次的页眉」给出同一个答案）；修复属另立任务。

### ③④ 的两列标题真值（本轮新增）

③「标题保留率」和④「跨主题混合率」都要一个「标题真值」。旧实现用的是**生产判据**
（`is_heading_like` + 噪声闸门）—— 那正是切片器自己的闸门，**循环**：系统性误判在
两列里同时出现，互相抵消，永远报不出来。故另加一列**独立真值** `text_level`
（MinerU 对 `text` item 的原始标注），两列并排报、**不挑一列当真值**（这里的「独立」
指它**不由本项目的生产代码产出**；⚠️ 但 T3 起切片器正是**从它派生标题**的 ⇒ ③ 在该列上
三份语料全过（1.0）**大多是构造使然**，别当独立的质量证据 —— 见「度量诚实性」第 3 条）：

| 语料 | 文本项 | regex_rule 标题数 | text_level 标题数 | 两列一致 | 只有 regex_rule 认 | 只有 text_level 认（原因分解） | B 的 ③ 判决翻面 |
| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |
| `genesis_pdf` | 83 | 58 | 48 | 48 | 10 | 0 | 2 / 13 |
| `pptx_1436` | 1288 | 604 | 217 | 102 | 502 | 115（**106** 被 C2/C3 噪声闸门丢、9 不像标题） | 233 / 248 |
| `crosspage` | 82 | 58 | 48 | 48 | 10 | 0 | 3 / 14 |

两列**在这三份语料上都可用**（`text_level_usable = true`；语料没有标注时该列报
`value = None` + 一句「不可用」的说明，**不回落**到生产判据 —— 回落等于把自证当独立）。
分歧是**真的分歧**，报告里逐条报出而不是抹平：

- `genesis` / `crosspage`：`regex_rule` 多认 10 项（`編號：`、`V1.13`、`2026 年 2 月`
  这类短行）—— MinerU 没标它们，生产判据按「短 + 不以句末符结尾」认了标题。
- `pptx_1436`：分歧最大（617/1288 项不一致），其中 106 项是 `**Developer**`、
  `**Features**` 这类**像标题但被 C2/C3 重复闸门丢掉**的短块（同一串在幻灯片里重复
  ≥ 3 次）；另 502 项是生产判据认了而 MinerU 没标的幻灯片正文短行（`單獨列出來`、
  `治理模式`、`User journey`）。
- 逐 chunk 看，翻面**清一色是「旧规则列判错、独立列判对」**（`pptx` 233 / `genesis` 2 /
  `crosspage` 3，反方向 0 个）—— `pptx` 的典型是 `【**基礎模型** / Genesis store支持5類場景】`
  配「完成應用類資產開發」正文：**独立列认它**（`Genesis store支持5類場景` 是 MinerU 标的
  level-2 标题），**旧规则列不认**（它把 502 项正文短行也算作「应有的标题」，
  期望值于是落在别的块上）。两列对「哪个块该进包头」的判断不同，
  不是切片器一处一处写错了。**这就是要说出来的分歧本身**，报告不做调和。
  ⚠ 「B 的 ③ 判决翻面」一列与本节的两个例子是 **2026-09-27（T6）复跑值**；旧值
  （`3 / 11`、`10 / 12`、`4 / 12`）与旧例子方向相反（说「生产列下正确」），属 T3 之前的读数。

### 度量诚实性：本轮修的四处「会空转通过的仪器」（+ 一处截断容错）

> 另有两处小的：`evals/__init__.py` 的用法指引原先指「L1 评估台」这个不存在的标题名，
> 已改为本节的实际标题「评估台（L1）」；③ 的截断容错见第 5 条。

1. **切片器自己的统计不再被丢掉。** `run.py` 原先 `chunks, _stats = build_chunks(...)`
   —— 文本路径的五项指标**看不见表格路径**，一次 `cells_hard_cut`（§5.5 步骤 6 允许的
   有损降级）永远不会出现在报告里。现落进 `B.stats`（`chunk_stats_dict` 全量）。
   ⚠ 读这个数之前先看口径：它数的是**硬切产生的碎片段数**，不是单元格数 ——
   一个 400 字单元格在 budget=60 下报 11（实测），一个都没有时才是 0。
   三份语料实测：`cells_hard_cut` 都是 0；但另外几个**只在这里可见**的数不小 ——
   `pptx_1436`（甲阶段 T6 复跑）：`blocks_dropped_noise=**0**`、`contract_placeholder_chunks=132`、
   `file_source_degraded=9`（240 降级链真被触发了 9 次）、`trailing_headings_dropped=**4**`。
   ⚠️ 前两个数随 T3/T4 变过：噪声门在 T4 之后**不再作用文本路径**（`text` / `page_footnote` 豁免）
   ⇒ `blocks_dropped_noise` 由 671 恒降为 0；标题判据在 T3 改由 `text_level` 真值派生 ⇒
   `trailing_headings_dropped` 由 44 降到 4。另两个（132 / 9）逐值未变。
2. **样本量**（见上两张表）：空样本 `value = None`，不再有「完美默认值」。
3. **③④ 的两列标题真值**（见上一小节），⚠️ **T3 之后口径变了**：切片器的标题判据已切到
   `text_level` 真值（整篇无真值才回落正则，`text_packer._heading_of`），故
   **`regex_rule` 列（旧判据 `is_heading_like` + 噪声闸门）不再是生产判据、也不再
   「同源 ⇒ 自证」** —— 它现在只是一份**历史口径**：拿它读新切片器会得到「大幅退步」的
   假象（`pptx_1436`：③ `regex_rule` **0.060** vs `text_level` **1.0**；④ `regex_rule`
   **2.024** vs `text_level` **0.0** —— 前一列把 502 项正文短行当成了「应有的标题」）。
   反过来，`text_level` 列虽是 MinerU 的标注、与生产代码无关，但**切片器现在正是从它派生
   标题的** ⇒ ③ 在该列上三份语料逐 chunk 全过（1.0）**大多是构造使然**（两列同源的另一头），
   **别当独立的质量证据读**；它仍能暴露「窗口挤掉标题」这类打包损失 —— 那由 T6 的
   `content_coverage`（源侧覆盖率）度量，见「甲阶段 T6」一节。
4. **⑤ 从「查边界」升级为「查可追溯」**：除原有的「区间落在 `content` 内且非空白」，
   现在还逐条把 `content[start:end]` 与**对应源块的文本**对照（子串关系；不符按
   `out_of_bounds` / `source_missing` / `whitespace_differs` / `whitespace_only_differs`
   / `not_substring` 分类计数并留样例 —— 最后一类才是「指向了别处」的真问题），
   并报**正文覆盖率**
   （正文里被引用区间**并集**覆盖的字符占比）。三份语料（T6 复跑）：覆盖率
   **0.9903 / 0.9043 / 0.9954**，**`uncovered_nonws` 全为 0** —— 没被覆盖的那几个字符
   全是跨块换行 `\n`（§5.4 列出的合成文本），没有「正文有字符溯源不到」的情况
   （注意这条量的是**输出侧**：`pptx` 的 0.9043 是「产出里每个字都能溯源」，
   与 T6 的**源侧**覆盖率 0.970 是两件事，见「甲阶段 T6」一节）。
5. **③ 容忍 §5.4 写死的包头截断形态。** 包头超 8% 预算时截成 `【A / 关于…】`、完整
   包头回退成正文首行；旧口径拿截断行去 `split(" / ")` 做精确成员比对，会把一个
   **正确**的长标题报成违规。现在优先用回退行（`heading_full`）做精确比对，拿不到时
   按「正确包头的前缀」判。**T6 复跑：`genesis` / `crosspage` 截断包头 0 个，
   `pptx_1436` 是 1 个**（`B.heading_retention.text_level.n_truncated_head = 1`，
   该 chunk 的 ③ 仍判通过 —— 容错生效）。这条容错另有合成样例钉住：4 项 `content_list`
   （两个 73 字编号标题 + 两段正文）→ 包头 151 字被截，③ 报 `1.0（n_truncated_head = 1）`；
   按旧口径同一 chunk 会被判成 `False`（已实测）。

### 与计划原文实现的口径修正（6 处）

计划给的 `metrics.py` / `run.py` 与它自己的验收判据（`B.sentence_cut_rate == 0.0`）互相
矛盾 —— 按原文实现在三份语料上得到 `B.sentence_cut_rate = 0.75–1.0`、
`B.heading_retention = 0.0`、`B.topic_mix_rate` 最高 4.0。这六处都是**评估台自己的**
口径 / 回映问题，不是切片器的（切片器一行没改）：

1. **①③④ 只对文本路径的 chunk 计。** 原文把表格 / 契约类 chunk 也算进 ①：表格内容以
   `|` 结尾、契约占位行是裸文本，永远不可能以句末符收尾 ⇒ ① 恒不可能为 0；③ 同理 ——
   设计文档 §6.1 明说「被硬边界（表格 / 图片 / 公式 / 代码块）切开的块，本来就不该有包头」。
   ④ 的口径也是「一个 chunk 内的**文本**」，不把表格算进去（否则 B 的 0 值会稀释平均）。
2. **① 还要看源块是否被更靠后的 chunk 继续。** 块尾天然不带句末符时（页码行、
   `Content-Type: …` 端点行、目录行、`....28` 这类点领导航行）末尾不是句末符，
   但那是块的天然结尾，不是「切在句子中间」。
3. **⑤ 的偏移按 `content` 空间对，不能先 `body_of` 削掉包头。** 打包器的偏移就是按
   `content` 记的（`text_packer.flush` 的 `body_base`），先削包头会让**每一个**引用
   都错位一个包头长度（原文在三份语料上因此只报 0.12–0.43）。
4. **② 另给一列 `length_text`**：A 在本台只产文本 chunk，拿它跟 B 的全量（含 132 个
   契约占位行）并排比会失真。
5. **A 的块回映**改用包自带的 `block_count` 前推（原文按「正文行 == 块文本」字符串比对，
   多行块如目录、含换行的 HTML 会被 `split("\n")` 拆散、指针一次跑到底，之后所有包都
   拿不到序号 —— `A.heading_retention` 因此只剩 1 个样本）。A 另改为**只喂文本块**并像
   旧管线那样传 `repeat_index`：`pack_text_blocks` 自己的契约就是「输入是纯文本块序列，
   硬边界已由调用方冲刷」，传表格 HTML / code 是被测函数契约之外的用法。
6. **B 的 `block_indexes` 只算正文块**（原文把「只渲染进包头」的标题 span 也算进去，于是
   `_headings_before(min(block_indexes))` 恰好把 chunk 自己的标题排除在外 ⇒ ③ 恒判错、
   ④ 凭空多算一级）。语料侧 `is_heading` 也补上了噪声过滤 —— 页码 `1`、幻灯片标签 `2.6`
   这类被两个打包器都当噪声丢掉的短块不可能出现在包头里，拿它当「应有的标题」同样让
   ③ 恒判错。

### 图表样本缺失（D23）

`evals/corpus/chart_sample.json` **不存在**：全仓 1119 个 JSON 里搜不到任何 `chart` item
（`chart_caption` / `chart_footnote` 键 0 命中），本台**没有**用别的样本冒充它。
故设计文档 §7.1「图表 `content` 恒为空 ⇒ 必须 VLM 兜底」的结论**待复现** ——
要复现需把含图表的 pptx 重新过一遍 MinerU（本机 MinerU `:20490`）
并把产物落进 `evals/corpus/`。§9.2 第 3 条「图表样本过 P2 不崩」因此**未验证**。
