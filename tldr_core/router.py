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


def route_target(target: str, settings: Any, *, trusted_stream_id: str = "") -> Route:
    value = target.strip()
    if not value:
        raise UnsupportedSource(stage="route")
    if len(re.findall(r"https?://|(?:^|\s)(?:BV\w+|av\d+)", value)) > 1:
        raise UnsupportedSource(stage="route")
    chat_match = re.fullmatch(r"(?:chat|群聊)(?:\s+(?:window|窗口|limit|条数)=(?:\d+))?(?:\s+(?:window|窗口|limit|条数)=(?:\d+))?", value, re.I)
    if chat_match:
        if not getattr(settings, "chat_enabled", False) or not trusted_stream_id or trusted_stream_id not in getattr(settings, "chat_allowed_streams", []):
            raise PermissionDenied(source_type="chat", stage="route")
        return Route(SourceType.CHAT, "chat", trusted_stream_id)
    parsed = urlsplit(value if "://" in value else "https://" + value)
    if re.search(r"(?:^|\b)BV[A-Za-z0-9]+\b|(?:^|\b)av\d+\b", value) or _host_is(parsed.hostname, "bilibili.com") or _host_is(parsed.hostname, "b23.tv") or _host_is(parsed.hostname, "bili2233.cn"):
        if not getattr(settings, "bilibili_enabled", False):
            raise PermissionDenied(source_type="bilibili", stage="route")
        return Route(SourceType.BILIBILI, value)
    if _host_is(parsed.hostname, "github.com"):
        parts = [part for part in parsed.path.split("/") if part]
        reserved = {"issues", "pull", "blob", "tree", "releases", "actions", "wiki"}
        if len(parts) == 2 and parts[0] and parts[1]:
            if not getattr(settings, "github_enabled", False):
                raise PermissionDenied(source_type="github", stage="route")
            return Route(SourceType.GITHUB, value)
        if not getattr(settings, "github_enabled", False):
            raise PermissionDenied(source_type="github", stage="route")
        if len(parts) < 2 or any(part.lower() in reserved for part in parts):
            raise UnsupportedSource(source_type="github", stage="route")
    if parsed.scheme in {"http", "https"}:
        if not getattr(settings, "web_enabled", False):
            raise PermissionDenied(source_type="web", stage="route")
        return Route(SourceType.WEB, value)
    raise UnsupportedSource(stage="route")
