#!/usr/bin/env python3
# -*- coding:utf-8 -*-
"""开放 API 文档提交暂存区的对象存储生命周期规则（部署动作 + 巡检）。

背景
----
开放 API 上传文档是两步式：文件先落到**暂存前缀**，能力层校验通过后复制到规范键位
并删除暂存对象。下列情形会让暂存对象成为孤儿，且平台侧不可见：

- 预签名直传：调用方拿到 PUT URL 后完成上传，却从不回来确认（平台连 upload_id
  都不落库，无从枚举）；
- 确认请求在前置校验处失败（清理逻辑不在该执行路径上）；
- 能力层复制成功但删除暂存失败（``copied=True`` 之后不再重试）；
- 网关写成功但请求在网关侧中断（非 ``_OpenApiError`` 分支不进清理）；
- 进程在复制与删除之间被杀。

孤儿只能靠桶侧过期回收。两条前缀形态不同：

- ``{COS_KEY_PREFIX}/staging/``：固定前缀，一条规则即可覆盖；
- ``{COS_KEY_PREFIX}/kb/{租户}/_staging/``：**租户段在路径中间**，而 COS / S3 /
  MinIO 的生命周期过滤器只做字面前缀匹配（无通配符、无正则），必须**逐租户一条
  规则**。

租户清单不单独维护：脚本按桶里 ``{prefix}/kb/`` 下一层的实际目录枚举，新开租户后
再跑一次 ``--apply`` 即可补齐。

⚠️ 规则不可放宽
--------------
生产桶同时承载知识库正式文档（``{prefix}/kb/{租户}/{kb}/{doc}/...``），部署画像里
``MPS_COS_BUCKET`` 与 ``COS_BUCKET`` 通常同值，即视频也在同一个桶。任何前缀放宽到
``{prefix}/kb/`` 或桶根都会连同正式数据一起删。脚本内置前缀断言，只接受两条暂存
前缀。

CLI
---
    # 只读巡检：现有规则、期望规则是否齐全、两条前缀的对象量与最老时间
    python deploy/scripts/cos_staging_lifecycle.py --env-file deploy/.env --check

    # 下发（幂等；先读全量再合并，不覆盖别人的规则）
    python deploy/scripts/cos_staging_lifecycle.py --env-file deploy/.env --apply --days 1

    # 在容器内执行（环境变量已在容器里，不需要 --env-file）
    docker exec -i jonex-knowledge-base python - --apply < deploy/scripts/cos_staging_lifecycle.py

退出码：0 = 成功；1 = 执行异常；2 = 参数或配置非法。
"""

from __future__ import annotations

import argparse
import datetime
import os
import re
import sys

DEFAULT_ID_PREFIX = "jonex-staging"

# 租户 ID 约束与平台一致：1–64 字符，字母/数字开头，允许 . _ -
_TENANT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# 桶列表分页单页上限
_PAGE = 1000


# --------------------------------------------------------------------------- #
# 配置装载
# --------------------------------------------------------------------------- #
def load_env_file(path: str) -> None:
    """把 KEY=VALUE 形式的 env 文件读进进程环境（已存在的环境变量优先）。"""
    if not os.path.isfile(path):
        raise SystemExit(f"env 文件不存在：{path}")
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export ") :]
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = value


def storage_ctx() -> dict:
    """读取存储配置；缺失必填项直接报错退出。"""
    backend = (os.getenv("OBJECT_STORAGE_BACKEND") or "local").strip().lower()
    prefix = (os.getenv("COS_KEY_PREFIX") or "jonex").strip("/")
    if not prefix:
        raise SystemExit("COS_KEY_PREFIX 为空，拒绝继续（前缀为空等于对整个桶生效）")

    if backend == "cos":
        required = ["COS_REGION", "COS_SECRET_ID", "COS_SECRET_KEY", "COS_BUCKET"]
    elif backend == "s3":
        required = [
            "S3_REGION",
            "S3_ACCESS_KEY_ID",
            "S3_SECRET_ACCESS_KEY",
            "S3_BUCKET",
        ]
    else:
        raise SystemExit(
            f"OBJECT_STORAGE_BACKEND={backend}：只有 cos / s3 需要生命周期规则，"
            "local 后端不在此脚本范围内"
        )

    missing = [k for k in required if not os.getenv(k)]
    if missing:
        raise SystemExit(f"缺少环境变量：{', '.join(missing)}")

    bucket = os.getenv("COS_BUCKET") if backend == "cos" else os.getenv("S3_BUCKET")
    return {"backend": backend, "prefix": prefix, "bucket": bucket}


def make_client(backend: str):
    if backend == "cos":
        from qcloud_cos import CosConfig, CosS3Client

        cfg = CosConfig(
            Region=os.environ["COS_REGION"],
            SecretId=os.environ["COS_SECRET_ID"],
            SecretKey=os.environ["COS_SECRET_KEY"],
            Scheme="https",
            Timeout=60,
        )
        return CosS3Client(cfg)

    import boto3
    from botocore.config import Config

    addressing = os.getenv("S3_ADDRESSING_STYLE") or (
        "path" if os.getenv("S3_ENDPOINT_URL") else "virtual"
    )
    return boto3.client(
        "s3",
        region_name=os.getenv("S3_REGION"),
        endpoint_url=os.getenv("S3_ENDPOINT_URL") or None,
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
        config=Config(s3={"addressing_style": addressing}, signature_version="s3v4"),
    )


# --------------------------------------------------------------------------- #
# 前缀安全断言
# --------------------------------------------------------------------------- #
def assert_safe_prefix(value: str, prefix: str) -> None:
    """只接受两条暂存前缀，且必须以 / 结尾。

    这个断言是脚本的安全边界：放宽任何一级都会命中正式文档或视频对象。
    """
    if not value.endswith("/"):
        raise SystemExit(f"规则前缀必须以 / 结尾（当前 {value!r}）")
    if ".." in value:
        raise SystemExit(f"规则前缀不得含 ..（当前 {value!r}）")
    global_ok = value == f"{prefix}/staging/"
    tenant_ok = bool(
        re.fullmatch(rf"{re.escape(prefix)}/kb/[A-Za-z0-9][A-Za-z0-9._-]*/_staging/", value)
    )
    if not (global_ok or tenant_ok):
        raise SystemExit(
            f"拒绝下发规则：前缀 {value!r} 不在允许范围内"
            f"（只允许 {prefix}/staging/ 与 {prefix}/kb/<租户>/_staging/）"
        )


# --------------------------------------------------------------------------- #
# 桶操作
# --------------------------------------------------------------------------- #
def list_tenant_dirs(client, backend: str, bucket: str, prefix: str) -> list[str]:
    """枚举 ``{prefix}/kb/`` 下一层的租户目录名。"""
    tenants: list[str] = []
    marker = ""
    base = f"{prefix}/kb/"
    while True:
        if backend == "cos":
            kw = {"Bucket": bucket, "Prefix": base, "Delimiter": "/", "MaxKeys": _PAGE}
            if marker:
                kw["Marker"] = marker
            resp = client.list_objects(**kw)
            for cp in resp.get("CommonPrefixes") or []:
                name = cp.get("Prefix", "")[len(base) :].strip("/")
                if name:
                    tenants.append(name)
            truncated = str(resp.get("IsTruncated", "")).lower() == "true"
            marker = resp.get("NextMarker") or ""
        else:
            kw = {"Bucket": bucket, "Prefix": base, "Delimiter": "/", "MaxKeys": _PAGE}
            if marker:
                kw["ContinuationToken"] = marker
            resp = client.list_objects_v2(**kw)
            for cp in resp.get("CommonPrefixes") or []:
                name = cp.get("Prefix", "")[len(base) :].strip("/")
                if name:
                    tenants.append(name)
            truncated = bool(resp.get("IsTruncated"))
            marker = resp.get("NextContinuationToken") or ""
        if not truncated or not marker:
            break
    return sorted(set(tenants))


def scan_prefix(client, backend: str, bucket: str, key_prefix: str) -> dict:
    """统计某前缀下的对象数、总体积、最老对象与「超过 1 天」的数量。"""
    count = 0
    size = 0
    oldest = None
    older_than_day = 0
    now = datetime.datetime.now(datetime.timezone.utc)
    marker = ""
    while True:
        if backend == "cos":
            kw = {"Bucket": bucket, "Prefix": key_prefix, "MaxKeys": _PAGE}
            if marker:
                kw["Marker"] = marker
            resp = client.list_objects(**kw)
            items = resp.get("Contents") or []
            truncated = str(resp.get("IsTruncated", "")).lower() == "true"
            next_marker = resp.get("NextMarker") or (items[-1]["Key"] if items else "")
        else:
            kw = {"Bucket": bucket, "Prefix": key_prefix, "MaxKeys": _PAGE}
            if marker:
                kw["ContinuationToken"] = marker
            resp = client.list_objects_v2(**kw)
            items = resp.get("Contents") or []
            truncated = bool(resp.get("IsTruncated"))
            next_marker = resp.get("NextContinuationToken") or ""

        for item in items:
            count += 1
            size += int(item.get("Size", 0))
            last = item["LastModified"]
            if isinstance(last, str):
                last_dt = datetime.datetime.fromisoformat(last.replace("Z", "+00:00"))
            else:
                last_dt = last
            if oldest is None or last_dt < oldest:
                oldest = last_dt
            if (now - last_dt).total_seconds() > 86400:
                older_than_day += 1

        if not truncated or not next_marker:
            break
        marker = next_marker
    return {
        "count": count,
        "size": size,
        "oldest": oldest,
        "older_than_day": older_than_day,
    }


def _cos_error_code(exc: Exception) -> str:
    getter = getattr(exc, "get_error_code", None)
    return getter() if callable(getter) else ""


def _s3_error_code(exc: Exception) -> str:
    return ((getattr(exc, "response", None) or {}).get("Error") or {}).get("Code", "")


def get_existing_rules(client, backend: str, bucket: str) -> list[dict]:
    """读取现有规则原始结构（不做改写，避免破坏别人的规则形态）。"""
    try:
        if backend == "cos":
            resp = client.get_bucket_lifecycle(Bucket=bucket)
            rules = resp.get("Rule") or []
        else:
            resp = client.get_bucket_lifecycle_configuration(Bucket=bucket)
            rules = resp.get("Rules") or []
    except Exception as exc:  # noqa: BLE001 - 无规则配置是正常状态
        code = _cos_error_code(exc) if backend == "cos" else _s3_error_code(exc)
        if code in ("NoSuchLifecycleConfiguration", "NoSuchLifecycle"):
            return []
        raise

    # xmltodict 可能把单条规则解析成 dict 而非 list
    if isinstance(rules, dict):
        rules = [rules]
    return list(rules)


def put_rules(client, backend: str, bucket: str, rules: list[dict]) -> None:
    if backend == "cos":
        client.put_bucket_lifecycle(Bucket=bucket, LifecycleConfiguration={"Rule": rules})
    else:
        client.put_bucket_lifecycle_configuration(
            Bucket=bucket, LifecycleConfiguration={"Rules": rules}
        )


def rule_id(rule: dict) -> str:
    return str(rule.get("ID") or rule.get("Id") or "")


def rule_prefix(rule: dict) -> str:
    filt = rule.get("Filter") or {}
    if isinstance(filt, dict) and filt.get("Prefix"):
        return str(filt["Prefix"])
    # 旧式顶层 <Prefix>
    return str(rule.get("Prefix") or "")


def rule_days(rule: dict) -> str:
    parts = []
    exp = rule.get("Expiration") or {}
    if exp.get("Days") is not None:
        parts.append(f"expire={exp['Days']}d")
    abt = rule.get("AbortIncompleteMultipartUpload") or {}
    if abt.get("DaysAfterInitiation") is not None:
        parts.append(f"abort={abt['DaysAfterInitiation']}d")
    tag = (rule.get("Filter") or {}).get("Tag") if isinstance(rule.get("Filter"), dict) else None
    if tag:
        parts.append(f"tag={tag.get('Key')}={tag.get('Value')}")
    return " ".join(parts) or "-"


# --------------------------------------------------------------------------- #
# 规则构造
# --------------------------------------------------------------------------- #
def _slug(value: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]", "-", value)
    return slug[:120]


def build_rules(
    prefix: str, tenants: list[str], days: int, id_prefix: str, abort: bool
) -> list[dict]:
    """构造本脚本管理的规则集合（COS / S3 共用同一 XML 结构）。"""
    global_prefix = f"{prefix}/staging/"
    assert_safe_prefix(global_prefix, prefix)
    rules: list[dict] = [
        {
            "ID": f"{id_prefix}-global-expire",
            "Filter": {"Prefix": global_prefix},
            "Status": "Enabled",
            "Expiration": {"Days": days},
        }
    ]
    if abort:
        # >1MB 上传走分块，中断后留下的是未完成分块，Expiration 看不到，
        # 必须由 AbortIncompleteMultipartUpload 回收。
        rules.append(
            {
                "ID": f"{id_prefix}-global-abort",
                "Filter": {"Prefix": global_prefix},
                "Status": "Enabled",
                "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": days},
            }
        )
    for tenant in tenants:
        tenant_prefix = f"{prefix}/kb/{tenant}/_staging/"
        assert_safe_prefix(tenant_prefix, prefix)
        rules.append(
            {
                "ID": f"{id_prefix}-tenant-{_slug(tenant)}",
                "Filter": {"Prefix": tenant_prefix},
                "Status": "Enabled",
                "Expiration": {"Days": days},
            }
        )
    return rules


def merge_rules(
    existing: list[dict], fresh: list[dict], id_prefix: str
) -> tuple[list[dict], list[dict]]:
    """保留非本脚本管理的规则（原样），替换本脚本管理的规则。"""
    foreign = [r for r in existing if not rule_id(r).startswith(id_prefix)]
    fresh_ids = {rule_id(r) for r in fresh}
    stale = [
        r
        for r in existing
        if rule_id(r).startswith(id_prefix) and rule_id(r) not in fresh_ids
    ]
    return foreign + fresh, stale


# --------------------------------------------------------------------------- #
# 展示
# --------------------------------------------------------------------------- #
def print_rules(title: str, rules: list[dict]) -> None:
    print(f"\n{title}（{len(rules)} 条）")
    if not rules:
        print("  （无）")
        return
    for rule in rules:
        print(
            f"  - {rule_id(rule) or '<无 ID>'}\n"
            f"      prefix={rule_prefix(rule) or '-'}  {rule_days(rule)}"
        )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="开放 API 暂存区的对象存储生命周期规则（巡检 / 下发）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="只读巡检（默认）")
    mode.add_argument("--apply", action="store_true", help="合并下发规则")
    parser.add_argument("--days", type=int, default=1, help="过期天数，默认 1")
    parser.add_argument("--tenant", action="append", default=[], help="补充租户 ID，可重复")
    parser.add_argument(
        "--id-prefix",
        default=DEFAULT_ID_PREFIX,
        help=f"规则 ID 命名空间，默认 {DEFAULT_ID_PREFIX}",
    )
    parser.add_argument(
        "--no-abort-incomplete",
        action="store_true",
        help="不配未完成分块清理规则（MinIO 等不支持该动作的兼容后端）",
    )
    parser.add_argument("--env-file", help="从文件装载环境变量（不覆盖已有变量）")
    parser.add_argument("--skip-scan", action="store_true", help="巡检时跳过对象量统计")
    args = parser.parse_args()

    if args.days < 1:
        print("--days 必须 >= 1（对象存储最小过期粒度为天）", file=sys.stderr)
        return 2

    if args.env_file:
        load_env_file(args.env_file)

    ctx = storage_ctx()
    backend, prefix, bucket = ctx["backend"], ctx["prefix"], ctx["bucket"]
    client = make_client(backend)

    print(f"backend={backend}  bucket={bucket}  prefix={prefix}  days={args.days}")

    # 租户清单
    tenants = sorted(set(list_tenant_dirs(client, backend, bucket, prefix)))
    extra = []
    for tenant in args.tenant:
        if not _TENANT_ID_RE.fullmatch(tenant):
            print(f"忽略非法租户 ID：{tenant!r}", file=sys.stderr)
            continue
        if tenant not in tenants:
            extra.append(tenant)
    if extra:
        print(f"手工补充租户（桶内暂无目录）：{', '.join(extra)}")
        tenants = sorted(set(tenants) | set(extra))
    if not tenants:
        print("⚠️ 桶内未发现任何租户目录，租户内暂存前缀将没有规则覆盖", file=sys.stderr)
    else:
        print(f"租户目录 {len(tenants)} 个：{', '.join(tenants)}")

    fresh = build_rules(prefix, tenants, args.days, args.id_prefix, not args.no_abort_incomplete)
    existing = get_existing_rules(client, backend, bucket)
    merged, stale = merge_rules(existing, fresh, args.id_prefix)

    print_rules("现有规则", existing)
    print_rules("本次下发后应存在", merged)
    if stale:
        print_rules("将移除的本脚本旧规则（对应租户已不存在）", stale)

    if not args.skip_scan:
        for label_prefix in [f"{prefix}/staging/"] + [
            f"{prefix}/kb/{t}/_staging/" for t in tenants
        ]:
            stat = scan_prefix(client, backend, bucket, label_prefix)
            oldest = stat["oldest"].isoformat() if stat["oldest"] else "-"
            print(
                f"\n[对象量] {label_prefix}\n"
                f"  count={stat['count']}  size={stat['size'] / 1048576:.1f}MB  "
                f"oldest={oldest}  >1d={stat['older_than_day']}"
            )

    if not args.apply:
        print("\n== 巡检模式，未做任何修改。加 --apply 下发 ==")
        return 0

    # 保护：枚举不到任何租户目录却已存在本脚本的租户规则时，多半是列举异常（权限、
    # 分页、前缀写错）。此时下发会把全部租户规则当 stale 删掉，拒绝执行。
    if not tenants and any(
        rule_id(r).startswith(f"{args.id_prefix}-tenant-") for r in existing
    ):
        print(
            "❌ 桶内枚举到 0 个租户目录，但已有本脚本的租户规则；疑似列举异常，拒绝下发。\n"
            "   确认租户确实已清空后再手工删除这些规则。",
            file=sys.stderr,
        )
        return 2

    put_rules(client, backend, bucket, merged)
    verify = get_existing_rules(client, backend, bucket)
    print(f"\n✅ 已下发，回读校验：{len(verify)} 条规则")
    ours = {rule_id(r) for r in fresh}
    missing = ours - {rule_id(r) for r in verify}
    if missing:
        print(f"❌ 回读缺少规则：{', '.join(sorted(missing))}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
