#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 公开工具描述（面向模型使用的契约文本）。

单层注册后，工具定义只有 tools.py 一处；公开描述与 handler docstring 语义不同，
集中保存在此并由注册装饰器显式传入，避免 handler 内部注释顶替对外契约。
文本由 tools/list 全量快照逐字节固化，含 Python 编译期保留的行尾换行。
"""

_DESCRIPTIONS: dict[str, str] = {
    "list_domain_services": "列出 MCP Key 对应租户下所有领域服务。",
    "list_documents": "列出领域服务下所有文档。以领域服务为入口自动解析所属知识库。\n支持可选 file_name 关键词过滤。返回文档 id + file_name，可直接用于 read_source 获取原文。",
    "list_ontology_entity_types": "浏览本体知识库的「实体类型目录」：返回实体类型（如设备、部件）及其实例数量、状态和说明，是本体列式浏览的第一列。\n\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库（旧用法）。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组（形状由服务端校验，非法返回 -32602）。\n- 两者都不传：查询该服务下全部可读知识库（最多 20 个，默认上限，部署可调）。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供。\n\n返回：单个知识库保持原结构；多个知识库返回 groups，每项含 knowledge_base_id。某个库不可访问时该组带 errors，其余库照常返回。\n\n何时用：需要先了解知识库抽取出了哪些实体类型、每类有多少实例时，作为后续 list_ontology_instances 的入口。\n\n何时不用：已知具体实例、想沿关系探索时用 expand_ontology_neighbors；想检索文档内容时用 search_ontology。只有本体类（lightrag）知识库有数据，其他类型知识库返回空列表；想浏览 Jonex Wiki 知识库请用 list_wiki_topics / list_wiki_pages，OpenKB 暂无浏览工具。\n\n注意：不同知识库中的同名类型是不同类型，请按 groups[].knowledge_base_id 区分；不提供跨知识库关系边，也不做同名合并。",
    "list_ontology_instances": "分页浏览某个实体类型下的具体实例（如「1号变压器」），支持按名称或别名关键词模糊搜索。返回的实例行没有 `id`，定位单个实例请用 `type` + `name`。\n\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库（旧用法）。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组（形状由服务端校验，非法返回 -32602）。\n- 两者都不传：查询该服务下全部可读知识库（最多 20 个，默认上限，部署可调）。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供。\n\n返回：单个知识库保持原结构；多个知识库返回 groups，每项含 knowledge_base_id。某个库不可访问时该组带 errors，其余库照常返回。\n\n何时用：已知实体类型，想列出或搜索该类下的具体实例时。\n\n何时不用：还不知道有哪些类型时先用 list_ontology_entity_types；想沿关系展开某个实例的邻居时用 expand_ontology_neighbors；Jonex Wiki 知识库请用 list_wiki_pages（本体工具对非 lightrag 库返回空列表）。\n\n注意：多个知识库时 page / page_size 对每个知识库独立生效（不是全局第 N 页），顶层 total 为各库 total 之和，且不返回顶层 items；不跨库合并同名实例。",
    "expand_ontology_neighbors": "展开一个本体实例的邻居：默认一跳；传入 depth=2 或 3 可在一次调用里展开多跳。传入实体类型 + 规范名称定位起点，返回与之相连的节点和边。\n\n何时用：已知一个具体实例，想看看它直接连着哪些实体；或需要在一次调用里看清 2–3 跳范围时用 depth。\n何时不用：还没有具体实例名时，先用 list_ontology_instances；想看类型全貌时用 list_ontology_entity_types；Jonex Wiki 知识库请用 expand_wiki_links（本体工具对非 lightrag 库返回空列表）。depth>1 会按分支因子放大返回体量，仅在确有多跳需要时使用（局部属性查询、hub 节点、上下文紧张时不要用）。\n\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库（旧用法）。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组（形状由服务端校验，非法返回 -32602）。\n- 两者都不传：查询该服务下全部可读知识库（最多 20 个，默认上限，部署可调）。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供。\n\n返回：单个知识库（且 depth=1）保持原结构 {nodes, edges, degraded}；多个知识库只返回 groups，每项含 knowledge_base_id，不提供顶层 nodes / edges / degraded。depth>1 时 nodes/edges 每项带 hop（起点 hop=0），并返回 depth / limit / returned / truncated / truncated_reason / fanout / capped_nodes；多个库时每组独立 depth / limit。某个库不可访问时该组带 errors，其余库照常返回。\n\n注意：depth 默认 1、上限 3（部署可调）；limit 是单次返回的总边数（默认 50，上限 200），depth>1 时每个节点每层还会固定限制 20 条邻居。**调大 limit 只放宽总边数，不能解除每节点 20 条的扇出上限**；要完整枚举请改为逐跳 depth=1。truncated 仅在 depth>1 返回：true 表示结果不完整，truncated_reason 说明原因（limit=总边数超限，fanout=命中每节点 20 条扇出），fanout 是扇出上限，capped_nodes 是命中扇出的节点 id。depth>1 时工具内部已按节点 id 去重并去环，无需自行维护已访问集合；depth=1 时请自行维护已访问集合，不要重复展开同一节点。多库时同名节点不合并，也没有跨库关系边。",
    "list_wiki_topics": "浏览 Jonex Wiki 知识库的目录/主题树，是 Jonex Wiki 列式浏览的第一列。\n\n仅支持 Jonex Wiki（jonex_wiki 管线）知识库；LightRAG / OpenKB 库会返回 -32602。\n想浏览本体（lightrag）知识库请用 list_ontology_entity_types / list_ontology_instances。\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组。\n- 两者都不传：查询该服务下全部 Jonex Wiki 知识库（超过 20 个时要求显式指定）。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供；显式列表（即使 1 个元素）返回 groups。\n\n返回：topics（语义主题树）、page_count、outline_available、outline_version、stale、wiki_degraded。\n未生成目录时 outline_available=false 且 topics=[]；stale=true 表示目录可能过期。\n\n何时用：想先了解这个 Wiki 有哪些语义主题、再按主题浏览页面时。\n何时不用：已知页面路径想看链接关系时用 expand_wiki_links；想直接检索内容时用 search_jonex_wiki / search_mix。\n\n注意：不提供跨知识库连边，也不做同名合并；source/table/concept 仅作为页面过滤条件，不是第一列。",
    "list_wiki_pages": "分页浏览 Jonex Wiki 知识库的页面列表，是 Jonex Wiki 列式浏览的第二列。\n\n仅支持 Jonex Wiki 知识库。可按 list_wiki_topics 返回的主题 id 过滤（含其子节点），\n也可用 type 做内部过滤（source / table / concept / article，仅作过滤、不作为第一列暴露）。\n想浏览本体（lightrag）知识库请用 list_ontology_entity_types / list_ontology_instances。\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组。\n- 两者都不传：查询该服务下全部 Jonex Wiki 知识库。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供；显式列表（即使 1 个元素）返回 groups。\n\n返回：单库 items/total/page/page_size/outline_available/stale/wiki_degraded；\n多库只返回 {total, groups}，没有顶层 items/page/page_size。topic 不存在或该库未生成目录 → -32602。\n\n何时用：已确定主题，想列出该主题下的页面时。\n何时不用：还不知道主题时先用 list_wiki_topics；已知具体页面想沿链接展开时用 expand_wiki_links。\n\n注意：多库时 page/page_size 对每个库独立生效；不跨库合并同名页面。",
    "read_wiki_page": "按页读取已授权的 Wiki 文章正文；长正文通过 next_offset 继续读取。\n\n先用 list_wiki_pages 取得 canonical path；返回的引用只表示文章链接的来源，\n不表示每句话都已核验。每次最多 12000 个字符。\n",
    "expand_wiki_links": "沿 Jonex Wiki 页面的出链做多跳展开，并附一跳链入，是 Jonex Wiki 列式浏览的第三列。\n\n仅支持 Jonex Wiki 知识库。path 是起点页面 canonical path（兼容旧口径\nsummaries/、entities/、concepts/ 前缀，会自动补 .md）。\n想浏览本体（lightrag）知识库的邻域请用 expand_ontology_neighbors。\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组。\n- 两者都不传：查询该服务下全部 Jonex Wiki 知识库。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供；显式列表（即使 1 个元素）返回 groups。\n\n返回：pages（含 hop，起点 hop=0）、links（含 hop）、start_found、depth、limit、returned、\ntruncated、truncated_reason、wiki_degraded。每个返回页附 backlinks / backlink_total /\nbacklinks_truncated。depth=1 不含起点，只返回一跳目标页。\n链入只来自同一张语义图的反向边，**可能被截断**（最多 30 条），不能当成「全部链入」；\n正文提及型链入请用既有 get_wiki_backlinks 能力。source 页也在这张语义图里。\n\n何时用：已知一个页面，想看清它的出链 1–3 跳范围，或需要引用它的链入页面时。\n何时不用：还没有具体页面路径时先用 list_wiki_pages；只想检索内容时用 search_jonex_wiki。\n\n注意：BFS 只沿出链；每节点每层最多 20 条、总边数受 limit 限制，被截断时 truncated=true\n（truncated_reason 含 limit / fanout / source_pages / source_links）。多库时每组独立展开，\n不提供跨库连边，也没有顶层 pages/links。",
    "list_wiki_claims": "读取 Jonex Wiki 页面/文档的 claim 级溯源明细，是 Jonex Wiki 列式浏览的第四列。\n\n仅支持 Jonex Wiki 知识库。想浏览本体（lightrag）知识库请用 list_ontology_entity_types / list_ontology_instances。\npath 与 document_id 至少提供一个：\n- path：页面 canonical path；\n- document_id：来源文档 id。\n知识库选择（二选一）：\n- knowledge_base_id：指定单个知识库。\n- knowledge_base_ids：字符串数组，指定多个知识库，单次聚合并按库分组。\n- 两者都不传：查询该服务下全部 Jonex Wiki 知识库。\nknowledge_base_id 与 knowledge_base_ids 不能同时提供；显式列表（即使 1 个元素）返回 groups。\n\n返回：items（每条 text 已截断 400）、total（截断前总数）、returned、limit、\ntruncated（total > returned）、text_limit=400、wiki_degraded。多库只返回 groups。\n\n何时用：需要核对某页/某文档里的断言原文与来源 chunk 时。\n何时不用：想浏览页面结构时用 list_wiki_topics / list_wiki_pages；想沿链接探索时用 expand_wiki_links。\n\n注意：不提供跨知识库连边；limit 上限 500。",
    "search_ontology": "语义搜索——检索领域服务下 LightRAG（本体）知识库的相关内容。\n仅适用于 LightRAG 管线知识库；jonex_wiki / OpenKB 库请用 search_jonex_wiki /\nsearch_llmwiki，不确定管线类型或服务含多种管线时用 search_mix。\n适用于常规问答、文档检索、知识查询。\n搜索模式：naive / local / global / hybrid（默认 hybrid）。\n支持严格模式（strict_mode=True）多次验证循环确保可靠性。\n支持 with_reasoning 推理链追踪（默认 False），返回逐步推导过程与 chunk 召回信息。\n响应顶层含 request_id（本次检索的反馈锚点）；MCP 检索不写入搜索历史。\n引用默认不返回对象存储原文链接（raw_url 剥离），需要原文时用 read_source 换取\n300 秒平台短链；图片给平台短链。",
    "search_deep": "[实验性，需配置启用] 深度多轮查询——将复杂问题拆解为子问题逐一检索后汇总归并。\n仅适用于需要多步推理的复杂分析场景，常规搜索请优先使用 search_ontology 或 search_mix。\n当前可能因 DEEP_QUERY_ENABLED 未启用而不可用。\n搜索模式：naive / local / global / hybrid（默认 hybrid）。\n支持严格模式（strict_mode=True）多次验证循环确保可靠性。\n支持 with_reasoning 推理链追踪（默认 False），返回逐步推导过程与 chunk 召回信息。\n响应顶层含 request_id（本次检索的反馈锚点）；MCP 检索不写入搜索历史。\n引用默认不返回对象存储原文链接（raw_url 剥离），需要原文时用 read_source 换取\n300 秒平台短链；图片给平台短链。",
    "search_llmwiki": "Wiki 知识检索——从 OpenKB 编译的 Wiki 知识库中检索。\n仅适用于 OpenKB 管线知识库；不确定管线类型时用 search_mix。\n搜索模式：naive / local / global / hybrid（默认 hybrid）。\n不支持严格模式（OpenKB 编译产物无严格模式语义）。\n支持 with_reasoning 推理链追踪（默认 False），返回 wiki 浏览轨迹。\n响应顶层含 request_id（本次检索的反馈锚点，回退时取最终成功那次）；MCP 检索不写入搜索历史。",
    "search_jonex_wiki": "Jonex Wiki 知识检索——从 jonex_wiki 编译的 Wiki 知识库中检索。\n仅适用于 jonex_wiki 管线知识库；不确定管线类型时用 search_mix。\n检索模式固定为 hybrid、top_k=5，不提供 mode / top_k 参数。\nthinking_mode：fast（默认，检索决策与最终回答都不思考）/ standard（检索决策允许思考、最终回答不思考）/ deep（两阶段都允许思考）。不改变命中数、工具调用数、时间预算，且取决于上游模型能力。\n不支持严格模式（jonex_wiki 编译产物无严格模式语义）。\n支持 with_reasoning 推理链追踪（默认 False），返回 wiki 浏览轨迹。\n响应顶层含 request_id（本次检索的反馈锚点，回退时取最终成功那次）；MCP 检索不写入搜索历史。",
    "search_mix": "混合检索——自动识别知识库管线类型（LightRAG / OpenKB / jonex_wiki）并扇出并行检索。\n不确定该用哪个检索工具时优先用它；适用于包含多种管线知识库的领域服务。\n搜索模式：naive / local / global / hybrid（默认 hybrid）。\n支持 with_reasoning 推理链追踪（默认 False），返回逐步推导过程与 chunk 召回信息。\n响应顶层含 request_id（本次检索的反馈锚点）；MCP 检索不写入搜索历史。\n引用默认不返回对象存储原文链接（raw_url 剥离），需要原文时用 read_source 换取\n300 秒平台短链；图片给平台短链。",
    "read_source": "获取文档源文件的短时下载 URL（300 秒）。以领域服务为入口，自动解析文档所属知识库。\n\n返回平台地址；打开时平台校验票据与发起端 IP，再 302 到对象存储取字节，\n字节不经过网关。票据默认绑定发起端 IP：换网络后链接失效，需要时重新调用本工具。\n音视频不支持经 MCP 下载，请在平台网页端查看。",
    "confirm_upload": "确认 COS 直传结果并触发解析索引（直传闭环最后一步）。\n\n先调 generate_upload_url 拿预签名 PUT URL + storage_key，客户端直传对象存储后，\n再调本工具传 storage_key 确认入库并触发解析，否则文档不会进入检索。\n上传后异步解析，用 get_upload_status 查询处理进度。\n写入前会校验目标知识库：所属领域空间必须启用，且 KB 绑定的领域服务至少一个\n启用；不满足返回 -32004（data.reason 指明原因），不要换 Key 重试。",
    "get_upload_status": '查询已上传文档的处理状态。返回 status（pending/parsing/ingesting/ready/failed）、\nontology_status（pending/extracting/ready/failed）、error_message、file_name、\nfile_size、knowledge_base_id、created_at、updated_at 等字段，以及图谱降级提示：\n\n- ontology_error：本体抽取失败原因；\n- ontology_retry_count / ontology_retry_limit：已重试次数 / 上限；\n- degraded / degraded_reason：status=ready 且 ontology_status=failed 时为\n  true / "ontology_failed"（部分成功：正文仍可问答，但知识图谱未建成）；\n- retry_exhausted：重试已达上限（此时 status 仍为 ready）。\n\n用于追踪 confirm_upload 后的异步解析进度。',
    "generate_upload_url": "生成 COS 预签名上传 URL，用于文件直传（替代 base64 内联上传）。\n返回 {doc_id, storage_key, upload_url, storage_backend}。\n客户端 curl -X PUT --upload-file <file> <upload_url> 直传 COS 后，\n必须调用 confirm_upload 确认入库并触发解析索引，否则文档不会进入检索。\n处理进度用 get_upload_status 查询。\nfile_size 为待上传字节数（可选，默认 0 表示未知）：传 >0 时服务端校验上限并\n将 Content-Length 签入预签名，锁死精确大小。\n生成 URL 前会校验目标知识库：所属领域空间必须启用，且 KB 绑定的领域服务至少\n一个启用；不满足返回 -32004（data.reason 指明原因），不要换 Key 重试。",
    "submit_search_feedback": "提交检索反馈（点赞 / 点踩），用于对检索结果做效果反馈。\n\n适用场景：调用任一检索工具拿到结果后，把响应顶层的 request_id 与\n对应的 service_id 回传，标记本次检索是否有帮助。\nfeedback_type 取 like / dislike；点踩时 feedback_reason 必填，取值：\ninaccurate / not_answered / incomplete / wrong_reference / missing_knowledge / other；\nfeedback_comment 可选补充说明（≤ 300 字符）。\nrequest_id 必须来自本次 MCP 检索响应——MCP 检索不写搜索历史，没有其他锚点。\n重复提交同一次检索时按 operation_id 幂等（缺省自动生成）。\n返回 {feedback, superseded, idempotent}：feedback 为反馈记录，\nsuperseded 表示版本号落后被丢弃，idempotent 表示该 operation_id 已处理过。",
    "list_data_sources": '列出服务下各知识库的数据源，并标出哪些能被 ask_data 查询。\n\n结构化数据（数据库）问数前的第一步：只有 access_type == "database"\n的源（is_queryable=true）能被 ask_data 查询，其余是文件/推送/对象存储源。\n返回 {items: [{knowledge_base_id, id, name, access_type, status,\ndocument_count, is_queryable}], total}；个别知识库失败时附 kb_errors，\n不整体失败。knowledge_base_id 可选（必须属于该服务）。',
    "ask_data": "按问题查结构化数据（NL→SQL）：把一个自然语言问题落到某个数据库数据源\n的某张表上，生成并执行一条只读 SQL，返回表格结果。\n\n适用场景：问题要的是「精确的数字/清单/统计」（有多少、有哪些、求和、\n分组计数），而不是文档里的描述性答案。先用 list_data_sources 看哪些源\n可查（is_queryable=true），必要时用 get_schema 确认表名列名。\n\n成功返回：{ok: true, sql, columns, rows, row_count, truncated, offset,\nnext_offset, contract_version, blocks, data_source_id, source_name,\nentity_name, knowledge_base_id}。blocks 是表格块，可直接展示。\n\n⚠ ok=false 是正常结果（这个源这次答不了），不是工具错误：reason_code\n取值 no_candidate / ambiguous / entity_gone / no_readonly_creds /\nnot_a_database_source / source_gone / not_answerable /\nrejected_unsafe_sql / rejected_sensitive —— 这些重试没有意义；\n只有 llm_failed / exec_failed 值得重试。\ntruncated=true 表示行数上限被平台加上或收紧过（不是结果被截断）。\ndata_source_id / entity_name 可选，用于点名；缺省由候选匹配决定。",
    "get_schema": '读取编译 schema（表 / 列 / 关系 / 库口径），用于选择 ask_data 的目标。\n\ndetail="names"（默认）只给实体名 + 物理表名 + 列名 + 关系端点，体量小；\ndetail="full" 另带类型、描述、样例与 constraints（库口径，例如软删标记\n取值约定），问数结果不符合预期时可据此确认口径。\n\n⚠ 两种粒度：带 data_source_id 才是 ask_data 实际使用的那份 schema；\n不带则是知识库级（若该 KB 有抽象 schema，返回的是抽象投影）。返回项用\nis_data_source_level 标明，source_type 也会一并给出，两者不要混用。\n返回 {items: [schema...], total, detail}；个别知识库失败附 kb_errors。',
    "ask_data_multi": "跨数据源问数：一次调用把问题扇出到多个库/源，返回**并列**的数据块。\n\n与 ask_data 的差别：ask_data 是「一问一源出一条 SQL」，本工具是「一问多源\n各出一块」，上游按源并行（每源都有 data_source_id / source_name / text /\ntable / sql / row_count）。**不做跨源汇总**——不同源口径不同，合成一个数\n会把口径差异抹成确定的错，聚合由调用方按块自行判断。\n\nknowledge_base_ids 可选（必须都属于该服务；缺省 = 该服务下全部知识库）。\n返回原样透传上游 data_blocks，并补 knowledge_base_ids / block_count /\nanswered_count / error_count。全部块都失败也仍是成功返回。",
    "ask_metric": '按**已登记指标**确定性问数（不猜意图、不调 LLM），结果可溯源到表/列。\n\n只认知识库里登记过、且有可执行定义与实体落点的指标；命中即用指标自带的\n确定性 SQL。group_by / time_grain 必须由调用方显式给——上游不猜，猜错比\n不说更糟。指标在多个数据源有落点时用 data_source_id 点名（否则回\nambiguous_source）。\n\n成功返回 {ok: true, mode: "metric", metric, sql, columns, rows, row_count,\ntruncated, offset, provenance, knowledge_base_id}。\n\n⚠ ok=false 是正常业务答复，不是工具错误：reason_code 常见\nno_metric（该库没登记指标，先去登记，重试无用）/ ambiguous_metric /\nambiguous_source / ambiguous_landing（需点名，可能带 candidates、clarifications）/\nno_landing / metric_not_approved / compile_error / rejected_unsafe_sql /\nrejected_sensitive / exec_failed（后两类值得重试）。',
}


_TITLES: dict[str, str] = {
    "list_domain_services": "列出领域服务",
    "list_documents": "列出服务文档",
    "list_ontology_entity_types": "本体实体类型",
    "list_ontology_instances": "本体实体实例",
    "expand_ontology_neighbors": "本体邻居展开",
    "list_wiki_topics": "Wiki 主题列表",
    "list_wiki_pages": "Wiki 页面列表",
    "read_wiki_page": "读取 Wiki 页面",
    "expand_wiki_links": "Wiki 链接展开",
    "list_wiki_claims": "Wiki 溯源明细",
    "search_ontology": "本体知识检索",
    "search_deep": "深度检索",
    "search_llmwiki": "LLM Wiki 检索",
    "search_jonex_wiki": "Jonex Wiki 检索",
    "search_mix": "混合检索",
    "read_source": "读取原文",
    "confirm_upload": "确认文档上传",
    "get_upload_status": "查询上传状态",
    "generate_upload_url": "生成上传地址",
    "submit_search_feedback": "提交检索反馈",
    "list_data_sources": "列出数据源",
    "ask_data": "数据问答",
    "ask_data_multi": "跨源数据问答",
    "ask_metric": "指标问答",
    "get_schema": "读取数据结构",
}

# 会产生外部副作用的三个工具：确认写文档、签发上传地址、写检索反馈。
# 其余工具均为只读查询。
_WRITE_TOOLS = frozenset(
    {"confirm_upload", "generate_upload_url", "submit_search_feedback"}
)


def public_description(name: str) -> str:
    """按公开工具名取契约描述；缺失即说明注册漏配，直接失败。"""
    try:
        return _DESCRIPTIONS[name]
    except KeyError as exc:
        raise KeyError(f"缺少公开工具描述: {name}") from exc


def public_title(name: str) -> str:
    """按公开工具名取人类可读标题；缺失即说明注册漏配，直接失败。"""
    try:
        return _TITLES[name]
    except KeyError as exc:
        raise KeyError(f"缺少公开工具标题: {name}") from exc


def tool_annotations(name: str):
    """按工具语义返回 MCP ``ToolAnnotations``（只读 / 写操作提示）。"""
    from mcp.types import ToolAnnotations

    if name in _WRITE_TOOLS:
        return ToolAnnotations(readOnlyHint=False, destructiveHint=False)
    return ToolAnnotations(readOnlyHint=True)
