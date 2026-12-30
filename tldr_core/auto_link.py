from __future__ import annotations

import html
import json
import re
from typing import Any
from urllib.parse import urlsplit

from .extractors.nga import NGA_HOSTS
from .router import _valid_bare_host
from .extractors import BilibiliExtractor, TiebaExtractor, WechatExtractor, WeiboExtractor

_SHARE_DOMAINS = BilibiliExtractor.supported_hosts | TiebaExtractor.domains | WechatExtractor.domains | WeiboExtractor.domains

_URL_RE = re.compile(r"https?://[^\s<>，！；]+", re.I)
_ID_RE = re.compile(r"\b(?:BV[0-9A-Za-z]{10}|av\d+)\b", re.I)
_TRAILING = "\uff09)]\u3001\u3002，！；？】》”’,\"' >"
_SKIP_KEYS = {"icon", "preview", "reply", "reply_message", "target_message_content"}
_REPLY_PREFIX = re.compile(r"(?:@[^\s\[]+\s*)?(\[回复了)(?:一条消息，但原消息已无法访问\]|[^\n]*?的消息[:：])")
_SKIP_HOSTS = {"m.q.qq.com", "open.gtimg.cn"}
_IMAGE_EXT = re.compile(r"\.(?:jpg|jpeg|png|webp|gif)(?:$|[?#])", re.I)


def _clean(value: str) -> str | None:
    value = re.sub(r"&(?:[A-Za-z0-9]+|#\d+|#[xX][0-9a-fA-F]+);", lambda match: html.unescape(match[0]), value)
    value = value.strip().rstrip(_TRAILING)
    if not value:
        return None
    if value.lower().startswith(("http://", "https://")):
        try:
            parsed = urlsplit(value)
        except ValueError:
            return None
        host = (parsed.hostname or "").rstrip(".")
        if host in NGA_HOSTS and parsed.path == "/read.php":
            value = re.split(r"[。？】）》、”’]", value, maxsplit=1)[0]
        elif any(host == domain or host.endswith("." + domain) for domain in _SHARE_DOMAINS):
            value = re.split(r"[。？】）》、”’…，！；」』]", value, maxsplit=1)[0].rstrip(".!;:)")
        if (parsed.hostname or "").lower() in _SKIP_HOSTS or _IMAGE_EXT.search(value):
            return None
    return value


def strip_host_reply_prefix(text: str) -> str:
    text = re.sub(r"\[CQ:reply(?:,[^\]]*)?\]", "", text, flags=re.I).lstrip()
    while match := _REPLY_PREFIX.match(text):
        depth = 0
        for index in range(match.start(1), len(text)):
            if text[index] == "[":
                depth += 1
            elif text[index] == "]":
                depth -= 1
                if depth == 0:
                    text = text[index + 1:].lstrip()
                    break
        else:
            return ""
    return text


def _is_reply(value: Any) -> bool:
    return isinstance(value, dict) and str(value.get("type", "")).lower() == "reply"


def _scan_card(value: Any, key: str = "") -> str | None:
    if isinstance(value, str):
        for candidate in _json_candidates(strip_host_reply_prefix(value)):
            found = _scan_card(candidate, key)
            if found:
                return found
        return None
    if isinstance(value, dict):
        if _is_reply(value):
            return None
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
    elif isinstance(value, (list, tuple)):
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


def _reply_text(message: dict[str, Any]) -> str | None:
    raw = message.get("raw_message")
    if not isinstance(raw, (list, tuple)) or not any(_is_reply(part) for part in raw):
        return None
    parts = []
    for segment in raw:
        if not isinstance(segment, dict) or str(segment.get("type", "")).lower() != "text":
            continue
        data = segment.get("data")
        if isinstance(data, dict):
            data = data.get("text")
        value = data or segment.get("text")
        if isinstance(value, str):
            parts.append(value)
    return " ".join(parts).strip()


def extract_auto_link_target(message: dict[str, Any]) -> str | None:
    found = _scan_card(message.get("raw_message"))
    if found:
        return found
    own_text = _reply_text(message)
    texts = [own_text] if own_text is not None else [
        message.get(field) for field in ("processed_plain_text", "text", "message")
    ]
    for text in texts:
        if not isinstance(text, str):
            continue
        text = strip_host_reply_prefix(text)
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


def ignored_domains(entries: list[str]) -> set[str]:
    domains = set()
    for entry in entries:
        value = entry.strip().strip(".")
        try:
            parsed = urlsplit(value if "://" in value else "https://" + value)
            domain = (parsed.hostname or "").strip(".").lower()
            if parsed.scheme in {"http", "https"} and _valid_bare_host(domain):
                domains.add(domain)
        except ValueError:
            continue
    return domains


def reply_id(message: dict[str, Any], kwargs: dict[str, Any]) -> str:
    for source in (message, kwargs, message.get("message_info"), kwargs.get("message_info")):
        if isinstance(source, dict) and str(source.get("reply_to") or "").strip():
            return str(source["reply_to"]).strip()
    for raw in (message.get("raw_message"), kwargs.get("raw_message")):
        if isinstance(raw, str):
            match = re.search(r"\[CQ:reply,id=([^,\]]+)", raw, re.I)
            if match:
                return match[1].strip()
        elif isinstance(raw, (list, tuple)):
            for segment in raw:
                if not _is_reply(segment):
                    continue
                value = segment.get("target_message_id") or segment.get("data")
                if isinstance(value, dict):
                    value = value.get("target_message_id") or value.get("message_id") or value.get("id")
                if value:
                    return str(value).strip()
    return ""


def quoted_text(message: dict[str, Any], text: str) -> str:
    own_text = _reply_text(message)
    return strip_host_reply_prefix(own_text if own_text is not None else text)


def quoted_target(message: dict[str, Any], text: str) -> str | None:
    text = quoted_text(message, text)
    target = extract_auto_link_target(message)
    if not target and text != message.get("processed_plain_text"):
        target = extract_auto_link_target({"text": text})
    if target and target.lower().startswith(("https://", "http://")):
        return target
    for candidate in (target, text):
        if candidate and (re.fullmatch(r"(?:cv\d+|BV[A-Za-z0-9]+|av\d+)", candidate, re.I) or _valid_bare_host(candidate)):
            return candidate
    return None
