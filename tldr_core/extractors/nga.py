from __future__ import annotations

import asyncio
import html
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, NamedTuple
from urllib.parse import parse_qs, urlencode, urlsplit

from ..errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest

NGA_HOSTS = {"bbs.nga.cn", "nga.178.com", "ngabbs.com", "bbs.ngacn.cc", "bbs.bigccq.cn", "g.nga.cn"}
_ENDPOINT = "https://bbs.nga.cn/read.php"
_FORMAT = re.compile(
    r"\[/?(?:b|i|u|del|h|color|size|align|font|list|\*|pid|tid|uid|table|tr|td|url|sub|sup)"
    r"(?:[=\s][^\]]*)?\]|\[s:[^\]]*\]", re.I,
)


class NgaTarget(NamedTuple):
    tid: str
    pid: str
    page: int
    url: str

    @property
    def key(self) -> str:
        return f"nga:tid{self.tid}:p{self.page}:pid{self.pid}"


def _clean(value: Any) -> str:
    text = re.sub(r"<br\s*/?>", "\n", str(value or ""), flags=re.I)
    text = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", text))
    text = re.sub(r"\[img(?:=[^\]]*)?\].*?\[/img\]", "[图片]", text, flags=re.I | re.S)
    text = re.sub(r"\[collapse(?:=([^\]]*))?\]", r"\n\1\n", text, flags=re.I)
    text = re.sub(r"\[/collapse\]", "\n", text, flags=re.I)
    text = re.sub(r"\[quote(?:=[^\]]*)?\]", "\n> ", text, flags=re.I)
    text = re.sub(r"\[/quote\]", "\n", text, flags=re.I)
    text = _FORMAT.sub("", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _substantial(text: str) -> bool:
    return bool(re.search(r"\w", text.replace("[图片]", "")))


def _rows(value: Any) -> list[dict]:
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _number(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _is_main(post: dict) -> bool:
    return str(post.get("lou")) == "0" and str(post.get("pid", "0")) in ("0", "")


def _author(post: dict, users: dict) -> str:
    uid = str(post.get("authorid", ""))
    user = users.get(uid)
    name = post.get("author") or (user.get("username") if isinstance(user, dict) else None)
    name = str(name or "").strip()
    if _number(uid) < 0 and (not name or name.startswith("UID:")):
        return "匿名用户"
    name = name or (f"UID:{uid}" if uid else "未知")
    return "匿名用户" if name.startswith("#anony_") else name


def _floor_text(post: dict, users: dict) -> str:
    lines = [_clean(post.get("content"))]
    comments = post.get("comment")
    if isinstance(comments, dict) and "content" in comments:
        comments = [comments]
    for comment in _rows(comments)[:5]:
        content = _clean(comment.get("content"))
        if _substantial(content):
            lines.append(f"贴条（{_author(comment, users)}）：{content[:300]}")
    return "\n".join(lines).strip()


class NgaExtractor(BaseExtractor):
    source_type = SourceType.NGA

    def __init__(self, http: SafeHttpClient, *, settings: Any = None) -> None:
        self.http = http
        self.settings = settings

    @staticmethod
    def normalize(target: str) -> NgaTarget:
        value = target.strip()
        try:
            parsed = urlsplit(value if "://" in value else "https://" + value)
            if (parsed.scheme not in {"http", "https"} or (parsed.hostname or "").rstrip(".") not in NGA_HOSTS
                    or parsed.username is not None or parsed.path != "/read.php"):
                raise ValueError
            params = parse_qs(parsed.query, keep_blank_values=True)
            anchor = re.fullmatch(r"pid([0-9]+)", parsed.fragment, re.I)
            if anchor:
                params.setdefault("pid", [anchor[1]])
            query = {}
            for name in ("tid", "pid", "page"):
                if name in params:
                    raw, = params[name]
                    if not re.fullmatch(r"[0-9]+", raw) or not int(raw):
                        raise ValueError
                    query[name] = str(int(raw))
            if not ("tid" in query or "pid" in query):
                raise ValueError
        except ValueError:
            raise UnsupportedSource(source_type="nga", stage="route") from None
        page = int(query.get("page", 1))
        if page == 1:
            query.pop("page", None)
        return NgaTarget(query.get("tid", ""), query.get("pid", ""), page, f"{_ENDPOINT}?{urlencode(query)}")

    @staticmethod
    def cookie_value(settings: Any) -> str:
        cookie = str(getattr(settings, "nga_cookie", "") or "").strip()
        return "" if "\r" in cookie or "\n" in cookie else cookie

    async def _fetch(self, *, tid: str = "", pid: str = "", page: int = 1) -> dict:
        query = f"tid={tid}" if tid else f"pid={pid}"
        url = f"{_ENDPOINT}?{query}&__output=11"
        if tid and page > 1:
            url += f"&page={page}"
        headers = {"User-Agent": "Nga_Official/80023"}
        if cookie := self.cookie_value(self.settings):
            headers["Cookie"] = cookie
        try:
            response = await self.http.fetch(url, headers=headers)
            status = int(response.get("status", 200))
            if status == 429:
                raise RateLimited(source_type="nga", stage="fetch", status_code=status)
            if status in (401, 403):
                raise PermissionDenied(source_type="nga", stage="fetch", status_code=status)
            if status != 200:
                raise ValueError
            payload = json.loads(response["body"])
            error = payload.get("error")
            if payload.get("code") in (12, "12") or re.search(
                r"未登录|请先登录|访客不能直接访问|权限|无权", f"{error} {payload.get('msg', '')}"
            ):
                raise PermissionDenied(source_type="nga", stage="fetch")
            if error or payload.get("code") not in (None, 0, "0"):
                raise ValueError
            data = payload["data"]
            if not isinstance(data.get("__R"), (dict, list)):
                raise ValueError
            if any(data.get(key) and not isinstance(data[key], dict) for key in ("__T", "__F", "__U")):
                raise ValueError
            return data
        except (PermissionDenied, RateLimited, asyncio.CancelledError):
            raise
        except Exception:
            raise SourceUnavailable(source_type="nga", stage="fetch") from None

    async def extract(self, ctx: Any, request: ExtractionRequest) -> ExtractedContent:
        target = self.normalize(request.target)
        data = await self._fetch(tid=target.tid, pid=target.pid, page=target.page)
        posts = _rows(data["__R"])
        thread = data.get("__T") or {}
        forum = data.get("__F") or {}
        users = data.get("__U") or {}
        tid = _number(thread.get("tid"))
        existing = {str(post["pid"]): post for post in posts if post.get("pid") is not None}
        supplement = {}
        try:
            if target.tid and target.pid and target.pid not in existing:
                floor_data = await self._fetch(pid=target.pid)
                floor_tid = (floor_data.get("__T") or {}).get("tid")
                if not floor_tid or str(floor_tid) == target.tid:
                    supplement = floor_data
            elif not target.tid and tid > 0 and not any(_is_main(post) for post in posts):
                supplement = await self._fetch(tid=str(tid))
        except SourceUnavailable:
            supplement = {}
        if supplement:
            for post in _rows(supplement["__R"]):
                pid = str(post.get("pid"))
                if pid in existing:
                    if not target.tid and _number(post.get("lou")) > 0:
                        existing[pid]["lou"] = post["lou"]
                elif not target.tid or pid == target.pid:
                    posts.append(post)
                    existing[pid] = post
            thread = {**(supplement.get("__T") or {}), **thread}
            forum = forum or supplement.get("__F") or {}
            users = {**(supplement.get("__U") or {}), **users}

        main = next((post for post in posts if _is_main(post)), None)
        title = _clean(thread.get("subject")) or "NGA 玩家社区帖子"
        author = _author(thread if thread.get("author") else main or thread, users)
        lines = [f"版块：{forum.get('name') or '未知'}", f"标题：{title}", f"楼主：{author}"]
        timestamp = _number(thread.get("postdate") or (main or {}).get("postdate"))
        if 0 < timestamp < 253402272000:
            date = datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8)))
            lines.append(f"发帖时间：{date:%Y-%m-%d %H:%M:%S}")
        total = _number(thread.get("replies"), -1)
        if total >= 0:
            lines.append(f"回复总数：{total}")
        body = _floor_text(main or {}, users)
        if body:
            lines.append(f"主楼正文：\n{body}")

        def priority(post: dict) -> tuple:
            hot = post.get("hotreply")
            return (str(post.get("pid")) != target.pid, not hot or hot == "0",
                    -max(0, _number(post.get("score"))), _number(post.get("lou")))

        selected = set()
        found = False
        truncated = False
        for post in sorted(posts, key=priority):
            pid = str(post.get("pid", ""))
            floor = str(post.get("lou", "?"))
            identity = pid or f"lou{floor}"
            if _is_main(post) or identity in selected:
                continue
            text = _floor_text(post, users)
            if not _substantial(text):
                continue
            selected.add(identity)
            specified = bool(target.pid and pid == target.pid)
            found |= specified
            label = "指定楼层" if specified else "精选回复"
            if not specified and len(text) > 600:
                text = text[:600] + "…"
                truncated = True
            position = f"{floor}楼，" if _number(floor) > 0 else ""
            lines.append(f"{label}（{position}{_author(post, users)}）：{text}")
            if len(selected) == 8:
                break
        if not selected and not _substantial(body):
            raise InsufficientContent(source_type="nga", stage="extract")
        notes = []
        if not main:
            notes.append("未能读取主楼")
        if target.pid and not found:
            notes.append("未能读取指定楼层")
        if len(selected) + bool(main) == 1:
            notes.append("仅读取单楼")
        if total > len(selected) or len(posts) > len(selected) + bool(main):
            notes.append(f"仅选取 {len(selected)} 条有效回复")
        if truncated:
            notes.append("长回复已截断")
        return ExtractedContent(
            source_type=self.source_type, source_key=target.key, source_url=target.url,
            title=title, text="\n".join(lines), partial=bool(notes), coverage_note="；".join(notes),
        )
