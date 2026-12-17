# ELK runner（reasoner 子进程契约）

ELK 0.6.0（OWL 2 EL）适配器。源码源自 `ontology-reasoner-lab/runners/elk-runner`，
按 Jonex reasoner 契约改造：

- **输出全 IRI**（缓存跨命名空间不碰撞；lab 版输出短名）；
- 新增 `--entailment-queries=path`（`[[sub, sup], ...]`，用 `OWLReasoner.isEntailed`
  作答，供激活差分门禁）；
- 等价类成员不作为对方的父类（避免等价组产生假环）；
- 补齐 `class_count` / `axiom_count` / `subclass_pairs_truncated=false`；
- 不做解释（ELK 不支持 justification）。

## 构建

```bash
# 125 上已有 ELK 0.6.0 OWLAPI 发行版：
ELK_LIB_DIR=/opt/jonex-reasoner-lab/runners/elk-runner/lib \
  ./build.sh
```

`lib/` 需要 owlapi 5.5.1 的**完整**依赖（本仓库不提交 jar）。最省事的方式是用
Maven 解析（125 的 `.m2` 已有缓存）：

```bash
cat > /tmp/elkdeps/pom.xml <<'POM'
<project ...><dependencies>
  <dependency><groupId>net.sourceforge.owlapi</groupId><artifactId>owlapi-distribution</artifactId><version>5.5.1</version></dependency>
  <dependency><groupId>org.semanticweb.elk</groupId><artifactId>elk-owlapi</artifactId><version>0.6.0</version></dependency>
  <dependency><groupId>org.liveontologies</groupId><artifactId>puli</artifactId><version>0.1.0</version></dependency>
  <dependency><groupId>org.liveontologies</groupId><artifactId>owlapi-proof</artifactId><version>0.1.0</version></dependency>
  <dependency><groupId>com.google.code.gson</groupId><artifactId>gson</artifactId><version>2.11.0</version></dependency>
</dependencies></project>
POM
mvn -q dependency:copy-dependencies -DoutputDirectory=lib
```

关键传递依赖：`caffeine`、`commons-rdf-api`、`javax.inject`、`rdf4j-* 5.0.2`、
`hppcrt`。缺任何一个都会在 `OWLManager` 初始化时抛 `NoClassDefFoundError`。

镜像构建时 `java -cp ".../elk-runner.jar:.../lib/*"` 会加载 `lib/` 下全部 jar。

## 运行

```bash
java -cp "target/elk-runner.jar:$CP" local.jonex.lab.ElkRunner \
  --out=/tmp/out.json [--stats-only] [--entailment-queries=/tmp/q.json] input.ttl
```

## 输出字段

与 `hermit-runner` 同形（`reasoner/engines/hermit.py::_to_result` 可直接复用）：
`consistent`、`unsatisfiable_classes`、`inferred_subclass_pairs`（direct edges，全 IRI）、
`inferred_class_assertions`、`entailment_results`、`precompute_errors`、`counts`、`timings_ms`。

## 限制

- 只支持 OWL 2 EL；范围外公理被忽略（stderr warning），因此 `complete` 由 Python 侧按
  `precompute_errors` 判定。
- 不支持 `equivalentClass` 之外的定义类推理细节；需要 DL 语义的 TBox 用 HermiT/Openllet。
