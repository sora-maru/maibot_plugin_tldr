from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class BilibiliExtractor(BaseExtractor):
    source_type = SourceType.BILIBILI
    supported_hosts = {"bilibili.com", "b23.tv", "bili2233.cn"}
    _headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", "Referer": "https://www.bilibili.com/"}

    def __init__(self, http_client: SafeHttpClient | None = None) -> None:
        self.http = http_client or SafeHttpClient()

    @classmethod
    def normalize(cls, target: str) -> tuple[str, str, str]:
        value = target.strip()
        parsed = urlsplit(value if "://" in value else f"https://www.bilibili.com/video/{value}")
        match = re.search(r"(BV[A-Za-z0-9]+|av\d+)", parsed.path)
        if not match:
            if (parsed.hostname or "").lower().rstrip(".") in {"b23.tv", "bili2233.cn"}:
                return "short", "1", value
            raise UnsupportedSource(source_type="bilibili", stage="route")
        raw_id = match.group(1)
        video_id = raw_id if raw_id.startswith("BV") else raw_id.lower()
        page = parse_qs(parsed.query).get("p", ["1"])[0]
        return video_id, page, f"https://www.bilibili.com/video/{video_id}?p={page}"

    @staticmethod
    def _json(response: dict[str, Any]) -> dict[str, Any]:
        data = response.get("json")
        if isinstance(data, dict):
            return data
        import json
        try:
            return json.loads(response.get("body", b"{}"))
        except Exception:
            return {}

    async def _api(self, url: str) -> dict[str, Any]:
        response = await self.http.fetch(url, headers={**self._headers, "Accept": "application/json"})
        if int(response.get("status", 200)) == 429:
            raise RateLimited(source_type="bilibili", stage="api", status_code=429)
        data = self._json(response)
        code = int(data.get("code", 0))
        if code in {-412, -509}:
            raise RateLimited(source_type="bilibili", stage="api", status_code=code)
        if code == -101:
            raise PermissionDenied(source_type="bilibili", stage="api", status_code=code)
        if code in {-404, 62002}:
            raise SourceUnavailable(source_type="bilibili", stage="api", status_code=code)
        if code != 0:
            raise SourceUnavailable(source_type="bilibili", stage="api", status_code=code)
        return data.get("data") or {}

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        video_id, page, canonical = self.normalize(request.target)
        if video_id == "short":
            short = urlsplit(request.target)
            query = urlencode({"p": parse_qs(short.query).get("p", ["1"])[0]}) if "p" in parse_qs(short.query) else ""
            short_url = urlunsplit((short.scheme, short.netloc, short.path or "/", query, ""))
            response = await self.http.fetch(short_url, headers=self._headers)
            final_url = str(response.get("url", ""))
            parsed = urlsplit(final_url)
            if (parsed.hostname or "").lower().rstrip(".") not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"} or not parsed.path.startswith("/video/"):
                raise UnsupportedSource(source_type="bilibili", stage="redirect")
            video_id, page, canonical = self.normalize(final_url)
        query = f"bvid={quote(video_id)}" if video_id.startswith("BV") else f"aid={quote(video_id[2:])}"
        detail = await self._api(f"https://api.bilibili.com/x/web-interface/view?{query}")
        pages = detail.get("pages") or []
        index = int(page) - 1
        if index < 0 or index >= max(len(pages), 1):
            raise UnsupportedSource(source_type="bilibili", stage="page")
        selected = pages[index] if pages else detail
        cid = str(selected.get("cid") or detail.get("cid") or "")
        title = str(detail.get("title") or video_id)
        player = await self._api(f"https://api.bilibili.com/x/player/v2?{query}&cid={quote(cid)}") if cid else {}
        subtitles = ((player.get("subtitle") or {}).get("subtitles") if isinstance(player, dict) else None) or []
        chosen = next((item for item in subtitles if str(item.get("lan", "")).lower() in {"zh-cn", "ai-zh", "zh-hans", "zh-hant", "zh"}), None)
        chosen = chosen or next((item for item in subtitles if item.get("subtitle_url")), None)
        text = ""
        if chosen and chosen.get("subtitle_url"):
            subtitle_url = str(chosen["subtitle_url"])
            if subtitle_url.startswith("//"):
                subtitle_url = "https:" + subtitle_url
            subtitle_data = self._json(await self.http.fetch(subtitle_url, headers=self._headers))
            body = subtitle_data.get("body") or []
            text = "\n".join(f"[{float(item.get('from', 0)):05.1f}s] {item.get('content', '')}" for item in body if isinstance(item, dict))
        partial = False
        note = ""
        if not text.strip():
            desc = str(detail.get("desc") or "").strip()
            comments = ""
            try:
                reply = await self._api(f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={detail.get('aid', '')}&mode=3&ps=5")
                comments = "\n".join(str(item.get("content", {}).get("message", "")) for item in (reply.get("replies") or [])[:5])
            except (SourceUnavailable, RateLimited, PermissionDenied):
                comments = ""
            text = desc
            if comments:
                text += "\n以下热门评论仅代表观众观点，非视频实录证据：\n" + comments
            partial = True
            note = "未读取视频内容，仅依据简介／评论"
        if len(text.strip()) < 10:
            raise InsufficientContent(source_type="bilibili", stage="extract")
        return ExtractedContent(source_type=SourceType.BILIBILI, source_key=f"{video_id}:p{page}:cid{cid}", title=title, text=text, source_url=canonical, partial=partial, coverage_note=note)
