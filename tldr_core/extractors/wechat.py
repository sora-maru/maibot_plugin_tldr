from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from typing import NamedTuple
from urllib.parse import parse_qs, urlencode

from bs4 import BeautifulSoup

from ..errors import InsufficientContent, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from ._social import DESKTOP_UA, clean, parse_target, plain_text
from .base import BaseExtractor, ExtractionRequest


class WechatTarget(NamedTuple):
    url: str

    @property
    def key(self) -> str:
        return "wechat:" + self.url.split("/s", 1)[1].lstrip("/")


def _variable(page: str, name: str) -> str:
    match = re.search(rf"\b{name}\b['\"]?\s*[:=]\s*(?:htmlDecode\(\s*)?(?:\"((?:\\.|[^\"\\])*)\"|'((?:\\.|[^'\\])*)'|([0-9]+))", page)
    if not match:
        return ""
    value = next(part for part in match.groups() if part is not None)
    value = re.sub(r"\\(?:x([0-9a-f]{2})|u([0-9a-f]{4}))", lambda item: chr(int(item[1] or item[2], 16)), value, flags=re.I)
    return clean(html.unescape(value.replace(r"\'", "'").replace(r'\"', '"').replace(r"\n", "\n")))


_PUBLISH_TIME = re.compile(
    r"\b(?:ct|create_time|create_timestamp)\b['\"]?\s*[:=]\s*"
    r"(?P<quote>['\"]?)(?P<value>[1-9][0-9]{8,10}|[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}(?::[0-9]{2})?)"
    r"(?P=quote)(?![\w.])"
)


def _published(visible: str, page: str) -> str:
    if visible and not visible.isdecimal():
        return visible
    if re.fullmatch(r"[1-9][0-9]{8,10}", visible):
        return _format_timestamp(visible)
    for match in _PUBLISH_TIME.finditer(page):
        value = match["value"]
        if value.isdecimal():
            return _format_timestamp(value)
        try:
            datetime.fromisoformat(value)
        except ValueError:
            continue
        return value
    return ""


def _format_timestamp(value: str) -> str:
    return datetime.fromtimestamp(int(value), timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _usable(text: str) -> bool:
    return re.search(r"\w(?:\W*\w){3}", text) is not None


class WechatExtractor(BaseExtractor):
    source_type = SourceType.WECHAT
    domains = {"mp.weixin.qq.com"}

    def __init__(self, http: SafeHttpClient) -> None:
        self.http = http

    @classmethod
    def normalize(cls, target: str) -> WechatTarget:
        parsed = parse_target(target, "wechat")
        if (parsed.hostname or "").rstrip(".") in cls.domains:
            path = parsed.path.removesuffix("/")
            if re.fullmatch(r"/s/[A-Za-z0-9_-]+", path):
                return WechatTarget("https://mp.weixin.qq.com" + path)
            if path == "/s":
                query = parse_qs(parsed.query)
                fields = ("__biz", "mid", "idx", "sn")
                if all(len(query.get(name, [])) == 1 for name in fields):
                    return WechatTarget("https://mp.weixin.qq.com/s?" + urlencode([(name, query[name][0]) for name in fields]))
        raise UnsupportedSource(source_type="wechat", stage="route")

    async def extract(self, ctx, request: ExtractionRequest) -> ExtractedContent:
        target = self.normalize(request.target)
        response = await self.http.fetch(
            target.url, headers={"User-Agent": DESKTOP_UA, "Accept-Language": "zh-CN,zh;q=0.9"},
            max_response_bytes=10 * 1024 * 1024, max_decompressed_bytes=16 * 1024 * 1024,
        )
        status = int(response.get("status", 200))
        page = response.get("body", b"").decode("utf-8", "replace")
        if status in (403, 429) or "wappoc_appmsgcaptcha" in response.get("url", ""):
            raise RateLimited(source_type="wechat", stage="fetch", status_code=status)
        if status >= 400:
            raise SourceUnavailable(source_type="wechat", stage="fetch", status_code=status)
        soup = BeautifulSoup(page, "html.parser")
        root = soup.select_one("#js_content")
        body = clean(html.unescape(plain_text(root)).replace("\xa0", " ")) if root else ""
        partial = not _usable(body)
        if partial:
            if any(marker in page for marker in ("环境异常", "wappoc_appmsgcaptcha", "访问过于频繁", "访问频繁")):
                raise RateLimited(source_type="wechat", stage="fetch")
            if any(marker in page for marker in ("该内容已被发布者删除", "此内容因违规无法查看", "内容已被删除", "该内容已被删除")):
                raise SourceUnavailable(source_type="wechat", stage="fetch")

        def field(selector: str) -> str:
            node = soup.select_one(selector)
            return clean(str(node.get("content") or node.get_text())) if node else ""

        title = field("#activity-name") or field('meta[property="og:title"]') or _variable(page, "msg_title")
        author = field("#js_name") or field("#profileBt") or _variable(page, "nickname")
        published = _published(field("#publish_time"), page)
        if partial:
            body = field('meta[property="og:description"]')
            if not _usable(body):
                body = _variable(page, "msg_desc")
            if not _usable(body) and root:
                body = "\n".join(clean(image.get("alt", "")) for image in root.find_all("img"))
        if not _usable(body):
            raise InsufficientContent(source_type="wechat", stage="extract")
        lines = [f"公众号：{author}" if author else "", f"发布时间：{published}" if published else "", body]
        return ExtractedContent(
            source_type=self.source_type, source_key=target.key, source_url=target.url,
            title=title or "微信公众号文章", text="\n".join(filter(None, lines)), partial=partial,
            coverage_note="未读到文章正文，仅依据描述或配图说明" if partial else "",
        )
