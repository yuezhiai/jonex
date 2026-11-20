"""JonexAnything 错误层次。

自包含项目，不依赖平台的 JonexException。平台侧适配器（P3）负责把这里
的错误映射到平台契约。
"""

from __future__ import annotations


class AppError(Exception):
    """所有领域错误的基类。"""

    status_code: int = 500
    code: str = "internal_error"

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


class ValidationError(AppError):
    status_code = 400
    code = "validation_error"


class AuthError(AppError):
    status_code = 401
    code = "unauthorized"


class TenantError(AppError):
    status_code = 400
    code = "invalid_tenant"


class FileSourceParseError(ValidationError):
    """锚点串解不开（外部形状 / 畸形段 / 类型不对）。

    **必须与普通 `ValidationError` 区分开**：写回通道要软处理的只有这一种
    （外部数据不可控，跳过 + 计数 + 告警）。而「补丁键名写错」是**调用方代码 bug**，
    抛普通 `ValidationError`、原样冒出去 —— 两者共用一个 except 的话，P3b 把
    `aext` 写成 `ext` 会静默降级成「外部锚点串问题」，那行锚点永远改不动、
    排查方向还被指错。
    """

    code = "file_source_unparsable"


class UnsupportedMediaError(ValidationError):
    """媒体格式在引擎侧不受支持（非 mp4 系视频：avi/flv/wmv/mpg/mpeg）。

    是 `ValidationError` 的子类**而不是** `ExternalServiceError`：拒绝发生在外呼
    **之前**、不依赖任何外部服务 —— 400 系（请求带的这个文件不支持）与 502 系
    （对面坏了）在任务行上必须一望可辨（同 `FileSourceParseError` 与普通
    ValidationError 分离的纪律）。`code` 独立：运维要能 grep 出「又是一次 avi
    上传」vs「真的解析失败」。
    """

    code = "unsupported_media"


class ExternalServiceError(AppError):
    """外部服务（取件 / MinerU）返回了不可用的结果。

    502 而不是 500：责任在对面，不在本服务 —— 这个区分在排查时最有用的一条信息。
    """

    status_code = 502
    code = "upstream_error"


class FetchError(ExternalServiceError):
    """取原始文件失败（URL 过期 / 超限 / 网络错误）。"""

    code = "fetch_failed"


class NotFoundError(AppError):
    """资源不存在 —— 跨租户与不存在同形（不泄露存在性，design §4.2）。"""

    status_code = 404
    code = "not_found"


class ConflictError(AppError):
    """资源当前状态与请求冲突（如：破坏性操作未带显式确认）。

    409 而不是 400：请求本身合法，拒绝的理由是**当前状态**（重跑会毁掉既有产物）——
    提示里给出解除方式（显式确认），状态一变同一请求即可通过。
    """

    status_code = 409
    code = "conflict"
