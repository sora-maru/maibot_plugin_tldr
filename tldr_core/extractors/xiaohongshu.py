from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest

QQ_HEADER = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 16; 2201123C Build/1450000) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Version/4.0 Chrome/121.0.6167.71 Safari/537.36 Mobile Safari/537.36 "
                  "V1_AND_SQ_9.3.70_16410_YYB_D QQ/9.3.70.41925 AppId/537395443",
}
DESKTOP_HEADER = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
}
_ORIGIN = "https://www.xiaohongshu.com"
_HOSTS = {"xiaohongshu.com", "www.xiaohongshu.com", "m.xiaohongshu.com", "rednote.com", "www.rednote.com"}
_SHORT_HOSTS = {"xhslink.com", "xhslink.cn"}
_NOTE_PATH = re.compile(r"/(?:explore|discovery/item|search_result|user/profile/[^/]+)/([0-9a-fA-F]{16,32})/?")
_NOT_FOUND = re.compile(r'''\b(?:class|id)\s*=\s*["'][^"']*\bnotFoundPage\b''', re.I)
_STATE = re.compile(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script\s*>", re.S)
_JS_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|\bundefined\b|\bnew\s+(?:Set|Map|Date)\s*\(|[()]')


def _extract_initial_state(html: str) -> dict[str, Any] | None:
    match = _STATE.search(html)
    if not match:
        return None
    raw = match[1]
    parts = []
    start = depth = 0
    for token in _JS_TOKEN.finditer(raw):
        value = token[0]
        if value.startswith('"'):
            continue
        if depth:
            if value.endswith("("):
                depth += 1
            elif value == ")":
                depth -= 1
                if not depth:
                    start = token.end()
        elif value == "undefined" or value.startswith("new"):
            parts.extend((raw[start:token.start()], "null"))
            start = token.end()
            depth = int(value.startswith("new"))
    if depth:
        return None
    parts.append(raw[start:])
    try:
        state = json.loads("".join(parts))
    except (ValueError, RecursionError):
        return None
    return state if isinstance(state, dict) else None


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _clean(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"#([^#\r\n]+?)\[话题\]#", r"#\1", value.strip())


def _content(note_id: str, url: str, note: dict[str, Any], comments: Any) -> ExtractedContent:
    desc = _clean(note.get("desc"))
    title = _clean(note.get("title")) or desc.partition("\n")[0][:60].strip()
    if not title:
        raise InsufficientContent(source_type="xiaohongshu", stage="extract")
    lines = []
    user = _mapping(note.get("user"))
    author = _clean(user.get("nickName") or user.get("nickname"))
    if author:
        lines.append(f"作者：{author}")
    info = _mapping(note.get("interactInfo"))
    counts = (("likedCount", "点赞"), ("collectedCount", "收藏"), ("commentCount", "评论"), ("shareCount", "分享"))
    stats = [f"{label} {info[key]}" for key, label in counts if info.get(key) not in (None, "")]
    if stats:
        lines.append("互动统计：" + "，".join(stats))
    tags = note.get("tagList")
    if isinstance(tags, list):
        names = [_clean(tag.get("name") if isinstance(tag, dict) else tag) for tag in tags]
        if any(names):
            lines.append("标签：" + "、".join(filter(None, names)))
    lines.append(desc or title)
    if isinstance(comments, list):
        popular = []
        for item in comments:
            comment = _mapping(item)
            text = _clean(comment.get("content"))
            if not text:
                continue
            commenter = _mapping(comment.get("userInfo") or comment.get("user"))
            name = _clean(commenter.get("nickName") or commenter.get("nickname"))
            popular.append(f"{name}：{text}" if name else text)
            if len(popular) == 5:
                break
        if popular:
            lines.extend(["以下热门评论仅代表网友观点，非笔记正文：", *popular])
    kind = note.get("type")
    video = kind == "video" or (bool(note.get("video")) and kind not in ("normal", "image"))
    return ExtractedContent(
        source_type=SourceType.XIAOHONGSHU, source_key=f"xiaohongshu:{note_id}", source_url=url,
        title=title, text="\n".join(lines), partial=video,
        coverage_note="视频画面未解析，仅依据笔记标题、文案与评论" if video else "",
    )


class XiaohongshuExtractor(BaseExtractor):
    source_type = SourceType.XIAOHONGSHU

    def __init__(self, http: SafeHttpClient | None = None, *, settings: Any = None) -> None:
        self.http = http or SafeHttpClient()
        self.settings = settings

    @staticmethod
    def cookie_value(settings: Any) -> str:
        value = getattr(settings, "xiaohongshu_cookie", "") or ""
        return re.split(r"[\r\n]", value.strip(), maxsplit=1)[0].strip()

    @staticmethod
    def normalize(target: str) -> tuple[str, str, str, str]:
        url = target if "://" in target else "https://" + target
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.username is not None:
            raise UnsupportedSource(source_type="xiaohongshu", stage="route")
        query = parse_qs(parsed.query)
        token = query.get("xsec_token", [""])[0]
        source = query.get("xsec_source", [""])[0]
        if parsed.hostname in _SHORT_HOSTS and parsed.path.strip("/"):
            return "short", token, source, url
        match = _NOTE_PATH.fullmatch(parsed.path)
        if parsed.hostname not in _HOSTS or not match:
            raise UnsupportedSource(source_type="xiaohongshu", stage="route")
        return match[1], token, source, f"{_ORIGIN}/explore/{match[1]}"

    async def _fetch(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            response = await self.http.fetch(url, headers=headers)
        except (PermissionDenied, asyncio.CancelledError):
            raise
        except RateLimited:
            response = {"status": 429}
        except Exception:
            return {}
        if response.get("status") == 429:
            raise RateLimited(source_type="xiaohongshu", stage="fetch", status_code=429)
        return response

    async def extract(self, ctx: Any, request: ExtractionRequest) -> ExtractedContent:
        note_id, token, source, url = self.normalize(request.target)
        if note_id == "short":
            response = await self._fetch(url, QQ_HEADER)
            landing = response.get("url", "")
            if urlsplit(landing).hostname not in _HOSTS:
                raise SourceUnavailable(source_type="xiaohongshu", stage="redirect")
            try:
                note_id, share_token, share_source, url = self.normalize(landing)
            except UnsupportedSource:
                raise SourceUnavailable(source_type="xiaohongshu", stage="redirect") from None
            token, source = share_token or token, share_source or source

        cookie = self.cookie_value(self.settings)
        channels = (("discovery/item", "pc_share", QQ_HEADER), ("explore", "pc_feed", DESKTOP_HEADER))
        for path, default_source, agent in channels:
            query = {"xsec_source": source or default_source}
            if token:
                query["xsec_token"] = token
            endpoint = f"{_ORIGIN}/{path}/{note_id}?{urlencode(query)}"
            headers = dict(agent)
            if cookie:
                headers["Cookie"] = cookie
            response = await self._fetch(endpoint, headers)
            if not response or response.get("status", 200) != 200:
                continue
            final = urlsplit(response.get("url", endpoint))
            if final.hostname not in _HOSTS:
                continue
            landing_note = _NOTE_PATH.fullmatch(final.path)
            if not landing_note or landing_note[1].lower() != note_id.lower():
                continue
            body = response.get("body", b"")
            html = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
            if _NOT_FOUND.search(html):
                continue
            state = _extract_initial_state(html)
            if not state or state.get("notFoundPage"):
                continue
            if path == "discovery/item":
                data = _mapping(_mapping(state.get("noteData")).get("data"))
                note = _mapping(data.get("noteData"))
                comments = _mapping(data.get("commentData")).get("comments")
            else:
                details = _mapping(_mapping(state.get("note")).get("noteDetailMap"))
                note = _mapping(_mapping(details.get(note_id)).get("note"))
                comments = []
            if note:
                return _content(note_id, url, note, comments)
        raise SourceUnavailable(source_type="xiaohongshu", stage="fetch")
