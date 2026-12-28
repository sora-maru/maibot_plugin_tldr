from __future__ import annotations

import re
import time
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urljoin, urlsplit

from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient, validate_public_url
from ..models import ExtractedContent, SourceType
from ._social import MOBILE_UA, api_json, mapping, parse_target, plain_text
from .base import BaseExtractor, ExtractionRequest


class WeiboTarget(NamedTuple):
    kind: str
    identifier: str

    @property
    def key(self) -> str:
        return f"weibo:{self.kind}:{self.identifier}"

    @property
    def url(self) -> str:
        if self.kind == "article":
            return f"https://weibo.com/ttarticle/p/show?id={self.identifier}"
        if self.kind == "short":
            return f"https://mapp.api.weibo.cn/fx/{self.identifier}.html"
        return f"https://m.weibo.cn/detail/{self.identifier}"


class WeiboExtractor(BaseExtractor):
    source_type = SourceType.WEIBO
    domains = {"weibo.com", "weibo.cn"}

    def __init__(self, http: SafeHttpClient, *, settings: Any = None) -> None:
        self.http = http
        self.settings = settings

    @staticmethod
    def cookie_value(settings) -> str:
        value = str(getattr(settings, "weibo_cookie", "") or "")
        return value.strip() if "\r" not in value and "\n" not in value else ""

    @staticmethod
    def normalize(target: str) -> WeiboTarget:
        parsed = parse_target(target, "weibo")
        host = (parsed.hostname or "").rstrip(".")
        path = parsed.path.removesuffix("/")
        query = parse_qs(parsed.query)
        if host in {"weibo.com", "www.weibo.com", "m.weibo.cn"}:
            if match := re.fullmatch(r"/[0-9]+/([A-Za-z0-9]+)", path):
                return WeiboTarget("status", match[1])
        if host in {"m.weibo.cn", "weibo.cn"}:
            if match := re.fullmatch(r"/(?:status|detail)/([A-Za-z0-9]+)", path):
                return WeiboTarget("status", match[1])
        if host in {"weibo.com", "www.weibo.com"}:
            mid = query.get("mid", [""])[0]
            if re.fullmatch(r"/tv/show/[0-9]+:[0-9]+", path) and re.fullmatch(r"[0-9]+", mid):
                return WeiboTarget("status", mid)
            if path in {"/ttarticle/p/show", "/ttarticle/x/m/show"}:
                if path == "/ttarticle/x/m/show":
                    query = parse_qs(parsed.fragment.lstrip("/"))
                identifier = query.get("id", [""])[0]
                if re.fullmatch(r"[0-9]+", identifier):
                    return WeiboTarget("article", identifier)
        if host == "card.weibo.com" and (match := re.fullmatch(r"/article/m/show/id/([0-9]+)", path)):
            return WeiboTarget("article", match[1])
        if host == "mapp.api.weibo.cn" and (match := re.fullmatch(r"/fx/([A-Za-z0-9_-]+)\.html", path)):
            return WeiboTarget("short", match[1])
        raise UnsupportedSource(source_type="weibo", stage="route")

    async def _resolve(self, target: WeiboTarget) -> WeiboTarget:
        response = await self.http.fetch(target.url, headers={"User-Agent": MOBILE_UA}, follow_redirects=False)
        if int(response.get("status", 200)) == 429:
            raise RateLimited(source_type="weibo", stage="redirect", status_code=429)
        location = response.get("redirect_url") or response["headers"].get("location")
        if not location or not 300 <= int(response.get("status", 200)) < 400:
            raise SourceUnavailable(source_type="weibo", stage="redirect")
        url = urljoin(target.url, location)
        validate_public_url(url)
        resolved = self.normalize(url)
        if resolved.kind == "short":
            raise UnsupportedSource(source_type="weibo", stage="redirect")
        return resolved

    async def _request(self, url: str, cookie: str, referer: str) -> dict:
        headers = {"User-Agent": MOBILE_UA, "Accept": "application/json, text/plain, */*", "Referer": referer}
        if urlsplit(url).hostname == "m.weibo.cn":
            headers.update({
                "Origin": "https://m.weibo.cn", "X-Requested-With": "XMLHttpRequest", "MWeibo-Pwa": "1",
                "Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty",
            })
        if cookie and urlsplit(url).netloc in {"m.weibo.cn", "card.weibo.com"}:
            headers["Cookie"] = cookie
        response = await self.http.fetch(url, headers=headers, follow_redirects=False)
        status = int(response.get("status", 200))
        if 300 <= status < 400:
            raise RateLimited(source_type="weibo", stage="fetch", status_code=status)
        if status == 401:
            raise PermissionDenied(source_type="weibo", stage="fetch", status_code=status)
        payload = api_json(response, "weibo")
        if urlsplit(url).path == "/statuses/show" and "ok" not in payload:
            raise SourceUnavailable(source_type="weibo", stage="fetch")
        if str(payload.get("ok", 1)) != "1" or not isinstance(payload.get("data"), dict):
            raise SourceUnavailable(source_type="weibo", stage="fetch")
        return payload["data"]

    async def _status_text(self, data: dict, cookie: str, referer: str) -> tuple[str, bool]:
        text = data.get("longTextContent") or data.get("text") or ""
        partial = bool(data.get("isLongText") and not data.get("longTextContent"))
        identifier = str(data.get("id") or "")
        if partial and re.fullmatch(r"[0-9A-Za-z]+", identifier):
            try:
                extended = await self._request(f"https://m.weibo.cn/statuses/extend?id={identifier}", cookie, referer)
                if full := plain_text(str(extended.get("longTextContent") or "")):
                    return full, False
            except (SourceUnavailable, RateLimited):
                pass
        return plain_text(str(text)), partial

    async def extract(self, ctx, request: ExtractionRequest) -> ExtractedContent:
        target = self.normalize(request.target)
        if target.kind == "short":
            target = await self._resolve(target)
        cookie = self.cookie_value(self.settings or getattr(getattr(ctx, "config", None), "sources", None))
        timestamp = int(time.time() * 1000)
        partial = False
        if target.kind == "article":
            url = f"https://card.weibo.com/article/m/aj/detail?id={target.identifier}&_t={timestamp}"
            data = await self._request(url, cookie, "https://weibo.com/")
            title = data.get("title") or "微博头条文章"
            author = mapping(data.get("userinfo")).get("screen_name")
            published = data.get("create_at")
            body = plain_text(str(data.get("content") or ""))
            stats = ""
        else:
            url = f"https://m.weibo.cn/statuses/show?id={target.identifier}&_={timestamp}"
            data = await self._request(url, cookie, target.url)
            author = mapping(data.get("user")).get("screen_name")
            title = f"{author}的微博" if author else "微博正文"
            published = data.get("created_at")
            body, partial = await self._status_text(data, cookie, target.url)
            original = mapping(data.get("retweeted_status"))
            if original:
                name = mapping(original.get("user")).get("screen_name") or "未知作者"
                original_text, incomplete = await self._status_text(original, cookie, target.url)
                if original_text:
                    body += f"\n转发原微博（{name}）：\n{original_text}"
                partial = partial or incomplete or not original_text
            stats = "，".join(f"{label}：{data[key]}" for key, label in (
                ("reposts_count", "转发"), ("comments_count", "评论"), ("attitudes_count", "点赞"),
            ) if key in data)
        if not re.search(r"\w", body):
            raise InsufficientContent(source_type="weibo", stage="extract")
        lines = [f"作者：{author}" if author else "", f"发布时间：{published}" if published else "", body, stats]
        return ExtractedContent(
            source_type=self.source_type, source_key=target.key, source_url=target.url, title=str(title),
            text="\n".join(filter(None, lines)), partial=partial, coverage_note="长微博或原微博未能完整读取" if partial else "",
        )
