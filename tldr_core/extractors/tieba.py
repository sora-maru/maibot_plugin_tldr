from __future__ import annotations

import re
from typing import NamedTuple
from urllib.parse import parse_qs, urlencode

from ..errors import InsufficientContent, RateLimited, SourceUnavailable, UnsupportedSource
from ..http_safe import SafeHttpClient
from ..models import ExtractedContent, SourceType
from ._social import MOBILE_UA, api_json, clean, display_time, mapping, parse_target
from .base import BaseExtractor, ExtractionRequest


class TiebaTarget(NamedTuple):
    kz: str
    page: int
    see_lz: bool

    @property
    def url(self) -> str:
        params = {}
        if self.page > 1:
            params["pn"] = self.page
        if self.see_lz:
            params["see_lz"] = 1
        return f"https://tieba.baidu.com/p/{self.kz}" + ("?" + urlencode(params) if params else "")

    @property
    def key(self) -> str:
        return f"tieba:{self.kz}:p{self.page}:lz{int(self.see_lz)}"


def _number(value) -> int:
    return int(value) if re.fullmatch(r"[0-9]{1,18}", str(value)) else 0


def _content(blocks) -> str:
    parts = []
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        kind = str(block.get("type", 0))
        if kind == "3":
            parts.append("[图片]")
        elif kind == "10":
            parts.append("[语音]")
        elif kind != "2":
            parts.append(str(block.get("text") or ""))
    return clean("".join(parts))


class TiebaExtractor(BaseExtractor):
    source_type = SourceType.TIEBA
    domains = {"tieba.baidu.com", "c.tieba.baidu.com", "tiebac.baidu.com", "wapp.baidu.com", "m.tieba.com"}

    def __init__(self, http: SafeHttpClient) -> None:
        self.http = http

    @classmethod
    def normalize(cls, target: str) -> TiebaTarget:
        parsed = parse_target(target, "tieba")
        match = re.fullmatch(r"/p/([0-9]+)/?", parsed.path)
        query = parse_qs(parsed.query)
        page = _number(query.get("pn", [1])[0])
        if not match or not page or (parsed.hostname or "").rstrip(".") not in cls.domains:
            raise UnsupportedSource(source_type="tieba", stage="route")
        return TiebaTarget(match[1], page, query.get("see_lz") == ["1"])

    async def extract(self, ctx, request: ExtractionRequest) -> ExtractedContent:
        target = self.normalize(request.target)
        url = f"https://tieba.baidu.com/mg/p/getPbData?kz={target.kz}&pn={target.page}&rn=10"
        if target.see_lz:
            url += "&see_lz=1"
        response = await self.http.fetch(url, headers={"User-Agent": MOBILE_UA})
        payload = api_json(response, "tieba")
        if str(payload.get("no", 0)) != "0":
            if re.search(r"验证|频繁|风控", str(payload.get("error") or payload.get("errmsg"))):
                raise RateLimited(source_type="tieba", stage="fetch")
            raise SourceUnavailable(source_type="tieba", stage="fetch")
        data = mapping(payload.get("data"))
        posts = data.get("post_list")
        if not isinstance(posts, list) or not posts:
            raise SourceUnavailable(source_type="tieba", stage="fetch")
        thread = mapping(data.get("thread"))
        title = mapping(posts[0]).get("title") or thread.get("title") or "百度贴吧帖子"
        forum = mapping(data.get("forum")).get("name")
        total = _number(thread.get("reply_num") or mapping(data.get("page")).get("total_num"))
        main = ""
        replies = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            body = _content(post.get("content"))
            if not re.search(r"\w", body.replace("[图片]", "").replace("[语音]", "")):
                continue
            floor = _number(post.get("floor"))
            author = mapping(post.get("author"))
            name = author.get("name_show") or author.get("name") or "匿名用户"
            likes = _number(mapping(post.get("agree")).get("agree_num"))
            stamp = display_time(post.get("time"))
            meta = f"{floor}楼，{name}，{likes}赞" + (f"，{stamp}" if stamp else "")
            if floor == 1:
                main = f"主楼正文（{meta}）：\n{body}"
            else:
                truncated = len(body) > 400
                excerpt = body[:400] + "…" if truncated else body
                replies.append((likes, floor, f"精选回复（{meta}）：{excerpt}", truncated))
        if not main and not replies:
            raise InsufficientContent(source_type="tieba", stage="extract")
        ranked = sorted(replies, key=lambda row: (-row[0], row[1]))
        selected = ranked[:4] + sorted(ranked[4:], key=lambda row: row[1])[:4]
        lines = [f"贴吧：{forum}" if forum else "", f"回复总数：{total}", main]
        lines.extend(row[2] for row in selected)
        truncated = any(row[3] for row in selected)
        partial = truncated or not main or target.page > 1 or target.see_lz or max(total, len(replies)) > len(selected)
        note = f"仅依据第 {target.page} 页的" + ("主楼与" if main else "") + f"{len(selected)} 条精选回复"
        if target.see_lz:
            note += "（只看楼主）"
        if truncated:
            note += "，长回复已截断"
        return ExtractedContent(
            source_type=self.source_type, source_key=target.key, source_url=target.url, title=str(title),
            text="\n".join(filter(None, lines)), partial=partial, coverage_note=note if partial else "",
        )
