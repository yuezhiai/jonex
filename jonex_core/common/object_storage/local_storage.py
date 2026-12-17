#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本地文件对象存储实现（开发回退，等价当前 /app/inputs 行为）。

D3/D9：local 后端下 presigned_url 返回空（前端需从 download 端点获取文件）。
"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from jonex_core.common import get_logger

from .base import ObjectMeta, PutIfAbsentResult

logger = get_logger("object_storage.local")


class LocalObjectStorage:
    """本地文件系统存储适配器（开发回退）。"""

    def __init__(self) -> None:
        self._base_dir = Path(os.getenv("KB_INPUT_DIR", "/app/inputs"))
        self._base_dir.mkdir(parents=True, exist_ok=True)

    def _resolve(self, key: str) -> Path:
        # 兼容两种 storage_key 形态：
        #   1) 相对 key（如 "tenant/xxx.md"、"jonex/kb/..."）→ 拼到 base_dir 下
        #   2) 绝对路径（历史 file_path，如 "/app/inputs/tenant/xxx.md"）→ 直接使用
        # 都必须落在 base_dir 内，防止路径穿越。
        base = self._base_dir.resolve()
        raw = Path(key)
        if raw.is_absolute():
            full = raw.resolve()
        else:
            full = (self._base_dir / raw.as_posix().lstrip("/")).resolve()
        if full != base and not str(full).startswith(str(base) + os.sep):
            raise ValueError(f"路径穿越拒绝: {key}")
        return full

    async def put_bytes(self, key: str, data: bytes, *, content_type: str | None = None) -> str:
        dst = self._resolve(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        logger.debug("local_storage: put %s (%d bytes)", key, len(data))
        return key

    async def put_from_path(self, src_path: str, key: str, *, content_type: str | None = None) -> str:
        """把本地文件复制到对象键位（分块复制，不整体读入内存）。"""
        dst = self._resolve(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, src_path, str(dst))
        logger.debug("local_storage: put_from_path %s -> %s", src_path, key)
        return key

    async def copy_object(self, src_key: str, dst_key: str) -> str:
        """本地后端「服务端复制」即文件系统复制。"""
        src = self._resolve(src_key)
        dst = self._resolve(dst_key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(shutil.copyfile, str(src), str(dst))
        return dst_key

    async def get_bytes(self, key: str) -> bytes:
        path = self._resolve(key)
        return path.read_bytes()

    def fs_path(self, key: str) -> str:
        """返回 key 对应的本地绝对文件路径。

        供需要直接读取文件的下游使用（如 atomic-rag 解析直接读共享卷文件）。
        """
        return str(self._resolve(key))

    async def get_to_path(self, key: str, dst_path: str) -> str:
        src = self._resolve(key)
        shutil.copy2(str(src), dst_path)
        return dst_path

    async def presigned_url(self, key: str, tenant_id: str, *, expires: int = 900) -> str:
        """本地模式下无可公开访问 URL，返回空字符串（前端降级）。"""
        logger.debug("local_storage: presigned_url not supported (local backend)")
        return ""

    async def presigned_put_url(
        self, key: str, *, tenant_id: str, expires: int = 300, content_length: int | None = None
    ) -> str:
        """本地后端不支持预签名直传，返回空字符串（前端降级走 multipart 上传）。"""
        logger.debug("local_storage: presigned_put_url not supported (local backend)")
        return ""

    async def head_object_size(self, key: str) -> int | None:
        """返回对象字节数；不存在返回 None（与 COS/S3 口径一致）。"""
        path = self._resolve(key)
        try:
            return path.stat().st_size
        except OSError:
            return None

    async def delete(self, key: str) -> bool:
        path = self._resolve(key)
        if path.exists():
            path.unlink()
            return True
        return False

    async def head(self, key: str) -> ObjectMeta | None:
        """读取本地文件元数据；不存在返回 None。"""
        path = self._resolve(key)
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return ObjectMeta(backend="local", key=key, size=stat.st_size, version=None)

    async def put_if_absent(
        self, key: str, data: bytes, *, content_type: str | None = None
    ) -> PutIfAbsentResult:
        """以 O_CREAT|O_EXCL 原子创建；已存在则原样复用，不覆盖。

        local 后端没有对象版本号，`version` 恒为 None —— 调用方必须回读内容做
SHA-256 校验，不能把「键存在」当成「内容相同」。
        """
        dst = self._resolve(key)
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            meta = await self.head(key)
            if meta is None:
                # 竞态：判定存在后立刻被删除；按未创建处理，交由调用方重试。
                raise FileNotFoundError(f"条件写竞态，对象已被删除: {key}")
            logger.debug("local_storage: put_if_absent 跳过已存在对象 %s", key)
            return PutIfAbsentResult(created=False, meta=meta)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except BaseException:
            # 写失败不要留下半截对象：键已存在会让下一次 put_if_absent 误判。
            dst.unlink(missing_ok=True)
            raise
        logger.debug("local_storage: put_if_absent 创建 %s (%d bytes)", key, len(data))
        return PutIfAbsentResult(
            created=True,
            meta=ObjectMeta(backend="local", key=key, size=len(data), version=None),
        )


__all__ = ["LocalObjectStorage"]
