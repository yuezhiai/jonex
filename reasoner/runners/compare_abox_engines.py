"""ELK vs Openllet 的 ABox realization 对比（M7c 验收工具）。

同一份 TBox+ABox 分别交给两个引擎，比较「非 asserted 的推断类型」集合、
一致性与耗时。默认跳过 Openllet 不可达的情况。

用法（125 容器内）：
    python reasoner/runners/compare_abox_engines.py /tmp/abox.ttl \
        --elk-jar /app/reasoner/runners/elk-runner/target/elk-runner.jar \
        --elk-cp '/app/reasoner/runners/elk-runner/lib/*' \
        --openllet-url http://reasoner-openllet:8021 \
        --openllet-key reasoner-internal-2026

输出 JSON：`{elk, openllet, diff}`；退出码 0 表示类型集合一致。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from reasoner.engines.base import EngineRequest  # noqa: E402
from reasoner.engines.elk import ElkEngine  # noqa: E402
from reasoner.engines.openllet import OpenlletEngine  # noqa: E402


async def _realize(engine, data: bytes):
    started = time.monotonic()
    types = await engine.realize(
        EngineRequest(artifact_bytes=data, manifest={"format": "ttl"})
    )
    elapsed = round((time.monotonic() - started) * 1000, 1)
    return {f"{individual}\t{cls}" for individual, cls in types or []}, elapsed


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("ttl", help="TBox+ABox 的 Turtle 文件")
    parser.add_argument("--elk-jar", default=os.getenv("REASONER_ELK_JAR", ""))
    parser.add_argument("--elk-cp", default=os.getenv("REASONER_ELK_CP", ""))
    parser.add_argument("--elk-java", default=os.getenv("REASONER_ELK_JAVA_BIN", "java"))
    parser.add_argument("--openllet-url", default=os.getenv("REASONER_OPENLLET_URL", ""))
    parser.add_argument(
        "--openllet-key", default=os.getenv("REASONER_OPENLLET_API_KEY", "")
    )
    args = parser.parse_args()

    data = Path(args.ttl).read_bytes()
    elk = ElkEngine(
        jar_path=args.elk_jar, classpath=args.elk_cp, java_bin=args.elk_java
    )
    openllet = OpenlletEngine(
        base_url=args.openllet_url, api_key=args.openllet_key
    )
    if not elk.available:
        print(json.dumps({"error": f"ELK 不可用: {args.elk_jar}"}))
        return 2
    if not openllet.available:
        print(json.dumps({"error": f"Openllet 不可用: {args.openllet_url}"}))
        return 2

    elk_types, elk_ms = await _realize(elk, data)
    openllet_types, openllet_ms = await _realize(openllet, data)
    only_elk = sorted(elk_types - openllet_types)
    only_openllet = sorted(openllet_types - elk_types)
    result = {
        "elk": {"types": len(elk_types), "elapsed_ms": elk_ms},
        "openllet": {"types": len(openllet_types), "elapsed_ms": openllet_ms},
        "diff": {
            "only_elk": only_elk[:20],
            "only_openllet": only_openllet[:20],
            "equal": not only_elk and not only_openllet,
        },
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["diff"]["equal"] else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
