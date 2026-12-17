"""jonex-reasoner：TBox 权威编译服务（内部，端口 8020）。

同镜像两个进程：

- `reasoner-api`：FastAPI，校验/编译请求、作业状态、报告查询；不跑引擎；
- `reasoner-worker`：认领作业，按 profile 调子系统引擎。

所有权边界见 `docs/adr/0001-tbox-reasoner-boundary.md`：本服务只产制品和报告，
不拥有知识库的 TBox 版本与 active 指针。
"""

__version__ = "0.1.0"
