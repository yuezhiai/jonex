# Konclude 发行版（构建时放入，不入库）

本目录用于存放 Konclude 官方预编译发行版（约 49 MB），`reasoner.Dockerfile`
会整体 `COPY` 到镜像 `/opt/konclude/`。仓库只保留本 README 与 `.gitkeep`。

## 准备（125 上已有现成发行版）

```bash
cp -r /opt/jonex-reasoner-lab/tools/konclude/Konclude-v0.7.0-1137-Linux-x64-GCC-Static-Qt5.12.10/* \
      reasoner/runners/konclude/
# libpcre.so.3 在发行版目录之外（tools/konclude/lib）
cp -r /opt/jonex-reasoner-lab/tools/konclude/lib \
      reasoner/runners/konclude/lib
ls reasoner/runners/konclude/Binaries/Konclude   # 可执行文件
```

目录结构：

```
Binaries/Konclude
lib/libpcre.so.3
Configs/
```

## 镜像内配置

`reasoner.Dockerfile` 已设置：

```
REASONER_KONCLUDE_BIN=/opt/konclude/Binaries/Konclude
REASONER_KONCLUDE_LIB=/opt/konclude/lib
```

`KoncludeEngine` 的输入需要 OFN：默认用 HermiT runner 的 `--to-ofn`
（`REASONER_KONCLUDE_PREP_JAR` 缺省回退 `REASONER_HERMIT_JAR`）。

## 已知限制

- Konclude 不支持批量蕴含查询 CLI：`check_subsumptions` 用一次 classification
  的 taxonomy 闭包回答（差分门禁只调用一次、传入全部对，成本可接受）。
- 不做 ABox realization（engine 未实现 `realize`，路由会明确拒绝）；
  realization 走 HermiT/Openllet。
- 输出 taxonomy 的等价组按 M7b 口径归一化：展开组、去组内对与 top/bottom 平凡边。
