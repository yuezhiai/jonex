"""制品存储：MinIO（S3 兼容）/ 内存。

契约很小：`put_bytes` / `get_bytes` / `exists` / `ping`。
缺失对象统一抛 `ArtifactNotFound`，让 API 层稳定映射 404，
而不是把 boto3 的 `NoSuchKey` 漏成 500。
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Dict, Optional, Protocol, Tuple

from .errors import ArtifactNotFound


class ArtifactStore(Protocol):
    async def put_bytes(
        self, key: str, data: bytes, content_type: Optional[str] = None
    ) -> None:
        ...

    async def get_bytes(self, key: str) -> bytes:
        ...

    async def exists(self, key: str) -> bool:
        ...

    async def ping(self) -> bool:
        ...

    async def list(self, prefix: str = "") -> list[Tuple[str, datetime]]:
        """列出对象 `(key, last_modified)`；GC 用，测试实现可省略。"""
        ...

    async def delete(self, key: str) -> None:
        """删除单个对象；不存在时静默成功。"""
        ...


class MemoryArtifactStore:
    """测试与本地冒烟用；进程重启即清空。"""

    def __init__(self):
        self._objects: Dict[str, bytes] = {}
        self._modified: Dict[str, float] = {}

    async def put_bytes(self, key, data, content_type=None) -> None:
        self._objects[key] = bytes(data)
        self._modified[key] = time.time()

    async def list(self, prefix: str = ""):
        return [
            (
                key,
                datetime.fromtimestamp(self._modified.get(key, 0), tz=timezone.utc),
            )
            for key in sorted(self._objects)
            if key.startswith(prefix)
        ]

    async def delete(self, key: str) -> None:
        self._objects.pop(key, None)
        self._modified.pop(key, None)

    async def get_bytes(self, key) -> bytes:
        try:
            return self._objects[key]
        except KeyError:
            raise ArtifactNotFound(
                message=f"制品不存在: {key}", details={"object_key": key}
            ) from None

    async def exists(self, key) -> bool:
        return key in self._objects

    async def ping(self) -> bool:
        return True

    # 测试辅助：列出所有键（不进生产契约）
    def keys(self) -> list[str]:
        return sorted(self._objects)


class S3ArtifactStore:
    """MinIO / S3 兼容后端。boto3 是同步的，统一丢到线程池。"""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: Optional[str] = None,
        access_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        region: str = "us-east-1",
        addressing_style: str = "path",
        prefix: str = "",
    ):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.prefix = prefix.rstrip("/")
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url or None,
            aws_access_key_id=access_key or None,
            aws_secret_access_key=secret_key or None,
            region_name=region,
            config=Config(s3={"addressing_style": addressing_style}),
        )

    def _full_key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def _ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self.bucket)
        except Exception:
            self._client.create_bucket(Bucket=self.bucket)

    async def put_bytes(self, key, data, content_type=None) -> None:
        def _put():
            self._ensure_bucket()
            self._client.put_object(
                Bucket=self.bucket,
                Key=self._full_key(key),
                Body=data,
                ContentType=content_type or "application/octet-stream",
            )

        await asyncio.to_thread(_put)

    async def get_bytes(self, key) -> bytes:
        def _get() -> bytes:
            try:
                response = self._client.get_object(
                    Bucket=self.bucket, Key=self._full_key(key)
                )
            except Exception as exc:  # botocore NoSuchKey / 404
                raise ArtifactNotFound(
                    message=f"制品不存在: {key}",
                    details={"object_key": key, "error": str(exc)},
                ) from exc
            return response["Body"].read()

        return await asyncio.to_thread(_get)

    async def exists(self, key) -> bool:
        def _exists() -> bool:
            try:
                self._client.head_object(
                    Bucket=self.bucket, Key=self._full_key(key)
                )
                return True
            except Exception:
                return False

        return await asyncio.to_thread(_exists)

    async def list(self, prefix: str = ""):
        def _list():
            token = None
            rows = []
            while True:
                kwargs = {"Bucket": self.bucket, "Prefix": self._full_key(prefix)}
                if token:
                    kwargs["ContinuationToken"] = token
                response = self._client.list_objects_v2(**kwargs)
                for item in response.get("Contents") or []:
                    key = item["Key"]
                    if self.prefix and key.startswith(self.prefix + "/"):
                        key = key[len(self.prefix) + 1 :]
                    rows.append((key, item["LastModified"]))
                if not response.get("IsTruncated"):
                    break
                token = response.get("NextContinuationToken")
            return rows

        return await asyncio.to_thread(_list)

    async def delete(self, key: str) -> None:
        def _delete():
            self._client.delete_object(
                Bucket=self.bucket, Key=self._full_key(key)
            )

        await asyncio.to_thread(_delete)

    async def ping(self) -> bool:
        def _ping() -> bool:
            try:
                self._client.head_bucket(Bucket=self.bucket)
                return True
            except Exception:
                return False

        return await asyncio.to_thread(_ping)


def build_store(
    *,
    backend: str = "memory",
    bucket: Optional[str] = None,
    endpoint_url: Optional[str] = None,
    access_key: Optional[str] = None,
    secret_key: Optional[str] = None,
    region: str = "us-east-1",
    addressing_style: str = "path",
    prefix: str = "",
) -> ArtifactStore:
    if backend == "memory":
        return MemoryArtifactStore()
    if backend == "s3":
        if not bucket:
            raise ValueError("S3 存储必须配置 bucket")
        return S3ArtifactStore(
            bucket=bucket,
            endpoint_url=endpoint_url,
            access_key=access_key,
            secret_key=secret_key,
            region=region,
            addressing_style=addressing_style,
            prefix=prefix,
        )
    raise ValueError(f"未知存储后端: {backend}")


__all__ = [
    "ArtifactStore",
    "MemoryArtifactStore",
    "S3ArtifactStore",
    "build_store",
]
