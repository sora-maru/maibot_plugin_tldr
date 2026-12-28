from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from itertools import zip_longest
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from bs4 import BeautifulSoup, Tag

from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest

KEY_STR = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"
_WEB_PARAMS = {
    "app": "heybox", "os_type": "web", "x_app": "heybox_website", "x_client_type": "web",
    "x_os_type": "Windows", "x_client_version": "", "client_type": "web", "web_version": "3.0", "version": "999.0.4",
}
_VIEW = "/bbs/app/link/web/view"
_TREE = "/bbs/app/link/tree"


def _map_chars(value: str, alphabet: str = KEY_STR) -> str:
    return "".join(alphabet[ord(char) % len(alphabet)] for char in value)


def _checksum(suffix: bytes) -> int:
    def double(value: int) -> int:
        return (value << 1) ^ (0x11B if value & 0x80 else 0)

    mixed = [0] * 4
    for index, value in enumerate(suffix[:4]):
        twice = double(value)
        four = double(twice)
        sixteen = double(double(four))
        mixed[index] ^= sixteen ^ value
        mixed[(index + 1) % 4] ^= twice ^ value
        mixed[(index + 2) % 4] ^= four ^ twice
        mixed[(index + 3) % 4] ^= sixteen ^ four
    return (sum(mixed) + sum(suffix[4:])) % 100


def get_hkey(path: str, timestamp: int, nonce: str) -> str:
    normalized = "/" + "/".join(filter(None, path.split("/"))) + "/"
    parts = _map_chars(str(timestamp), KEY_STR[:-2]), _map_chars(normalized), _map_chars(nonce)
    interleaved = "".join("".join(group) for group in zip_longest(*parts, fillvalue=""))
    digest = hashlib.md5(interleaved[:20].encode(), usedforsecurity=False).hexdigest()
    return _map_chars(digest[:5], KEY_STR[:-4]) + f"{_checksum(digest[-6:].encode()):02d}"


def _clean(value: str) -> str:
    return re.sub(r"\[cube_[^\]]*\]", "", value).strip()


def _text(node: Tag | None) -> str:
    return _clean(node.get_text(" ", strip=True)) if node else ""


def _article(node: Tag | None) -> str:
    if not node:
        return ""
    for hidden in node.select("script, style, noscript, template"):
        hidden.decompose()
    for image in node.select("img[data-description]"):
        caption = _clean(str(image.get("data-description", "")))
        image.replace_with(f"\n配图说明：{caption}\n" if caption else "")
    for element in node.select("br, p, div, h1, h2, h3, h4, h5, h6, li, blockquote, figure"):
        if element.name != "br":
            element.insert_before("\n")
        element.insert_after("\n")
    return "\n".join(line.strip() for line in _clean(node.get_text()).splitlines() if line.strip())


def _blocks(value: Any, depth: int = 0) -> str:
    if depth > 10:
        return ""
    if isinstance(value, str):
        if value.lstrip().startswith(("[", "{")):
            try:
                decoded = json.loads(value)
            except ValueError:
                pass
            else:
                return _blocks(decoded, depth + 1)
        return _article(BeautifulSoup(value, "html.parser")) if "<" in value else _clean(value)
    if isinstance(value, list):
        return "\n".join(filter(None, (_blocks(item, depth + 1) for item in value)))
    if not isinstance(value, dict):
        return ""
    kind = value.get("type")
    if kind in ("img", "image", "video"):
        caption = _blocks(value.get("description") or value.get("desc") or value.get("text") or value.get("title"), depth + 1)
        if not caption:
            return ""
        return ("视频说明：" if kind == "video" else "配图说明：") + caption
    for key in ("blocks", "text", "content", "html", "data"):
        if value.get(key):
            return _blocks(value[key], depth + 1)
    return ""


def _name(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("username") or value.get("name") or value.get("topic_name")
    return _clean(value) if isinstance(value, str) else ""


def _comments(groups: Any) -> list[str]:
    comments = []
    if not isinstance(groups, list):
        return comments
    for group in groups:
        if not isinstance(group, dict):
            continue
        comment = group.get("comment", group)
        if isinstance(comment, list):
            comment = comment[0] if comment else None
        if not isinstance(comment, dict):
            continue
        text = _blocks(comment.get("text") or comment.get("content"))
        if text:
            comments.append(f"- {_name(comment.get('user')) or '匿名'}：{text}")
        if len(comments) == 5:
            break
    return comments


class XiaoheiheExtractor(BaseExtractor):
    source_type = SourceType.XIAOHEIHE

    def __init__(self, http_client: SafeHttpClient | None = None, *, settings: Any = None) -> None:
        self.http = http_client or SafeHttpClient()
        self.settings = settings

    @staticmethod
    def normalize(target: str) -> tuple[str, str]:
        parsed = urlsplit(target if "://" in target else "https://" + target)
        host = (parsed.hostname or "").rstrip(".")
        path = parsed.path.rstrip("/")
        link_id = ""
        if parsed.scheme in ("http", "https") and parsed.username is None:
            web_host = host in ("xiaoheihe.cn", "www.xiaoheihe.cn", "m.xiaoheihe.cn")
            if (web_host and path == "/bbs/post_share") or (
                host == "api.xiaoheihe.cn" and path in ("/v3/bbs/app/api/web/share", _VIEW)
            ):
                values = parse_qs(parsed.query, keep_blank_values=True).get("link_id", [])
                if len(values) == 1:
                    link_id = values[0]
            elif web_host:
                match = re.fullmatch(r"/(?:app/)?bbs/link/([^/]+)", path)
                if match:
                    link_id = match[1]
            elif host == "api.xiaoheihe.cn" and path.startswith("/maxnews/app/share/detail/"):
                link_id = path.removeprefix("/maxnews/app/share/detail/")
        if not re.fullmatch(r"[0-9a-fA-F]{5,}", link_id):
            raise UnsupportedSource(source_type="xiaoheihe", stage="route")
        return link_id, f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}"

    @staticmethod
    def token_value(settings: Any) -> str:
        raw = getattr(settings, "xiaoheihe_token", "") or ""
        token = re.split(r"[;\r\n]", raw.strip(), maxsplit=1)[0].removeprefix("x_xhh_tokenid=").strip()
        return token if token.isascii() and token.isprintable() and not re.search(r'[ ",;\\]', token) else ""

    async def _request(self, path: str, link_id: str, token: str = "") -> str | dict:
        timestamp = int(time.time())
        nonce = secrets.token_hex(16).upper()
        params = dict(_WEB_PARAMS, link_id=link_id, hkey=get_hkey(path, timestamp, nonce), _time=str(timestamp), nonce=nonce)
        headers = {}
        if path == _VIEW:
            params["return_json"] = "1"
        elif path == _TREE and token:
            params.update(page="1", is_first="1", limit="20", owner_only="0", index="1")
            headers["Cookie"] = f"x_xhh_tokenid={token}"
        response = await self.http.fetch(f"https://api.xiaoheihe.cn{path}?{urlencode(params)}", headers=headers)
        status = int(response.get("status", 200))
        if status >= 400:
            error = {429: RateLimited, 401: PermissionDenied, 403: PermissionDenied}.get(status, SourceUnavailable)
            raise error(source_type="xiaoheihe", stage="api", status_code=status)
        body = response.get("body", "")
        if isinstance(body, bytes):
            body = body.decode("utf-8-sig", "replace")
        mime = response.get("content_type") or response.get("headers", {}).get("content-type", "")
        payload = response.get("json")
        if payload is None and path == _VIEW and "json" not in mime.lower() and not body.lstrip().startswith("{"):
            return body
        if payload is None:
            try:
                payload = json.loads(body)
            except (ValueError, RecursionError):
                raise SourceUnavailable(source_type="xiaoheihe", stage="api") from None
        if not isinstance(payload, dict) or payload.get("status") != "ok" or not isinstance(payload.get("result"), dict):
            raise SourceUnavailable(source_type="xiaoheihe", stage="api")
        return payload["result"]

    def _parse(self, data: str | dict, link_id: str, canonical: str) -> ExtractedContent:
        comments = []
        if isinstance(data, str):
            soup = BeautifulSoup(data, "html.parser")
            post_title = _text(soup.select_one(".article-header .title .text, .post-box .title .text"))
            title = post_title or _text(soup.title)
            if title == "小黑盒" or re.fullmatch(r"小黑盒\s*[-–—|].*游戏玩家社区", title):
                title = ""
            author = _text(soup.select_one(".user-name"))
            level = _text(soup.select_one(".medal-name.level"))
            if author and level:
                author += f"（{level}）"
            topics = [_text(node) for node in soup.select(".topic-wrapper .topic-name")]
            content = soup.select_one("#post-content") or soup.select_one(".article-content")
            if not content and not soup.select_one(".post-box, .article-header"):
                raise InsufficientContent(source_type="xiaoheihe", stage="extract")
            body = _article(content)
            if not body and not (title and (post_title or soup.select_one(".post-box img, #post-content img, .article-content img"))):
                raise InsufficientContent(source_type="xiaoheihe", stage="extract")
        else:
            link = data.get("link")
            if not isinstance(link, dict):
                link = {"text": link}
            title = _name(link.get("title"))
            author = _name(link.get("user")) or _name(link.get("poster")) or _name(link.get("author"))
            tags = link.get("topics") or link.get("topic") or []
            topics = [_name(tag) for tag in tags] if isinstance(tags, list) else [_name(tags)]
            body = _blocks(link.get("content")) or _blocks(link.get("text") or link.get("blocks"))
            if not body:
                body = _blocks(link.get("description"))
            video = link.get("video")
            if isinstance(video, dict):
                body = "\n".join(filter(None, (body, _blocks({**video, "type": "video"}))))
            comments = _comments(data.get("comments"))
            if not body and not comments:
                raise InsufficientContent(source_type="xiaoheihe", stage="extract")
        lines = []
        if author:
            lines.append(f"作者：{author}")
        community = "、".join(dict.fromkeys(filter(None, topics)))
        if community:
            lines.append(f"社区：{community}")
        lines.append(body or title)
        if comments:
            lines.extend(["热门评论（仅代表玩家观点）：", *comments])
        return ExtractedContent(
            source_type=self.source_type, source_key=f"xiaoheihe:{link_id}", source_url=canonical,
            title=(title or "小黑盒帖子")[:200], text="\n".join(lines)[:500000],
        )

    async def extract(self, ctx: Any, request: ExtractionRequest) -> ExtractedContent:
        link_id, canonical = self.normalize(request.target)
        token = self.token_value(self.settings)
        if token:
            try:
                return self._parse(await self._request(_TREE, link_id, token), link_id, canonical)
            except Exception:
                pass
        return self._parse(await self._request(_VIEW, link_id), link_id, canonical)
