# Ontology Exchange Contract v3

本目录是 Ontology Builder 与Jonex平台之间的**唯一契约源**。

- `v3.schema.json`：字段名、类型、必填性、枚举与 `extensions` 规则的唯一规范；
- `fixtures/`：两端共用的 golden fixtures；
- 版本与变更记录：见本文件与 schema 中的 `version` 常量。

消费规则：

- 消费仓以固定版本 / commit 的契约包（子模块、CI 检出或包依赖）获取本目录内容，并校验文件哈希；
- 消费仓不得手工维护可编辑的第二份 schema / fixtures 副本；
- 任何字段变更先修改本目录，再升级契约版本。
