from typing import TYPE_CHECKING

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, ExtractorNotReady

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class ChatExtractor(BaseExtractor):
    """预留当前已授权群聊的限量查询和消息格式化。"""

    source_type = SourceType.CHAT

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        raise ExtractorNotReady(self.__doc__)
