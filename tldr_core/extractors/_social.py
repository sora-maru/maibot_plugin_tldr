from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import SplitResult, urlsplit

from bs4 import BeautifulSoup, Tag

from ..errors import RateLimited, SourceUnavailable, UnsupportedSource

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
DESKTOP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?)\s*(?:!important)?\s*(?:;|$)", re.I)


def parse_target(target: str, source: str) -> SplitResult:
    value = target.strip()
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
        if parsed.scheme in {"http", "https"} and parsed.username is None and parsed.port in (None, 80, 443):
            return parsed
    except ValueError:
        pass
    raise UnsupportedSource(source_type=source, stage="route")


def mapping(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def api_json(response: dict, source: str) -> dict:
    status = int(response.get("status", 200))
    if status in (403, 429):
        raise RateLimited(source_type=source, stage="fetch", status_code=status)
    if status >= 400:
        raise SourceUnavailable(source_type=source, stage="fetch", status_code=status)
    payload = response.get("json")
    if payload is None:
        body = response.get("body", b"")
        try:
            payload = json.loads(body)
        except (TypeError, ValueError) as exc:
            page = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
            if any(marker in page.lower() for marker in ("<html", "<!doctype", "visitor system", "captcha", "安全验证")):
                raise RateLimited(source_type=source, stage="fetch") from exc
            raise SourceUnavailable(source_type=source, stage="fetch") from exc
    if not isinstance(payload, dict):
        raise SourceUnavailable(source_type=source, stage="fetch")
    return payload


def clean(value: str) -> str:
    value = re.sub(r"[\u200b\ufeff]", "", value)
    return "\n".join(line for raw in value.splitlines() if (line := " ".join(raw.split())))


def plain_text(content: Tag | str) -> str:
    root = BeautifulSoup(content, "html.parser") if isinstance(content, str) else content
    for node in root.select("script, style, noscript, [hidden], [style]"):
        if node.attrs is not None and (node.name in {"script", "style", "noscript"} or node.has_attr("hidden")
                                       or _HIDDEN.search(node.get("style", ""))):
            node.decompose()
    for node in root.find_all(["br", "p", "div", "section", "li", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"]):
        if node.name != "br":
            node.insert_before("\n")
        node.insert_after("\n")
    return clean(root.get_text())


def display_time(value: Any) -> str:
    raw = str(value or "").strip()
    if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", raw):
        return datetime.fromtimestamp(int(raw[:10]), timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    return raw
