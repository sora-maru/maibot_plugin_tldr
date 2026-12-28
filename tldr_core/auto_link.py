from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import urlsplit

from .extractors.nga import NGA_HOSTS
from .extractors import BilibiliExtractor, TiebaExtractor, WechatExtractor, WeiboExtractor

_SHARE_DOMAINS = BilibiliExtractor.supported_hosts | TiebaExtractor.domains | WechatExtractor.domains | WeiboExtractor.domains

_URL_RE = re.compile(r"https?://[^\s<>，！；]+", re.I)
_ID_RE = re.compile(r"\b(?:BV[0-9A-Za-z]{10}|av\d+)\b", re.I)
_TRAILING = "\uff09)]\u3001\u3002，！；？】》”’,\"' >"
_SKIP_KEYS = {"icon", "preview"}
_SKIP_HOSTS = {"m.q.qq.com", "open.gtimg.cn"}
_IMAGE_EXT = re.compile(r"\.(?:jpg|jpeg|png|webp|gif)(?:$|[?#])", re.I)


def _clean(value: str) -> str | None:
    value = re.sub(r"&(?:[A-Za-z0-9]+|#\d+|#[xX][0-9a-fA-F]+);", lambda match: html.unescape(match[0]), value)
    value = value.strip().rstrip(_TRAILING)
    if not value:
        return None
    if value.lower().startswith(("http://", "https://")):
        parsed = urlsplit(value)
        host = (parsed.hostname or "").rstrip(".")
        if host in NGA_HOSTS and parsed.path == "/read.php":
            value = re.split(r"[。？】）》、”’]", value, maxsplit=1)[0]
        elif any(host == domain or host.endswith("." + domain) for domain in _SHARE_DOMAINS):
            value = re.split(r"[。？】）》、”’…，！；」』]", value, maxsplit=1)[0].rstrip(".!;:)")
        if (parsed.hostname or "").lower() in _SKIP_HOSTS or _IMAGE_EXT.search(value):
            return None
    return value


def _scan_card(value: Any, key: str = "") -> str | None:
    if isinstance(value, str):
        for candidate in _json_candidates(value):
            found = _scan_card(candidate, key)
            if found:
                return found
        return None
    if isinstance(value, dict):
        for candidate in ("qqdocurl", "jumpUrl", "pcJumpUrl", "url"):
            if candidate in value and candidate not in _SKIP_KEYS:
                found = _clean(str(value[candidate]))
                if found:
                    return found
        for child_key, child in value.items():
            if str(child_key).lower() in _SKIP_KEYS:
                continue
            found = _scan_card(child, str(child_key))
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _scan_card(child, key)
            if found:
                return found
    return None


def _json_candidates(text: str) -> list[Any]:
    candidates: list[Any] = []
    for match in re.finditer(r"\[CQ:json,data=(.*?)]", html.unescape(text), re.I):
        raw = match.group(1).replace("\\/", "/")
        try:
            candidates.append(json.loads(raw))
        except (TypeError, ValueError):
            continue
    stripped = text.strip().replace("\\/", "/")
    if stripped.startswith(("{", "[")):
        try:
            candidates.append(json.loads(stripped))
        except (TypeError, ValueError):
            pass
    return candidates


def extract_auto_link_target(message: dict[str, Any]) -> str | None:
    raw = message.get("raw_message")
    found = _scan_card(raw)
    if found:
        return found
    for field in ("processed_plain_text", "text", "message"):
        text = message.get(field)
        if not isinstance(text, str):
            continue
        for candidate in _json_candidates(text):
            found = _scan_card(candidate)
            if found:
                return found
        for match in _URL_RE.finditer(text):
            found = _clean(match.group(0))
            if found:
                return found
        match = _ID_RE.search(text)
        if match:
            return match.group(0)
    return None
