"""取原始文件（spec §5.2 / D6）。

输入是 **KB 侧生成的预签名 URL** —— 本项目不持对象存储凭据（那会破坏自包含：
`pyproject.toml` 里没有 COS SDK，也不该有平台的密钥）。

下载落**临时文件**而不是内存：解析可能要几分钟、文件可能几百 MB，而
`MinerU` 客户端吃的是路径。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import httpx
import structlog

from jonex_anything.kernel.errors import ExternalServiceError, FetchError

logger = structlog.get_logger(__name__)

TEMP_DIR: Path | None = None          # 测试注入用；None = 系统临时目录
_CHUNK = 1 << 20                      # 1 MiB


def _new_client() -> httpx.AsyncClient:
    """独立工厂：测试用 MockTransport 替换它（而不是打桩整个 httpx）。"""
    return httpx.AsyncClient(follow_redirects=True)


def _suffix_of(url: str) -> str:
    """从 URL 路径上取后缀（含点）。没有就返回空串。

    后缀要保留：`media_kind` 判据与 MinerU 的视频分派都看它。
    查询串必须先剥掉 —— 预签名 URL 的 `?X-Amz-…` 里带点很常见。
    """
    path = url.split("?", 1)[0]
    name = path.rsplit("/", 1)[-1]
    return Path(name).suffix


async def fetch_to_tempfile(url: str, *, max_bytes: int, timeout: float = 60.0) -> Path:
    """下载到临时文件并返回路径。**调用方负责删除**（`path.unlink(missing_ok=True)`）。

    失败与被取消都收敛在**同一个 `finally` 出口**清理：句柄关闭、文件删除。
    清理不能挂在逐条 `except` 上 —— `asyncio.CancelledError` 继承 `BaseException`，
    `except Exception` 接不住它，而被取消时调用方根本拿不到 `Path`，没法替我们删。
    """
    if not url.strip():
        raise FetchError("file_url 为空", detail={"url": url})

    handle = tempfile.NamedTemporaryFile(
        delete=False, suffix=_suffix_of(url), dir=TEMP_DIR
    )
    target = Path(handle.name)
    written = 0
    succeeded = False
    try:
        async with _new_client() as client:
            async with client.stream("GET", url, timeout=timeout) as response:
                if response.status_code >= 400:
                    raise FetchError(
                        f"取文件失败：HTTP {response.status_code}",
                        detail={"url": url, "status": response.status_code},
                    )
                declared = response.headers.get("content-length")
                if declared and declared.isascii() and declared.isdigit():
                    try:
                        declared_bytes = int(declared)
                    except ValueError:
                        # CPython 3.11+ 给 int↔str 转换设了长度上限（默认 4300 位），
                        # 而 `isdigit()` 对几千位的数字串照样为真 ⇒ 畸形/恶意的
                        # Content-Length 能让 `int()` 抛裸 `ValueError`，把本该 502
                        # （责任在对面）的判定变成 500。位数都没法比大小了，直接按超限报。
                        # （`isascii()` 同理兜住另一类 `isdigit()` 为真、`int()` 不认的
                        # 字符，如「²」。）
                        raise FetchError(
                            "文件超过下载上限（Content-Length 声明）",
                            detail={
                                "declared_digits": len(declared),
                                "max_bytes": max_bytes,
                            },
                        ) from None
                    if declared_bytes > max_bytes:
                        raise FetchError(
                            "文件超过下载上限（Content-Length 声明）",
                            detail={"declared": declared_bytes, "max_bytes": max_bytes},
                        )
                async for block in response.aiter_bytes(_CHUNK):
                    written += len(block)
                    if written > max_bytes:
                        raise FetchError(
                            "文件超过下载上限（流式计数）",
                            detail={"written": written, "max_bytes": max_bytes},
                        )
                    handle.write(block)
        succeeded = True
    except httpx.HTTPError as exc:
        raise FetchError(f"取文件失败：{exc}", detail={"url": url}) from exc
    finally:
        handle.close()
        if not succeeded:
            target.unlink(missing_ok=True)

    logger.info("file_fetched", url_path=url.split("?", 1)[0], bytes=written)
    return target


def _inputs_root() -> Path:
    """共享卷根。与 KB / wiki / openkb 读取侧走**同一个** env（无引擎前缀）。"""
    return Path(os.getenv("KB_INPUT_DIR", "/app/inputs")).resolve()


def copy_local_to_tempfile(local_path: str | Path) -> Path:
    """把共享卷上的本地文件**复制**到临时文件并返回路径（P4b，local 存储）。

    为什么是复制而不是直接用源路径：`run_ingest` 的 `finally` 会对 `temp_path`
    做 `unlink()` —— 直接返回源路径就是把共享卷上的原文件删掉（那份文件还要
    给编译侧和其他消费者用）。调用方照旧负责删除返回的临时文件。

    **守卫**：源路径（解析符号链接后）必须落在 `KB_INPUT_DIR` 之内。`local_path`
    来自 KB 侧按 `storage_key` 推导，正常情况下必在根内；越界只有两种成因 ——
    调用方代码 bug 或伪造路径，都该让任务**明确失败**而不是读到任意宿主机文件。
    失败一律抛 `ExternalServiceError`（任务行上记 `upstream_error`，不吞）。
    """
    resolved = Path(local_path).resolve()
    root = _inputs_root()
    try:
        resolved.relative_to(root)
    except ValueError:
        raise ExternalServiceError(
            "local_path 不在 KB_INPUT_DIR 内",
            detail={"local_path": str(local_path), "inputs_root": str(root)},
        ) from None
    if not resolved.is_file():
        raise ExternalServiceError(
            "local_path 指向的文件不存在（共享卷未挂载？）",
            detail={"local_path": str(resolved)},
        )

    handle = tempfile.NamedTemporaryFile(
        delete=False, suffix=resolved.suffix, dir=TEMP_DIR
    )
    target = Path(handle.name)
    written = 0
    succeeded = False
    try:
        with resolved.open("rb") as source:
            while block := source.read(_CHUNK):
                written += len(block)
                handle.write(block)
        succeeded = True
    except OSError as exc:
        raise ExternalServiceError(
            f"读取 local_path 失败：{exc}", detail={"local_path": str(resolved)}
        ) from exc
    finally:
        handle.close()
        if not succeeded:
            target.unlink(missing_ok=True)

    logger.info("local_file_copied", path=str(resolved), bytes=written)
    return target
