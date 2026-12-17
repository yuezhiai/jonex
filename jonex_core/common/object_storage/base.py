#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""对象存储抽象协议（ObjectStorage）。

D3/D5：凭证集中在业务侧配置，atomic 不直连 COS。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class ObjectMeta:
    """对象身份：判定「是不是同一个对象」所需要的全部信息。"""

    backend: str
    key: str
    size: int
    version: str | None = None  # ETag / 对象版本号；local 后端为 None


@dataclass(frozen=True)
class PutIfAbsentResult:
    """条件写结果：`created=True` 表示本次写入生效；`False` 表示键已存在、内容未被改动。"""

    created: bool
    meta: ObjectMeta


@runtime_checkable
class ObjectStorage(Protocol):
    """对象存储接口（异步优先）。"""

    async def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        """上传字节到指定对象键，返回 key。"""
        ...

    async def get_bytes(self, key: str) -> bytes:
        """获取对象字节内容。"""
        ...

    async def get_to_path(self, key: str, dst_path: str) -> str:
        """将对象下载到本地临时文件，返回 dst_path。"""
        ...

    async def put_from_path(self, src_path: str, key: str, *, content_type: str | None = None) -> str:
        """从本地文件上传到指定对象键（按块流式读，不整体进内存），返回 key。"""
        ...

    async def copy_object(self, src_key: str, dst_key: str) -> str:
        """服务端复制对象（对象存储不经过本进程搬运字节），返回 dst_key。"""
        ...

    async def head_object_size(self, key: str) -> int | None:
        """返回对象字节数（读存储元数据，不下载内容）；对象不存在返回 None。"""
        ...

    async def presigned_url(self, key: str, tenant_id: str, *, expires: int = 900) -> str:
        """生成预签名 GET URL（调用前需校验租户归属）。"""
        ...

    async def presigned_put_url(
        self, key: str, *, tenant_id: str, expires: int = 300, content_length: int | None = None
    ) -> str:
        """生成预签名 PUT URL（local 后端返回空字符串降级）。"""
        ...

    async def delete(self, key: str) -> bool:
        """删除指定对象。"""
        ...

    async def head(self, key: str) -> ObjectMeta | None:
        """读取对象元数据；对象不存在返回 None。"""
        ...

    async def put_if_absent(
        self, key: str, data: bytes, *, content_type: str | None = None
    ) -> PutIfAbsentResult:
        """条件创建：键不存在才写入。

        已存在时不覆盖、不改内容，返回 `created=False` 与现有对象元数据；
        调用方必须再回读一次内容做 SHA-256 校验，不能只信 `created`。
        """
        ...


__all__ = ["ObjectMeta", "ObjectStorage", "PutIfAbsentResult"]
