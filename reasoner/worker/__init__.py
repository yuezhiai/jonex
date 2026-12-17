"""reasoner worker 进程（不暴露 HTTP）。

一次只跑一个重任务：认领 → 引擎子进程 → 落制品 → 回写作业。
崩溃不影响 API；进程由 compose 单节点部署。
"""
