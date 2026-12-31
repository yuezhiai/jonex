#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体交换归档包容器（`.jonex-ontology.zip`，阶段四）。

archive 不是单 YAML：zip 内包含 ``manifest.yaml`` 与 ``resources/`` 文件。
导入时校验相对路径安全、资源存在性、media_type 与 sha256；任一失败拒绝整包。
"""
from __future__ import annotations

import hashlib
import io
import zipfile
from typing import Any, Dict, Union

from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.ontology_exchange_v3 import (
    OntologyExchangeV3,
    dump_exchange_v3,
    parse_exchange_v3,
)

MANIFEST_NAME = "manifest.yaml"


def _invalid(message: str) -> InvalidParameterError:
    return InvalidParameterError(message=message)


def sha256_hex(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _validate_href(href: str) -> str:
    text = str(href or "").strip()
    if not text:
        raise _invalid("归档资源 href 不能为空")
    if text.startswith(("/", "\\")) or (len(text) > 1 and text[1] == ":"):
        raise _invalid(f"归档资源 href 不得是绝对路径: {text}")
    parts = text.replace("\\", "/").split("/")
    if any(part in ("..", "") for part in parts):
        raise _invalid(f"归档资源 href 含非法路径段: {text}")
    return text


def build_archive(
    manifest: Union[OntologyExchangeV3, Dict[str, Any]],
    files: Dict[str, Union[bytes, str]],
) -> bytes:
    """构造归档 zip 并校验每个资源的 sha256 / href / media_type。"""
    if isinstance(manifest, OntologyExchangeV3):
        pkg = manifest
    else:
        pkg, report = parse_exchange_v3(manifest, allow_archive=True)
        if pkg is None:
            details = "; ".join(
                [*report.blocking_unsupported_sections, *report.warnings]
            )
            raise _invalid(f"归档 manifest 无效: {details[:500]}")
    if pkg.profile != "archive":
        raise _invalid("归档包 manifest 的 profile 必须是 archive")
    if not pkg.resources:
        raise _invalid("归档包 manifest 缺少 resources 清单")
    seen_ids: set[str] = set()
    for resource in pkg.resources:
        if resource.id in seen_ids:
            raise _invalid(f"归档资源 id 重复: {resource.id}")
        seen_ids.add(resource.id)
        href = _validate_href(resource.href)
        if not resource.media_type.strip():
            raise _invalid(f"归档资源 {resource.id} 缺少 media_type")
        if href not in files:
            raise _invalid(f"归档资源文件缺失: {href}")
        raw = files[href]
        data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        actual = sha256_hex(data)
        if actual != resource.sha256:
            raise _invalid(
                f"归档资源 {href} 哈希不匹配: manifest={resource.sha256} actual={actual}"
            )

    manifest_text = dump_exchange_v3(pkg)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(MANIFEST_NAME, manifest_text.encode("utf-8"))
        for resource in pkg.resources:
            href = _validate_href(resource.href)
            raw = files[href]
            data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
            archive.writestr(href, data)
    return buf.getvalue()


def read_archive(data: bytes) -> tuple[OntologyExchangeV3, Dict[str, bytes]]:
    """解析归档 zip；任一资源缺失/哈希不符/路径越界则拒绝。"""
    if not data:
        raise _invalid("归档包为空")
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise _invalid(f"不是合法的 zip 归档包: {exc}") from exc
    with archive:
        names = archive.namelist()
        for name in names:
            _validate_href(name)
        if MANIFEST_NAME not in names:
            raise _invalid("归档包缺少 manifest.yaml")
        try:
            manifest_text = archive.read(MANIFEST_NAME).decode("utf-8")
        except (KeyError, UnicodeDecodeError) as exc:
            raise _invalid(f"manifest.yaml 读取失败: {exc}") from exc
        pkg, report = parse_exchange_v3(manifest_text, allow_archive=True)
        if pkg is None:
            details = "; ".join(
                [*report.blocking_unsupported_sections, *report.warnings]
            )
            raise _invalid(f"归档 manifest 无效: {details[:500]}")
        if pkg.profile != "archive":
            raise _invalid("归档包 manifest 的 profile 必须是 archive")
        files: dict[str, bytes] = {}
        for info in archive.infolist():
            if info.filename == MANIFEST_NAME:
                continue
            files[info.filename] = archive.read(info.filename)
        for resource in pkg.resources:
            href = _validate_href(resource.href)
            if href not in files:
                raise _invalid(f"归档包缺少资源文件: {href}")
            actual = sha256_hex(files[href])
            if actual != resource.sha256:
                raise _invalid(
                    f"归档资源 {href} 哈希不匹配: manifest={resource.sha256} actual={actual}"
                )
            if not resource.media_type.strip():
                raise _invalid(f"归档资源 {resource.id} 缺少 media_type")
            files.pop(href, None)
        if files:
            raise _invalid(f"归档包存在未声明的资源文件: {sorted(files)[0]}")
        resources = {resource.href: archive.read(resource.href) for resource in pkg.resources}
        return pkg, resources


__all__ = ["MANIFEST_NAME", "build_archive", "read_archive", "sha256_hex"]
