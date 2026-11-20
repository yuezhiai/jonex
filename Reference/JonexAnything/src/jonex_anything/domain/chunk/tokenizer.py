"""token 计数：`o200k_base`（与旧实现的 `gpt-4o-mini` 同编码，spec §7.4）。

**为什么不用 lightrag 的 TiktokenTokenizer**：本项目的全局约束禁止引入
`lightrag` —— 旧实现是借它的封装拿编码的，这里直接用 `tiktoken`。

**离线**：首次取编码需联网下载 BPE 文件。取不到时降级为字符预算 +
WARNING，**不得让整批失败**（与旧实现「加载失败即静默跳过断言」同形，
区别只是这里会响亮地记一条日志）。生产镜像在**构建期预热**：`Dockerfile` 把
`TIKTOKEN_CACHE_DIR` 指到 `/opt/tiktoken-cache` 并当场下载一次编码，运行时（可能无外网）
直接命中该目录，不会退化成字符预算。
"""

from __future__ import annotations

import structlog

logger = structlog.get_logger(__name__)

ENCODING_NAME = "o200k_base"

# 实测校准：`RAG_TEXT_PACK_CHARS=1260` = 900 token × 1.4（spec §7.4）。
# 中文实测 0.60–0.68 token/字 = 1.48–1.66 字符/token，取 1.4 留约 5% 余量。
#
# ⚠ **`CHARS_PER_TOKEN`（及由它定义的 `chars_for_tokens`）不在降级路径上**，别按
# 「降级时用它换算预算」去读（`chars_for_tokens` 的 docstring 同此）。预算在运行时是
# 一个**调用方给的常量**（`text_packer.DEFAULT_BUDGET` / `table_packer.DEFAULT_BUDGET`
# = 1260，可经 `build_chunks(budget=…)` 覆写），与 tokenizer 可用与否**无关**：
# 降级只让 token 断言被跳过，字符预算一个字都不变。
CHARS_PER_TOKEN = 1.4

_encoding = None
_load_attempted = False


def _load():
    """懒加载编码。失败只记一次 WARNING，之后恒返回 None。"""
    global _encoding, _load_attempted
    if _load_attempted:
        return _encoding
    _load_attempted = True
    try:
        import tiktoken

        _encoding = tiktoken.get_encoding(ENCODING_NAME)
    except Exception as exc:  # noqa: BLE001 —— 离线/无缓存/版本漂移都走这条
        logger.warning(
            "tiktoken_unavailable_degraded_to_char_budget",
            encoding=ENCODING_NAME,
            error=str(exc),
        )
        _encoding = None
    return _encoding


def count_tokens(text: str) -> int | None:
    """实测 token 数；编码不可用时返回 `None`（调用方降级）。"""
    enc = _load()
    if enc is None:
        return None
    # `disallowed_special=()`：MinerU 正文里会出现 `<|endoftext|>` 这类串，
    # 默认设置会对它抛 ValueError。
    return len(enc.encode(text, disallowed_special=()))


def chars_for_tokens(n: int) -> int:
    """按实测比例把 token 上限换算成字符预算。**纯换算，不在降级路径上、生产无人调用。**

    保留它只有一个用途：把 `1260 = 900 × 1.4` 这条**校准依据**写成可执行的形式
    （spec §7.4）。当前引用者只有 `tests/test_chunk_tokenizer.py`。

    真实的字符预算是**调用方给的常量**（`text_packer.DEFAULT_BUDGET` /
    `table_packer.DEFAULT_BUDGET` = 1260，可用 `build_chunks(budget=…)` 覆写），
    冲刷判据直接拿它比，**不经过本函数**。tokenizer 不可用时（`count_tokens` 返回
    `None`）变的是**别的东西**：`flush` 里的 1200-token 断言被整条跳过
    （`oversize_text_chunks` 因此恒为 0 —— 读那个数前先看 `tokenizer_available`），
    字符预算本身不受影响。旧措辞「降级与冲刷断言共用」会把这两件事混起来。
    """
    return int(n * CHARS_PER_TOKEN)


def tokenizer_available() -> bool:
    """编码是否可用 —— 供编排层写进观测计数（降级跑出来的指标要能被识别）。"""
    return _load() is not None


def reset_for_tests() -> None:
    """清缓存。仅测试使用 —— 让用例能重新走一遍加载/失败路径。"""
    global _encoding, _load_attempted
    _encoding = None
    _load_attempted = False
