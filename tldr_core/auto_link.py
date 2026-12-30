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

_URL_RE = re.compile(r"https?://[^\s<>\"'，！；]+", re.I)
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
    if not _REPLY_PREFIX.match(text):
        return text
    depth = 0
    last_unmatched = -1
    for index, char in enumerate(text):
        if char == "[":
            depth += 1
        elif char == "]":
            if depth:
                depth -= 1
            else:
                last_unmatched = index

    offset = last_unmatched + 1
    while match := _REPLY_PREFIX.match(text, offset):
        depth = 0
        first_close = None
        for index in range(match.start(1), len(text)):
            if text[index] == "[":
                depth += 1
            elif text[index] == "]":
                if first_close is None:
                    first_close = index
                depth -= 1
                if not depth:
                    offset = index + 1
                    break
        else:
            return text[first_close + 1:].lstrip() if first_close is not None else ""
        while offset < len(text) and text[offset].isspace():
            offset += 1
    return text[offset:].lstrip()


def _is_reply(value: Any) -> bool:
    return isinstance(value, dict) and str(value.get("type", "")).lower() == "reply"


def _json_card(text: str) -> dict | list | None:
    if text.startswith(("{", "[")):
        try:
            return json.loads(text)
        except ValueError:
            pass
    return None


def _scan_card(value: Any) -> str | None:
    if isinstance(value, str):
        text = strip_host_reply_prefix(value)
        card = _json_card(text)
        if card is not None:
            return _scan_card(card)
        if "[cq:json," in text.lower():
            pattern = re.compile(r"\[CQ:json,data=(.*?)]", re.I)
            for match in pattern.finditer(text):
                found = _scan_card(_json_card(html.unescape(match[1])))
                if found:
                    return found
            text = pattern.sub(" ", text)
        for match in _URL_RE.finditer(text):
            found = _clean(match.group(0))
            if found:
                return found
        match = _ID_RE.search(text)
        return match.group(0) if match else None
    if isinstance(value, dict):
        if _is_reply(value):
            return None
        for candidate in ("qqdocurl", "jumpUrl", "pcJumpUrl", "url"):
            if isinstance(value.get(candidate), str):
                found = _clean(value[candidate])
                if found:
                    return found
        for child_key, child in value.items():
            if str(child_key).lower() in _SKIP_KEYS:
                continue
            found = _scan_card(child)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for child in value:
            found = _scan_card(child)
            if found:
                return found
    return None


def _card_texts(value: Any, key: str = ""):
    if isinstance(value, str):
        text = strip_host_reply_prefix(value)
        card = _json_card(text)
        if card is not None:
            yield from _card_texts(card, key)
        elif key in {"data", "text", "prompt", "desc", "title", "content"}:
            yield text
    elif isinstance(value, dict) and not _is_reply(value):
        for name, child in value.items():
            name = str(name).lower()
            if name not in _SKIP_KEYS:
                yield from _card_texts(child, name)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _card_texts(child, key)


def _has_reply(raw: Any) -> bool:
    return isinstance(raw, (list, tuple)) and any(_is_reply(part) for part in raw)


def extract_auto_link_target(message: dict[str, Any]) -> str | None:
    raw = message.get("raw_message")
    found = _scan_card(raw)
    if found or _has_reply(raw):
        return found
    for field in ("processed_plain_text", "text", "message"):
        text = message.get(field)
        if isinstance(text, str):
            found = _scan_card(text)
            if found:
                return found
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
    raw = message.get("raw_message")
    if _has_reply(raw):
        return " ".join(_card_texts(raw)).strip()
    return strip_host_reply_prefix(text)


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
