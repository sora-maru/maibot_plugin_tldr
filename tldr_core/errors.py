from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

class ErrorCode(str, Enum):
    PERMISSION_DENIED = "PERMISSION_DENIED"
    UNSUPPORTED = "UNSUPPORTED"
    RATE_LIMITED = "RATE_LIMITED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    INSUFFICIENT_CONTENT = "INSUFFICIENT_CONTENT"
    MODEL_FAILED = "MODEL_FAILED"

_MESSAGES = {
    ErrorCode.PERMISSION_DENIED: "没有权限读取该来源。",
    ErrorCode.UNSUPPORTED: "暂不支持该目标格式。",
    ErrorCode.RATE_LIMITED: "来源请求过于频繁，请稍后再试。",
    ErrorCode.SOURCE_UNAVAILABLE: "来源暂时不可用，请稍后再试。",
    ErrorCode.INSUFFICIENT_CONTENT: "可读取的正文不足，无法生成可靠摘要。",
    ErrorCode.MODEL_FAILED: "摘要模型暂时失败，请稍后再试。",
}

@dataclass
class TldrError(Exception):
    code: ErrorCode
    source_type: str | None = None
    stage: str | None = None
    status_code: int | None = None
    duration_ms: int | None = None
    detail: str = ""
    def __post_init__(self) -> None:
        Exception.__init__(self, self.user_message)
    @property
    def user_message(self) -> str:
        if self.code is ErrorCode.RATE_LIMITED and self.stage != "cooldown":
            return "目标平台触发频率限制或风控验证，请稍后再试；若该平台支持可选 Cookie，可在插件配置中补充。"
        if self.code is ErrorCode.PERMISSION_DENIED and self.stage == "fetch" and self.source_type in {
            "nga", "xiaohongshu", "weibo", "bilibili", "xiaoheihe",
        }:
            return "该内容需要登录或更高权限，可在插件配置中补充对应登录状态或 Cookie 后重试。"
        return _MESSAGES[self.code]
    def log_fields(self) -> dict[str, Any]:
        return {k: v for k, v in {"source_type": self.source_type, "stage": self.stage, "status_code": self.status_code, "duration_ms": self.duration_ms}.items() if v is not None}

class PermissionDenied(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.PERMISSION_DENIED, **kwargs)
class UnsupportedSource(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.UNSUPPORTED, **kwargs)
class RateLimited(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.RATE_LIMITED, **kwargs)
class SourceUnavailable(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.SOURCE_UNAVAILABLE, **kwargs)
class InsufficientContent(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.INSUFFICIENT_CONTENT, **kwargs)
class ModelFailed(TldrError):
    def __init__(self, **kwargs: Any): super().__init__(ErrorCode.MODEL_FAILED, **kwargs)
