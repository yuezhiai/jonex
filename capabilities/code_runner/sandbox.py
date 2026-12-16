"""代码工具沙箱执行（只在 code-runner 容器内使用）。

- 子进程 + 资源上限（CPU / 内存 / 文件大小）+ 超时杀进程组
- 不传任何凭据；网络与文件系统隔离由部署层保证（deploy/docker-compose.yml：
  独立 internal 网络 + 只读根文件系统 + tmpfs + 非 root）
- 脚本契约：Python `def run(args) -> dict`；JavaScript `function run(args)`
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any, Optional

LANGUAGES = ("python", "javascript")
MAX_SOURCE_BYTES = 64 * 1024
MAX_ARGUMENTS_BYTES = 1024 * 1024
MIN_TIMEOUT_MS = 100
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 10000
MAX_OUTPUT_BYTES = 256 * 1024
MAX_STREAM_BYTES = 64 * 1024
MEMORY_LIMIT_BYTES = 256 * 1024 * 1024
FILE_SIZE_LIMIT_BYTES = 8 * 1024 * 1024

PY_RUNNER = r'''
import json
import sys


def main():
    args_path, src_path, result_path = sys.argv[1], sys.argv[2], sys.argv[3]
    out = None
    try:
        with open(args_path, "r", encoding="utf-8") as f:
            args = json.load(f)
        with open(src_path, "r", encoding="utf-8") as f:
            source = f.read()
        ns = {"__name__": "__tool__"}
        exec(compile(source, "user_code.py", "exec"), ns)
        fn = ns.get("run")
        if not callable(fn):
            out = {"ok": False, "error": "missing_run", "message": "脚本必须定义 run(args) 函数"}
        else:
            out = {"ok": True, "result": fn(args)}
    except BaseException as exc:
        out = {"ok": False, "error": "exec_error", "message": "%s: %s" % (type(exc).__name__, exc)}
    try:
        text = json.dumps(out, ensure_ascii=False)
    except (TypeError, ValueError):
        text = json.dumps({"ok": False, "error": "bad_response",
                           "message": "run(args) 必须返回 JSON 可序列化的值"}, ensure_ascii=False)
    with open(result_path, "w", encoding="utf-8") as f:
        f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
'''

JS_RUNNER = r'''
const fs = require('fs');
const vm = require('vm');
const argsPath = process.argv[2];
const srcPath = process.argv[3];
const resultPath = process.argv[4];
let out;
try {
  const args = JSON.parse(fs.readFileSync(argsPath, 'utf8'));
  const source = fs.readFileSync(srcPath, 'utf8');
  const ctx = { console: { log: function () {}, error: function () {}, warn: function () {} }, __args: args };
  vm.createContext(ctx);
  vm.runInContext(source + '\n; if (typeof run === "function") { globalThis.__result = run(globalThis.__args); }', ctx, { timeout: 4000 });
  if (typeof ctx.__result === 'undefined') {
    out = { ok: false, error: 'missing_run', message: '脚本必须定义 run(args) 函数' };
  } else {
    const text = JSON.stringify(ctx.__result);
    out = text === undefined
      ? { ok: false, error: 'bad_response', message: 'run(args) 必须返回 JSON 可序列化的值' }
      : { ok: true, result: JSON.parse(text) };
  }
} catch (e) {
  out = { ok: false, error: 'exec_error', message: String((e && e.message) || e) };
}
fs.writeFileSync(resultPath, JSON.stringify(out));
'''


def _bad(message: str) -> Exception:
    from jonex_core.common.exceptions import InvalidParameterError  # noqa: PLC0415

    return InvalidParameterError(message=message, details={"reason": "invalid_code"})


def _apply_limits(timeout_s: int, limit_as: bool = True):
    def _inner() -> None:
        try:
            import resource  # noqa: PLC0415
        except Exception:  # noqa: BLE001
            return
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (timeout_s, timeout_s))
        except Exception:  # noqa: BLE001
            pass
        # Node 需要预留大块虚拟地址（CodeRange），RLIMIT_AS 会让它直接 OOM；
        # JS 的内存靠 --max-old-space-size + 容器 mem_limit 约束
        if limit_as and platform.system() == "Linux":
            try:
                resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT_BYTES, MEMORY_LIMIT_BYTES))
            except Exception:  # noqa: BLE001
                pass
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_SIZE_LIMIT_BYTES, FILE_SIZE_LIMIT_BYTES))
        except Exception:  # noqa: BLE001
            pass

    return _inner


def _fail(error: str, message: str = "", duration_ms: int = 0, **extra: Any) -> dict:
    out: dict = {"status": "failed", "ok": False, "error": error,
                 "message": str(message)[:500], "duration_ms": duration_ms}
    out.update(extra)
    return out


def _clamp_timeout(timeout_ms: Optional[int]) -> int:
    try:
        value = int(timeout_ms) if timeout_ms is not None else DEFAULT_TIMEOUT_MS
    except (TypeError, ValueError):
        value = DEFAULT_TIMEOUT_MS
    return max(MIN_TIMEOUT_MS, min(MAX_TIMEOUT_MS, value))


async def run_script(
    language: str, source: str, arguments: Optional[dict] = None,
    timeout_ms: Optional[int] = None,
) -> dict:
    """在子进程里执行用户脚本（run(args) → JSON）。返回 {status, ok, output?, error?, message?}。"""
    lang = str(language or "python").strip().lower()
    if lang not in LANGUAGES:
        raise _bad("language 只能是 " + "/".join(LANGUAGES))
    if not isinstance(source, str) or not source.strip():
        raise _bad("source 不能为空")
    if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _bad("source 不能超过 " + str(MAX_SOURCE_BYTES) + " 字节")
    args = arguments if isinstance(arguments, dict) else {}
    try:
        args_text = json.dumps(args, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        raise _bad("arguments 不是可 JSON 序列化的对象")
    if len(args_text.encode("utf-8")) > MAX_ARGUMENTS_BYTES:
        raise _bad("arguments 不能超过 " + str(MAX_ARGUMENTS_BYTES) + " 字节")

    timeout = _clamp_timeout(timeout_ms)
    timeout_s = timeout / 1000.0
    node = shutil.which("node") if lang == "javascript" else None
    if lang == "javascript" and not node:
        return _fail("runner_unavailable", "node 未安装（javascript 不可用）")

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="code_run_") as tmp:
        args_path = os.path.join(tmp, "args.json")
        src_path = os.path.join(tmp, "user_code." + ("js" if lang == "javascript" else "py"))
        runner_path = os.path.join(tmp, "runner." + ("js" if lang == "javascript" else "py"))
        result_path = os.path.join(tmp, "result.json")
        with open(args_path, "w", encoding="utf-8") as f:
            f.write(args_text)
        with open(src_path, "w", encoding="utf-8") as f:
            f.write(source)
        with open(runner_path, "w", encoding="utf-8") as f:
            f.write(JS_RUNNER if lang == "javascript" else PY_RUNNER)

        if lang == "javascript":
            cmd = [node, "--max-old-space-size=256", runner_path, args_path, src_path, result_path]
        else:
            cmd = [sys.executable, "-I", "-S", runner_path, args_path, src_path, result_path]
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": tmp,
            "TMPDIR": tmp,
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        try:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=tmp, env=env, start_new_session=True,
                preexec_fn=_apply_limits(int(timeout_s) + 1, limit_as=(lang != "javascript")),
            )
        except Exception as exc:  # noqa: BLE001
            return _fail("runner_unavailable", type(exc).__name__, int((time.perf_counter() - started) * 1000))
        try:
            out_b, err_b = proc.communicate(timeout=timeout_s + 0.5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
            try:
                proc.communicate(timeout=2)
            except Exception:  # noqa: BLE001
                pass
            return _fail("timeout", "脚本执行超过 " + str(timeout) + "ms",
                         int((time.perf_counter() - started) * 1000))
        duration_ms = int((time.perf_counter() - started) * 1000)
        result_raw = None
        too_large = False
        if os.path.exists(result_path):
            try:
                if os.path.getsize(result_path) > MAX_OUTPUT_BYTES:
                    too_large = True
                else:
                    with open(result_path, "rb") as f:
                        result_raw = f.read()
            except Exception:  # noqa: BLE001
                result_raw = None
        returncode = proc.returncode

    stdout = (out_b or b"")[:MAX_STREAM_BYTES].decode("utf-8", errors="replace")
    stderr = (err_b or b"")[:MAX_STREAM_BYTES].decode("utf-8", errors="replace")
    extra = {}
    if stdout.strip():
        extra["stdout"] = stdout
    if stderr.strip():
        extra["stderr"] = stderr

    if too_large:
        return _fail("output_too_large", "返回值超过 " + str(MAX_OUTPUT_BYTES) + " 字节", duration_ms, **extra)
    if result_raw is None:
        return _fail("exec_crash", "脚本进程异常退出（returncode=" + str(returncode) + "）",
                     duration_ms, **extra)
    try:
        payload = json.loads(result_raw.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return _fail("bad_response", "脚本结果不是合法 JSON", duration_ms, **extra)

    if payload.get("ok"):
        result = {"status": "executed", "ok": True, "output": payload.get("result"), "duration_ms": duration_ms}
        result.update(extra)
        return result
    return _fail(str(payload.get("error") or "exec_error"), str(payload.get("message") or ""),
                 duration_ms, **extra)
