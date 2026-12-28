from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit, urlunsplit

from ..bili_auth import build_cookie_header, resolve_bilibili_credential
from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient, validate_public_url
from ..models import ExtractedContent, SourceType
from ._social import DESKTOP_UA, clean, display_time, mapping, plain_text
from .base import BaseExtractor, ExtractionRequest

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


_OPTIONAL_ERRORS = (SourceUnavailable, ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError)


def _paragraph(value: Any, depth: int = 0) -> str:
    if depth > 16:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(filter(None, (_paragraph(item, depth + 1) for item in value)))
    if not isinstance(value, dict):
        return ""
    if isinstance(value.get("nodes"), list):
        return "".join(_paragraph(item, depth + 1) for item in value["nodes"])
    for key in ("word", "words", "rich", "text", "orig_text", "code", "blockquote", "quote", "list", "items",
                "paragraphs", "content", "children", "lines", "para", "link", "title", "name", "desc", "alt"):
        if value.get(key) and (text := _paragraph(value[key], depth + 1)):
            return text
    if value.get("pic"):
        return "[图片]" + _paragraph(value["pic"], depth + 1)
    if value.get("pics"):
        return _paragraph(value["pics"], depth + 1)
    return ""


def _stats(value: Any) -> str:
    stats = mapping(value)
    parts = []
    for key, label in (("forward", "转发"), ("comment", "评论"), ("like", "点赞"), ("view", "阅读")):
        count = stats.get(key)
        if isinstance(count, dict):
            count = count.get("count")
        if count is not None:
            parts.append(f"{label}：{count}")
    return "，".join(parts)


def _article_fields(state: dict) -> tuple[str, dict, str, str]:
    title, author, paragraphs, stats = "", {}, [], ""
    for module in mapping(state.get("detail")).get("modules") or []:
        if not isinstance(module, dict):
            continue
        kind = str(module.get("module_type", "")).removeprefix("MODULE_TYPE_").lower()
        if kind not in {"title", "author", "content", "stat"}:
            kind = next((name for name in ("title", "author", "content", "stat") if module.get(f"module_{name}")), "")
        if kind == "title":
            title = _paragraph(module.get("module_title") or module.get("title")).strip() or title
        elif kind == "author":
            author = mapping(module.get("module_author") or module.get("author")) or author
        elif kind == "content":
            content = module.get("module_content") or module.get("content") or module
            paragraphs.append(_paragraph(mapping(content).get("paragraphs")))
        elif kind == "stat":
            stats = _stats(module.get("module_stat") or module.get("stat")) or stats
    body = clean("\n".join(paragraphs))
    legacy = mapping(state.get("readInfo"))
    if legacy and not re.search(r"\w", body.replace("[图片]", "")):
        title = legacy.get("title") or title
        author = mapping(legacy.get("author")) or author
        body = plain_text(str(legacy.get("content") or ""))
        stats = _stats(legacy.get("stats")) or stats
    return title, author, body, stats


class BilibiliExtractor(BaseExtractor):
    source_type = SourceType.BILIBILI
    supported_hosts = {"bilibili.com", "b23.tv", "bili2233.cn"}
    _headers = {"User-Agent": DESKTOP_UA, "Referer": "https://www.bilibili.com/", "Accept-Language": "zh-CN,zh;q=0.9"}
    _MIXIN_TABLE = (46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52)

    def __init__(self, http_client: SafeHttpClient | None = None, settings=None) -> None:
        self.http = http_client or SafeHttpClient()
        self.settings = settings
        self._wbi_key = ""
        self._wbi_expires = 0.0
        self._buvid = ("", "")
        self._buvid_lock = asyncio.Lock()

    @classmethod
    def normalize(cls, target: str) -> tuple[str, str, str]:
        value = target.strip()
        if re.fullmatch(r"cv[0-9]+", value, re.I):
            value = f"https://www.bilibili.com/read/{value.lower()}"
        elif re.fullmatch(r"(?:BV[A-Za-z0-9]+|av\d+)(?:[?#].*)?", value, re.I):
            value = f"https://www.bilibili.com/video/{value}"
        parsed = urlsplit(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").rstrip(".")
        if parsed.scheme not in {"http", "https"} or parsed.username is not None:
            raise UnsupportedSource(source_type="bilibili", stage="route")
        if host in {"b23.tv", "bili2233.cn"}:
            query = parse_qs(parsed.query)
            page = query.get("p", ["1"])[0]
            return "short", page, urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode({"p": page}) if "p" in query else "", ""))
        if host == "t.bilibili.com" and (match := re.fullmatch(r"/([0-9]+)/?", parsed.path)):
            return f"dynamic:{match[1]}", "1", f"https://t.bilibili.com/{match[1]}"
        if host in {"www.bilibili.com", "m.bilibili.com", "bilibili.com"}:
            if match := re.fullmatch(r"/read/(cv[0-9]+)/?", parsed.path):
                return match[1], "1", f"https://www.bilibili.com/read/{match[1]}"
            if match := re.fullmatch(r"/(opus|dynamic)/([0-9]+)/?", parsed.path):
                canonical = f"https://www.bilibili.com/opus/{match[2]}" if match[1] == "opus" else f"https://t.bilibili.com/{match[2]}"
                return f"{match[1]}:{match[2]}", "1", canonical
        if parsed.path.startswith(("/read/", "/opus/", "/dynamic/")) or (host != "bilibili.com" and not host.endswith(".bilibili.com")):
            raise UnsupportedSource(source_type="bilibili", stage="route")
        match = re.search(r"(BV[A-Za-z0-9]+|av\d+)", parsed.path)
        if not match:
            raise UnsupportedSource(source_type="bilibili", stage="route")
        raw_id = match.group(1)
        video_id = raw_id if raw_id.startswith("BV") else raw_id.lower()
        page = parse_qs(parsed.query).get("p", ["1"])[0]
        if not re.fullmatch(r"[0-9]{1,9}", page):
            raise UnsupportedSource(source_type="bilibili", stage="page")
        return video_id, page, f"https://www.bilibili.com/video/{video_id}?p={page}"

    @staticmethod
    def _checked_json(response: dict[str, Any], stage: str) -> dict[str, Any]:
        status = int(response.get("status", 200))
        if status in (403, 412, 429):
            raise RateLimited(source_type="bilibili", stage=stage, status_code=status)
        if status == 401:
            raise PermissionDenied(source_type="bilibili", stage=stage, status_code=status)
        data = response.get("json")
        if not isinstance(data, dict):
            try:
                data = json.loads(response.get("body", b"{}"))
            except (TypeError, ValueError, RecursionError):
                data = {}
        if not isinstance(data, dict):
            raise SourceUnavailable(source_type="bilibili", stage=stage)
        try:
            code = int(data.get("code", 0))
        except (ValueError, TypeError, OverflowError) as exc:
            raise SourceUnavailable(source_type="bilibili", stage=stage) from exc
        if code in {-352, -412, -509}:
            raise RateLimited(source_type="bilibili", stage=stage, status_code=code)
        if code == -101:
            raise PermissionDenied(source_type="bilibili", stage=stage, status_code=code)
        if status >= 400 or code != 0:
            raise SourceUnavailable(source_type="bilibili", stage=stage, status_code=code or status)
        return data

    async def _api(self, url: str, cred=None, *, cookie=True) -> dict[str, Any]:
        headers = {**self._headers, "Accept": "application/json, text/plain, */*"}
        if cookie and urlsplit(url).netloc == "api.bilibili.com" and urlsplit(url).scheme == "https":
            value = build_cookie_header(cred, fallback_buvid3=self._buvid[0], fallback_buvid4=self._buvid[1])
            if value:
                headers["Cookie"] = value
        response = await self.http.fetch(url, headers=headers)
        data = self._checked_json(response, "api")
        payload = data.get("data") or {}
        if not isinstance(payload, dict):
            raise SourceUnavailable(source_type="bilibili", stage="api")
        return payload

    async def _get_buvid(self) -> tuple[str, str]:
        if all(self._buvid):
            return self._buvid
        async with self._buvid_lock:
            if all(self._buvid):
                return self._buvid
            try:
                data = await self._api("https://api.bilibili.com/x/frontend/finger/spi", cookie=False)
            except SourceUnavailable:
                return self._buvid
            pair = (str(data.get("b_3") or "").strip(), str(data.get("b_4") or "").strip())
            if all(pair) or not any(self._buvid):
                self._buvid = pair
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
        return self._subtitle_text(self._checked_json(response, "subtitle"))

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

    async def _article(self, key: str, url: str, cred) -> ExtractedContent:
        headers = {
            **self._headers,
            "Accept-Encoding": "identity",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        cookie = build_cookie_header(cred, fallback_buvid3=self._buvid[0], fallback_buvid4=self._buvid[1])
        if cookie:
            headers["Cookie"] = cookie
        response = await self.http.fetch(url, headers=headers)
        status = int(response.get("status", 200))
        if status in (403, 412, 429):
            raise RateLimited(source_type="bilibili", stage="fetch", status_code=status)
        if status >= 400 or urlsplit(response.get("url", url)).path.rstrip("/") == "/read/error":
            raise SourceUnavailable(source_type="bilibili", stage="fetch", status_code=status)
        page = response.get("body", b"").decode("utf-8", "replace")
        match = re.search(r"window\.__INITIAL_STATE__\s*=\s*", page)
        if not match:
            raise SourceUnavailable(source_type="bilibili", stage="extract")
        try:
            state, _ = json.JSONDecoder().raw_decode(page, match.end())
        except (ValueError, RecursionError) as exc:
            raise SourceUnavailable(source_type="bilibili", stage="extract") from exc
        title, author, body, stats = _article_fields(mapping(state))
        if not re.search(r"\w", body.replace("[图片]", "")):
            raise InsufficientContent(source_type="bilibili", stage="extract")
        name = author.get("name") or mapping(author.get("author")).get("name")
        published = display_time(author.get("pub_ts") or author.get("pub_time"))
        lines = [f"作者：{name}" if name else "", f"发布时间：{published}" if published else "", body, stats]
        return ExtractedContent(source_type=self.source_type, source_key=key, source_url=url,
                                title=title or "B 站图文", text="\n".join(filter(None, lines)))

    async def _dynamic(self, key: str, url: str, cred) -> ExtractedContent:
        identifier = key.split(":")[1]
        data = await self._api(f"https://api.bilibili.com/x/polymer/web-dynamic/v1/detail?id={identifier}", cred)
        item = mapping(data.get("item"))
        if not item:
            raise SourceUnavailable(source_type="bilibili", stage="api")
        title, lines, notes = "", [], []
        for index, entry in enumerate((item, mapping(item.get("orig")))):
            if not entry:
                if item.get("type") == "DYNAMIC_TYPE_FORWARD":
                    notes.append("原动态不可用")
                break
            modules = mapping(entry.get("modules"))
            author = mapping(modules.get("module_author"))
            dynamic = mapping(modules.get("module_dynamic"))
            major = mapping(dynamic.get("major"))
            opus = mapping(major.get("opus"))
            article = mapping(major.get("article"))
            archive = mapping(major.get("archive"))
            name = author.get("name") or "未知作者"
            heading = opus.get("title") or article.get("title") or archive.get("title")
            if not index:
                title = heading or f"{name}的动态"
            parts = [_paragraph(dynamic.get("desc")), heading, _paragraph(opus.get("summary")),
                     article.get("desc"), archive.get("desc")]
            if entry.get("type") == "DYNAMIC_TYPE_ARTICLE":
                rid = str(entry.get("rid_str") or article.get("id") or "")
                opus_id = str(entry.get("id_str") or (identifier if not index else ""))
                full = None
                if re.fullmatch(r"[1-9][0-9]*", rid):
                    full = f"cv{rid}"
                elif opus and re.fullmatch(r"[0-9]+", opus_id) and key != f"opus:{opus_id}":
                    full = f"https://www.bilibili.com/opus/{opus_id}"
                if full:
                    article_key, _, article_url = self.normalize(full)
                    try:
                        result = await self._article(article_key, article_url, cred)
                    except (InsufficientContent, SourceUnavailable, RateLimited):
                        pass
                    else:
                        if not index:
                            return result
                        lines.append(f"原动态：{result.title}\n{result.text}")
                        continue
                notes.append("专栏仅读取动态摘要")
            if archive:
                notes.append("视频仅读取配文、标题与简介")
            body = clean("\n".join(dict.fromkeys(str(part).strip() for part in parts if part)))
            if not body.replace("[图片]", "").strip():
                if index and item.get("type") == "DYNAMIC_TYPE_FORWARD":
                    notes.append("原动态不可用")
                continue
            lines.append(f"{'原动态' if index else '作者'}：{name}")
            if stamp := display_time(author.get("pub_ts") or author.get("pub_time")):
                lines.append(f"发布时间：{stamp}")
            lines.extend((body, _stats(modules.get("module_stat"))))
        if not lines:
            raise InsufficientContent(source_type="bilibili", stage="extract")
        return ExtractedContent(source_type=self.source_type, source_key=key, source_url=url, title=title,
                                text=clean("\n".join(lines)), partial=bool(notes), coverage_note="；".join(notes))

    async def _resolve_short(self, url: str) -> tuple[str, str, str]:
        for _ in range(self.http.max_redirects):
            response = await self.http.fetch(url, headers=self._headers, follow_redirects=False)
            self._checked_json(response, "redirect")
            location = response.get("redirect_url") or response["headers"].get("location")
            if not location or int(response.get("status", 200)) not in {301, 302, 303, 307, 308}:
                raise SourceUnavailable(source_type="bilibili", stage="redirect")
            url = validate_public_url(urljoin(url, location))
            parsed = urlsplit(url)
            host = (parsed.hostname or "").rstrip(".")
            if host in {"b23.tv", "bili2233.cn"}:
                continue
            if parsed.path == "/read/error":
                raise SourceUnavailable(source_type="bilibili", stage="redirect")
            if host == "t.bilibili.com":
                valid = re.fullmatch(r"/[0-9]+/?", parsed.path)
            else:
                valid = host in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"} and parsed.path.startswith(
                    ("/video/", "/read/cv", "/opus/", "/dynamic/")
                )
            if not valid:
                raise UnsupportedSource(source_type="bilibili", stage="redirect")
            return self.normalize(url)
        raise SourceUnavailable(source_type="bilibili", stage="redirect")

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        video_id, page, canonical = self.normalize(request.target)
        settings = getattr(ctx, "config", None)
        sources = self.settings or getattr(settings, "sources", None)
        own_dir = getattr(getattr(ctx, "paths", None), "data_dir", None)
        cred, _ = resolve_bilibili_credential(own_dir, share_bilibili_login=bool(getattr(sources, "bilibili_share_login", True)), manual_sessdata=str(getattr(sources, "bilibili_sessdata", "") or ""))
        if video_id == "short":
            video_id, page, canonical = await self._resolve_short(canonical)
        if video_id.startswith(("cv", "opus:", "dynamic:")):
            await self._get_buvid()
            if video_id.startswith("cv"):
                return await self._article(video_id, canonical, cred)
            if video_id.startswith("opus:"):
                try:
                    return await self._article(video_id, canonical, cred)
                except (SourceUnavailable, InsufficientContent):
                    pass
            return await self._dynamic(video_id, canonical, cred)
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
            except _OPTIONAL_ERRORS:
                wbi = ""
        player = {}
        if cid and cred and wbi:
            try:
                params = {"bvid": video_id, "cid": cid} if video_id.startswith("BV") else {"aid": video_id[2:], "cid": cid}
                player = await self._api(f"https://api.bilibili.com/x/player/wbi/v2?{self._sign(params, wbi)}", cred)
            except _OPTIONAL_ERRORS:
                pass
        if cid and not player:
            try:
                player = await self._api(f"https://api.bilibili.com/x/player/v2?{query}&cid={quote(cid)}", cred)
            except _OPTIONAL_ERRORS:
                pass
        try:
            text = await self._subtitle(player, self._headers) if player else ""
        except _OPTIONAL_ERRORS:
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
            except _OPTIONAL_ERRORS:
                pass
        if not text.strip():
            desc = str(detail.get("desc") or "").strip()
            comments = ""
            try:
                reply = await self._api(f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={detail.get('aid', '')}&mode=3&ps=5", cred)
                comments = "\n".join(str(item.get("content", {}).get("message", "")) for item in (reply.get("replies") or [])[:5])
            except _OPTIONAL_ERRORS:
                pass
            text = desc
            if comments:
                text += "\n以下热门评论仅代表观众观点，非视频实录证据：\n" + comments
            partial = True
            need_login = bool((player.get("need_login_subtitle") or mapping(player.get("subtitle")).get("need_login_subtitle")) and not cred)
            note = "未读取视频内容，仅依据简介／评论（未登录 B 站，可共用 Bilibili 插件或私聊 /省流 登录 读字幕）" if need_login else "未读取视频内容，仅依据简介／评论"
        if len(text.strip()) < 10:
            raise InsufficientContent(source_type="bilibili", stage="extract")
        return ExtractedContent(source_type=SourceType.BILIBILI, source_key=f"{video_id}:p{page}:cid{cid}", title=title, text=text, source_url=canonical, partial=partial, coverage_note=note)
