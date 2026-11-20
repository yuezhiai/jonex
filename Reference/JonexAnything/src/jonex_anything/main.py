"""进程入口：uvicorn。"""

from __future__ import annotations

import uvicorn

from jonex_anything.api.app import create_app
from jonex_anything.infra.settings import get_settings

app = create_app()


def run() -> None:
    settings = get_settings()
    # 传 **app 对象**，不传 "jonex_anything.main:app"：字符串形式会让 uvicorn
    # 以真实模块名再 import 一次本模块，于是 `create_app()` 跑两遍（本模块 import
    # 时一次、uvicorn 解析字符串时一次）。当前无害（create_app 无副作用），
    # 但 router 一旦有 import 期状态就会翻倍。
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8007,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    run()
