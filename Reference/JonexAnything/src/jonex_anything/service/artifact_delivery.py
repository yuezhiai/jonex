# -*- coding: utf-8 -*-
"""[jonex] P3b/P4b：jonex_wiki / openkb 解析产物的**交付**段（jxa 侧）。

格式契约**逐字移植**自 `raganything/service/task_manager.py`：
- `deliver_content_list` ← `_write_jonex_wiki_raw_artifact`（P3b，2026-10-17）；
- `deliver_content_md`   ← `_write_openkb_artifact`（P4b，2026-10-17）。

差一个键、差一种 img_path 形态，wiki 引擎的 `normalize_inline_content_list` 就可能判错
type；openkb 编译读 `parsed/{doc}/content.md`，格式差一个空行就是静默退化 ——
**产物错而编译不报错**。

与源函数的差异（两者同型，共**四处**）：
1. 不写 `task.storage` / `task.result_summary.extensions` —— jxa 没有这套任务状态字段，
   而产物路径是 KB 侧**算出来**的（`jonex_wiki_artifact_path()` / openkb 的固定路径），
   不需要 status 透传；
2. `out_dir` 由 `{inputs_root}/parsed/{document_id}` 算，而不是调用方传；
3. 支持**内存图片字节**（`images_by_path`）—— jxa 的真实形状：`ParseResult.images`，
   键就是 content_list 里 `img_path` 的原值（`images/{sha}.{ext}`）；磁盘绝对路径
   分支保留给 raganything 的形状（对拍测试走这条）；
4. 空/非数组 `content_list` 直接返回 `None`（与 raganything 的调用方同口径，不写空产物）。

⚠ **写盘失败必须抛出**：吞掉的话编译侧会因为「产物不存在」而静默跳过/退化，
表现为文档永远编译不出来而没有任何报错。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger(__name__)

#: 会被相对化 / 复制的图片字段（与源函数**逐字一致**）。
_IMAGE_FIELDS = ("img_path", "table_img_path", "equation_img_path", "image_path")

#: 只在 MinerU 原始输出里存在、不属 content_list 结构的字段（写进 json 会污染引擎判定）。
_STASH_FIELD = "_jonex_raw_markdown"


def deliver_content_list(
    content_list: list, *, document_id: str, inputs_root: str | Path,
    images_by_path: Mapping[str, bytes] | None = None,
) -> Path | None:
    """把 MinerU `content_list` 落成 wiki 产物，返回产物目录（空产物返回 None）。

    产物：`{inputs_root}/parsed/{document_id}/content_list.json` + `images/`。

    `images_by_path` 是**内存里的图片字节**（jxa 的真实形状：`ParseResult.images`，
    键就是 content_list 里 `img_path` 的原值 `images/{sha}.{ext}`）。命中优先于磁盘；
    未传/未命中时回落到「本地绝对路径」分支（raganything 的形状，对拍测试走这条）。
    """
    if not isinstance(content_list, list) or not content_list:
        # 与 raganything 的调用方同口径（`task_manager.py:1677-1678`）：空产物不写。
        # 写 `[]` 会让 KB 的 `jonex_wiki_artifact_exists()` 变真，wiki 编译在空产物上
        # 「成功」——那是比失败更糟的静默。
        logger.warning("[jonex] content_list 为空/非数组，跳过 wiki 产物交付: doc=%s", document_id)
        return None
    # document_id 直接参与路径拼接（引擎首次按请求字段写盘）——挡掉 `../` 之类的相对穿越。
    # 裸 `.`/`..` 的 `.name` 就是自身（POSIX），要单独挡。
    if document_id in (".", "..") or Path(document_id).name != document_id:
        raise ValueError(f"document_id 不能含路径分隔符：{document_id!r}")

    out_dir = Path(inputs_root) / "parsed" / document_id
    out_dir.mkdir(parents=True, exist_ok=True)
    images_dir = out_dir / "images"
    written_images = 0

    items: list[dict] = []
    for item in content_list:
        if not isinstance(item, dict):
            continue
        it = {k: v for k, v in item.items() if k != _STASH_FIELD}
        for field in _IMAGE_FIELDS:
            img = it.get(field)
            if not isinstance(img, str) or not img:
                continue
            if img.startswith(("http://", "https://", "s3://")):
                continue
            data = images_by_path.get(img) if images_by_path else None
            dst_name = os.path.basename(img)
            try:
                if data is not None:
                    images_dir.mkdir(parents=True, exist_ok=True)
                    (images_dir / dst_name).write_bytes(data)
                elif os.path.isfile(img):
                    images_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(img, images_dir / dst_name)
                else:
                    # 非本地文件、非内存图、非 URL：置空，避免引擎 _safe_item 越界丢弃警告
                    it[field] = ""
                    continue
                it[field] = f"images/{dst_name}"
                written_images += 1
            except Exception:
                logger.warning("[jonex] wiki 产物图片写入失败: %s", img)
                it[field] = ""
        if it:
            items.append(it)

    (out_dir / "content_list.json").write_text(
        json.dumps(items, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(
        "[jonex] wiki 产物已交付 doc=%s dir=%s items=%d images=%d",
        document_id, out_dir, len(items), written_images,
    )
    return out_dir


def deliver_content_md(
    content_list: list, *, document_id: str, inputs_root: str | Path,
    images_by_path: Mapping[str, bytes] | None = None,
) -> Path | None:
    """把 MinerU `content_list` 落成 openkb 产物，返回产物目录（空产物返回 None）。

    产物：`{inputs_root}/parsed/{document_id}/content.md` + `assets/`。
    组装规则逐条复刻 `_write_openkb_artifact`（`task_manager.py:1686-1764`）：
    text / equation / table / image / (video|audio) 依次成段，`\\n\\n` 拼接；
    图片落 `assets/{name}`、引用写成 `![caption](images/{document_id}/{name})`；
    未知类型与非 dict 项跳过。

    `images_by_path` 是**内存里的图片字节**（jxa 的真实形状：`ParseResult.images`，
    键就是 content_list 里 `img_path` 的原值）。命中优先于磁盘；未传/未命中时回落到
    「本地绝对路径」分支（raganything 的形状，对拍测试走这条）。两者都没有 ⇒
    **不产图片引用片段**（`description` 描述的段落仍保留）。

    ⚠ `RAG_OPENKB_ARTIFACT_ENABLED` 只作用于 **rag 链**的写入器（raganything 侧）；
    jxa 侧是否交付由 per-task 的 `artifact_kind` 决定，本函数**不做开关判断**。
    """
    if not isinstance(content_list, list) or not content_list:
        # 与 raganything 的调用方同口径（`task_manager.py:1677-1678`）：空产物不写。
        logger.warning("[jonex] content_list 为空/非数组，跳过 openkb 产物交付: doc=%s", document_id)
        return None
    if not document_id:
        logger.warning("[jonex] document_id 为空，跳过 openkb 产物交付")
        return None
    # document_id 直接参与路径拼接（引擎首次按请求字段写盘）——挡掉 `../` 之类的相对穿越。
    # 裸 `.`/`..` 的 `.name` 就是自身（POSIX），要单独挡。
    if document_id in (".", "..") or Path(document_id).name != document_id:
        raise ValueError(f"document_id 不能含路径分隔符：{document_id!r}")

    out_dir = Path(inputs_root) / "parsed" / document_id
    assets_dir = out_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    md_parts: list[str] = []
    written_assets = 0
    for item in content_list:
        if not isinstance(item, dict):
            continue
        t = item.get("type", "text")
        if t == "text":
            txt = (item.get("text") or "").strip()
            if txt:
                md_parts.append(txt)
        elif t == "equation":
            txt = (item.get("text") or "").strip()
            if txt:
                md_parts.append(f"$$\n{txt}\n$$")
        elif t == "table":
            caption = (item.get("table_caption") or "")
            if isinstance(caption, list):
                caption = " ".join(str(c) for c in caption)
            body = item.get("table_body") or item.get("text") or ""
            if isinstance(body, list):
                body = "\n".join(
                    "\t".join(str(c) for c in row if c is not None)
                    for row in body if row
                )
            block = ((caption.strip() + "\n") if caption.strip() else "") + str(body).strip()
            if block.strip():
                md_parts.append(block)
        elif t == "image":
            # VLM 描述段（富化段产出）写在图片引用前，编译时 LLM 上下文连贯；
            # 无描述则只有图片引用。
            vlm_desc = item.get("description") or ""
            if isinstance(vlm_desc, list):
                vlm_desc = " ".join(str(c) for c in vlm_desc)
            vlm_desc = str(vlm_desc).strip()
            if vlm_desc:
                md_parts.append(vlm_desc)
            img = item.get("img_path") or ""
            caption = item.get("img_caption") or ""
            if isinstance(caption, list):
                caption = " ".join(str(c) for c in caption)
            if img:
                data = images_by_path.get(img) if images_by_path else None
                dst_name = os.path.basename(img)
                written = False
                try:
                    if data is not None:
                        (assets_dir / dst_name).write_bytes(data)
                        written = True
                    elif os.path.isfile(img):
                        shutil.copy2(img, assets_dir / dst_name)
                        written = True
                except Exception:
                    logger.warning("[jonex] OpenKB artifact 图片写入失败: %s", img)
                if written:
                    written_assets += 1
                    # 引用路径对齐 OpenKB 短文档约定：source md 在 wiki/sources/{doc}.md，
                    # 图片经 adapter 复制到 wiki/sources/images/{doc}/，
                    # 故相对引用为 images/{doc}/{name}。
                    md_parts.append(f"![{caption}](images/{document_id}/{dst_name})")
        elif t in ("video", "audio"):
            # 转写正文（富化段的产出，含时间戳）写进 content.md
            desc = item.get("description") or item.get("transcription") or ""
            if isinstance(desc, list):
                desc = " ".join(str(c) for c in desc)
            desc = str(desc).strip()
            if desc:
                md_parts.append(desc)

    md_text = "\n\n".join(md_parts).strip() + "\n"
    (out_dir / "content.md").write_text(md_text, encoding="utf-8")
    logger.info(
        "[jonex] openkb 产物已交付 doc=%s dir=%s items=%d assets=%d",
        document_id, out_dir, len(md_parts), written_assets,
    )
    return out_dir
