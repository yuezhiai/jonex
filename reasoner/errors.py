"""reasoner 服务自己的异常类型。

继承 `JonexException` 以复用统一的错误响应信封与全局异常处理器。
错误码沿用平台既有区间（1001 / 5001 等）；**不新增全局错误码**，
避免和 `jonex_core/common/messages/*.yaml` 的语言包编号产生空洞。

HTTP 状态码按契约固定：
- 413：制品超过硬上限（100 MiB）；
- 422：规模超限（类/公理数）或契约 major 不支持；
- 404：MinIO 制品不存在；
- 503：引擎不可用 / API Key 未配置。
"""
from jonex_core.common.exceptions import JonexException, ServiceUnavailableError


class ReasonerError(JonexException):
    code = 1001
    status_code = 400
    default_message = "reasoner 请求无效"


class PayloadTooLarge(ReasonerError):
    code = 1001
    status_code = 413
    default_message = "TBox 制品超过大小上限"


class ResourceLimitExceeded(ReasonerError):
    code = 1001
    status_code = 422
    default_message = "TBox 规模超过上限"


class UnsupportedContractVersion(ReasonerError):
    code = 1001
    status_code = 422
    default_message = "不支持的契约 major 版本"


class ArtifactIntegrityError(ReasonerError):
    code = 1001
    status_code = 422
    default_message = "制品哈希与 manifest 声明不一致"


class ArtifactNotFound(ReasonerError):
    code = 1002
    status_code = 404
    default_message = "制品不存在"


class EngineUnavailable(ServiceUnavailableError):
    """引擎不可用/超时。

    继承 `ServiceUnavailableError`（5xxx / `ServiceError`）而不是 `ReasonerError`：
    worker 用 `except ServiceError` 统一判定「可重试的上游故障」，
    超时再通过 `details["kind"]="timeout"` 细分为毒任务。
    """

    default_message = "推理引擎暂不可用"


class UnknownEngine(ReasonerError):
    code = 1001
    status_code = 422
    default_message = "未知的推理引擎"


class GuardRejected(ReasonerError):
    """能力守卫拒绝：不能创建/执行编译作业。"""

    code = 1001
    status_code = 422
    default_message = "TBox 含守卫拒绝的构造，不能编译"


__all__ = [
    "ArtifactIntegrityError",
    "ArtifactNotFound",
    "EngineUnavailable",
    "GuardRejected",
    "PayloadTooLarge",
    "ReasonerError",
    "ResourceLimitExceeded",
    "UnknownEngine",
    "UnsupportedContractVersion",
]
