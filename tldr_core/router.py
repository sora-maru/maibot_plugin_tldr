from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit
from typing import Any

from .errors import PermissionDenied, UnsupportedSource
from .models import SourceType


@dataclass(frozen=True)
class Route:
    source_type: SourceType
    target: str
    stream_id: str = ""


def _host_is(hostname: str | None, domain: str) -> bool:
    host = (hostname or "").lower().rstrip(".")
    return host == domain or host.endswith("." + domain)


def _valid_bare_host(value: str) -> bool:
    try:
        parsed = urlsplit("https://" + value)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return False
    if not hostname or parsed.username or parsed.password or any(ch.isspace() for ch in value):
        return False
    if port is not None and not 0 < port <= 65535:
        return False
    if re.fullmatch(r"(?:\d{1,3}\.){3}\d{1,3}", hostname):
        return all(int(part) <= 255 for part in hostname.split("."))
    if hostname == "localhost":
        return True
    labels = hostname.rstrip(".").split(".")
    if len(labels) < 2 or any(not re.fullmatch(r"[A-Za-z0-9-]+", label) or label[0] == "-" or label[-1] == "-" for label in labels):
        return False
    tld = labels[-1]
    return bool(re.fullmatch(r"[A-Za-z]{2,}", tld) or re.fullmatch(r"xn--[A-Za-z0-9-]+", tld))


def chat_allowed(settings: Any, stream_id: str, group_id: str) -> bool:
    if not getattr(settings, "chat_enabled", False) or not stream_id:
        return False
    allowed = {str(item).strip() for item in getattr(settings, "chat_allowed_streams", []) if str(item).strip()}
    return stream_id in allowed or (bool(group_id) and group_id in allowed)


def route_target(target: str, settings: Any, *, trusted_stream_id: str = "", trusted_group_id: str = "") -> Route:
    value = target.strip()
    if not value:
        raise UnsupportedSource(stage="route")
    if len(re.findall(r"https?://|(?:^|\s)(?:BV\w+|av\d+)", value)) > 1:
        raise UnsupportedSource(stage="route")
    chat_match = re.fullmatch(r"(?:chat|群聊)(?:\s+(?:window|窗口|limit|条数)=(?:\d+))?(?:\s+(?:window|窗口|limit|条数)=(?:\d+))?", value, re.I)
    if chat_match:
        if not chat_allowed(settings, trusted_stream_id, trusted_group_id):
            raise PermissionDenied(source_type="chat", stage="route")
        return Route(SourceType.CHAT, "chat", trusted_stream_id)
    has_protocol = "://" in value
    if not has_protocol and re.search(r"\s", value):
        raise UnsupportedSource(stage="route")
    is_bili_id = bool(re.fullmatch(r"(?:BV[A-Za-z0-9]+|av\d+)(?:[?#].*)?|cv[0-9]+", value, re.I))
    if not has_protocol and not is_bili_id and not _valid_bare_host(value):
        raise UnsupportedSource(stage="route")
    normalized = value if has_protocol or is_bili_id else "https://" + value
    parsed = urlsplit(normalized)
    from .extractors import BilibiliExtractor, TiebaExtractor, WechatExtractor, WeiboExtractor
    for extractor in (WechatExtractor, TiebaExtractor, WeiboExtractor):
        if any(_host_is(parsed.hostname, domain) for domain in extractor.domains):
            source = extractor.source_type
            if not getattr(settings, f"{source.value}_enabled", True):
                raise PermissionDenied(source_type=source.value, stage="route")
            return Route(source, extractor.normalize(normalized).url)
    from .extractors.nga import NGA_HOSTS, NgaExtractor
    if (parsed.hostname or "").rstrip(".") in NGA_HOSTS:
        if not getattr(settings, "nga_enabled", True):
            raise PermissionDenied(source_type="nga", stage="route")
        return Route(SourceType.NGA, NgaExtractor.normalize(normalized).url)
    if any(_host_is(parsed.hostname, domain) for domain in ("xiaohongshu.com", "rednote.com", "xhslink.com", "xhslink.cn")):
        if not getattr(settings, "xiaohongshu_enabled", True):
            raise PermissionDenied(source_type="xiaohongshu", stage="route")
        from .extractors.xiaohongshu import XiaohongshuExtractor
        XiaohongshuExtractor.normalize(normalized)
        return Route(SourceType.XIAOHONGSHU, normalized)
    if _host_is(parsed.hostname, "xiaoheihe.cn"):
        if not getattr(settings, "xiaoheihe_enabled", True):
            raise PermissionDenied(source_type="xiaoheihe", stage="route")
        from .extractors.xiaoheihe import XiaoheiheExtractor
        XiaoheiheExtractor.normalize(normalized)
        return Route(SourceType.XIAOHEIHE, normalized)
    if is_bili_id or any(_host_is(parsed.hostname, domain) for domain in BilibiliExtractor.supported_hosts):
        if not getattr(settings, "bilibili_enabled", False):
            raise PermissionDenied(source_type="bilibili", stage="route")
        BilibiliExtractor.normalize(normalized)
        return Route(SourceType.BILIBILI, normalized)
    if _host_is(parsed.hostname, "github.com"):
        parts = [part for part in parsed.path.split("/") if part]
        reserved = {"issues", "pull", "blob", "tree", "releases", "actions", "wiki"}
        if len(parts) == 2 and parts[0] and parts[1]:
            if not getattr(settings, "github_enabled", False):
                raise PermissionDenied(source_type="github", stage="route")
            return Route(SourceType.GITHUB, normalized)
        if not getattr(settings, "github_enabled", False):
            raise PermissionDenied(source_type="github", stage="route")
        if len(parts) < 2 or any(part.lower() in reserved for part in parts):
            raise UnsupportedSource(source_type="github", stage="route")
    if parsed.scheme in {"http", "https"}:
        if not getattr(settings, "web_enabled", False):
            raise PermissionDenied(source_type="web", stage="route")
        return Route(SourceType.WEB, normalized)
    raise UnsupportedSource(stage="route")
