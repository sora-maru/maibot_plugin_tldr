from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from bs4 import BeautifulSoup

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, context_value
from ..errors import InsufficientContent, PermissionDenied, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class WebExtractor(BaseExtractor):
    """预留公开网页安全获取、正文提取和去噪。"""

    source_type = SourceType.WEB

    def __init__(self, http_client: SafeHttpClient | None = None) -> None:
        self.http = http_client or SafeHttpClient()

    @staticmethod
    def _canonical(url: str) -> str:
        p = urlsplit(url)
        query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                 if not (k.lower().startswith(("utm_", "fbclid", "gclid", "mc_")))]
        return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/", urlencode(query), ""))

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        response = await self.http.fetch(request.target)
        if not isinstance(response, dict): raise SourceUnavailable(source_type="web", stage="fetch")
        status = int(response.get("status", 200))
        if status in (401, 403): raise PermissionDenied(source_type="web", stage="fetch", status_code=status)
        if status >= 400: raise SourceUnavailable(source_type="web", stage="fetch", status_code=status)
        content_type = str(response.get("content_type", response.get("headers", {}).get("Content-Type", ""))).lower()
        body = response.get("body", b"")
        if isinstance(body, bytes):
            if "html" not in content_type and "text/plain" not in content_type: raise UnsupportedSource(source_type="web", stage="content", status_code=status)
            body = body.decode("utf-8", "replace")
        final_url = str(response.get("url") or request.target)
        if "text/plain" in content_type:
            lines = [line.strip() for line in str(body).splitlines() if line.strip()]
            title = lines[0][:200] if lines else "网页"
            text = "\n".join(lines)
            if len(text) < 40 or len(lines) <= 1:
                raise InsufficientContent(source_type="web", stage="extract")
            canonical = self._canonical(final_url)
            return ExtractedContent(source_type=SourceType.WEB, source_key=canonical, title=title, text=text[:500000], source_url=canonical)
        soup = BeautifulSoup(str(body), "html.parser")
        title_tag = soup.select_one("title") or soup.select_one("meta[property='og:title']") or soup.select_one("meta[name='twitter:title']")
        title = title_tag.get("content", "") if title_tag and title_tag.name == "meta" else (title_tag.get_text(" ", strip=True) if title_tag else "")
        for tag in soup.select("script,style,nav,header,footer,aside,form,advertisement,.ad,.ads,.advert"):
            tag.decompose()
        main = soup.select_one("main, article") or soup.body or soup
        for tag in main.select("nav,header,footer,aside,form"): tag.decompose()
        blocks = [node.get_text(" ", strip=True) for node in main.select("h1,h2,h3,h4,h5,h6,p,li,pre,blockquote")]
        blocks = [x for x in blocks if len(x) >= 2]
        if not title: title = (blocks[0] if blocks else "网页")[:200]
        text = "\n".join(blocks)
        if len(text.strip()) < 40 or (len(blocks) <= 1 and len(text) < 120): raise InsufficientContent(source_type="web", stage="extract")
        canonical = self._canonical(final_url)
        return ExtractedContent(source_type=SourceType.WEB, source_key=canonical, title=title[:200], text=text[:500000], source_url=canonical)
