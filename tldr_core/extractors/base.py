from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from ..models import ExtractedContent, SourceType

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


@dataclass(frozen=True)
class ExtractionRequest:
    """由入口构建的来源请求；聊天流必须来自可信宿主上下文。"""

    target: str
    stream_id: str = ""
    message_limit: int = 80
    window_minutes: int = 60


class ExtractorNotReady(NotImplementedError):
    """来源抽取器尚未接入。"""


class BaseExtractor(ABC):
    source_type: ClassVar[SourceType]

    @abstractmethod
    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        """生成带来源和覆盖标记的文档，不调用模型或发送消息。"""
