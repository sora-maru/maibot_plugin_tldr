from typing import TYPE_CHECKING

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, ExtractorNotReady

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class WebExtractor(BaseExtractor):
    """预留公开网页安全获取、正文提取和去噪。"""

    source_type = SourceType.WEB

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        raise ExtractorNotReady(self.__doc__)
