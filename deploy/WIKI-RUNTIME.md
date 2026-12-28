# Wiki Agent 服务器部署

## 候选分支交付

平台 Wiki 的候选分支为 `dev-jonex-wiki`。更新候选时先获取远端最新 `dev` 并合入现有候选分支，保留候选已有提交，再提交并推送本次改动。用户自行从 `dev-jonex-wiki` 向 `dev` 发起和处理 PR。服务器部署在改动合入 `dev` 后按下述步骤执行。

## 日常更新

以下步骤适用于已完成平台基础配置、部署改动已合入 `dev` 的 Linux 服务器。在服务器的平台仓库根目录执行，先核对当前分支与工作区，再拉取最新代码。

```bash
git pull --ff-only origin dev
make build-service SERVICE=jonex-wiki
# 需要先迁移数据库时，按下文处理后再切换容器。
make up-server
make wiki-check
```

`jonex-wiki` 是服务名示例。根据本次变更和服务依赖，为每个受影响的服务执行 `make build-service SERVICE=服务名`。如需全量构建，可用 `make build`。按服务器实际配置选择 `make up-server` 或 `make up-gpu`，它们应用对应的 Compose 配置并可能更新配置已变化的其他容器。Wiki 的 `make wiki-check` 检查运行中的 Agent 沙箱、来源只读和 Wiki 解析分流，业务功能仍需按改动验证。

若本次更新包含数据库迁移，在服务和数据库可用时先运行 `make db-migrate-dry`，检查待应用的迁移和相关发布说明。预览不会执行迁移脚本，但若版本表缺失会先创建 `public.schema_migrations`。按具体迁移要求的先后顺序完成备份、迁移和容器切换。平台 SQL 迁移通过 `make db-migrate` 交互执行，也可在自动化部署中使用 `make db-migrate-yes`，该命令会执行全部待应用的平台迁移。Wiki 和 Anything 容器自身迁移遵循各自启动入口。迁移细节见[数据库管理](README.md#数据库管理)。

`make up`、`make up-server`、`make up-gpu` 和 `make up-jonex-wiki` 使用同一初始化入口。首次生成 Wiki 运行配置后，递归重新读取 Makefile，确保同一次启动就加载新配置。`make build` 仅构建镜像，不修改主机或数据库。

Wiki 常规查询使用固定发布版本的 Claims、原文、整表与原图组装证据，模型第一次作答后按具体材料缺口补充一次。查询引用通过 Wiki 的固定版本原件路由回到 PDF 页或视频时段。本次阅读和查询升级涉及 Wiki、知识库服务和核心业务前端，已有发布包可直接读取。

## 升级内容编排与人工核对

- 本批 Wiki 功能涉及 `jonex-wiki`、`knowledge-base-service`、`gateway`、`core-business-frontend`。合并其他平台变更时按整体差异扩大构建范围。先备份数据库、配置和完整 Wiki 存储，保留被引用的基础版本与私有编译目录。旧库按上述数据库流程执行 `20261221181000_wiki_review_guides.sql`，新库初始化已包含同表。每条常用提示按租户、库和用户隔离。
- Wiki 容器从 `deploy/.env.jonex_wiki` 读取 `LLM_MODEL=deepseek/deepseek-flash`。核对知识库模型配置中的「Wiki 编译」及平台侧模型，显式设置的库可覆盖环境默认值。更换编译模型会改变编译身份，先在新测试库验证。模型网关中的 `LLMGW_DISABLE_THINKING_MODELS` 只登记哪些模型适用关闭思考的规则，不能用它选择模型。用真实任务和网关日志核对请求的模型名。
- `make up-server` 读取模板和有效配置，更新 `deploy/.wiki-runtime/compile-limits.yml`。本批单次写作输出上限为 65536，模板参与取最大值。无需手改生成文件。已有容器须切换后再检查实际生效值。
- 新建 Wiki 库上传多份资料，检查编排试写不改变公开版本。生成后保存一条与原文相悖的练习修订，仅在测试库发布。检查当前阅读版本、检索引用及核对结果。预览影响后采用原文，再追加一份资料，确认旧的错误说法没有回流。分别记录发布、回读、问答和后台核对耗时。

## 批量入库与回归

- `jonex_anything` 返回 MinerU HTTP 502、503、504 时，知识库服务可为 Wiki 读取原件。PDF 默认用 `pdftotext -layout` 保留行列。英文并排正文占多数页时，再用 `pdftotext -raw` 提取内容流。两次页数一致时，只替换识别为分栏且有文本的页面。内容流顺序仍可能与视觉顺序不同，验收时要抽查跨栏段落和表格。DOCX 使用原生段落、表格与图片，图片保留像素，视频使用 FFmpeg 和已配置的 ASR。只有扫描图且没有文本层的 PDF 仍报解析失败。工作簿的预览失败或等待超过 180 秒时，直接交付 OOXML，逻辑表由 Wiki 从原件读取。部署时一起构建知识库服务和 Wiki。
- 备用交付沿用租户、知识库、文档、代次和原件哈希。排查时检查 `extra_metadata.wiki_native_input` 对应回执中的 `quality.gaps`，尤其要检查缺少文字的页面。批量回执读取超时后仅用相同材料重试一次，避免因响应丢失把已接收材料整批报错。
- 编译重试要同时检查引擎发布版本、来源登记和平台各文档的终态。聚类合并可减少页面数。新版本保留旧版全部原件且可核对全部新来源、记录定位和段落覆盖时，允许合并后页数降低。任务中心的候选筛选改动须通过其服务版本发布才会生效。
- 中文问题涉及英文资料时，先在当前授权范围内的文件或工作表目录中按需选材。目录超过 32 项或模型未给出可用选择时沿用原文索引检索。大表按问题取相关记录并附行列统计，目录与检索词不作为回答证据。
- 知识库查询客户端向 Wiki 的 `query_status` 请求传入 `wait_ms`。Wiki 在本进程等待终态，普通请求最多 4 秒，有进度会话时最多 1 秒。旧客户端不传该参数时立即返回。部署时先更新 Wiki 及其适配器，再更新知识库服务，核对 Sidecar 的调用量和客户端完整耗时。
- 固定发布版本中的重复转写按实际拼接位置核对。无图注图片按同一来源的原文标记排版。纯图资料直接展示原图和来源，跳过文本写作调用。旧文章需重新编译才会带上这些改动。
- 单库问答响应中的 `total_tokens` 包含选材、回答、补读或异常恢复的消耗。首次文本响应格式损坏或视觉推理截断时，只有已知上轮用量且估算仍有足够额度，才用相同材料请求一次简短回答。用量目标为每题低于 10,000 tokens，验收以网关回执为准。引擎查询记录的 `retrieval_policy.detail.retrieval_ms` 计量选材与补读，`latency_ms` 还包含模型作答。客户端总耗时另含平台排队、传输及历史保存。按这三个口径分别检查耗时。

## 人工编辑和增量核验

重启隔离 Wiki 后，打开文章立即保存和确认，分别计时至发布成功、新版回读和第一次问答。记录是否命中基础索引、是否连续发布及文件规模。

具备可编辑文章、SQLite 目录和至少 2048 个注册文件的库，在自动编译切换版本前可在锁外拆出只读来源索引。准备目录为本库的 `compile/editor-reserve/<完整版本 SHA>`。开始准备时检查可用空间至少为目录数据库大小的三倍加 512 MiB，另需考虑保留版本和临时写入。来源位置缓存最多 65000 行，只复用精确区间。分词缓存只复用同一基础版本的相同文本行，建库时对照整篇分词结果。未命中时照常处理。

正文发布命中 `edit_base=immutable_base` 时，新版的 `editor-layer.json` 直接指向同库完整版本。通过两个受限相对目录链接复用 `wiki` 和 `json-shards`，通过硬链接共享只读来源目录库 `catalog.sqlite`。每版的 `authored.sqlite` 独立保存文章检索和引用关系。新的变更层直接引用原基础版本，不逐层追溯。读取必须使用支持分层的 Bundle 接口。直接查询单份 SQLite 会漏掉文章。正文、索引、待核对标记随版本指针一起生效。

分层候选在保存后即可准备。大库完整编译和校验后，在同租户、同库、同基础版本的准备目录生成 `layer.json` 和 `members.bin`。后者按文件名摘要的首字节分成 256 块，每块单独校验。新编辑层的 `indexes/manifest.json` 标记 `file_layout=wiki.edit-manifest.v2`。它只列本层文件，其摘要覆盖 `editor-layer.json`，后者固定基础版、原始清单摘要和共享文件分块索引摘要。查询文件是否存在时只读相应分块。需要完整清单的调用方使用 Bundle 接口，不能直接把编辑层的 `files` 当作全库清单。

正文发布仍核验权限、父版本、本层文件、目录链接和基础清单身份。此路径依赖已验证的只读基础版。共享正文在实际读取时按原摘要校验，例行发布不再逐一打开未访问的共享文件。完整性审计、历史版本恢复和完整编译仍可遍历全部内容。清单身份变化时重新验摘要。丢失分块索引时可由完整清单读取，必要时先展开再发布。跨版本回读、备份和降级均须保留被引用的完整基础版。已发布的扁平版本及旧版编辑层可继续读取，旧服务不认识新格式，切换前先备份并验证完整版本。无需数据库迁移。

新版分层在 `base-proofs.json` 中只保留本层文件的摘要及校验时的设备号、文件号、长度、修改时间和状态变更时间。进程重启后，文件身份及摘要必须同时匹配。清理已退出使用的编辑层时，只有在同一个打开的文件上观察到本次解除硬链接、链接数恰少一个且设备号、文件号、长度、修改时间不变，才能沿用既有校验。文件身份不符、校验记录损坏或清理被打断，下一次使用时重新校验。缓存缺失时首次发布可能更慢。

来源变化、事实修订和基础版缺失等情况仍可能触发独立构建。一次性副本命中时显示 `verified_reserve`。旧版分层的 `base-proofs.json` 保留原兼容逻辑。统计保存到生效时从保存草稿开始计时，发布返回后另行核对新版本、正文及证据。问答完成和后台核对完成须分别计时。

跨语义复核使用 `wiki.semantic_review.v9`。索引中保留的翻译和扩展词仅影响候选查找。进程最多缓存 256 个已命中的争议分组选项，保存 300 秒，键包含租户、库、版本、模型、问题和有序候选。带上文的问题不复用该选项。每次重新读取当前核对状态和证据，不能用缓存回答。增量编译在人工修订生效后再校验原文摘要和修订锚点。编译计时中 `catalog_evidence_locations` 位于 `article_source_staging` 内，`final_seal_edits` 位于 `bundle_render_and_persist` 内。阶段相互嵌套，不能直接相加。

分层要求同一文件系统支持硬链接、相对符号链接与原子重命名。备份应保留整个知识库的版本树、相对链接、私有修订记录和版本指针。回收时须同时保留活动、上一版和被固定版本引用的完整基础。缺少准备目录可在完整校验后展开为独立版本。基础版本损坏应恢复备份。旧的完整版本仍可读，旧程序不能直接读取分层版本。降级前保留备份并用兼容程序切换至经验证的完整版本，核实人工修订和权限。此变更无需数据库迁移。

查询等待复核时，会在可见范围内找同时匹配的两处修订，包括另一处没有改动的现行说法。若只命中一处修订，问句和该修订含相同的明确缩写和条款号，或唯一的共同缩写和百分比且原文明确将该值赋予该指标，可在至多两份关联原文、合计 4 MiB 内查找唯一条款并给出相邻条件。仅显示可回读的原句和待核对提示。条款不唯一或依据不足时保留待核对状态。待查行可跨连续发布延续，自动合并后对新来源集合重新标记。合并保留的旧段落会排在实际改写之后，避免先耗尽复核预算。长文差异记录按可见文本对齐，原样保留链接坐标变化，合并决策仍以原始内容为准。后台会利用新旧修订共同引用的原文，在原有预算内补提跨文章的候选，仍须核验语境和条件。

导航来源标识另计，`navigation_source_id_pages_reused` 记录从上版读取且正文未重绘的页，`navigation_source_id_pages_parsed` 记录重新解析 Markdown 的页。沿用上版分片时对照原始存储格式，缺失必要信息就重新生成。导航条目、内容页、阅读页的覆盖范围不同，不能把三项计数相加。

链接索引的可选字段 `mention_terms` 保存可见正文里精确、区分大小写的 ASCII 词表、连续词对的筛选位和明确的 Wiki 链接。跳过代码块、标题与链接标签的规则同完整提及匹配一致，显式 Wiki 链接单独处理。仅完整词和链接可以直接建立新边，筛选位只用于排除不可能的短语。词表或链接超过 512 项、两者合计超过 8192 字符、旧版缺字段时沿用原筛选及正文复查。`reading_pages_exact_term_hits` 仅计直接产生边的旧页。

待核对标记与新正文同时生效。复核尚未完成时，命中相关内容且能核实双方原句，问答会同时给出两条依据并说明尚未确认。若无法提供完整对照，允许 `pending_review` 无引用返回。完成复核后须再查一次并核对每条引用。长文按全文分块和索引位置选段，单份原文限 32 MiB，总读取上限 64 MiB，分句细查上限 8 MiB。检查覆盖不全时报告 `partial`，不能推断不存在矛盾。以上变更无需新增数据库迁移。

本次后端更新需要配套更新 `jonex-wiki` 和 `knowledge-base-service`。无新增数据库迁移。旧版本仍然可读，人工分歧随人工发布和来源重新编译更新。编译器指纹变化会使旧阅读索引失效。测增量时先用同一版服务建基线，再追加来源。

无可用基础索引的完整版本在授权打开编辑时，可在独立暂存目录准备待编辑文章的检索索引。草稿保存后会尝试准备候选，确认发布时复核版本、权限和文件完整性。临时目录需要足够空间。草稿准备失败或过期仍可正常提交。验收应分别测量首次打开、保存、紧接着请求发布、首次可检索的时间，单独记录预览就绪后再点发布的结果。核对 `pending_review` 的每条证据能否在同一发布版本打开。检测到相反依据时，直接答复可能没有模型调用。

人工正文发布后，Wiki 用现有模型网关后台查找跨文章和跨文档反证。每批最多 3 次模型请求，进程内最多同时运行 2 批。核对页的 `semantic_review` 给出状态、耗时、候选量和调用记录。`checking`、`partial`、`unavailable` 都不能当作无冲突。`ready` 仅表示本批预算内的检查已完成。发布回执和后台复核分别计时。单次查询的零调用回执不包含独立的复核调用。检查已有模型网关可用性、Wiki 数据卷写权限和临时磁盘余量。无新增数据库迁移。

`compile/authored-semantic/<bundle_sha>.json` 在知识库自己的存储目录，按发布版隔离并随旧版回收。该文件保存复核状态、证据坐标和摘要，不能覆盖已发布材料。重启后核对页和查询入口可以恢复未完成的任务。验收时应检查改写、相反条件、引用原文、裁决后的再次查询及跨版本隔离。旧库升级可能触发一次完整编译，测增量时需在同一实现上建立基线。

排查复用时检查任务的 `previous_dependency_*`、`reading_index_*` 以及 `reading_pages_full_scan`、`reading_pages_target_scan`、`reading_pages_reused`。完整重读、只检查新增标题和完全跳过正文分别计数。内容页复用、人工文章保留及文件级复用另查。

## 第一次在服务器上使用

先配置平台已有的环境文件、数据库、模型网关、解析与图片服务，确保 Docker 在当前 Linux 宿主机运行。Wiki 专属配置使用 `deploy/.env.jonex_wiki`，不存在时按 `deploy/.env.jonex_wiki.example` 准备。Wiki 内部密钥缺失或为已知占位值时会自动生成；不会自动生成模型或解析服务凭据。

随后执行 `make build && make up`。Wiki 本机配置和内部密钥放在 `deploy/.wiki-runtime/`，不加入 Git。Wiki 解析、编译和阻塞线程池的默认并发为 15，Bundle 默认保留当前版和一个历史版。写作额度在启动前按新版模板与既有有效设置取较大值，默认单次请求输入 2 MiB、每批总时长 900 秒、无响应时长 300 秒和 200 次调用，单轮输出 16,384 token。有效额度记录在 `compile-limits.yml`。

每个原始主题批次默认有 600 万累计输入 token 的写作额度，另有 24 万短综合额度。拆分和续编共用原批账本。Agent 先整理短证据清单，再用新会话写正文。额度由服务器 `deploy/.env.jonex_wiki` 的 `JONEX_WIKI_AGENT_COMPILE_BATCH_MAX_INPUT_TOKENS` 和 `JONEX_WIKI_AGENT_COMPILE_BATCH_FINAL_INPUT_TOKENS` 控制。

升级已有环境时，若只设了旧变量 `JONEX_WIKI_AGENT_COMPILE_MAX_INPUT_TOKENS` 或 `JONEX_WIKI_AGENT_COMPILE_FINAL_INPUT_TOKENS`，该值按原始批次数平分。此前已把旧主额度明确用作每批额度的环境，部署前应把其值显式迁入新主额度变量。新变量优先。模板随源码更新，服务器已有的 `deploy/.env.jonex_wiki` 保留原值。用既有部署入口更新容器后，核对实际环境及首个任务的每批用量。并发仍由 `JONEX_WIKI_API_COMPILE_CONCURRENCY` 和 `JONEX_WIKI_COMPILE_CONCURRENCY` 约束。

如果用户命名空间上限小于 64，`make up` 会提示由管理员先运行 `make wiki-runtime-setup`。管理员入口可以通过 `sudo` 写入 `/etc/sysctl.d/90-jonex-wiki.conf` 并应用设置。该设置对整个宿主机生效。已有内容不同的同名文件交由管理员处理。以部署用户运行命令即可，脚本只在设置主机参数时调用 sudo。

平台 SQL 迁移不由 `make up` 自动执行。已有数据库升级前运行 `make db-migrate-dry`，有待执行迁移时按平台数据库部署说明备份和处理。Wiki 容器自身迁移仍遵循其容器启动入口。全新数据库的准备也不能由 seccomp 初始化代替。

上传顺序由平台在 Wiki 文档版本受理事务中登记。已有数据库启动含该功能的候选前，需执行 `20261207213000_wiki_document_upload_seq.sql`。旧版本使用可追溯的受理时间，时间相同的版本没有可推断的先后。重解析沿用原顺序，回到历史文件版本时恢复该文件的原受理顺序。回退服务代码时保留顺序列和序列，以便再次升级时继续使用已登记的顺序。

确认一批同时增加、撤回的 Wiki 来源前，已有平台数据库需执行 `20261208090000_wiki_source_changes.sql`，运行同版知识库服务和 Wiki Sidecar。文档页的「批量替换来源」会列出所选旧文件，可同时选入之前上传的待处理新文件。用户确认后，后台沿现有任务中心解析新增材料，页面刷新后可从编译状态继续查看进度。经 API 调用时，通过 `POST /api/v1/knowledge-base/wiki/source-changes` 提交同库新、旧文件 ID 和可重试的 `change_id`。可选 `parent_bundle` 用于核对操作者已看到的发布版。通过 `GET /api/v1/knowledge-base/wiki/source-changes/{change_id}?knowledge_base_id=…` 查看状态和成功后的发布版本。

巡检在最多 30 分钟的准备窗口内等待同组交付。新增全部到齐前，原发布继续可读。交付登记后，撤回文档即时进入删除中，禁止新发原件访问和旧版新查询，直到引擎确认任务或明确拒绝。连接结果不确定时沿用同一确认标识与原交付重投。批次在应用前失败时，已解析的新文件可选入下一批。升级回退前先观察未完成操作，在确认、编译与清理已收口后再切回旧服务。

启用同次解析的图像证明时，确认 `knowledge-base-service`、Platform 的 `jonex-anything` 和 `jonex-wiki` 仍挂载同一 `/app/inputs`。先更新知识库读取端，再更新生成证明的 Anything 能力容器。回滚时按相反顺序。新读取端兼容旧任务的富化记录。切换后用单页图表核对原图摘要、原件页码和已发布旧版的回跳。

## seccomp 策略的选择顺序

1. 已有 `deploy/.wiki-runtime/compose.yml` 时，优先保留并使用该目录内原有策略。
2. 没有运行配置时，可通过 `WIKI_SECCOMP_PROFILE=/path/to/profile.json` 指定自定义策略；否则尝试查找旧 Wiki 容器的部署配置。
3. 没有旧策略时，Linux x86_64 自动使用项目内的 `deploy/wiki-seccomp-x86_64.json`。其他架构需要提供适用的策略。

策略基于测试服务器使用的配置，限制默认未列出的系统调用，禁止旧式 `socketcall`，`socket` 只放行编号小于 `AF_ALG`（38）的地址族，因此 `AF_ALG`、`AF_VSOCK`（40）均被拒绝。旧版策略写成对同一参数的两个"不等于"条件，runc 会把它拆成两条独立的放行规则，实际什么都没拦住；脚本检查已有策略时按 runc 的这一行为判断。它与 Wiki 沙箱所需的用户命名空间设置、`cap_drop: ALL`（只加回 `SETFCAP`）、`no-new-privileges` 一起使用。已有自定义策略不会被自动替换；如包含旧式网络规则，脚本会提示。不同内核和 Docker 环境仍需要执行 `make wiki-check`，这些规则不是对所有机器的安全认证。

检测到非本机 Docker 连接时，脚本要求在目标 Docker 宿主机执行，以免错误修改客户端机器的命名空间配置。macOS 上保留已有开发环境，不自动调整 Linux 虚拟机设置。

## 其他检查

`python3 deploy/wiki-runtime-ensure.py` 默认执行只读检查，包含数据库和解析服务配置，需要相关服务可访问。显式使用 `--repair` 可修复配置，并在备份后执行已登记的平台 SQL 迁移。先核对检查结果和数据库维护窗口。

检查通过不代表真实模型、图片展示、浏览器操作或所有业务功能已经完成端到端验收。

## Wiki Agent 沙箱的容器条件

Wiki Agent 的沙箱（bwrap）在容器内创建用户、挂载和网络命名空间。以下条件和报错均在
Ubuntu 26.04（内核 7.0）服务器上逐项对照实测：

| 条件 | 缺失时 bwrap 的报错 | 原因 |
|---|---|---|
| `cap_add: ["SETFCAP"]` | `setting up uid map: Operation not permitted` | 容器以 root 运行，bwrap 把 uid 0 映射为 uid 0；Linux 5.12 起映射父命名空间的 uid 0 要求创建者持有 `CAP_SETFCAP`，`cap_drop: ALL` 把它去掉了 |
| 宿主启用 AppArmor 时不用 `docker-default` | `Failed to make / slave: Permission denied` | Docker 的 `docker-default` 策略拒绝 `mount` |
| 内核有 `kernel.apparmor_restrict_unprivileged_userns` 开关时用 `apparmor=jonex-wiki-sandbox`，不用 `unconfined` | `loopback: Failed RTM_NEWADDR: Operation not permitted` | Ubuntu 23.10 起，unconfined 进程新建的用户命名空间会被切到 `unprivileged_userns` 策略，其中所有能力都被拒绝 |

AppArmor 一项按宿主机选择：

- 未启用 AppArmor（`/sys/module/apparmor/parameters/enabled` 不为 `Y`）：不加 AppArmor 选项。
- 启用 AppArmor，内核没有上述开关：`apparmor=unconfined`。
- 启用 AppArmor，内核有上述开关：`apparmor=jonex-wiki-sandbox`。不论开关当前是 0 还是 1 都这样配置，以免之后改为 1 时沙箱失效。
  这份策略在 `deploy/apparmor/jonex-wiki-sandbox`，内容是 `flags=(unconfined)` 外加 `userns` 放行，
  也就是 Ubuntu 给需要用户命名空间的程序的标准写法：容器的其余行为与 `unconfined` 相同，宿主机上其他进程仍受限制。
  `make wiki-runtime-setup` 用 sudo 把它装到 `/etc/apparmor.d/` 并加载，开机时由 AppArmor 自动加载；
  已有同名文件但内容不同时停止，不覆盖。`make up` 只检查，缺少时提示管理员先运行 `make wiki-runtime-setup`。
  撤销：`sudo apparmor_parser -R /etc/apparmor.d/jonex-wiki-sandbox && sudo rm -f /etc/apparmor.d/jonex-wiki-sandbox`。

seccomp 不需要放行 `unshare`：bwrap 通过 `clone` 创建命名空间，策略已放行带 `CLONE_NEWUSER` 的 `clone`。
seccomp 和 `no-new-privileges` 始终生效，除 `SETFCAP` 外不加回其他能力。

改动后旧的本机运行配置需要重建（`wiki-runtime-setup.sh` 不会覆盖已有配置）：

```bash
mv deploy/.wiki-runtime "deploy/.wiki-runtime.bak-$(date +%Y%m%d%H%M)"
make wiki-runtime-setup
make up-server
make wiki-check
```

排查顺序：

1. `docker exec jonex-wiki ls -l /usr/bin/bwrap` 应为字符设备。
2. `docker inspect jonex-wiki` 确认 `SecurityOpt` 带 seccomp 和上面选定的 AppArmor 选项，`CapAdd` 为 `CAP_SETFCAP`。
3. 看 bwrap 的真实报错，按上表对照。`make wiki-check` 不输出 stderr，只能看到 `AGENT_SANDBOX_PREFLIGHT_FAILED`，改用：

   ```bash
   docker exec -i jonex-wiki python -c '
   import subprocess, sys
   _run = subprocess.run
   def run(*a, **k):
       r = _run(*a, **k)
       if getattr(r, "stderr", None): sys.stderr.write(r.stderr)
       return r
   subprocess.run = run
   exec(compile(sys.stdin.read(), "preflight", "exec"))' < deploy/wiki-agent-preflight.py
   ```

4. 报错涉及能力被拒时，`sudo dmesg -T | grep apparmor= | tail` 会显示是哪个 AppArmor 策略拒绝了哪项能力。
