from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..errors import InsufficientContent, PermissionDenied, SourceUnavailable
from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class ChatExtractor(BaseExtractor):
    source_type = SourceType.CHAT

    def __init__(self, settings: object | None = None) -> None:
        self.settings = settings

    @staticmethod
    def _text(message: dict) -> str:
        if message.get("processed_plain_text"):
            return str(message["processed_plain_text"]).strip()
        parts = []
        for segment in message.get("raw_message") or []:
            if isinstance(segment, dict) and segment.get("type") == "text":
                parts.append(str(segment.get("data", "")))
        return "".join(parts).strip()

    @staticmethod
    def _redact(text: str) -> str:
        text = re.sub(r"[\w.+-]+@[\w.-]+\.\w+", "[邮箱已脱敏]", text)
        text = re.sub(r"(?<!\d)1\d{10}(?!\d)", "[手机号已脱敏]", text)
        text = re.sub(r"(?i)Bearer\s+[A-Za-z0-9._-]+", "Bearer [已脱敏]", text)
        text = re.sub(r"(?i)(?:sk-|ghp_)[A-Za-z0-9_-]+", "[密钥已脱敏]", text)
        text = re.sub(r"(?i)(token|secret|password|api[_-]?key|cookie|密钥)\s*[:=]\s*[^\s&]+", r"\1=[已脱敏]", text)
        def clean_url(match: re.Match[str]) -> str:
            url = match.group(0)
            parsed = urlsplit(url)
            safe = [(key, "[已脱敏]") if key.lower() in {"token", "secret", "key", "password", "auth", "code"} else (key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)]
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(safe), ""))
        return re.sub(r"https?://[^\s]+", clean_url, text)

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        settings = self.settings or getattr(ctx, "config", None)
        sources = getattr(settings, "sources", settings)
        trusted = request.stream_id or getattr(ctx, "stream_id", "") or getattr(ctx, "current_stream_id", "")
        if not getattr(sources, "chat_enabled", False) or not trusted or trusted not in getattr(sources, "chat_allowed_streams", []):
            raise PermissionDenied(source_type="chat", stage="permission")
        message_api = getattr(ctx, "message", None)
        if message_api is None:
            raise SourceUnavailable(source_type="chat", stage="message")
        limit = min(request.message_limit, int(getattr(sources, "chat_message_limit", request.message_limit)))
        now = time.time()
        start = now - request.window_minutes * 60
        try:
            if request.target.lower().startswith(("time:", "时间")):
                raw = await message_api.get_by_time_in_chat(trusted, str(int(start)), str(int(now)), limit=limit)
            else:
                raw = await message_api.get_recent(trusted, limit)
        except Exception as exc:
            raise SourceUnavailable(source_type="chat", stage="message") from exc
        if not isinstance(raw, list):
            raise SourceUnavailable(source_type="chat", stage="message")
        valid: list[tuple[float, str, dict]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                timestamp = float(item.get("timestamp", item.get("time", now)))
            except (TypeError, ValueError):
                continue
            if timestamp < start:
                continue
            info = item.get("message_info") if isinstance(item.get("message_info"), dict) else {}
            if item.get("is_command") or item.get("is_notify") or info.get("is_command") or info.get("is_notify"):
                continue
            text = self._text(item)
            if not text or text.startswith("/"):
                continue
            valid.append((timestamp, text, item))
        valid.sort(key=lambda entry: entry[0])
        filtered: list[dict] = []
        previous = None
        for _, text, item in valid:
            if text == previous:
                continue
            filtered.append(item)
            previous = text
        if not filtered:
            raise InsufficientContent(source_type="chat", stage="extract")
        try:
            readable = await message_api.build_readable(filtered, replace_bot_name=True, timestamp_mode="relative", truncate=False)
        except Exception as exc:
            raise SourceUnavailable(source_type="chat", stage="format") from exc
        if not isinstance(readable, str):
            raise SourceUnavailable(source_type="chat", stage="format")
        readable = self._redact(readable)
        return ExtractedContent(source_type=SourceType.CHAT, source_key=f"chat:{trusted}", title="群聊记录", text=readable, source_url=None)
