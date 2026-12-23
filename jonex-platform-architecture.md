# Jonex 平台系统架构设计文档

> 更新时间：2026-10-27
> 版本：0.5.0
> 文档定位：稳定架构说明。项目议题、风险和后续演进记录见 [PROJECT_ISSUES_AND_TODO.md](PROJECT_ISSUES_AND_TODO.md)。

---

## 一、项目定位

Jonex 平台是一个插件化、多租户的 AI 能力平台。平台由前端工作台、统一 API 入口、Sidecar 能力治理层、多个 capability service、RAG 原子能力和基础设施组件组成。

平台目标不是单个业务应用，而是支撑新子应用、新业务域和新 AI 能力持续接入的统一工程底座。

### 1.1 核心目标

| 目标 | 说明 |
|---|---|
| 多子应用统一入口 | 通过 `frontend-gateway` 聚合 shell、核心业务、平台管理、生态管理 4 个前端应用。 |
| 能力服务独立演进 | `platform`、`business_domain`、`knowledge_base`、`task_center`、`atomic-rag` 可独立部署和扩展。 |
| 统一工程规范 | 后端遵循 [backend-development-standard.md](backend-development-standard.md)，前端遵循 [frontend-development-standard.md](frontend-development-standard.md)。 |
| 显式租户隔离 | 业务数据必须使用合法 `tenant_id`，禁止默认租户兜底。 |
| 薄入口、厚服务 | Gateway 只做 HTTP 路由聚合；Sidecar 做认证、治理和代理；业务规则进入 capability service。 |
| 可治理能力体系 | 能力按原子能力、领域能力、业务能力分层，并通过统一契约调用。 |

### 1.2 技术栈

| 层级 | 技术 |
|---|---|
| 前端 | pnpm workspace、React、TypeScript、Vite、Ant Design、共享主题包、shell-sdk |
| 前端入口 | Nginx `frontend-gateway`，聚合静态资源并反代 `/api/**` |
| 后端框架 | Python 3.12、FastAPI、Uvicorn、Pydantic v1 兼容模式 |
| 数据访问 | SQLAlchemy 2.0 async、asyncpg、统一 `BaseRepository` |
| 数据库 | PostgreSQL 15，schema 包含 `platform`、`business_domain`、`knowledge_base`、`task_center` |
| 缓存和发现 | Redis 7，服务注册、心跳、任务状态和缓存 |
| RAG 和向量 | atomic-rag、LightRAG、Milvus 2.5、etcd 3.5、MinIO |
| 对象存储 | COS（腾讯云对象存储，生产） / 本地文件系统（开发回退），通过 `ObjectStorage` 抽象统一访问 |
| 本体图谱 | TBox YAML、Stage4 本体抽取、Neo4j ABox 图存储、增强搜索 |
| 部署 | Docker、Docker Compose、开发模式多端口暴露、生产模式仅 80 对外 |

---

## 二、总体架构

### 2.1 系统视图

```text
用户浏览器
  |
  v
frontend-gateway (Nginx, 80)
  |-- shell / core-business / platform-management / ecosystem-management
  |-- /api/** -> API Gateway (8000)
                 |
                 v
              Sidecar (8001)
                 |-- 认证 / 租户上下文 / 内部 JWT
                 |-- 计量 / 限流 / 熔断 hook
                 |-- 能力服务代理
                 |
                 +--> platform-service (8006)
                 +--> business-domain-service (8005)
                 +--> task-center-service (8007)
                 +--> knowledge-base-service (8003)
                 +--> atomic-rag (8004) -> lightrag (9621)
                                            -> llm-gateway (8787)  ← 所有 LLM/Embedding 出口
                                               -> TokenHub / Ollama 等上游

PostgreSQL / Redis / Neo4j / Milvus / etcd / MinIO / Keycloak（SSO，独立仓库纳管 + 生产甲方 DB）
```

### 2.2 暴露原则

| 模式 | 对外端口 | 说明 |
|---|---|---|
| 生产模式 | `frontend-gateway:80` | 唯一浏览器入口，其余后端、能力服务和基础设施仅容器内访问。 |
| 开发模式 | `80`、`8000`、`8001`、`8003`、`8004`、`8005`、`8006`、`8007`、`8787`、`9621` | 通过 Compose override 或本机开发命令暴露，方便独立调试。 |

浏览器生产环境只进入 `frontend-gateway`。前端业务请求统一调用 `/api/v1/**`，由 Gateway 转发到 Sidecar，再由 Sidecar 调用具体 capability service。

### 2.3 服务职责

| 服务 | dev 端口 | 职责 |
|---|---|---|
| `frontend-gateway` | `80` | 聚合前端静态资源，反代 `/api/**`，设置基础安全头和缓存策略。 |
| `api_gateway` | `8000` | 外部 API 路由聚合、CORS、request id、基础日志、协议适配。 |
| `sidecar` | `8001` | 认证、租户上下文、内部 JWT、治理 hook、能力代理、流式代理。 |
| `llm-gateway` | `8787` | OpenAI 兼容代理，统一 LLM/Embedding 出口、Token 计量（Redis 实时 + PG 明细）。 |
| `knowledge-base-service` | `8003` | 知识库、文档状态机、RAG 接入、Neo4j 本体图、增强搜索、数据源接入、血缘边（手工 / 文件 / OpenLineage）、结构化数据资产投影与跨模态对齐。 |
| `atomic-rag` | `8004` | 多模态解析、RAG 任务、LightRAG 调用、`ontology_data` 产出。 |
| `business-domain-service` | `8005` | 领域空间、领域服务、引擎、适配器、技能、模板。 |
| `task-center-service` | `8007` | 任务编排（定义 / 版本 / 发版）、触发、任务与子任务调度。**自己不监听任何 HTTP 业务端点**：只收发对内的函数调用，并出站派活给运行方。对前端唯一的入口是 Gateway 的 `/api/v1/task-center/**`（经 Sidecar `/invoke`）：① 任务记录八个 —— 四个只读（任务列表 / 子任务列表 / 任务详情 / 子任务详情，两个详情与各自的列表行同形）加四个写（停止任务 / 停止子任务 / 重试任务 / 重试子任务）；② 任务定义管理（2026-11-18 加）—— `GET/POST /definitions`、`PATCH/DELETE /definitions/{id}`、`POST .../run|copy|publish|disable`、`GET .../versions[/{no}]`、`PUT .../orchestration`、`GET /steps`。所有写接口判 `task_center:write`；定义管理另要求空间管理员（`space_manager` 或租户管理员）。`GET /tasks` 的 `definition_id` 已成**必填**。 |
| `platform-service` | `8006` | 登录、RBAC、菜单、应用注册、审计、任务。 |
| `lightrag` | `9621` | 文档索引、RAG 检索、生成、WebUI。 |
| `neo4j` | `7474`/`7687` dev | 本体 ABox 图存储，承载 `:OntologyEntity` 节点和 `[:ONT_REL]` 边。 |

### 2.4 调用链

```text
Frontend
  -> API Gateway
    -> Sidecar
      -> Capability Service
        -> Service
          -> Repository
            -> PostgreSQL / Redis / Neo4j / External Engine

LLM/Embedding 调用统一经 llm-gateway:
  LightRAG / ontology_extractor / ontology_llm / 其他 LLM 调用方
    -> llm-gateway (8787)
      -> Token Swap（校验内部 token → 注入上游 key）
      -> 计量记录（Redis 实时 + PG 批量 + 结构化日志）
      -> 上游 LLM（TokenHub / Ollama 等）
```

这条链路是新后端开发的默认结构。历史平铺式 `service.py / dao.py / models.py` 不能作为新功能模板。

---

## 三、前端架构

### 3.1 前端工作区

`frontends/` 是 pnpm workspace monorepo，包含 4 个子应用和共享库。

| 目录 | 职责 |
|---|---|
| `frontends/shell` | 壳应用，负责登录后工作台、应用导航、路由守卫、子应用加载和统一上下文。 |
| `frontends/core-business` | 核心业务子应用，对应业务域能力入口。 |
| `frontends/platform-management` | 平台管理子应用，承载用户、角色、菜单、应用、权限、审计、任务等界面。 |
| `frontends/ecosystem-management` | 生态管理子应用，承载生态接入和外部集成界面。 |
| `frontends/shared/platform-theme` | 统一主题、Ant Design theme、CSS tokens、布局样式。 |
| `frontends/shared/shell-sdk` | 登录态引导、认证存储、跳转处理、standalone shell context、共享类型。 |

### 3.2 前端入口和路由

`frontend-gateway` 负责：

- 聚合 4 个子前端构建产物。
- 为 shell 和各子应用提供 SPA fallback。
- 反向代理 `/api/**` 到 API Gateway。
- 统一设置基础安全头、缓存策略和静态资源访问规则。

前端路由边界：

| 路由 | 归属 |
|---|---|
| `/`、shell 相关路径 | `frontends/shell` |
| `/core-business/**` | `frontends/core-business` |
| `/platform-management/**` | `frontends/platform-management` |
| `/ecosystem-management/**` | `frontends/ecosystem-management` |
| `/api/**` | 反代到 API Gateway |

生产应用清单的单一事实来源是平台后端应用注册表。shell 通过 `GET /api/v1/platform/frontend/apps` 获取应用清单，静态 `frontends/shell/public/app-manifest.json` 仅作为本地开发和后端不可用时的 fallback。

### 3.3 前端设计边界

- shell 负责统一登录态、导航结构、应用加载和跨子应用上下文。
- 子应用负责各自业务界面，不承担全局认证、全局导航和平台级状态。
- 共享主题、认证存储、跳转处理应放入 `frontends/shared`。
- 新子应用应接入 shell 和 `frontend-gateway`，不新增独立外部入口。
- 前端调用后端时默认使用 Gateway 路径，不绕过 Sidecar 直接访问业务服务。

---

## 四、后端架构

### 4.1 API Gateway

代码位置：`api_gateway/`

Gateway 是 HTTP 路由聚合层，职责包括：

- 挂载 `/api/v1/auth`、`/api/v1/platform`、`/api/v1/knowledge-base`、`/api/v1/business-domain`、TCADP 等路由。
- 处理 CORS、request id、基础日志和统一异常。
- 将业务请求转发到 Sidecar。
- 对文件上传、流式查询等入口做协议层适配。

Gateway 不应该实现业务 CRUD、拼接业务数据、补默认租户或替 capability service 执行业务权限判断。

#### 4.1.1 两种代理模式与分流规则

Gateway → Sidecar → 能力服务存在两种代理模式，二者都经过 Sidecar 治理（认证/租户/计量/限流/熔断），但契约不同：

| 模式 | 代表 | Sidecar 入口 | 业务路由位置 | 请求映射 |
|---|---|---|---|---|
| REST 透传代理 | `platform` | `/platform/{path:path}`、`/auth/*` | 目标容器自身 REST 路由表 | method/path/query/body 原样透传 |
| invoke action 契约 | `business_domain`、`knowledge_base` | `/invoke`、`/invoke/stream` | 能力内 `_build_dispatch` action 分发 + `execute()` | 固定 POST，body 为 `{capability_id, payload:{action,data}, tenant_id}` |

分流规则（新增/改造接口时据此选择，不要为了形式统一强行互换）：

- **platform 保持 REST 透传**：它承载认证引导（`/auth/login` 无 token、无租户）和无租户的平台共享元数据（`Application`/`Menu`/`Permission`/`SystemConfig`，走 `*_shared`）。invoke 契约强制 `verify_any_auth` + 必有租户，会把登录和共享元数据接口挡掉，因此 platform 不走 invoke。
- **业务能力一律走 invoke action 契约**：`business_domain`、`knowledge_base` 等租户业务能力统一经 `/invoke`，由能力内 action 分发承载业务路由，便于按 `capability_id/action` 维度做计量、限流、熔断和流式。
- 能力容器**不再保留**并行 REST `api/` 层（2026-10 渗透测试整改中已物理删除）；**Gateway 链路从来不用它**，以 invoke `execute()` 为唯一权威入口。
  - **为什么删掉**：`knowledge_base`（84 条）与 `business_domain`（53 条）历史上在 `/invoke` 之外还挂了一层并行 REST（`/api/v1/knowledge-info`、`/api/v1/prompt-templates` 等）。该层**不在生产链路上** —— Gateway 对这两个能力一律经 Sidecar `/invoke`，前端只打网关前缀 —— 却**无任何鉴权**、且按客户端 `X-Tenant-ID` 决定租户；容器端口一旦可达（宿主端口发布，RC-B）即为跨租户读写面（报告 3.2/3.3/3.4/3.5）。
  - **处置过程**：先加 `CONTAINER_REST_ENABLED` 开关（默认 `false` → 生产不挂载，攻击面 137 → 0，挂载时强制内部服务 JWT），随后**把该层实现（12 文件 / 2295 行）与开关一并物理删除**。删除后「误挂载」从根上不可能，也不再存在「一个 env 就能把攻击面开回来」的隐患。
  - `platform` **不适用**上述删除 —— 它的 `/api/v1/*` 就是生产链路（上行 REST 透传），必须始终挂载；对它改用「路由清单守卫」测试（`tests/unit/test_container_rest_auth_guard.py`）保证未鉴权路由集合**恰等于**认证引导白名单（11 条 `/api/v1/auth/*`）。
  - 因此**新增能力 action 时只能加到 `_build_dispatch()`**（`register_routes` 已不再注册任何路由）。若确有「只在容器内被其他服务调用」的需求，同样走 `/invoke`（内部 JWT + 租户取自请求体），例如 `get_compiled_schema_for_extraction`。
  - 回归闸：`tests/unit/test_container_rest_auth_guard.py` 的 `TestContainerRestLayerRemoved` 锁住「不可导入 / 开关不存在 / 即便写回历史 env 也挂载 0 条路由」。
- 受控例外见 §6.4（知识库入站推送 `api_push`：免 JWT 公开端点 + 自包含 ingest key 解析真实租户）。

#### 4.1.2 开放 API 运行时（`/open/v1`）

对外集成方使用的稳定入口，与浏览器侧 `/api/v1/**` 分离：

核心端点示例（完整 46 个端点与动作以 `jonex_core/common/open_api_contract.py` 的
`ALL_PATHS` / `RUNTIME_ACTION_SPECS` 为唯一事实源；接入页文档元数据由
`open_api_doc_metadata.py` 生成）：

| 端点 | 说明 |
|---|---|
| `POST /open/v1/services/{service_id}/search` | 检索（`top_k` 默认 10、上限 50；`with_answer` 默认 false；范围为服务节点当前绑定的知识库） |
| `GET /open/v1/services/{service_id}/ask-data` | 结构化问数（服务节点 `knowledge.ask_data`） |
| `POST /open/v1/services/{service_id}/documents` | multipart 提交文档或预签名上传（202 + `Operation-Location` + `Retry-After: 5`） |
| `GET /open/v1/operations/{operation_id}` | 查询异步任务（`pending/running/succeeded/failed/cancelled`） |
| `GET /open/v1/services/{service_id}/knowledge-bases` | 分页列该服务当前绑定且通过密级过滤的知识库（`page_size` 默认 20、上限 100 + `cursor`） |
| `/open/v1/services/{service_id}/knowledge-bases/{knowledge_base_id}/documents/{document_id}[/archive\|/restore\|/parse\|/result]` | 文档详情、归档、恢复、解析、解析结果 |
| `/open/v1/services/{service_id}/knowledge-bases/{knowledge_base_id}/ontology[...]` | 本体读取、模型/实例管理、推理、动态本体动作执行 |
| `/open/v1/services/{service_id}/knowledge-bases/{knowledge_base_id}/data-sources[...]` | 数据源列表、管理、同步 |
| `/open/v1/services[/{service_id}]`、`/knowledge-bases`、`/compile` | 空间服务读取/管理、通用知识库列表、编译任务 |
| `/open/v1/tasks`、`/open/v1/tasks/execute` | 开放任务读取（仅本 Key 任务）与执行/停止/重试 |

- 网关只做路径 → `{capability_id, action, data}` 静态映射并透传 `Authorization`
  与 `X-Request-ID`；**不读**客户端 `X-Tenant-ID`，租户只由 Sidecar 从 `yxa_` Key 解析。
- 46 个 `open_api_*` 动作按契约分别路由到 `business.knowledge_base.v1` 与
  `business.task_center.v1`，并把 `X-Intent-Token` 注入 `data["intent_token"]`。
  授权摘要来自 Sidecar 构造的 `context["open_api_grants"]`；公共判定在
  `jonex_core/common/open_api_runtime.py`（权限码、资源快照、可信 Key 上下文）。
  服务/知识库/operation/task 的租户、软删、停用、空间状态实时查库。未授权 → 404
  （不泄露存在性），权限不足 → 403，服务停用 → 503。
- **权限目录**：6 类 26 项，25 项 `implemented=true`（仅 `knowledge.review=false`）；
  旧三权限字段兼容集合冻结在 `RUNTIME_COMPAT_PERMISSION_CODES`。每资源授权支持
  `custom=false` 继承态（按全局权限 ∩ 适用范围推导）与 `custom=true` 完整快照；
  管理面高风险/写入类新增权限由目录元数据触发确认字段。
- **两层资源权限（2026-12-21）**：资源树只有 `service` 与 `knowledge_base` 两类节点。
  - `service:<sid>` 节点：持有成员资格并通过 `knowledge.search_qa` / `knowledge.ask_data`
    控制检索问答 / 智能问数（开启后覆盖该服务实时绑定的全部知识库，不再逐库枚举组合权限），
    并以 `service.read` / `service.manage` 控制服务读取与管理。
  - `knowledge_base:<kid>` 节点：承载知识库自身操作权限（`document.*`、`knowledge.kb_manage`、
    `knowledge.parse` / `knowledge.compile` / `knowledge.result_read`、`ontology.*`、`data_source.*`）；
    未关联任何服务的知识库可独立授权，短期仅支持知识库自身操作（如更新名称/描述），文档、解析、
    本体与数据源操作仍需经已绑定领域服务通道并校验服务实时绑定关系。
  - 空间级权限：`knowledge.kb_create` 与 `service.create` 只在全局权限，不落资源节点；动作契约
    `operation_permission_codes` 将 `operation=create` 映射到对应创建权限，原 `knowledge.kb_manage` /
    `service.manage` 不再允许创建；`update` / `delete` 仍需全局 manage 权限 + 对应资源节点 manage 权限。
  - 旧 `service_kb` 资源类型 / `service_kb:*` 资源键在 DTO、存储读取、自省快照与运行时校验中
    fail-closed 拒绝；存量迁移脚本
    `deploy/postgres/update/20261221180000_open_api_two_layer_permission_migration.sql` 将旧组合行与
    知识库节点上的 `knowledge.search_qa` / `knowledge.ask_data` 合并到服务节点、为 manage 持有者
    补授 create、删除组合行并校验完整性，按「允许自动扩大」口径生效。
  - `resource_permissions=[]` 是合法的空间级权限快照：只控制创建等空间级动作，任何需要服务成员资格 /
    知识库节点的资源动作仍 fail-closed 拒绝。
- **IntentToken 一次性确认**：归档、恢复、数据源管理/同步、服务管理、任务执行
  （含 stop/retry）、动态本体动作执行强制校验 `X-Intent-Token`。令牌绑定
  tenant/key/action/payload_hash/expires_at/jti，默认 Redis 存储、TTL 5 分钟
  （`OPEN_API_INTENT_TTL_SECONDS`，非法值 fail-closed 回落 300）、消费即删防重放；
  缺失/过期/绑定不符/重放统一 403 `SCOPE_DENIED`（`details.reason` 为
  `INTENT_REQUIRED`/`INTENT_INVALID`）。审计只记录 `jti`，绝不记录令牌原文。
- **开放任务**：模板（`task_center.open_task_templates`）冻结版本字段与
  `resource_manifest`（仅同租户同空间资源、权限码必须已实现），Key 绑定
  （`ecosystem_management.open_api_key_task_bindings`）无跨 schema 外键；任务写入
  `open_api_key_id` 与 `task_source=open_api.task.execute`；步骤执行上下文用
  HMAC-SHA256 签名（`OPEN_API_TASK_SIGNING_SECRET`，空则回落 `JWT_SECRET`），
  输出按模板 `output_redaction_rules` 脱敏，跨 Key/越界统一 404。
- **开放写动作审计**：Sidecar 对开放写动作强制采集，记录 `key_id` /
  `key_prefix`（`platform.audit_logs` 可空列 + 索引，管理面审计可按 key_id 检索）；
  46 个开放动作均已登记到 `audit_enums._ACTION_TO_RESOURCE`，`task` / `operation`
  为独立资源类型；`request_params` 仅保留业务定位白名单字段与解析出的
  `intent_jti`，绝不记录令牌原文、凭据或文件正文。
- **运行时空间隔离**：自省 active 响应携带 Key 所属 `space_id`；Sidecar 把它注入
  `context["open_api_key_space_id"]`，缺失/空串一律拒绝（fail-closed，空值不表示
  「不限空间」）。能力侧在 search / submit_document / request_upload /
  list_knowledge_bases / get_operation 五条路径统一比对
  `service.space_id == key.space_id`，知识库查询再按 Key 空间过滤；资源被迁出
  Key 所属空间后统一 404。发布顺序：**先 business_domain（自省补 `space_id`）再 Sidecar**；
  滚动窗口内旧服务不返回该字段会让新 Sidecar 对全部开放调用 fail-closed。
- **检索出口不返回原文直链**：`items[]` 由
  `capabilities/knowledge_base/services/open_api_projection.py` 统一投影 ——
  `raw_url` 恒定省略（`should_expose_raw_url()` 固定 `False`），`location` 按白名单
  投影（`asset_url` / `presigned_url` / `download_url` / `url` 与对象键中间量一律
  丢弃），图片只保留平台带 token 的短链 `asset_view_url`（只接受平台相对路径，
  有公开基址时转绝对地址；对象存储直链即使写进该字段也丢弃）。
- **租户超管 API Key（`yxs_`）**：每租户唯一，仅 `tenant:admin` 且不含 `platform:admin` 的用户可创建/编辑/重置/启停/撤销，写操作需 `X-Step-Up-Token` 步进认证（`POST /api/v1/auth/step-up` 校验当前用户密码后签发短期凭证，窗口 `OPEN_API_SUPER_KEY_STEP_UP_MAX_AGE_SECONDS`，缺失默认 300 秒，空串/非法/`<=0` fail-closed）。运行时直通本租户全部空间、等同租户管理员最高密级；管理面拒绝写 `tenant_super_admin_key.access_denied` 审计，运行时拒绝写 `open_api.access_denied`。
- **数据资产写动作**：`manage` / `publish` / `archive` / `delete` 四个写动作登记 `data_source.manage` 权限、仅超管 Key 可调、属高危审计；手工管理信息与发布/归档/删除状态写入 `knowledge_base.data_asset_overrides` 覆盖层，读取目录时叠加，不改动底层派生数据。
- **情况追踪分页**：保留 `page`/`page_size` 分页形态（契约例外，不走 cursor），单页上限按接口契约校验。
- **多 KB 回答反馈**：采纳/取消采纳与删除反馈前按反馈记录的 `knowledge_base_ids` 逐个校验当前 Key 的知识库只读范围，任一不满足即拒绝；普通 Key 的 KB-only 能力面实时校验知识库与可用领域服务的绑定关系。
- **审计冷存与导出**：热表到期迁入 `platform.audit_logs_cold`（冷保留默认 365 天），`GET /api/v1/platform/audit-logs/export?format=csv|jsonl` 支持原筛选条件、`include_cold` 与 `limit`（默认 10000，最大 50000），容量评估与操作说明见 `docs/permissions/audit-cold-archive-and-export.md`。
- **集成方归因**：`X-Integration-Name` 由 Gateway 透传到 Sidecar，审计归因优先使用该头（缺失回落 Key 名称）；文档列表项补 `space_id`/`knowledge_base_id`/`kb_type` 并移除不存在的 `links.self`。
- **全量授权是管理面行为**：创建/编辑时前端把当前空间全部可调用服务、实时绑定知识库与
  未关联知识库展开为两层资源节点提交，**不新增** `/open/v1` 动作，也不在运行时增加分支；
  后端按整维度全量替换并校验条数上限（`OPEN_API_MAX_SERVICE_GRANTS` / `OPEN_API_MAX_KB_GRANTS`，
  超限整单 400、绝不截断）。全量授权按所选接口权限生成继承默认权限（未关联知识库仅获得
  知识库自身适用权限），后续新增资源不自动纳入快照；空间级权限只落全局权限，不落资源树节点。
- **资源授权目录（开放 API 独立一套）**：管理面
  `GET /api/v1/platform/open-api-catalog?space_id=...`（网关登记并转 Sidecar invoke
  `business.business_domain.v1` 的开放 API 管理 action）自包含返回可授权空间 `spaces:[{id,name}]`、指定空间的领域服务
  与 `kbs:[{id,name}]` 成对知识库、以及开放 API 自有 `access`（5 个运行时端点 +
  `base_url`）。数据查询与 access DTO 均为开放 API 自有实现，不依赖 MCP 服务
  仓储 / 服务 / DTO；不关联 `mcp_service_publish`。守卫是
  `openapi:key:view/manage/grant` 任一，空间必须是调用方**可管理空间**（租户
  管理员不受限；`spaces` 对管理员返回全部 active 未删空间，普通用户仅返回其
  `space_manager` 空间），否则统一 404。`selectable =
  service_status=='active' && enabled!=0`，不返回系统写服务；只读查询，不触发
  发布桩写入。items 不再提供 MCP 语义字段 `status` / `kb_ids` / `kb_names`，
  `kbs` 是唯一权威配对结构。开放 API 自有授权汇总接口
  `GET /api/v1/platform/open-api-keys/authorized-key-summary?space_id=&service_id=`
  （两参数必填，仅 `openapi:key:view`，范围与目录同口径，返回
  `open_api_key_count`，不含 MCP 计数）与 `GET /api/v1/platform/open-api-keys/quota`
  一样必须在网关登记，且注册在 `/open-api-keys/{key_id}` 之前。
- **撤销口径**：撤销只收回调用凭证，**不中止**在途文档任务（继续跑完并落库）；
  撤销后对外查询 operation 一律 404；撤销审计记录 `in_flight_operations`（撤权瞬间
  在途任务数，统计失败记 `null`，只告警、不阻塞撤销）。撤销 / 授权收回最坏 5 秒
  生效（自省正向缓存 TTL 默认 5s，`OPEN_API_KEY_CACHE_TTL` 可运维调整）。
- 错误码在网关出口由 `jonex_core/common/open_api_errors.py` 把内部整数码换成对外
  字符串码（如 3006 → `SCOPE_DENIED`/403、3028 → `SERVICE_UNAVAILABLE`/503），
  响应体固定为 `{"error": {"code", "message", "request_id"}}`；`message` 按 `X-Lang`。
- `Idempotency-Key` 24 小时内同键同载荷回原 operation，不同载荷 `DUPLICATE_REQUEST`；
  operation 保留 30 天，过期查询 404。
- 网关入口有按 IP 的双桶粗限流（默认 120/分/声明客户端、10 倍/对端），压住未认证
  Key 探测；每 Key 的精确限流仍在 Sidecar。

### 4.2 Sidecar

代码位置：`jonex_core/sidecar/`

Sidecar 是能力调用的治理入口，职责包括：

- 校验用户 JWT、测试 token 和 API Key。
- 识别 `Authorization: Bearer yxa_...` 外部开放 API Key：调 business_domain 内部自省端点换身份
  （`/api/v1/business-domain/open-api-keys:introspect`）
  （正向缓存 5s、负结果短 TTL；授权收回最坏 5 秒生效），租户**只来自 Key**（客户端 `X-Tenant-ID` 与 body
  `tenant_id` 丢弃），按 Key 独立限流（默认 60 次/分）；自省超时/异常 fail-closed（503）。
  开放 Key 只能调 `open_api_*` 动作，流式端点对它关闭。
- 解析并规范化租户上下文。
- 校验 JWT 与 `X-Tenant-ID` 的一致性。
- 生成内部服务 JWT。
- 执行计量、限流、熔断 hook。
- 按能力 ID 代理到具体 capability service。
- 支持普通调用、标准流式调用和 RAG 专用流式代理。

核心端点：

| 端点 | 说明 |
|---|---|
| `/health` | Sidecar 健康检查。 |
| `/capabilities` | 能力列表。 |
| `/auth/login`、`/auth/me`、`/auth/refresh` | 认证相关代理或无状态认证接口。 |
| `/platform/{path:path}` | platform service 反向代理。 |
| `/invoke` | 标准能力调用。 |
| `/invoke/stream` | 标准流式能力调用。 |
| `/invoke/stream/rag` | RAG 查询流式代理。 |

Sidecar 静态 fallback 配置：

| service key | 配置 |
|---|---|
| `platform` | `PLATFORM_URL` |
| `business_domain` | `BUSINESS_DOMAIN_URL` |
| `knowledge_base` | `KNOWLEDGE_BASE_URL` |
| `task_center` | `TASK_CENTER_URL` |
| `rag.lightrag` | `ATOMIC_RAG_URL` |

### 4.3 Capability Service

`capabilities/` 下的每个业务域都应视为独立 capability service。规范结构：

```text
capabilities/{capability_name}/
├── api/             # FastAPI route，只解析输入、提取租户、调用 service
├── models/          # SQLAlchemy 实体
├── repository/      # 数据访问层，继承 BaseRepository
├── services/        # 业务规则层
├── dtos/            # Pydantic v1 request/response 模型
├── contracts/       # 对外契约、能力声明或集成契约
├── integrations/    # 外部系统适配
└── workers/         # 后台任务
```

能力服务职责：

| 服务 | 主要职责 |
|---|---|
| `platform` | 登录、用户、角色、权限、菜单、应用、审计、任务调度。 |
| `business_domain` | 领域空间、领域服务、引擎、适配器、技能、模板。 |
| `knowledge_base` | 知识库、文档状态机、检索历史、RAG 接入、Neo4j 本体图、增强搜索、数据源接入、血缘边（手工 / 文件 / OpenLineage）、结构化数据资产投影与跨模态对齐。 |
| `task_center` | 任务编排定义与版本（草稿→发布，发布后不可变；定义本身另有 draft/published/disabled 状态）、触发、任务 / 子任务 / 尝试记录（任务的**来源**记在 `tasks.task_source`，取值是协议层 `TASK_SOURCES` 写死枚举 —— 运行方经 `init_task` 发起时必传，平台侧自己触发的任务留空），以及后台派活、自动重试、超时巡检。是**管理方**：自己不执行任何一步业务动作、自己不监听 HTTP 端点；对浏览器**只经 Gateway `/api/v1/task-center/**` 开口子**（任务记录八个 + 任务定义管理一组，见上表 `task-center-service` 那一行）。 |

### 4.4 服务间请求头契约（X-Jonex-*）

平台内部调用 LLM / Embedding 时，调用方（能力服务、LightRAG、OpenKB 等）用 `X-Jonex-*` 请求头把计量与追踪上下文带给 llm-gateway。**本节是这些头的唯一清单**，其他文档只引用本节，不重复维护枚举。

| 头名 | 可选性 | 方向 | 语义 | 生产者 | 消费者 | 校验 |
|---|---|---|---|---|---|---|
| `X-Jonex-Tenant-Id` | 可选；缺失按 `unknown` 解析 | 调用方 → llm-gateway | 调用归属租户 | 各 LLM/Embedding 调用点（`ontology_llm` / `ontology_embedding` / `rerank` / `vision_llm` / LightRAG、OpenKB 适配层） | llm-gateway `MeteringContext`、监控采集 | 网关只解析记录，不据此鉴权；采集侧要求合法业务租户，`unknown`、空串及 `default` / `system` 等整条丢弃（不造假租户） |
| `X-Jonex-User-Id` | 可选 | 调用方 → llm-gateway | 发起调用的用户标识，写入计量明细；监控采集据此写稳定标识 `user:<本地用户主键>`（非本地主键则原样保留） | 知晓用户的调用点（`ontology_llm`、`rerank`、`vision_llm` 等） | llm-gateway、监控采集 | 仅计量/展示，不参与鉴权；缺失时监控 `source` 记 `platform` |
| `X-Jonex-Username` | 可选 | 调用方 → llm-gateway（与 `X-Jonex-User-Id` 并列） | 用户名字面值，仅作展示 / 前向兼容保留；**不参与监控 `source` 生成** | 可选透传的业务调用点 | llm-gateway | trim 后 1..128 字符、仅 ASCII 可打印字符；保留字 `platform` / `anonymous` / `unknown` 无效；**仅在存在合法 `X-Jonex-User-Id` 时采纳**；不参与鉴权、租户判定或授权 |
| `X-Jonex-Scene` | 可选；缺失按 `unknown` | 调用方 → llm-gateway | 计量场景标签（如 `ontology_qa` / `lightrag_extract` / `openkb_query`） | 各调用点 | llm-gateway、监控采集（按 `MONITOR_SYSTEM_SCENES` 判定 `trigger_type`） | 未登记场景不影响记账；缺失归 `unknown`，监控触发方兜底为 `user` |
| `X-Jonex-Kb-Id` | 可选 | 调用方 → llm-gateway | 知识库维度 | 知识库链路调用点（`ontology_*`、LightRAG 适配层） | llm-gateway | 仅计量维度；网关不做知识库存在性/归属校验（由上游业务链负责），缺失记空 |
| `X-Jonex-Doc-Id` | 可选 | 调用方 → llm-gateway | 文档维度 | 本体抽取、重排、文档向量化等调用点 | llm-gateway | 同上，仅计量维度 |
| `X-Jonex-Trace-Id` | 可选；缺失兼容回落 `X-Request-ID` | 调用方 → llm-gateway | 链路追踪 ID，一次业务请求内不变，用于把该请求下的多次 LLM 调用归组 | 任务 / 问答入口生成并全链路透传 | llm-gateway（派生 `request_id`）、监控采集 | 网关只做归组；监控列宽 64，超长整条丢弃 |
| `X-Jonex-Request-Id` | 可选 | 调用方 → llm-gateway | 计量幂等键 | 调用方需要自控幂等时显式透传 | llm-gateway（`metering.llm_usage_log` 去重） | 显式值优先、截断 64 字符；缺失由网关按 `trace_id` + 规范化请求体哈希确定性派生。调用方若显式给值，重试时必须稳定（勿每次随机） |

约束与口径：

- **信任级别**：`X-Jonex-*` 全部只是**计量/展示上下文**，不参与鉴权、租户判定或授权。身份与租户的权威来源仍是 Gateway / Sidecar 的认证链与内部 token。
- **不出网关**：`upstream_headers()` 对上游 LLM 采用白名单重建，只发 `Authorization`、固定 `Content-Type` 和可选 `User-Agent`；所有 `X-Jonex-*` **不会转发给上游 LLM**。
- **采集侧租户口径**：`tenant_id` 必填且必须是合法业务租户；空串、`default`、`default_tenant`、`system` 与兜底字面量 `unknown` 一律整条丢弃，不做假租户兜底。
- **采集与读侧口径**：`monitor.call_log.source` 由两个采集点统一写**稳定标识** `user:<本地用户主键>`（`jonex_core/common/monitor_identity.py` 的 `format_user_identity`），非用户调用方保留 `apikey` / `platform` / `anonymous` / `unknown` 等系统标识；**不写用户名** —— 用户名可变，写进记录后改名会让同一个人分裂成两条来源。展示名只在读侧解析：按**每行自身 `tenant_id`** 查 `platform.users`（`capabilities/platform/repository/monitor_caller.py`），`user:<id>` 与裸数字等价，匹配顺序 `id` → `external_id` → `upstream_subject` → `username`（历史用户名形态兜底归并到同一用户）；`is_deleted = 0` 为有效，**已软删用户不参与解析命中**。解析不改变调用归属：租户始终取请求头，不从 `users` 反推。
- **存量形态归一**：历史数据里的用户名与裸数字形态由 `deploy/postgres/update/083_monitor_call_log_source_to_user_identity.sql` 回刷为 `user:<id>`；回刷按行自身 `tenant_id` 匹配活跃用户，系统标识、空串与解析不到的行保持原值，已是 `user:<id>` 的行原样跳过（可重跑）。迁移须在采集端全部升级后执行，否则旧采集端会把旧形态写回来。
- **开放 API 按 Key 追溯**：`monitor.call_log.key_id` 记录发起调用的开放 API Key 标识（仅开放 API 链路有值，用户 JWT / 内部调用 / MCP 恒 NULL）；列可空以支持滚动升级，采集侧对该列补齐 NULL 保证同批多行键集合一致。部署必须**先迁移、再启新版 Sidecar**，否则整批写入被拒。
- **读侧租户隔离（2026-11-06 口径变更）**：平台监控三族（任务 / 调用 / Token）的 18 条读接口**一律按生效租户过滤**，原「读接口不按租户过滤」的显式例外已撤销。生效租户只取认证上下文（用户 JWT / 模拟 token 的 `tenant_id`），不接收 body / query / 自定义 Header；平台管理员跨租户走既有 impersonation（换目标租户 token）。筛选元数据同样限定租户；`tenant_id='unknown'` 的行不作为任何租户展示（生效租户为 `unknown` 时直接 403）。跨租户详情统一按「不存在」处理并写拒绝审计。租户管理员自 2026-11-06 起持有 `platform:monitor:read`（U8 方案 A，复用现有菜单；这是租户管理员唯一被授予的平台面码，新租户由 `seed_tenant_roles` 白名单复制、存量由 `update/107` 回填）。设计见 `docs/monitor/monitor-tenant-isolation-sdd-cdd-bdd.md`。

> 观察时刻 2026-10-28：`X-Jonex-Tenant-Id` / `User-Id` / `Scene` / `Kb-Id` / `Doc-Id` / `Trace-Id` / `Request-Id` 已在 `jonex_core/llm_gateway/context.py` 解析落地；`X-Jonex-User-Id` 经 `format_user_identity` 转为监控 `source` 的稳定标识；`X-Jonex-Username` 仅解析入 `MeteringContext`，不再驱动 `source` 生成或回写。

---

## 五、能力体系

### 5.1 能力分层

```text
业务能力 Business Capability
  编排领域能力和原子能力，面向产品功能和可售卖能力

领域能力 Domain Capability
  复用业务场景能力，例如文本 RAG、语义检索、摘要等

原子能力 Atomic Capability
  技术组件能力，例如 LLM、向量、ASR、RAG、多模态解析
```

能力 ID 使用 `{类型}.{能力ID}.{版本}`：

| 示例 | 含义 |
|---|---|
| `business.knowledge_base.v1` | 知识库业务能力。 |
| `business.business_domain.v1` | 业务领域能力。 |
| `business.task_center.v1` | 任务中心能力（编排 / 触发 / 调度）；自己不监听 HTTP 端点，前端只经 Gateway `/api/v1/task-center/**` 进来：**任务记录八条路**（四个只读 —— 任务列表 / 子任务列表 / 任务详情 / 子任务详情，加四个写 —— 停止任务 / 停止子任务 / 重试任务 / 重试子任务），**加任务定义管理一组**（列表/创建/编辑/删除/执行/复制/版本查询/版本详情/编排保存/发布/停用/步骤清单，2026-11-18 加）。 |
| `atomic.rag.lightrag.v1` | 基于 LightRAG 的 RAG 原子能力。 |

### 5.2 能力 SDK

代码位置：`jonex_core/capability/`

| 模块 | 职责 |
|---|---|
| `base.py` | `BaseCapability` 抽象基类。 |
| `models.py` | `CapabilityMetadata`、`CapabilityRequest`、`CapabilityResponse`、`CapabilityType`。 |
| `registry.py` | 能力注册中心。 |
| `locator.py` | 读取运行时清单，决定 local、remote、mock 调用方式。 |
| `atomic/` | LLM、vector、ASR、RAG、本体抽取等原子能力 client 和 adapter。 |
| `domain/` | 面向业务场景的领域能力。 |

### 5.3 本体知识引擎

知识库能力支持 RAG + 本体知识引擎。本体层面向强类型实体、关系和属性，作为 LightRAG 内部图谱之外的业务 ABox 存储。

核心设计：

- TBox 配置位于 `deploy/config/ontology/default.yaml`。
- atomic-rag 在解析和 RAG 入库后执行 Stage4 本体抽取，产出 `ontology_data`。
- atomic-rag 不直接依赖 Neo4j，只负责把本体抽取结果放入任务结果。
- knowledge-base service 读取 `ontology_data`，通过 `OntologyGraphRepository` 写入 Neo4j。
- Neo4j 中使用 `:OntologyEntity` 节点和 `[:ONT_REL]` 关系表达 ABox。
- 本体图按 `tenant_id`、`knowledge_base_id`、实体类型和规范名称进行隔离与合并。
- Neo4j 不可用时，知识库能力应降级到普通 RAG，不阻塞文档基础流程和检索能力。
- 编译配置以定义层四张 KB 级表为权威：`ontology_object_defs`（对象，含固定内置 Skill / Action）、`ontology_attribute_defs`（属性，含内置只读属性）、`ontology_relation_defs`（关系，含启停与逆关系编码）、`ontology_constraint_defs`（约束，含启停）；写入时经 `OntologyDefinitionCompiler` 投影到 KB 级 `ontology_compiled_schemas`。数据源级 compiled schema 独立保留。
- 对象不再保存父类字段，对象层级由启用的 `subClassOf` 公理表达；属性 `parent_attributes` 仍为定义层独立字段，不与 `subPropertyOf` 公理互相同步；运行时 `ReasoningView` 将公理层级纳入计算（环检测告警）并计入 fingerprint。旧前端整份 `PUT compiled-schema`（KB 级）已停用返回 1004，数据源级/模板/YAML/重编译/重置仍保留。
- 公理（`subClassOf / subPropertyOf` 等）与推理规则分别存 KB 级表 `knowledge_base.ontology_axioms` / `ontology_reasoning_rules`；抽象 schema 的 `axioms` 只作 Studio 往返镜像，读取以公理表为准。公理与规则启停统一用 `status`（仅 `active / inactive`），公理表达式按 OWL Manchester 语法渲染，规则支持结构化配置与 DSL v1 双向转换。
- 本体动作（抽象 schema get/save/import/merge/快照、公理、规则、定义层读写）由库级 `knowledge_info.ontology_enabled` 控制，独立于 `structured_enabled`；规则推理链另受进程开关 `ONTOLOGY_REASONING_ENABLED` 与库级 `reasoning_enabled` 双重控制。KB 存在 active 抽象 schema 时，定义层读写与写入均返回 1003。
- 定义层路由集中在 `/api/v1/knowledge-base/ontology/definitions/**`（对象/属性/关系/约束 CRUD、启停与 delete-impact），公理/规则路由扩展列表筛选分页、状态切换、冲突报告；设计与前端契约见 `docs/ontology/ontology-compile-config-and-reasoning-refactor-plan.md`。
- 编译 schema 只存声明；属性继承、`super_types`、端点扩展和约束下放由 `resolve_reasoning_context()` / `expand_compiled_schema()` 在读取时展开，不落库。检索侧层级扩展由 `ONTOLOGY_HIERARCHY_EXPANSION_ENABLED` 控制（默认关）。
- A 档公理只展示和参与冲突检测，不执行；规则推导只进试跑/推理链，不写回 Neo4j、不进入问答作答。

知识库文档状态机由 `capabilities/knowledge_base/models/document.py` 中的 `DocStatus` 管理：

```text
pending -> parsing -> ready
                \-> failed
ready -> deleting -> deleted
              \-> failed
```

`capabilities/knowledge_base/capability.py` 启动 30 秒一次的异步对账循环，实际对账逻辑在 `ReconciliationService`：

| atomic-rag 状态 | knowledge-base 本地动作 |
|---|---|
| `completed` | 文档转 `ready`，写入 `rag_doc_ids`；若包含本体结果，则先写 Neo4j 再更新 PG 本体状态。 |
| `failed` | 文档转 `failed`，写入 `error_message`。 |
| `not_found` | 先尝试通过 LightRAG storage fallback 找回 `rag_doc_ids`；找不到则转 `failed`，提示用户删除后重传。 |
| `processing` / `pending` | 保持 `parsing`，仅记录 DEBUG 进度日志。 |

业务文档表与 LightRAG 内部存储分离，通过 `rag_task_id` 和 `rag_doc_ids` 做映射。

atomic-rag 的异步任务状态持久化在 Redis：

- key 格式为 `rag:task:{uuid}`。
- TTL 为 7 天，终态信息由 knowledge-base 对账回写到 PostgreSQL。
- `LightRAGAdapter._cleanup_orphan_tasks()` 在启动时扫描 `rag:task:*`，把 `pending` / `processing` 任务标记为 `failed`，避免容器重启后内存队列丢失导致文档长期卡在 `parsing`。
- 任务字段包含 `task_id`、`tenant_id`、`file_path`、`output_dir`、`status`、`progress`、`lightrag_doc_ids`、`error` 等。

TBox 由 YAML 管理，描述实体类型、关系类型和属性约束：

```yaml
# deploy/config/ontology/default.yaml
entity_types:
  - name: Organization
    aliases: ["公司", "企业", "机构"]
    attributes:
      - { name: legal_name, type: string }
relation_types:
  - name: BELONGS_TO
    source: Person
    target: Organization
```

本体状态机由 `OntologyStatus` 管理：

```text
pending -> extracting -> ready
                   \-> failed
```

- `pending`：文档解析完成但本体未抽取，或暂无可抽取候选实体。
- `extracting`：本体抽取进行中。
- `ready`：本体抽取成功，数据已通过 Cypher `MERGE` 写入 Neo4j。
- `failed`：本体抽取失败，`ontology_error` 记录原因。

`ReconciliationService.reconcile_ontology()` 定时扫描 `pending` / `failed` / `extracting` 文档，并通过 atomic-rag 的 `retry_ontology_extract` 触发重试，最多重试 3 次。

完整入库链路：

```text
上传落盘（本地 / COS 预签名直传）
  -> COS 下载（storage_backend=cos 时从 COS 下载到本地临时路径）
  -> Stage1 MinerU 解析
  -> Stage2 视频/音频转写：
       - 视频 + MPS_ENABLED + 存储在 COS：走腾讯云 MPS 视频智能分析（取代 ffmpeg+whisper ASR），
         失败即标 failed 不回退；保留 parse_video 元数据块
       - 其余视频/音频：ffmpeg 抽音轨 + whisper ASR（带 segment 时间戳切块）
  -> Stage3 推文本到 LightRAG（嵌入 + 图谱抽取，每块带 file_source 位置锚点）
  -> Stage4 本体抽取（ONTOLOGY_EXTRACT_ENABLED=true 时执行）
       -> LLM 按 TBox 归类、消歧、补属性
       -> 任务结果写入 ontology_data
       -> knowledge-base 对账写入 Neo4j
```

Neo4j schema 由 `jonex_core/common/neo4j_client.py` 的 `ensure_ontology_schema()` 在 knowledge-base 启动时幂等初始化：

| 名称 | 类型 | 作用 |
|---|---|---|
| `ont_entity_key` | 复合唯一约束 | 基于 `(tenant_id, kb_id, entity_type, canonical_name)` 确保实体 `MERGE` 幂等。 |
| `ont_entity_ft` | 全文索引 | 覆盖 `canonical_name` 和 `aliases_text`，支持中文实体检索。 |

增强搜索链路：

```text
用户查询
  -> SearchService.query_with_ontology
  -> Neo4j 全文索引检索候选实体
  -> 分数达到 ONTOLOGY_ROUTE_SCORE_MIN 时读取 1-hop 邻域事实
  -> LLM 基于事实回答
  -> 事实不足时回退普通 RAG
```

**编排推理链（P0 已实现）**：`query_with_ontology` 各阶段（本体匹配、路由决策、邻域取证、LLM 作答、RAG 兜底、多答案融合）通过 `ReasoningCollector` 结构化采集，以 `reasoning` 字段随响应返回。默认关闭（`with_reasoning=False`），双控安全（请求级开关 + 进程级 `REASONING_TRACE_ENABLED`）。详情见 [docs/reasoning-chain-design.md](docs/reasoning-chain-design.md)。

parse-result overlay：

- `ParseResultService` 读取 atomic-rag 解析结果。
- 实体列表可叠加 Neo4j 类型覆盖和 `ontology_typed` 标记。
- 关系列表可叠加 Neo4j 关系类型覆盖。
- 前端可同时看到原始解析结果和本体归类后的结构化视图。

本体详细执行计划和历史决策归档在：

- [docs/ontology-knowledge-engine-execution-plan.md](docs/ontology-knowledge-engine-execution-plan.md)

### 5.4 知识库数据源接入

knowledge-base 在「文件上传」之外支持多种数据源接入方式，KB 级实例统一登记在 `knowledge_base.knowledge_data_sources` 表，每个实例可引用定义页（`business_domain.data_access_methods`）的接入方式：

| `access_type` | 方向 | 说明 |
|---|---|---|
| `api` | 出站拉取 | 调外部 REST API（JSON 列表）拉文档，`services/ingestion/api_adapter.py`。 |
| `storage` | 出站拉取 | 连接外部 MinIO/S3 桶拉文档，`services/ingestion/storage_adapter.py`。 |
| `api_push` | 入站推送 | 对外暴露 OpenAPI 接收端点，外部用 ingest key 推送文档（见 §6.4）。 |
| `file` | 上传 | 既有文件上传方式。 |

- 出站同步（`api`/`storage`）：adapter 从外部源拉字节 → `get_object_storage().put_bytes()` 落平台存储 → 复用 `DocumentService.upload_document` 入库，与文件上传共用解析/本体编译管线。
- 外部存储数据源（客户的 MinIO/S3 桶）与平台存储后端（object_storage 抽象）是两个概念：前者是读取来源，后者是入库目的地。
- 平台存储后端支持 COS（腾讯云对象存储，生产）和 local（本地文件系统，开发回退），通过 `OBJECT_STORAGE_BACKEND` 环境变量切换。
- 凭据安全：外部 API token、S3 ak/sk 经 `jonex_core/common/crypto.py`（Fernet 对称加密）落库，列表/详情接口脱敏为 `***`。
- 一期范围：仅「立即同步」（定时同步需调度 worker，列为后续）、存储仅 MinIO/S3、API 仅 REST+JSON。
- 设计与逐文件执行计划见 `docs/knowledge-base-data-access-methods-plan.md`、`docs/data-access-backend-execution-plan.md`、`docs/data-access-frontend-execution-plan.md`。
- **外部 PostgreSQL 虚拟语义发布**（阶段二 A）：`access_type=database` 的源可发布
  `knowledge_base.kb_virtual_semantic_publications`，显式登记允许访问的 schema/表/列/Join、每 KB
  只读角色与执行限额。NL→SQL 实时查询外部库，不复制数据；候选召回和 SQL allowlist 只认 active
  发布。同一数据源不能同时选择 virtual 与 managed 模式。接口：
  `POST /data-sources/{ds_id}/virtual-publications/preview`、
  `POST /data-sources/{ds_id}/virtual-publications`、
  `GET /data-sources/{ds_id}/virtual-publications`、
  `POST /virtual-publications/{id}/archive`。
- **外部 PostgreSQL 受管入湖**（阶段二 B）：一个发布对应一张源表，首次发布和手动刷新都提交
  Task Center `definition-kb-managed-refresh` 的 `managed_publish` 步骤。抽取在外部库只读
  repeatable-read 事务内流式读取，写入平台 semantic schema 的 shadow 表；校验成功后复用
  active / `__prev` 原子切换。批次记录在 `kb_managed_ingestion_batches`；查询结果附带
  `source_mode=managed`、来源表、批次时间和 `freshness`。接口：
  `POST /data-sources/{ds_id}/managed-publications/preview`、
  `POST /data-sources/{ds_id}/managed-publications`、
  `POST /managed-publications/{id}/refresh`、
  `GET /managed-ingestion-batches`。

### 5.5 血缘、ETL 与结构化数据本体

血缘与结构化数据元数据是**平台自有数据**：外部数据平台（Open Metadata / DataHub / OpenLineage）只作为事件来源适配器，内容本身落在平台 PostgreSQL（权威）并由 Neo4j 投影为派生子图。

**来源与存储**

| 来源 | 入口 | `origin` | 说明 |
|---|---|---|---|
| 手工录入 | KB 设置 → Lineage 页签（`/lineage-edges` CRUD） | `manual` | 列级强制校验，逐条编辑，重复边 1001 / 缺失 1002 |
| 文件导入 | `POST /data-sources/{ds_id}/lineage-import`（JSON/CSV） | `platform` | 与 OpenLineage 同档（机器导入的结构性证据）；单次 `LINEAGE_IMPORT_MAX_ROWS`（默认 5000）行上限 |
| OpenLineage 事件 | `POST /api/v1/knowledge-base/lineage/ingest/{ds_id}` + `X-Ingest-Key` 或 `Authorization: Bearer <key>` | `platform` | ETL 数据源（`access_type=etl`）的一次性 ingest key；幂等 upsert |
| 编译 schema / join 发现 | per-source compiled schema、外键/join 发现 | 按编译产物声明（declared/comment/value/derived） | 低置信来源**不覆盖** manual/declared/comment |

- 表 `knowledge_base.lineage_edges`（migration 010 + 012）：列级端点非空、`origin` 白名单、部分唯一索引保证同一四元组只有一条活边；`last_seen_at` 记录来源最后一次确认时间。
- `origin` 置信阶梯：declared/manual 1.0 > comment 0.8 > platform 0.6 > value 0.4 > derived 0.2。
- **失效标记**：`origin=platform` 且 `last_seen_at` 超过 `LINEAGE_STALE_AFTER_DAYS`（默认 30 天）⇒ 读取时标 `stale=true`（不删除、不写回；重复导入/OpenLineage 摄入刷新新鲜度）。本表是有向列级数据流，不做「无向边按 FQN 排序去重」。

**结构化数据入本体（独立 label）**

- 投影器 `services/ontology_data_projection.py` 把 per-source **active compiled schema** + 血缘边写成 Neo4j `DataSourceEntity` 子图：表=节点（复合唯一 `tenant_id,kb_id,data_source_id,table`）、列=`attributes`、血缘=表级 `DERIVED_FROM` 边 + `column_map`。
- 使用独立 label 而非复用 `OntologyEntity`，与文档本体（ABox）在全部查询/统计/匹配面上物理隔离。
- 触发点：编译、ETL/文件导入、OpenLineage 入库、单边 CRUD、数据源删除、文档图改写；全部 best-effort（失败只记日志）。开关 `ONTOLOGY_DATA_PROJECTION_ENABLED`；手工重建 `POST /ontology/data-assets/rebuild`，只读查询 `GET /ontology/data-assets`（全图快照或 `table` 锚点子图）。
- **文档实体 ↔ 数据表对齐**：`knowledge_base.ontology_data_alignment`（migration 011）记录 `(doc_type, data_source_id, entity_name)` 三元组的人审状态 `proposed|active|rejected`。只有 `active` 才投影为 `MAPS_TO` 边（`OntologyEntity.canonical_name=doc_type → DataSourceEntity.table`）。文档侧 `doc_type` 必须取**存储的 KB 级 compiled schema 行**（`data_source_id IS NULL`），不能走会返回抽象投影的 `get_compiled_schema`。

**消费面**

- 本体问答解释块（A 用法）：命中实体经 `concept_sources → compiled schema source_object_id → walk` 装配 `data_lineage` 上下游；只在 `source == "ontology"` 且 `LINEAGE_ANSWER_ENABLED` 时出现，fail-open。
- ② NL→SQL：join 图 / 多跳路径评分复用血缘边池。
- 前端画布：KB 设置 Lineage 页签的 List / Graph 视图，按锚点分层展示多跳图，`truncated`（节点 ≤200 / 边 ≤400）、`unknown` 显式；路径高亮由 `GET /ontology/lineage-paths` 提供（join + lineage 同源边池，`reversed` 标注 data-flow 逆序）。

**约束**

- 全程不产生 1003/409：非法参数 1001、资源缺失 1002。
- Neo4j 是派生物：硬删 PG 血缘行后必须跑一次 rebuild 收敛投影；当前无后台定时刷新。

---

## 六、租户与认证架构

### 6.1 租户原则

租户规范以 [backend-development-standard.md](backend-development-standard.md) 为准。架构层保留核心约束：

- 所有业务数据必须有合法 `tenant_id`。
- 禁止租户：空字符串、`default`、`default_tenant`、`system`。
- 外部普通业务 API 的请求 body 不得声明业务 `tenant_id`。
- Sidecar `/invoke` body 中的 `tenant_id` 只允许作为一致性校验，不是新的租户来源。
- API Key 只代表调用方身份，不代表业务租户；需要租户隔离时必须额外携带合法 `X-Tenant-ID`。
- 正式用户 JWT 由 Sidecar 解析，下游服务接收规范化后的 `X-Tenant-ID`。
- 本地开发和演示数据使用 `tenant_jonex_demo`。

### 6.2 租户提取链路

```text
普通业务请求
  -> Gateway route 校验 Authorization 存在
  -> Gateway route 从测试 token 或 X-Tenant-ID 提取当前租户，并随 /invoke 透传给 Sidecar
  -> Sidecar 解析正式 JWT / API Key / X-Tenant-ID，并校验租户一致性
  -> Sidecar 向下游转发规范化后的 X-Tenant-ID
  -> Capability route 再次 extract_tenant_id(request)
  -> Service / Repository 调用 require_tenant()
```

登录是认证引导链路，不走普通业务请求的强制租户前置规则：

```text
POST /api/v1/auth/login
  -> Gateway 原样转发请求体，并透传可选 X-Tenant-ID
  -> Sidecar 允许无租户代理到 platform
  -> Platform AuthService 按 X-Tenant-ID + username 精确登录
  -> 未携带 X-Tenant-ID 时，仅当 username 对应唯一活跃用户时自动确定 tenant_id
  -> 登录成功后 JWT 写入 user.tenant_id，后续请求以 JWT 租户为权威上下文
```

如果同一用户名存在多个活跃租户账号，登录必须要求用户选择租户后重试，不能随机选择或落入默认租户。

### 6.3 平台共享数据和租户数据

| 类型 | 示例 | 访问规则 |
|---|---|---|
| 平台共享元数据 | `Application`、`ApplicationRoute`、`Menu`、`Permission`、`SystemConfig` | 不带 `tenant_id`，repository 使用 `*_shared` 方法。 |
| 平台租户运行数据 | `User`、`Role`、`UserRole`、`RolePermission`、`AuditLog`、`TaskSchedule`、`LoginTicket` | 必须带合法 `tenant_id`。 |

业务能力数据默认都是租户数据，适用于 `business_domain`、`knowledge_base` 和新增业务 capability。

### 6.4 入站推送端点鉴权（api_push 例外路径）

`POST /api/v1/knowledge-base/ingest/{ds_id}` 是面向外部系统的**公开端点**，不使用平台用户 JWT，是租户提取链路的受控例外：

- 外部携带 `X-Ingest-Key`（数据源专属 key，格式 `yxk_<base64(tenant|kb|ds|random)>.<HMAC 签名>`，**自包含**租户/知识库/数据源，库内仅存签名哈希）。
- Gateway 用 `decode_ingest_key` 解出**真实 `tenant_id`** 并校验 key 内 `ds_id` 与 URL 一致，再经 Sidecar `invoke` 传入；Sidecar 对 `ingest_push` 这类系统 action（`_SYSTEM_INVOKE_ACTIONS`）采用该真实租户，**不使用 `system` 兜底**，限流/计量/审计照常按真实租户进行。
- 能力侧 `ingest_push` 用 `verify_ingest_key` 比对签名哈希做权威校验，并与 ds 记录交叉校验 tenant/kb/ds。
- 该路径仍经 Gateway → Sidecar，不破坏「前端不直连能力」与「禁止默认租户」原则。

---

## 七、数据与基础设施

### 7.1 PostgreSQL

PostgreSQL 是平台主数据存储，schema 边界：

| schema | 归属 |
|---|---|
| `platform` | 平台管理、认证、RBAC、菜单、应用、审计、任务。 |
| `business_domain` | 业务领域、领域服务、引擎、适配器、技能、模板。 |
| `knowledge_base` | 知识库、文档、解析状态、RAG 关联信息、数据源实例（`knowledge_data_sources`）。 |
| `metering` | LLM/Embedding Token 用量明细（`llm_usage_log`），由 llm-gateway 写入。`trace_id` 按业务请求归组、`request_id`（UNIQUE）做重试幂等去重。维度：tenant/user/scene/model/kb/doc。详见 `docs/llm-gateway-token-metering-execution-plan.md` §9 与 `Reference/LightRAG/JONEX_CHANGES.md`。 |

所有新增持久化业务实体应使用 `jonex_core/common/entity.py` 中的 mixin：

- `TenantMixin`
- `TimestampMixin`
- `SoftDeleteMixin`
- `AuditMixin`

### 7.2 Redis

Redis 用于：

- 服务注册和心跳。
- Sidecar 或能力服务的缓存。
- RAG 任务状态。
- 计量、限流、熔断状态扩展。

### 7.3 RAG 与本体基础设施

| 组件 | 用途 |
|---|---|
| `atomic-rag` | 多模态文档解析、任务持久化、调用 LightRAG、产出 `ontology_data`。 |
| `lightrag` | 文档索引、RAG 检索、生成、WebUI。 |
| `Neo4j` | 本体 ABox 图存储，提供实体全文检索和邻域查询。 |
| `Milvus` | 向量检索基础设施。 |
| `etcd` | Milvus 元数据依赖。 |
| `MinIO` | Milvus 对象存储依赖。 |

---

## 八、代码结构

```text
jonex-platform/
├── README.md                                      # 项目入口：定位、架构概览、快速启动、服务端口、文档索引
├── CLAUDE.md                                      # AI 协作与开发守则：工作目录、本地命令、分层边界、租户规则
├── AGENTS.md                                      # 同上（自动同步副本，与 CLAUDE.md 内容一致）
├── backend-development-standard.md                # 后端 capability service 开发规范
├── frontend-development-standard.md               # 前端 workspace、子应用、页面和 shared 包开发规范
├── dev-guide.macos.md                             # macOS/Linux 本地前后端调试指南
├── dev-guide.windows.md                           # Windows 本地前后端调试指南
├── PROJECT_ISSUES_AND_TODO.md                     # 项目议题、风险、开发状态和后续演进跟踪
├── jonex-platform-architecture.md                 # 稳定系统架构文档
├── Makefile                                       # Linux/macOS 启动、构建、日志、重建命令
├── jonex.ps1                                      # Windows PowerShell 启动、构建、日志、重建命令
├── main.py                                        # Sidecar 本地启动入口
├── run_gateway.py                                 # API Gateway 本地启动入口
├── run_llm_gateway.py                             # LLM 网关本地启动入口
├── pyproject.toml                                 # Python 项目与工具配置
├── requirements.txt                               # Python 依赖清单
├── .env.local.example                             # 本地调试环境变量模板（后端 + Atomic RAG）
├── .env.rag.local.example                         # LightRAG 专用环境变量模板
├── api_gateway/                                   # FastAPI API Gateway，负责外部协议入口和路由聚合
│   ├── main.py                                    # Gateway 应用入口
│   └── routes/                                    # Gateway 路由层，转发到 Sidecar 或能力服务
│       ├── auth.py                                # 登录、认证相关路由
│       ├── platform.py                            # 平台管理路由代理
│       ├── knowledge_base.py                      # 知识库路由代理
│       ├── business_domain.py                     # 业务领域路由代理
│       └── tcadp.py                               # 腾讯 TCADP 集成路由
├── jonex_core/                                    # 核心框架与共享基础设施
│   ├── capability/                                # 能力 SDK 与能力分层抽象
│   │   ├── base.py                                # BaseCapability 抽象基类
│   │   ├── registry.py                            # 能力注册中心
│   │   ├── locator.py                             # CapabilityLocator，支持 local/remote/mock 三态
│   │   ├── models.py                              # 能力元数据、调用请求和调用结果模型
│   │   ├── atomic/                                # 原子能力：LLM、向量、ASR、RAG、Ontology
│   │   │   ├── audio/                             # ASR 原子能力适配器
│   │   │   ├── llm/                               # LLM 原子能力接口与适配器
│   │   │   ├── vector/                            # 向量数据库原子能力接口与适配器
│   │   │   ├── rag/                               # LightRAG HTTP 适配器、存储读取、本体抽取器
│   │   │   └── ontology/                          # OntologyRegistry 与 TBox 数据模型
│   │   └── domain/                                # 领域能力：RAG 文本、语义检索、语音处理、摘要生成
│   ├── common/                                    # 通用工具：配置、数据库、仓储、租户、缓存、日志、异常、响应、Neo4j、本体 LLM、对象存储、文件来源工具
│   ├── discovery/                                 # Redis 服务发现与心跳注册
│   ├── integrations/                              # 外部系统集成适配器
│   │   └── tcadp/                                 # 腾讯 TCADP 适配器
│   ├── security/                                  # 内部 JWT、用户密码认证等安全模块
│   ├── sidecar/                                   # Sidecar 代理、认证治理 hook、流式代理
│   └── llm_gateway/                               # LLM 网关：OpenAI 兼容代理 + Token 计量
├── capabilities/                                  # 业务能力实现，按 capability service 独立演进
│   ├── platform/                                  # 平台管理能力：登录、RBAC、菜单、应用、审计、任务
│   │   ├── api/                                   # HTTP route
│   │   ├── auth/                                  # 平台认证与密码处理
│   │   ├── contracts/                             # 平台能力对外契约
│   │   ├── models/                                # SQLAlchemy ORM 实体和枚举
│   │   ├── repository/                            # 数据访问层
│   │   ├── dtos/                                  # Pydantic v1 request/response 模型
│   │   └── services/                              # 业务规则和事务编排
│   ├── business_domain/                           # 业务领域能力：领域空间、服务、引擎、适配器、技能、模板
│   │   ├── api/                                   # HTTP route
│   │   ├── dtos/                                  # Pydantic v1 request/response 模型
│   │   ├── integrations/                          # 领域能力外部集成
│   │   ├── models/                                # SQLAlchemy ORM 实体和枚举
│   │   ├── repository/                            # 数据访问层
│   │   ├── services/                              # 业务规则和事务编排
│   │   └── workers/                               # 后台任务与异步工作器
│   ├── knowledge_base/                            # 知识库能力：文档、检索、RAG、本体状态机、Neo4j 图谱、数据源接入
│       ├── api/                                   # HTTP route
│       │   ├── services.py                        # 知识库主路由
│       │   ├── spaces.py / folders.py             # 空间与文件夹路由
│       │   ├── tags.py / document_tags.py         # KB 级标签路由
│       ├── models/                                # SQLAlchemy ORM 实体和枚举
│       │   ├── document.py                        # 文档、DocStatus、ontology_status 等核心模型
│       │   ├── space.py / folder.py               # 空间与文件夹模型
│       │   ├── tag.py                             # 标签模型
│       │   ├── data_source.py                     # 数据源实例模型
│       │   ├── domain_service.py                  # 领域服务关联模型
│       │   ├── knowledge_info.py                  # 知识信息模型
│       │   ├── ontology_schema.py / ontology_synonym.py  # 本体 schema / 同义词模型
│       │   ├── parser_setting.py                  # 解析器设置模型
│       │   ├── search_feedback.py / search_history.py    # 搜索反馈与历史模型
│       ├── repository/                            # 数据访问层
│       │   ├── document_repository.py             # 文档仓储
│       │   ├── space_repository.py / folder_repository.py
│       │   ├── data_source_repository.py          # 数据源实例仓储
│       │   ├── ontology_graph_repository.py       # Neo4j 本体图仓储
│       │   ├── ontology_schema_repository.py / ontology_synonym_repository.py
│       │   ├── parser_setting_repository.py
│       │   ├── search_feedback_repository.py / search_history_repository.py
│       │   ├── domain_service_repository.py / knowledge_info_repository.py
│       ├── dtos/                                  # Pydantic v1 request/response 模型
│       │   ├── document.py / search.py            # 文档 / 检索 DTO
│       │   ├── parse_result.py                    # 解析结果和 overlay DTO
│       │   ├── reasoning.py                       # 编排推理链 Step / Trace DTO
│       │   ├── reference.py                       # 引用富化 DTO
│       │   ├── data_source.py                     # 数据源 DTO
│       │   ├── ontology_*.py                      # 本体 schema / synonym 等 DTO
│       ├── services/                              # 业务规则、状态机、RAG 和本体编排
│       │   ├── knowledge_base_service.py          # 知识库 facade
│       │   ├── document_service.py                # 文档上传、状态流转、删除
│       │   ├── space_service.py / folder_service.py
│       │   ├── search_service.py                  # 普通 RAG 与本体增强搜索（含推理链埋点）
│       │   ├── search_history_service.py / search_feedback_service.py
│       │   ├── parse_result_service.py            # 解析结果查询与本体 overlay
│       │   ├── ontology_service.py                # 本体抽取结果入图、查询和清理
│       │   ├── ontology_compiler.py               # TBox → 编译 schema
│       │   ├── ontology_query_service.py          # 多跳邻域查询
│       │   ├── ontology_synonym_service.py
│       │   ├── data_source_service.py             # 数据源 CRUD、测试连接、立即同步、入站推送
│       │   ├── domain_service.py / knowledge_info_service.py
│       │   ├── parser_setting_service.py
│       │   ├── reasoning_trace.py                 # ReasoningCollector 编排推理链采集器
│       │   ├── template_schema_provider.py        # 编译 schema 模板提供器
│       │   ├── reconciliation_service.py          # 异步对账与失败重试
│       │   └── ingestion/                         # 出站数据源接入适配器（api / storage）
│       └── capability.py                          # knowledge-base capability 注册入口
├── frontends/                                     # 前端 monorepo，pnpm workspace，4 子应用 + 共享库
│   ├── MANIFEST.md                                # 子应用清单与接入说明
│   ├── pnpm-workspace.yaml                        # pnpm workspace 配置
│   ├── package.json                               # 前端工作区脚本和依赖
│   ├── _template/                                 # 新子应用模板
│   ├── shell/                                     # 壳应用：统一登录、导航、路由守卫、子应用加载
│   ├── core-business/                             # 核心业务子应用
│   ├── platform-management/                       # 平台管理子应用
│   ├── ecosystem-management/                      # 生态管理子应用
│   ├── dev-gateway/                               # 本地开发 Node.js 网关（替代生产 Nginx）
│   └── shared/                                    # 跨子应用共享库
│       ├── platform-theme/                        # 统一主题、Ant Design theme、CSS tokens
│       └── shell-sdk/                             # 登录态引导、认证存储、shell 上下文和共享类型
├── deploy/                                        # Docker、Nginx、数据库、本体配置和部署说明
│   ├── config/                                    # 部署配置
│   │   ├── capability_runtime.yaml                # 能力 local/remote/mock 运行时清单
│   │   └── ontology/                              # TBox YAML 配置
│   ├── docker/                                    # Dockerfile 与构建辅助脚本
│   │   ├── sidecar.Dockerfile                     # Sidecar 镜像
│   │   ├── capability.Dockerfile                  # capability service 通用镜像模板
│   │   ├── gateway.Dockerfile                     # API Gateway 镜像
│   │   ├── llm-gateway.Dockerfile                 # LLM 网关镜像
│   │   ├── atomic-rag.Dockerfile                  # atomic-rag 镜像，含 raganything 和模型预下载
│   │   ├── atomic-rag-requirements.txt            # atomic-rag 依赖
│   │   ├── lightrag-source.Dockerfile             # LightRAG 源码自建镜像
│   │   ├── frontend-gateway.Dockerfile            # frontend-gateway 镜像，生产唯一对外 80 端口
│   │   ├── download_models.py                     # 构建期预下载 whisper、mineru、paddlex 等模型
│   │   └── frontend-entrypoint.sh                 # 前端容器入口脚本
│   ├── nginx/                                     # Nginx 子应用和网关配置
│   │   ├── app-locations.conf                     # 聚合前端静态资源并反代 /api（两种接入模式共用）
│   │   ├── modes/                                 # 监听层：server-http.conf / server-https.conf 二选一
│   │   ├── 50x.html                               # 上游不可用时的静态错误页
│   │   └── shell.conf                             # shell 子应用 Nginx 配置
│   ├── postgres/                                  # PostgreSQL 初始化与迁移
│   │   ├── init.sql                               # 初始 schema 创建
│   │   └── migrations/                            # 编号迁移脚本（001_schemas, 002_platform, 004_knowledge_base, 005_business_domain, 006_seed_data, 007_comments）
│   ├── redis/                                     # Redis 配置
│   │   └── redis.conf                             # Redis 配置文件
│   ├── docker-compose.yml                         # 通用/生产 Compose 基线
│   ├── docker-compose.override.yml                # 本地 Docker 联调覆盖
│   ├── docker-compose.debug.yml                   # 宿主机后端/RAG 单服务调试覆盖
│   ├── docker-compose.mac.yml                     # macOS CPU 开发覆盖
│   ├── docker-compose.gpu.yml                     # GPU/服务器部署覆盖
│   ├── start_capability.py                        # capability service 通用启动入口（含 MonitorCollector 启停）
│   ├── .env.example                               # 平台部署环境变量示例
│   ├── .env.rag.example                           # RAG/LightRAG 环境变量示例
│   ├── README.md                                  # 部署指南
│   └── DEPLOYMENT_ARCHITECTURE.md                 # 部署架构详细文档
├── docs/                                          # 执行计划、历史方案和专题设计文档（60+ 篇）
│   ├── ontology-knowledge-engine-execution-plan.md # 本体知识引擎执行计划、阶段任务和历史决策
│   ├── data-access-backend-execution-plan.md       # 数据源接入后端执行计划
│   ├── llm-gateway-token-metering-execution-plan.md # LLM 网关 Token 计量
│   ├── reasoning-chain-design.md                   # 编排推理链设计
│   ├── audit-logging-design.md                     # 审计日志设计
│   ├── knowledge-base-flow/                        # 知识库流程相关文档
│   ├── parse-compile-split/                        # 解析编译拆分相关文档
│   ├── old/                                        # 历史归档文档
│   └── superpowers/                                # Superpowers 技能相关
├── tests/                                         # 测试目录：unit、integration、e2e
├── Reference/                                     # 外部源码参考和本地集成依赖
│   ├── LightRAG/                                  # LightRAG 源码集成
│   └── Rag-anything/                              # RagAnything 源码参考
└── data/                                          # 本地开发数据卷目录
    ├── rag-inputs/                                # RAG 输入文件
    ├── rag-models/                                # 本地模型缓存
    └── rag-storage/                               # RAG 存储数据
```

---

## 九、配置与环境变量

核心配置来源：
- **本地调试**：根级 `.env.local`（后端 + Atomic RAG）和 `.env.rag.local`（LightRAG），通过 VSCode `envFile` 加载。
- **Docker 部署**：`deploy/.env`、`deploy/.env.rag` 和 Compose 环境变量。
- **代码层**：`jonex_core/common/config.py` 统一读取环境变量。

| 配置项 | 说明 |
|---|---|
| `ENV` | 运行环境：`dev`、`test`、`uat`、`prod`。 |
| `DB_HOST`、`DB_PORT`、`DB_USERNAME`、`DB_PASSWORD`、`DB_NAME` | PostgreSQL 连接配置。 |
| `REDIS_URL`、`REDIS_HOST`、`REDIS_PORT` | Redis 连接配置。 |
| `JWT_SECRET`、`JWT_ALGORITHM`、`JWT_EXPIRE_DAYS` | 用户 JWT 配置。 |
| `JWT_INTERNAL_SECRET` | 内部服务 JWT 密钥。 |
| `SIDECAR_URL` | Gateway 调用 Sidecar 的地址。 |
| `PLATFORM_URL` | Sidecar 调用 platform service 的地址。 |
| `KNOWLEDGE_BASE_URL` | Sidecar 调用 knowledge-base service 的地址。 |
| `BUSINESS_DOMAIN_URL` | Sidecar 调用 business-domain service 的地址。 |
| `ATOMIC_RAG_URL` | Sidecar 调用 atomic-rag service 的地址。 |
| `LIGHTRAG_API_KEY` | atomic-rag 调用 LightRAG 的 API Key。 |
| `CAPABILITY_RUNTIME_FILE` | 能力 local、remote、mock 运行时清单。 |
| `NEO4J_URI`、`NEO4J_USER`、`NEO4J_PASSWORD` | knowledge-base service 访问 Neo4j 的连接配置。 |
| `ONTOLOGY_EXTRACT_ENABLED` | 是否启用 Stage4 本体抽取。 |
| `ONTOLOGY_SCHEMA_DIR` | TBox YAML 配置目录。 |
| `ONTOLOGY_ROUTE_SCORE_MIN` | 增强搜索命中本体路径的最低分。 |
| `REASONING_TRACE_ENABLED` | 编排推理链进程级总闸（默认开启）；前端再用 `with_reasoning` 按请求控制。 |
| `DATA_SOURCE_SECRET_KEY` | 数据源外部凭据对称加密密钥（Fernet，base64 urlsafe 32B）；未配置时从 `JWT_SECRET` 派生，仅限开发。 |
| `PUBLIC_API_BASE` | 生成 `api_push` 接收端点 URL（`ingest_url`）的对外基地址。 |
| `LLMGW_UPSTREAM_LLM_HOST` | LLM 网关上游 LLM 基地址。 |
| `LLMGW_UPSTREAM_LLM_API_KEY` | LLM 上游 API key，仅配在网关，其他服务不持有。 |
| `LLMGW_UPSTREAM_EMBED_HOST` | LLM 网关上游 Embedding 基地址。 |
| `LLMGW_UPSTREAM_EMBED_API_KEY` | Embedding 上游 API key。 |
| `LLMGW_INTERNAL_TOKENS` | 网关内部 token 白名单，逗号分隔。 |
| `LLMGW_METERING_ENABLED` | 是否启用 Token 计量（Redis + PG + 日志）。 |
| `LLMGW_PG_FLUSH_MAX_ROWS` | PG 批量写入阈值行数。 |
| `LLMGW_PG_FLUSH_MAX_SECONDS` | PG 定时刷新间隔秒数。 |
| `OBJECT_STORAGE_BACKEND` | 对象存储后端：`cos`（腾讯云 COS）或 `local`（本地文件系统，默认）。 |
| `COS_KEY_PREFIX` | COS 对象键前缀（目录），默认 `jonex`，所有文件统一存于此前缀下。 |
| `COS_REGION` | COS 地域（如 `ap-guangzhou`）。 |
| `COS_SECRET_ID` | COS 子账号 SecretId。 |
| `COS_SECRET_KEY` | COS 子账号 SecretKey。 |
| `COS_BUCKET` | COS 存储桶名称（如 `material-understand-1322124992`）。 |
| `COS_PRESIGN_EXPIRES` | 预签名 URL 过期秒数，默认 `900`。 |

---

## 十、新功能开发规范

新后端能力和新后端功能必须按照 [backend-development-standard.md](backend-development-standard.md) 创建；新前端子应用、新页面和新功能必须按照 [frontend-development-standard.md](frontend-development-standard.md) 创建。

### 10.1 后端分层规则

| 层 | 规则 |
|---|---|
| Gateway route | 只做协议入口和转发，不写业务规则。 |
| Capability route | 只解析请求、提取租户、调用 service。 |
| Service | 业务规则唯一归属，负责租户校验、资源归属、事务编排、异常转换。 |
| Repository | 继承 `BaseRepository`，租户实体查询必须包含合法租户过滤。 |
| Model | 业务实体默认继承统一 mixin。 |
| DTO | 对外请求和响应模型，不泄漏 ORM 内部对象。 |

### 10.2 前端接入规则

新增前端子应用时应：

- 放入 `frontends/` workspace。
- 接入 `frontends/shared/platform-theme`。
- 通过 `frontends/shared/shell-sdk` 复用登录态和认证跳转。
- 在平台后端应用注册表声明应用清单；shell 从 `GET /api/v1/platform/frontend/apps` 读取，静态 manifest 仅作本地 fallback。
- 在 `frontend-gateway` Nginx 配置中声明静态路由和 SPA fallback。
- 使用 `/api/v1/**` 调用后端，不直接访问后端容器端口。

### 10.3 数据规则

- 新业务实体默认带 `tenant_id`。
- 平台共享元数据必须明确列入共享清单，否则按租户数据处理。
- 禁止新增 `default`、`default_tenant`、`system` 作为业务租户。
- 本地开发和演示数据使用 `tenant_jonex_demo`。
- 新接口不得从 body 接收业务租户。
- 自定义 SQL 或 repository 查询必须显式包含租户条件和软删除条件。

### 10.4 本体开发规则

- TBox 修改优先进入 `deploy/config/ontology/default.yaml`。
- atomic-rag 只负责本体抽取产物，不直接写 Neo4j。
- Neo4j 写入、查询、删除和降级策略归属 knowledge-base service。
- 增强搜索必须保留普通 RAG fallback。
- parse-result overlay 只增强展示和检索，不应破坏原始解析结果。

---

## 十一、关键文件速查

| 模块 | 文件 | 用途 |
|------|------|------|
| 能力基类 | `jonex_core/capability/base.py` | 所有能力的抽象基类，含 `register_routes()` 自定义路由钩子 |
| 能力注册中心 | `jonex_core/capability/registry.py` | 全局能力注册与路由 |
| 能力定位器 | `jonex_core/capability/locator.py` | 运行时能力模式与端点解析（清单驱动） |
| 原子能力基类 | `jonex_core/capability/atomic/base.py` | 原子能力（LLM / 向量 / 音频 / RAG）基类 |
| 领域能力基类 | `jonex_core/capability/domain/base.py` | 领域能力（编排原子能力）基类 |
| RAG 客户端工厂 | `jonex_core/capability/atomic/rag/client.py` | RAGClient 抽象 + REMOTE / LOCAL / MOCK 工厂 |
| 本体注册中心 | `jonex_core/capability/atomic/ontology/registry.py` | TBox schema 加载 / 缓存 / 校验（YAML → OntologySchema） |
| 本体数据模型 | `jonex_core/capability/atomic/ontology/models.py` | 实体 / 关系类型定义、属性定义、消歧配置 |
| 本体抽取器 | `jonex_core/capability/atomic/rag/ontology_extractor.py` | Stage 4：LLM 本体抽取（归类 / 消歧 / 补属性） |
| Sidecar 应用 | `jonex_core/sidecar/main.py` | 统一 API 入口（认证 / 计量），含流式 invoke 路由 |
| Sidecar 反向代理 | `jonex_core/sidecar/proxy.py` | 能力服务 HTTP 反向代理，含流式代理 |
| 服务发现 | `jonex_core/discovery/registry.py` | 能力服务端点动态发现 |
| 心跳管理 | `jonex_core/discovery/heartbeat.py` | 心跳续约管理 |
| 内部服务认证 | `jonex_core/security/internal_auth.py` | 服务间 JWT Token 认证 |
| 用户认证 | `jonex_core/security/user_auth.py` | 密码哈希（bcrypt）+ 用户 JWT 签发 / 验签 |
| API 网关 | `api_gateway/main.py` | 对外公共 API 入口 + 中间件 |
| LLM 网关应用 | `jonex_core/llm_gateway/app.py` | FastAPI 应用工厂，注册 Token Swap 中间件 |
| LLM 网关路由 | `jonex_core/llm_gateway/router.py` | `/v1/chat/completions`、`/v1/embeddings`、`/metering/usage` |
| LLM 网关上游路由 | `jonex_core/llm_gateway/upstream.py` | 上游 host/key 解析、流式/非流式转发 |
| LLM 网关计量记录器 | `jonex_core/llm_gateway/recorder.py` | 三路落地：Redis 实时 + PG 批量 + 结构化日志 |
| LLM 网关 usage 抽取 | `jonex_core/llm_gateway/metering.py` | 从 chat/embedding/流式响应提取 token 用量 |
| LLM 网关上下文 | `jonex_core/llm_gateway/context.py` | 从 X-Jonex-* 请求头解析计量上下文（契约见 §4.4）；`X-Jonex-Username` 仅解析保留，不参与监控 `source` 生成 |
| LLM 网关认证 | `jonex_core/llm_gateway/auth.py` | Token Swap 中间件：校验内部 token → 注入上游 key |
| 能力服务启动脚本 | `deploy/start_capability.py` | 动态加载能力类 + 监控采集器启停 + 服务发现注册 + 心跳 |
| 本体图仓储 | `capabilities/knowledge_base/repository/ontology_graph_repository.py` | Neo4j Cypher MERGE + 全文检索 + 邻域查询 |
| Neo4j 客户端 | `jonex_core/common/neo4j_client.py` | Neo4j 异步驱动单例 + schema 初始化 |
| 本体问答 LLM | `jonex_core/common/ontology_llm.py` | `answer_from_facts()` 基于图谱事实回答 |
| 实体 mixin | `jonex_core/common/entity.py` | `TenantMixin` / `TimestampMixin` / `SoftDeleteMixin` / `AuditMixin` |
| 统一仓储基类 | `jonex_core/common/repository.py` | `BaseRepository`（租户隔离 + 软删除 + 分页） |
| 租户工具 | `jonex_core/common/tenant.py` | `extract_tenant_id` / `require_tenant` / `TenantContext` / `tenant_scope` |
| 服务可用性谓词 | `jonex_core/common/service_availability.py` | `SERVICE_SEARCHABLE_WHERE`（`status='active' AND COALESCE(enabled,1)<>0`）与 ORM 版 `searchable_service_conditions`；知识检索闸门与开放 API Key 保存校验唯一引用点 |
| 配置管理 | `jonex_core/common/config.py` | 配置项管理 |
| 数据库 | `jonex_core/common/database.py` | SQLAlchemy 异步 DB + 租户上下文 |
| 缓存 | `jonex_core/common/cache.py` | Redis 缓存工具 + 租户隔离 |
| 日志 | `jonex_core/common/logger.py` | 结构化日志 + 请求 ID |
| 异常体系 | `jonex_core/common/exceptions.py` | 5 类业务异常（错误码 1xxx-5xxx） |
| 全局异常处理器 | `jonex_core/common/exception_handler.py` | FastAPI 异常 → 统一 JSON 响应 |
| 标准响应 | `jonex_core/common/response.py` | `StandardResponse` / `success_response` / `error_response` |
| 数据源加解密 | `jonex_core/common/crypto.py` | Fernet 凭据对称加解密 + ingest key 生成/签名/解析（`generate_ingest_key` / `verify_ingest_key` / `decode_ingest_key`） |
| 数据源服务 | `capabilities/knowledge_base/services/data_source_service.py` | 数据源 CRUD / 测试连接 / 立即同步 / 入站推送（`ingest_push`） |
| 数据源接入适配器 | `capabilities/knowledge_base/services/ingestion/` | `api`（REST+JSON）/ `storage`（外部 MinIO·S3）出站拉取适配器 |
| 对象存储工厂 | `jonex_core/common/object_storage/__init__.py` | `get_object_storage()` 单例工厂，按 `OBJECT_STORAGE_BACKEND` 返回 COS / 本地后端 |
| COS 对象存储 | `jonex_core/common/object_storage/cos_storage.py` | `CosObjectStorage`：腾讯云 COS 适配器（`put_bytes` / `get_to_path` / `presigned_url` / `presigned_put_url` / `head_object` / `delete`） |
| 本地对象存储 | `jonex_core/common/object_storage/local_storage.py` | `LocalObjectStorage`：本地文件系统适配器（开发回退） |
| 文件来源工具 | `jonex_core/common/file_source_util.py` | `build_file_source(task, idx, loc)` 构造带位置锚点的 file_source 字符串；`parse_file_source(raw)` 解析为结构化引用；`classify_media(mime, name)` 分类媒体类型；`to_location(r)` 从引用数据生成 `SourceLocation` |
| 引用 DTO | `capabilities/knowledge_base/dtos/reference.py` | `SourceLocation`、`SourceReference`、`ParsedRef`、`ReferenceResolveRequest` |
| 推理链 DTO | `capabilities/knowledge_base/dtos/reasoning.py` | `ReasoningStep` / `ReasoningTrace` + STAGE_/STATUS_ 常量 |
| 推理链采集器 | `capabilities/knowledge_base/services/reasoning_trace.py` | `ReasoningCollector` — 编排推理链采集器（enabled=False 时全 no-op） |
| 引用富化服务 | `capabilities/knowledge_base/services/search_service.py` | `_build_references()` / `_build_references_by_doc_ids()` / `resolve_references()` — 从 file_source 解析引用 → DB 富化 → COS 预签名 URL |

## 十二、架构结论

Jonex 平台的正系统架构应理解为：

```text
frontend-gateway + shell/子应用
  -> API Gateway
    -> Sidecar
      -> platform / business_domain / knowledge_base / atomic-rag
        -> PostgreSQL / Redis / Neo4j / LightRAG / Milvus / MinIO / COS
```

后续新功能直接按照最终规范开发：

- 前端进入 `frontends/` workspace 并接入 shell。
- 后端进入对应 capability service。
- 业务规则进入 service。
- 数据访问进入 repository。
- Pydantic v1 request/response 模型进入 `dtos`。
- 租户隔离使用 `extract_tenant_id`、`require_tenant`、`TenantContext`、`BaseRepository`。
- 跨服务调用通过 Sidecar，服务内部调用通过明确的 service/repository 边界。
