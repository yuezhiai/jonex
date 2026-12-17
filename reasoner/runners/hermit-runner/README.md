# hermit-runner

HermiT 推理机子进程封装，供 `reasoner-worker` / `reasoner-api` 调用。

## 来源与改动

源码来自 `docs/roadmap/ontology/reasoner-lab/runners/hermit-runner`
（2026-10-28 实验台）。引入项目时做了三处**刻意**改动：

1. **输出全 IRI**：实验台为可读性把 IRI 缩成 short name；缓存与抽样差分跨
   命名空间，短名会碰撞（缓存方案 §4.4）。`shortName()` 现在直接返回 IRI。
2. **direct-edge**：`getSuperClasses(c, true)`。实验台用 `false`（全部祖先）
   是为了算 Jaccard；缓存只存 direct-edge，闭包由 Plan/`Index.supers` 计算。
3. **新增 `--entailment-queries=path`**：批量回答 `sub ⊑ sup`，供激活门禁的
   抽样差分使用。查询文件是 JSON 数组：`[["<sub>","<sup>"], ...]`。

另外：`class_count` 排除 `owl:Thing`/`owl:Nothing`（它们出现在公理里就会进
signature，会把类数量抬高）。

## 构建

```bash
export JAVA_HOME=/path/to/jdk-21     # JDK 17+
./build.sh                           # 需要 Maven 3.9+ 与 Maven Central
# 产物：target/hermit-runner.jar（约 21 MB，shaded）
```

`target/` 已进 `.gitignore`；Docker 构建上下文仍会带上（`.dockerignore` 不排除它）。

## CLI

```bash
java -jar target/hermit-runner.jar \
  --out=/tmp/out.json --no-pairs-truncate --stats-only ontology.ttl

java -jar target/hermit-runner.jar \
  --out=/tmp/ent.json --entailment-queries=/tmp/queries.json ontology.ttl
```

分类输出（节选）：

```json
{
  "engine": "hermit",
  "engine_version": "1.4.5.519",
  "class_count": 4,
  "axiom_count": 6,
  "consistent": true,
  "unsatisfiable_classes": ["urn:ex:Bad"],
  "precompute_errors": [],
  "subclass_pairs_truncated": false,
  "inferred_subclass_pairs": [["urn:ex:A", "urn:ex:B"]],
  "timings_ms": {"total_ms": 123}
}
```

蕴含输出：`{"consistent": true, "entailment_results": [true, false], "entailment_errors": []}`。

## 接到服务

`reasoner/engines/hermit.py` 负责调子进程并归一化结果。启用：

```bash
REASONER_DEFAULT_ENGINE=hermit
REASONER_HERMIT_JAR=/app/reasoner/runners/hermit-runner/target/hermit-runner.jar
REASONER_HERMIT_JAVA_BIN=java
REASONER_HERMIT_HEAP=12g
```

jar 不存在时注册表**不注册** hermit，`compile` 会明确返回「未知引擎」，不会静默
退回 fake。

## 已知限制

- 等价类组未显式合并：HermiT 的 direct 边可能包含等价类之间的双向边。
  Plan 的闭包对环安全，差分用 `isEntailed` 求证，因此当前是**正确但略冗余**；
  合并属后续优化。
- 未接 ELK / Konclude / Openllet：ELK 需要额外分发包；Konclude 需要 C++ 构建。
- `precompute_errors` 非空时 `complete=false`（门禁会阻断激活）。
