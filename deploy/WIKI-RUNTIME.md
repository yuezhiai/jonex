# Wiki Agent 服务器部署

## 日常更新

以下命令适用于已完成平台基础配置、并已合入本部署改动的 Linux 服务器：

```bash
git pull --ff-only origin dev
make build && make up
make wiki-check
```

`make up` 会自动查找并准备 Wiki 运行配置。首次生成后，递归重新读取 Makefile，确保同一次启动就加载新配置。`make wiki-check` 检查运行中的 Agent 沙箱、来源只读和 Wiki 解析分流；它不是完整业务验收。

`make up-server`、`make up-gpu` 和 `make up-jonex-wiki` 使用同一初始化入口。`make build` 仅构建镜像，不修改主机或数据库。

Wiki 常规查询使用固定发布版本的 Claims、原文、整表与原图组装证据，模型第一次作答后按具体材料缺口补充一次。查询引用通过 Wiki 的固定版本原件路由回到 PDF 页或视频时段。本次阅读和查询升级涉及 Wiki、知识库服务和核心业务前端，已有发布包可直接读取。

## 批量入库与回归

- `jonex_anything` 返回 MinerU HTTP 502、503、504 时，知识库服务可为 Wiki 读取原件。PDF 默认用 `pdftotext -layout` 保留行列。英文并排正文占多数页时，再用 `pdftotext -raw` 提取内容流。两次页数一致时，只替换识别为分栏且有文本的页面。内容流顺序仍可能与视觉顺序不同，验收时要抽查跨栏段落和表格。DOCX 使用原生段落、表格与图片，图片保留像素，视频使用 FFmpeg 和已配置的 ASR。只有扫描图且没有文本层的 PDF 仍报解析失败。工作簿的预览失败或等待超过 180 秒时，直接交付 OOXML，逻辑表由 Wiki 从原件读取。部署时一起构建知识库服务和 Wiki。
- 备用交付沿用租户、知识库、文档、代次和原件哈希。排查时检查 `extra_metadata.wiki_native_input` 对应回执中的 `quality.gaps`，尤其要检查缺少文字的页面。批量回执读取超时后仅用相同材料重试一次，避免因响应丢失把已接收材料整批报错。
- 编译重试要同时检查引擎发布版本、来源登记和平台各文档的终态。聚类合并可减少页面数。新版本保留旧版全部原件且可核对全部新来源、记录定位和段落覆盖时，允许合并后页数降低。任务中心的候选筛选改动须通过其服务版本发布才会生效。
- 中文问题涉及英文资料时，先在当前授权范围内的文件或工作表目录中按需选材。目录超过 32 项或模型未给出可用选择时沿用原文索引检索。大表按问题取相关记录并附行列统计，目录与检索词不作为回答证据。
- 知识库查询客户端向 Wiki 的 `query_status` 请求传入 `wait_ms`。Wiki 在本进程等待终态，普通请求最多 4 秒，有进度会话时最多 1 秒。旧客户端不传该参数时立即返回。部署时先更新 Wiki 及其适配器，再更新知识库服务，核对 Sidecar 的调用量和客户端完整耗时。
- 固定发布版本中的重复转写按实际拼接位置核对。无图注图片按同一来源的原文标记排版。纯图资料直接展示原图和来源，跳过文本写作调用。旧文章需重新编译才会带上这些改动。
- 单库问答响应中的 `total_tokens` 包含选材、回答、补读或异常恢复的消耗。首次文本响应格式损坏或视觉推理截断时，只有已知上轮用量且估算仍有足够额度，才用相同材料请求一次简短回答。用量目标为每题低于 10,000 tokens，验收以网关回执为准。引擎查询记录的 `retrieval_policy.detail.retrieval_ms` 计量选材与补读，`latency_ms` 还包含模型作答。客户端总耗时另含平台排队、传输及历史保存。按这三个口径分别检查耗时。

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
