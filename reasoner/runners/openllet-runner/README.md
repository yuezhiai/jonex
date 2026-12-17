# openllet-runner（AGPL-3.0）

Openllet 推理机子进程封装，供 `reasoner-openllet` 服务调用。

> **许可：AGPL-3.0。** 本目录与 Openllet 2.6.5 组合成一个作品，整体按
> AGPL-3.0 提供。Openllet 源码未修改。完整许可文本见
> <https://www.gnu.org/licenses/agpl-3.0.txt>；源码与构建步骤见本文件与
> 同目录 `LICENSE`。

## 为什么是独立进程

Openllet 本体是 AGPL-3.0。主 `reasoner` / knowledge-base / Jonex 平台
**不链接、不 import** Openllet 类，只通过网络调用做独立部署的
`reasoner-openllet` 服务（设计 §6.12）。AGPL 义务跟着 Openllet 及其
组合/衍生作品走，因此真正以 AGPL 开源的是 **runner 这一侧**（本目录 +
`reasoner/openllet_service/`）；调用方仍可保持闭源。这是部署边界，不是
法律意见，私有化分发/一体机交付需随附本目录源码与构建脚本。

## 来源与改动

- Openllet：`com.github.galigator.openllet:openllet-owlapi:2.6.5`
  （Maven Central；上游 <https://github.com/galigator/openllet>，版本 2.6.5）。
- OWL API：`net.sourceforge.owlapi:owlapi-distribution:5.1.20`。
- 本 runner 主类 `ai.jonex.openllet.OpenlletRunner` 为本项目新写，
  **未修改 Openllet 源码**。

runner 输出与 HermiT runner 同形（全会话 IRI + direct-edge taxonomy），
使主 reasoner 的 `refresh` 能复用同一套归一化逻辑。

## 构建（交付 jar 的精确步骤）

前置：JDK 17+、Maven 3.9+、可访问 Maven Central。

```bash
# 1. 取源码（仓库 tyyzbase/aicode/Jonex-platform，cnb.cool）
git clone https://cnb.cool/tyyzbase/aicode/Jonex-platform.git
cd Jonex-platform/reasoner/runners/openllet-runner

# 2. 构建 shaded jar
mvn -q -DskipTests package

# 3. 产物
ls -lh target/openllet-runner.jar
java -jar target/openllet-runner.jar --help 2>&1 | head -3
```

`target/` 已进 `.gitignore`。Docker 镜像由
`deploy/docker/reasoner-openllet.Dockerfile` 的多阶段构建自动执行同一
`mvn -q -DskipTests package`，不依赖宿主机产物。

## CLI

```bash
java -jar target/openllet-runner.jar \
  --out=/tmp/out.json \
  --format=ttl \
  --whitelist-version=2026-10-30.1 \
  ontology.ttl
```

可选 `--queries=/tmp/queries.json` 批量回答 `sub ⊑ sup`，查询文件是 JSON
数组：`[["<sub>", "<sup>"], ...]`；可选 `--max-pairs=N` 限制 taxonomy 边
数量（默认 200000，超限时 `truncated=true`）。

## 输出 JSON

```json
{
  "engine": "openllet",
  "engine_version": "2.6.5",
  "builtin_whitelist_version": "2026-10-30.1",
  "consistent": true,
  "complete": true,
  "truncated": false,
  "unsat_classes": ["urn:ex:Bad"],
  "subclass_pairs": [["urn:ex:A", "urn:ex:B"]],
  "class_assertions": [],
  "counts": {"classes": 4, "axioms": 6, "taxonomy_edges": 1, "unsat": 1},
  "errors": [],
  "query_results": [true, false],
  "timings_ms": {"load_ms": 20, "precompute_ms": 30, "total_ms": 51},
  "elapsed_ms": 51
}
```

`complete` 同时要求一致、未截断、无推理错误、无查询错误。

## 接到服务

`reasoner/openllet_service/` 负责把 HTTP 请求落到本 jar：

```bash
REASONER_OPENLLET_API_KEY=<内网 key>
OPENLLET_RUNNER_JAR=/app/openllet-runner.jar
OPENLLET_JAVA_BIN=java
OPENLLET_HEAP=4g
OPENLLET_TIMEOUT_SECONDS=1800
```

主 reasoner 侧（**opt-in**：URL 留空则不注册 `openllet` 引擎，含白名单
builtin 的 TBox 会被守卫明确 reject，不会回退 HermiT）。启用时 URL 与 API
key 必须成对设置，且与容器的 `REASONER_OPENLLET_API_KEY` 一致：

```bash
# deploy/.env（启用）
REASONER_OPENLLET_URL=http://reasoner-openllet:8021
REASONER_OPENLLET_API_KEY=<同一个 key>
```

## 已知限制

- v1 只对 TBox 做一致性/分类；ABox realization 输出字段已预留
  （`class_assertions`），但大 ABox 不交给 Openllet 在线跑。
- SWRL builtin 白名单由主 reasoner 的能力守卫（`reasoner/guards.py`）判定；
  runner 只回显 `builtin_whitelist_version` 供审计，不重复实现白名单。
- 未做 justification / 最小公理集（设计 §6.13，本期不做）。
