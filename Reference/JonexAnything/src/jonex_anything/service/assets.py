"""资产段（spec §5.5 / D10）：把图上传到平台对象存储，供检索侧推导 `asset_url`。

**产物只有两样**：对象存储里的键、以及喂给 `anchor_patch` 的 `{"aext": ext}`。
本模块**不写库** —— 锚点回补通过 `ChunkContentUpdate.anchor_patch` 走既有的
`update_chunk_contents`（契约 3：一律经 `build_file_source`，240 字节降级链不可绕过）。

扩展名**先于上传确定**（从 `img_path` 的后缀取），与旧链路同顺序
（`Reference/Rag-anything/raganything/pipeline/stages.py:1827`）——
不是「上传后才知道」。

`jonex_core` 的导入走**函数内 best-effort**（D10），不用模块级 import：
后者会让独立 compose / 裸跑**在 import 期**就炸，而不是优雅跳过。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import structlog

from jonex_anything.domain.modality.gate import is_layout_artifact, read_dimensions

logger = structlog.get_logger(__name__)

# zip 内 `img_path` 后缀 → 平台白名单里的扩展名。mimetypes 在 `.jpg` 上给的是
# `image/jpeg`，但我们要的是**扩展名**（`build_asset_key` 的入参）。
_EXT_BY_SUFFIX: dict[str, str] = {
    ".jpg": "jpg", ".jpeg": "jpeg", ".png": "png",
    ".gif": "gif", ".webp": "webp", ".bmp": "bmp",
}


@dataclass(frozen=True)
class AssetCounts:
    gated: int = 0        # 长宽比闸筛掉（**有意跳过**）
    missing: int = 0      # 没有对应字节
    unreadable: int = 0   # 读不出尺寸（坏数据）
    failed: int = 0       # 上传抛了
    unavailable: bool = False  # jonex_core 不可用（D10）


@dataclass(frozen=True)
class AssetOutcome:
    """`uploaded` = `image_idx -> ext`，**只有这些能写 `aext`**。"""

    uploaded: dict[int, str] = field(default_factory=dict)
    counts: AssetCounts = field(default_factory=AssetCounts)


# 装载点的类型：返回 `(storage, build_asset_key, normalize_asset_ext, asset_content_type)`，
# 或 `None`（平台不可用）。公开名 —— 它要被 `service/modality.py` 与测试一起用，
# 不是本模块的内部细节。
AssetStorageLoader = Callable[[], "tuple | None"]


def load_asset_storage():
    """**best-effort** 取平台对象存储（D10）。

    返回四元组；任一步不可用就返回 `None` —— 调用方据此整体跳过。
    **不用模块级 import**：后者会让独立 compose / 裸跑**在 import 期**就炸，
    而不是优雅跳过（`Reference/Rag-anything/raganything/pipeline/stages.py:1782-1801`
    的旧链路 `AssetUploadStage` 是同一个写法）。

    ⚠ 它同时是**注入点**（`upload_image_assets` 的 `storage_loader` 默认值）：
    用例传假实现即可覆盖全部逻辑，**不需要 `jonex_core` 真的可导入、
    也就不需要 `pytest.importorskip` 那种会让用例静默 skip 的写法**。
    """
    try:
        from jonex_core.common.object_storage import (  # noqa: PLC0415
            asset_content_type,
            build_asset_key,
            get_object_storage,
            normalize_asset_ext,
        )

        return get_object_storage(), build_asset_key, normalize_asset_ext, asset_content_type
    except Exception as exc:  # noqa: BLE001 —— 见模块 docstring：best-effort
        logger.warning("asset_storage_unavailable", error=str(exc))
        return None


def _ext_of(img_path: str) -> str | None:
    dot = img_path.rfind(".")
    if dot < 0:
        return None
    return _EXT_BY_SUFFIX.get(img_path[dot:].lower())


async def upload_image_assets(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    images_by_ordinal: Mapping[int, bytes],
    img_paths_by_ordinal: Mapping[int, str] | None = None,
    storage_loader: AssetStorageLoader = load_asset_storage,
) -> AssetOutcome:
    """上传全部模态目标图。**任何单张的问题都不使整批失败。**

    `img_paths_by_ordinal` 只用于取扩展名；缺它时按 `jpg` 处理（MinerU 实测产出的
    就是 `.jpg`，且 v2 的 content_list 不保证每个 item 都带 `img_path`）。

    `storage_loader` 是**注入点**（默认走真 `jonex_core`）：用例传假实现，
    于是「资产段有没有测过」不取决于 `jonex_core` 在不在 `PYTHONPATH` 上 ——
    `pytest.importorskip` 那条路会让整组用例静默 skip，而引擎的判据是 0 skipped。
    """
    if not images_by_ordinal:
        return AssetOutcome()

    loaded = storage_loader()
    if loaded is None:
        return AssetOutcome(counts=AssetCounts(unavailable=True))
    storage, build_asset_key, normalize_asset_ext, asset_content_type = loaded

    uploaded: dict[int, str] = {}
    gated = missing = unreadable = failed = 0

    for ordinal in sorted(images_by_ordinal):
        raw = images_by_ordinal[ordinal]
        if not raw:
            missing += 1
            continue
        dims = read_dimensions(raw)
        if dims is None:
            unreadable += 1
            continue
        if is_layout_artifact(*dims):
            gated += 1
            continue

        img_path = (img_paths_by_ordinal or {}).get(ordinal, "")
        ext = normalize_asset_ext(_ext_of(img_path) or "jpg")
        try:
            key = build_asset_key(tenant_id, kb_id, doc_id, ordinal, ext)
            await storage.put_bytes(key, raw, content_type=asset_content_type(ext))
        except Exception as exc:  # noqa: BLE001 —— 单张失败不使整批失败
            failed += 1
            logger.warning("asset_upload_failed", image_idx=ordinal, error=str(exc))
            continue
        # **只有走到这里才写进 `uploaded`** —— 这个字典就是「哪些能写 aext」的全部依据
        uploaded[ordinal] = ext

    counts = AssetCounts(
        gated=gated, missing=missing, unreadable=unreadable, failed=failed
    )
    logger.info(
        "assets_uploaded",
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        uploaded=len(uploaded),
        gated=gated, missing=missing, unreadable=unreadable, failed=failed,
    )
    return AssetOutcome(uploaded=uploaded, counts=counts)
