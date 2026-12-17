"""引擎注册表：按名字取引擎，未知名字明确报错。

只注册**可用**的引擎：HermiT 依赖外部 runner jar，没构建就不注册
（否则 API 直到运行期才 500）。默认引擎仍是 fake，生产用
`REASONER_DEFAULT_ENGINE=hermit` 切换。
"""
from __future__ import annotations

import logging
import os
from typing import Dict, Iterable, Optional

from ..errors import UnknownEngine
from .base import ReasonerEngine
from .elk import ElkEngine
from .fake import FakeEngine
from .konclude import KoncludeEngine
from .hermit import HermitEngine
from .openllet import OpenlletEngine

logger = logging.getLogger(__name__)

DEFAULT_ENGINE = FakeEngine.name


class EngineRegistry:
    def __init__(self, engines: Iterable[ReasonerEngine]):
        self._engines: Dict[str, ReasonerEngine] = {
            engine.name: engine for engine in engines
        }

    def names(self) -> list[str]:
        return sorted(self._engines)

    def get(self, name: Optional[str] = None) -> ReasonerEngine:
        key = name or DEFAULT_ENGINE
        engine = self._engines.get(key)
        if engine is None:
            raise UnknownEngine(
                message=f"未知引擎 {key!r}；可用: {', '.join(self.names())}",
                details={"engine": key, "available": self.names()},
            )
        return engine


def build_registry(settings=None) -> EngineRegistry:
    """fake 常驻；HermiT 仅在 jar（或显式 command）可用时注册。"""
    engines = [FakeEngine()]

    jar = os.getenv("REASONER_HERMIT_JAR", "") or getattr(
        settings, "hermit_jar", ""
    )
    if jar:
        heap = getattr(settings, "hermit_heap", "") or ""
        engine = HermitEngine(
            jar_path=jar,
            java_bin=getattr(settings, "hermit_java_bin", None),
            jvm_args=[f"-Xmx{heap}"] if heap else None,
            timeout_seconds=getattr(settings, "hermit_timeout_seconds", None),
        )
        if engine.available:
            engines.append(engine)
        else:
            logger.warning("HermiT runner jar 不存在，未注册 hermit 引擎: %s", jar)

    # ELK：runner jar + classpath（ELK/OWLAPI 依赖）都存在才注册。
    elk_jar = os.getenv("REASONER_ELK_JAR", "") or getattr(
        settings, "elk_jar", ""
    )
    if elk_jar:
        engine = ElkEngine(
            jar_path=elk_jar,
            classpath=os.getenv("REASONER_ELK_CP", "")
            or getattr(settings, "elk_classpath", ""),
            java_bin=getattr(settings, "elk_java_bin", None),
            timeout_seconds=getattr(settings, "elk_timeout_seconds", None),
        )
        if engine.available:
            engines.append(engine)
        else:
            logger.warning("ELK runner jar 不存在，未注册 elk 引擎: %s", elk_jar)

    # Konclude：可执行文件存在才注册（官方发行版还依赖 lib/ 的
    # LD_LIBRARY_PATH，未设置时由管理员提供）。
    konclude_bin = os.getenv("REASONER_KONCLUDE_BIN", "") or getattr(
        settings, "konclude_bin", ""
    )
    if konclude_bin:
        engine = KoncludeEngine(
            binary=konclude_bin,
            library_path=os.getenv("REASONER_KONCLUDE_LIB", "")
            or getattr(settings, "konclude_lib", ""),
            prep_jar=getattr(settings, "konclude_prep_jar", None),
            timeout_seconds=getattr(
                settings, "konclude_timeout_seconds", None
            ),
        )
        if engine.available:
            engines.append(engine)
        else:
            logger.warning(
                "Konclude 可执行文件不存在，未注册 konclude 引擎: %s",
                konclude_bin,
            )

    # Openllet 是外部 HTTP 服务：URL 非空就注册，不做连通性探测
    # （unavailable 时由调用期抛 EngineUnavailable）。
    openllet_url = os.getenv("REASONER_OPENLLET_URL", "") or getattr(
        settings, "openllet_url", ""
    )
    if openllet_url:
        engines.append(
            OpenlletEngine(
                base_url=openllet_url,
                api_key=getattr(settings, "openllet_api_key", "") or "",
                timeout_seconds=getattr(
                    settings, "openllet_timeout_seconds", None
                ),
            )
        )

    return EngineRegistry(engines)


__all__ = ["DEFAULT_ENGINE", "EngineRegistry", "build_registry"]
