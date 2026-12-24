from __future__ import annotations

import hashlib
import json
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlencode, urlsplit, urlunsplit

from ..bili_auth import build_cookie_header, resolve_bilibili_credential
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
    _MIXIN_TABLE = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52)

    def __init__(self, http_client: SafeHttpClient | None = None, settings=None) -> None:
        self.http = http_client or SafeHttpClient()
        self.settings = settings
        self._wbi_key = ""
        self._wbi_expires = 0.0
        self._buvid = ("", "")
        self._buvid_attempted = False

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
        try:
            return json.loads(response.get("body", b"{}"))
        except Exception:
            return {}

    async def _api(self, url: str, cred=None, *, cookie=True) -> dict[str, Any]:
        headers = {**self._headers, "Accept": "application/json"}
        if cookie and cred and urlsplit(url).hostname == "api.bilibili.com" and urlsplit(url).scheme == "https":
            value = build_cookie_header(cred, fallback_buvid3=self._buvid[0], fallback_buvid4=self._buvid[1])
            if value:
                headers["Cookie"] = value
        response = await self.http.fetch(url, headers=headers)
        if int(response.get("status", 200)) == 429:
            raise RateLimited(source_type="bilibili", stage="api", status_code=429)
        data = self._json(response)
        if not isinstance(data, dict):
            raise SourceUnavailable(source_type="bilibili", stage="api")
        code = int(data.get("code", 0))
        if code in {-412, -509}:
            raise RateLimited(source_type="bilibili", stage="api", status_code=code)
        if code == -101:
            raise PermissionDenied(source_type="bilibili", stage="api", status_code=code)
        if code in {-404, 62002}:
            raise SourceUnavailable(source_type="bilibili", stage="api", status_code=code)
        if code != 0:
            raise SourceUnavailable(source_type="bilibili", stage="api", status_code=code)
        payload = data.get("data") or {}
        if not isinstance(payload, dict):
            raise SourceUnavailable(source_type="bilibili", stage="api")
        return payload

    async def _get_buvid(self):
        if not self._buvid_attempted:
            self._buvid_attempted = True
            try:
                data = await self._api("https://api.bilibili.com/x/frontend/finger/spi", cookie=False)
                self._buvid = (str(data.get("b_3") or ""), str(data.get("b_4") or ""))
            except Exception:
                self._buvid = ("", "")
        return self._buvid

    async def _get_wbi_key(self, cred):
        if not cred or time.monotonic() < self._wbi_expires and self._wbi_key:
            return self._wbi_key if cred else ""
        data = await self._api("https://api.bilibili.com/x/web-interface/nav", cred)
        wbi = data.get("wbi_img") or {}
        img, sub = str(wbi.get("img_url") or ""), str(wbi.get("sub_url") or "")
        img, sub = img.rsplit("/", 1)[-1].split(".", 1)[0], sub.rsplit("/", 1)[-1].split(".", 1)[0]
        source = img + sub
        if len(source) < 64:
            return ""
        self._wbi_key = "".join(source[index] for index in self._MIXIN_TABLE)[:32]
        self._wbi_expires = time.monotonic() + 1800
        return self._wbi_key

    @staticmethod
    def _sign(params, mixin_key):
        params = {key: re.sub(r"[!'()*]", "", str(value)) for key, value in params.items()}
        params["wts"] = str(int(time.time()))
        query = urlencode(sorted(params.items()))
        params["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
        return urlencode(params)

    @staticmethod
    def _subtitle_text(data):
        body = data.get("body") or []
        return "\n".join(f"[{float(item.get('from', 0)):05.1f}s] {item.get('content', '')}" for item in body if isinstance(item, dict) and str(item.get("content") or "").strip())

    async def _subtitle(self, player, headers):
        subtitles = ((player.get("subtitle") or {}).get("subtitles") if isinstance(player, dict) else None) or []
        chosen = next((item for item in subtitles if item.get("subtitle_url") and str(item.get("lan", "")).lower() in {"zh-cn", "ai-zh", "zh-hans", "zh-hant", "zh"}), None)
        chosen = chosen or next((item for item in subtitles if item.get("subtitle_url")), None)
        if not chosen or not chosen.get("subtitle_url"):
            return ""
        subtitle_url = str(chosen["subtitle_url"])
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        response = await self.http.fetch(subtitle_url, headers={key: val for key, val in headers.items() if key.lower() != "cookie"})
        return self._subtitle_text(self._json(response))

    @staticmethod
    def _conclusion_text(data):
        result = data.get("model_result") or {}
        parts = [str(result.get("summary") or "").strip()]
        for chapter in result.get("outline") or []:
            if not isinstance(chapter, dict):
                continue
            title = str(chapter.get("title") or "").strip()
            if title:
                parts.append(title)
            for item in chapter.get("part_outline") or []:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()
                timestamp = item.get("timestamp")
                if content:
                    parts.append(f"[{timestamp}s] {content}" if timestamp is not None else content)
        return "\n".join(item for item in parts if item)

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        video_id, page, canonical = self.normalize(request.target)
        settings = getattr(ctx, "config", None)
        sources = self.settings or getattr(settings, "sources", None)
        own_dir = getattr(getattr(ctx, "paths", None), "data_dir", None)
        cred, _ = resolve_bilibili_credential(own_dir, share_bilibili_login=bool(getattr(sources, "bilibili_share_login", True)), manual_sessdata=str(getattr(sources, "bilibili_sessdata", "") or ""))
        if video_id == "short":
            short = urlsplit(request.target)
            query = urlencode({"p": parse_qs(short.query).get("p", ["1"])[0]}) if "p" in parse_qs(short.query) else ""
            response = await self.http.fetch(urlunsplit((short.scheme, short.netloc, short.path or "/", query, "")), headers=self._headers)
            parsed = urlsplit(str(response.get("url", "")))
            if (parsed.hostname or "").lower().rstrip(".") not in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"} or not parsed.path.startswith("/video/"):
                raise UnsupportedSource(source_type="bilibili", stage="redirect")
            video_id, page, canonical = self.normalize(str(response["url"]))
        query = f"bvid={quote(video_id)}" if video_id.startswith("BV") else f"aid={quote(video_id[2:])}"
        detail = await self._api(f"https://api.bilibili.com/x/web-interface/view?{query}", cred)
        pages = detail.get("pages") or []
        index = int(page) - 1
        if index < 0 or index >= max(len(pages), 1):
            raise UnsupportedSource(source_type="bilibili", stage="page")
        selected = pages[index] if pages else detail
        cid = str(selected.get("cid") or detail.get("cid") or "")
        title = str(detail.get("title") or video_id)
        if cred and not cred.get("buvid3"):
            await self._get_buvid()
        wbi = ""
        if cred:
            try:
                wbi = await self._get_wbi_key(cred)
            except Exception:
                wbi = ""
        player = {}
        if cid:
            try:
                params = {"bvid": video_id, "cid": cid} if video_id.startswith("BV") else {"aid": video_id[2:], "cid": cid}
                player = await self._api(f"https://api.bilibili.com/x/player/wbi/v2?{self._sign(params, wbi)}", cred) if cred and wbi else await self._api(f"https://api.bilibili.com/x/player/v2?{query}&cid={quote(cid)}", cred)
            except Exception:
                try:
                    player = await self._api(f"https://api.bilibili.com/x/player/v2?{query}&cid={quote(cid)}", cred)
                except Exception:
                    player = {}
        try:
            text = await self._subtitle(player, self._headers) if player else ""
        except Exception:
            text = ""
        partial = False
        note = ""
        if not text.strip() and cred and wbi and cid and (detail.get("owner") or {}).get("mid"):
            try:
                params = {"aid": detail.get("aid", ""), "cid": cid, "up_mid": (detail.get("owner") or {}).get("mid")}
                bvid = str(detail.get("bvid") or (video_id if video_id.startswith("BV") else ""))
                if bvid:
                    params["bvid"] = bvid
                result = await self._api(f"https://api.bilibili.com/x/web-interface/view/conclusion/get?{self._sign(params, wbi)}", cred)
                candidate = self._conclusion_text(result)
                if len(candidate.strip()) >= 10:
                    text = candidate
                    note = "依据 B 站官方 AI 视频总结与章节大纲"
            except Exception:
                pass
        if not text.strip():
            desc = str(detail.get("desc") or "").strip()
            comments = ""
            try:
                reply = await self._api(f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={detail.get('aid', '')}&mode=3&ps=5", cred)
                comments = "\n".join(str(item.get("content", {}).get("message", "")) for item in (reply.get("replies") or [])[:5])
            except Exception:
                pass
            text = desc
            if comments:
                text += "\n以下热门评论仅代表观众观点，非视频实录证据：\n" + comments
            partial = True
            need_login = bool((player.get("need_login_subtitle") or (player.get("subtitle") or {}).get("need_login_subtitle")) and not cred)
            note = "未读取视频内容，仅依据简介／评论（未登录 B 站，可共用 Bilibili 插件或私聊 /省流 登录 读字幕）" if need_login else "未读取视频内容，仅依据简介／评论"
        if len(text.strip()) < 10:
            raise InsufficientContent(source_type="bilibili", stage="extract")
        return ExtractedContent(source_type=SourceType.BILIBILI, source_key=f"{video_id}:p{page}:cid{cid}", title=title, text=text, source_url=canonical, partial=partial, coverage_note=note)
