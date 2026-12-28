from typing import TYPE_CHECKING, Any
import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from bs4 import BeautifulSoup

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest, context_value
from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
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

    @staticmethod
    def _decode_body(body: bytes, content_type: str) -> str:
        charset_match = re.search(r"(?:^|;)\s*charset\s*=\s*['\"]?([^;\s'\"]+)", content_type, re.I)
        charset = charset_match.group(1) if charset_match else None
        if not charset:
            head = body[:4096].decode("ascii", "ignore")
            meta_match = re.search(r"<meta[^>]+charset\s*=\s*['\"]?([^\"'\s/>]+)", head, re.I)
            charset = meta_match.group(1) if meta_match else "utf-8"
        try:
            return body.decode(charset, "replace")
        except (LookupError, UnicodeError):
            return body.decode("utf-8", "replace")

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        response = await self.http.fetch(request.target)
        if not isinstance(response, dict): raise SourceUnavailable(source_type="web", stage="fetch")
        status = int(response.get("status", 200))
        if status == 429:
            raise RateLimited(source_type="web", stage="fetch", status_code=status)
        if status in (401, 403): raise PermissionDenied(source_type="web", stage="fetch", status_code=status)
        if status >= 400: raise SourceUnavailable(source_type="web", stage="fetch", status_code=status)
        response_headers = response.get("headers", {})
        content_type = str(response.get("content_type") or next((value for key, value in response_headers.items() if str(key).lower() == "content-type"), "")).lower()
        body = response.get("body", b"")
        if isinstance(body, bytes):
            if "html" not in content_type and "text/plain" not in content_type: raise UnsupportedSource(source_type="web", stage="content", status_code=status)
            body = self._decode_body(body, content_type)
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
