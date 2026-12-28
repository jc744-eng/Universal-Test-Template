"""v3.2 统一异常类型（全部兼容 ValueError 旧接口）。"""


class ConfigError(ValueError):
    """配置缺失、格式错误或互相矛盾。"""

    def __init__(self, message, *, field="", kind="config"):
        super().__init__(message)
        self.field = field
        self.kind = kind


class PromptBudgetError(ValueError):
    """提示词超过字符或 token 预算；禁止静默截断。"""

    def __init__(self, message, *, chars=0, max_chars=0, estimated_tokens=None, detail=None):
        super().__init__(message)
        self.chars = chars
        self.max_chars = max_chars
        self.estimated_tokens = estimated_tokens
        self.detail = detail or {}


class ModelReplyTooLargeError(ValueError):
    """模型回复（原始 HTTP 响应字节数）超过大小限制。

    在 HTTP 响应读取层按累计原始字节数即时判定；超限时立即关闭响应并抛出本异常。
    该错误不代表网络故障，不应自动重试。
    """

    def __init__(self, message, *, max_bytes=0, received_bytes=0):
        super().__init__(message)
        self.kind = "reply_too_large"
        self.max_bytes = int(max_bytes or 0)
        self.received_bytes = int(received_bytes or 0)
        self.retryable = False
        self.ambiguous = False


class ModelCallError(ValueError):
    """模型调用失败的统一结构化异常。

    kind: config / http_400 / http_401 / http_403 / http_404 / http_413 / http_422 /
          http_429 / quota_exhausted / http_5xx / timeout / remote_disconnected /
          unexpected_eof / stream_interrupted / connection / tls / non_json /
          truncated / reply_too_large / unknown
    ambiguous=True 表示请求已发出但服务端是否受理/计费无法确认，默认不自动重发。
    """

    def __init__(self, message, *, kind="unknown", http_status=None, retryable=False,
                 ambiguous=False, attempts=0, recovery_status="", cause=None,
                 call_log=None, response_saved=None):
        super().__init__(message)
        self.kind = kind
        self.http_status = http_status
        self.retryable = bool(retryable)
        self.ambiguous = bool(ambiguous)
        self.attempts = attempts
        self.recovery_status = recovery_status
        self.call_log = call_log
        self.response_saved = response_saved
        self.cause = cause

    def to_dict(self):
        return {
            "kind": self.kind,
            "http_status": self.http_status,
            "retryable": self.retryable,
            "ambiguous": self.ambiguous,
            "attempts": self.attempts,
            "recovery_status": self.recovery_status,
            "response_saved": self.response_saved,
            "message": str(self),
        }


class ModelOutputError(ValueError):
    """模型成功返回但正文无法解析为合法测试代码（与网络故障区分）。"""

    def __init__(self, message, *, kind="invalid_tests", raw_path="", detail=""):
        super().__init__(message)
        self.kind = kind
        self.raw_path = raw_path
        self.detail = detail
