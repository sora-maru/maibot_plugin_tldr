from typing import TYPE_CHECKING

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, ExtractorNotReady

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class BilibiliExtractor(BaseExtractor):
    """预留视频编号、短链与分集归一化，优先字幕，简介与热评兜底。"""

    source_type = SourceType.BILIBILI

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        raise ExtractorNotReady(self.__doc__)
