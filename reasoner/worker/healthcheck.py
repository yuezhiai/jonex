"""worker 心跳文件与容器 healthcheck。

worker 不监听端口，容器层面只能靠心跳判活：主循环每轮 touch 一次文件，
超过 `MAX_AGE` 未更新即判定卡死。
"""
from __future__ import annotations

import os
import pathlib
import sys
import time

DEFAULT_PATH = "/tmp/reasoner-worker.heartbeat"
DEFAULT_MAX_AGE_SECONDS = 120


def heartbeat_is_fresh(path: str, max_age_seconds: float = DEFAULT_MAX_AGE_SECONDS) -> bool:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    return (time.time() - mtime) <= max_age_seconds


def write_heartbeat(path: str) -> None:
    target = pathlib.Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.touch()


def main() -> int:
    path = os.getenv("REASONER_WORKER_HEARTBEAT_FILE", DEFAULT_PATH)
    max_age = float(
        os.getenv("REASONER_WORKER_HEARTBEAT_MAX_AGE", DEFAULT_MAX_AGE_SECONDS)
    )
    return 0 if heartbeat_is_fresh(path, max_age) else 1


if __name__ == "__main__":  # pragma: no cover - 容器入口
    sys.exit(main())
