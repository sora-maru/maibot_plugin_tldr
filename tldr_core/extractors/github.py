from typing import TYPE_CHECKING

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, ExtractorNotReady

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class GitHubExtractor(BaseExtractor):
    """预留公开仓库的说明、语言统计和最新正式发布解析。"""

    source_type = SourceType.GITHUB

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        raise ExtractorNotReady(self.__doc__)
