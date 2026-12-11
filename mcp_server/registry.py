#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP 注册层：唯一持有 FastMCP 实例与工具注册入口。

这里**不 import 任何业务模块**（tools / auth / config），避免形成
``tools -> registry -> tools`` 的循环；``app.py`` 只引用 ``mcp`` 做 ASGI 组合，
``tools.py`` 通过 ``register_tool`` 把 handler 注册进来。
"""

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("jonex-knowledge-base", stateless_http=True, host="0.0.0.0")


def register_tool(
    fn,
    *,
    name: str,
    description: str,
    title: str | None = None,
    annotations=None,
) -> None:
    """注册公开工具（名字、描述、标题与注解都由调用方显式给出）。

    同名重复注册由 SDK 静默忽略（``add_tool`` 返回既有对象），因此双模块导入
    必须靠测试侧 ``sys.modules`` 别名统一，不能依赖后注册覆盖。
    """
    mcp.add_tool(
        fn,
        name=name,
        title=title,
        description=description,
        annotations=annotations,
    )
