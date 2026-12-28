from __future__ import annotations

import asyncio
import hashlib
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import Any, Literal

from .cache import MemoryCache
from .errors import RateLimited, UnsupportedSource
from .extractors import (
    BilibiliExtractor, ChatExtractor, ExtractionRequest, GitHubExtractor, WebExtractor, XiaoheiheExtractor,
    NgaExtractor, TiebaExtractor, WechatExtractor, WeiboExtractor, XiaohongshuExtractor,
)
from .http_safe import SafeHttpClient
from .models import ExtractedContent, SourceType, SummaryResult
from .router import Route, route_target
from .summarizer import Summarizer

SummaryMode = Literal["manual", "auto"]


def _network_options(settings: Any) -> dict[str, Any]:
    network = getattr(settings, "network", None)
    return {
        "proxy_url": getattr(network, "proxy_url", ""),
        "timeout_seconds": getattr(network, "timeout_seconds", 10.0),
        "retry_count": getattr(network, "retry_count", 2),
    }


class TldrPipeline:
    @staticmethod
    def _canonical_route_key(route: Route) -> str:
        if route.source_type is SourceType.WECHAT:
            return WechatExtractor.normalize(route.target).key
        if route.source_type is SourceType.TIEBA:
            return TiebaExtractor.normalize(route.target).key
        if route.source_type is SourceType.WEIBO:
            return WeiboExtractor.normalize(route.target).key
        if route.source_type is SourceType.NGA:
            return NgaExtractor.normalize(route.target).key
        if route.source_type is SourceType.BILIBILI:
            identifier, page, canonical = BilibiliExtractor.normalize(route.target)
            if identifier == "short":
                parsed = urlsplit(canonical)
                return f"bilibili:short:{parsed.hostname}{parsed.path}:p{page}"
            if identifier.startswith(("cv", "opus:", "dynamic:")):
                return f"bilibili:{identifier}"
            return f"bilibili:{identifier}:p{page}"
        if route.source_type is SourceType.XIAOHEIHE:
            link_id, _ = XiaoheiheExtractor.normalize(route.target)
            return f"xiaoheihe:{link_id}"
        if route.source_type is SourceType.XIAOHONGSHU:
            note_id, _, _, url = XiaohongshuExtractor.normalize(route.target)
            if note_id == "short":
                parsed = urlsplit(url)
                return f"xiaohongshu:short:{parsed.hostname}{parsed.path}"
            return f"xiaohongshu:{note_id}"
        if route.source_type is SourceType.GITHUB:
            parsed = urlsplit(route.target if "://" in route.target else f"https://{route.target}")
            parts = [part for part in parsed.path.split("/") if part]
            repo = parts[1].removesuffix(".git") if len(parts) > 1 else ""
            return f"github:{parts[0].lower()}/{repo.lower()}"
        if route.source_type is SourceType.WEB:
            parsed = urlsplit(route.target if "://" in route.target else f"https://{route.target}")
            query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True) if not key.lower().startswith(("utm_", "fbclid", "gclid", "mc_"))]
            return f"web:{urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path or '/', urlencode(query), ''))}"
        return f"chat:{route.stream_id}"

    def __init__(self, settings: Any) -> None:
        self.settings = settings
        self.config_generation = 0
        self.cache: MemoryCache[SummaryResult] = MemoryCache()
        self.cooldowns: MemoryCache[bool] = MemoryCache()
        self.inflight: dict[tuple[str, int], asyncio.Task[SummaryResult]] = {}
        self._semaphore = asyncio.Semaphore(int(settings.trigger.max_concurrent))
        self._http = SafeHttpClient(**_network_options(settings))
        self._bilibili = BilibiliExtractor(self._http, settings=settings.sources)

    def update_settings(self, settings: Any) -> None:
        old_limit = int(self.settings.trigger.max_concurrent)
        self.settings = settings
        self._bilibili.settings = settings.sources
        self._http.update_network(**_network_options(settings))
        if old_limit != int(settings.trigger.max_concurrent):
            self._semaphore = asyncio.Semaphore(int(settings.trigger.max_concurrent))

    def clear(self) -> None:
        self.cache.clear()
        self.cooldowns.clear()
        self._http.clear_proxy_cache()

    def cancel(self) -> None:
        for task in self.inflight.values():
            if not task.done():
                task.cancel()
        self.inflight.clear()
        self.clear()

    def _route(self, target: str, stream_id: str, *, group_id: str = "") -> Route:
        return route_target(target, self.settings.sources, trusted_stream_id=stream_id, trusted_group_id=group_id)

    def _extractor(self, route: Route) -> Any:
        if route.source_type is SourceType.WECHAT:
            return WechatExtractor(self._http)
        if route.source_type is SourceType.TIEBA:
            return TiebaExtractor(self._http)
        if route.source_type is SourceType.WEIBO:
            return WeiboExtractor(self._http, settings=self.settings.sources)
        if route.source_type is SourceType.NGA:
            return NgaExtractor(self._http, settings=self.settings.sources)
        if route.source_type is SourceType.BILIBILI:
            return self._bilibili
        if route.source_type is SourceType.XIAOHEIHE:
            return XiaoheiheExtractor(self._http, settings=self.settings.sources)
        if route.source_type is SourceType.XIAOHONGSHU:
            return XiaohongshuExtractor(self._http, settings=self.settings.sources)
        if route.source_type is SourceType.GITHUB:
            return GitHubExtractor(self._http)
        if route.source_type is SourceType.CHAT:
            return ChatExtractor(self.settings)
        if route.source_type is SourceType.WEB:
            return WebExtractor(self._http)
        raise UnsupportedSource(stage="route")

    def _cache_route_key(self, ctx: Any, route: Route) -> str:
        route_key = self._canonical_route_key(route)
        if route.source_type in (SourceType.NGA, SourceType.XIAOHEIHE, SourceType.XIAOHONGSHU, SourceType.WEIBO):
            if route.source_type is SourceType.WEIBO:
                token = WeiboExtractor.cookie_value(self.settings.sources)
            elif route.source_type is SourceType.NGA:
                token = NgaExtractor.cookie_value(self.settings.sources)
            elif route.source_type is SourceType.XIAOHONGSHU:
                token = XiaohongshuExtractor.cookie_value(self.settings.sources)
            else:
                token = XiaoheiheExtractor.token_value(self.settings.sources)
            fingerprint = hashlib.sha256(token.encode()).hexdigest()[:24] if token else "anonymous"
            return f"{route_key}:{fingerprint}"
        if route.source_type is SourceType.BILIBILI:
            from .bili_auth import credential_fingerprint, resolve_bilibili_credential
            own_dir = getattr(getattr(ctx, "paths", None), "data_dir", None)
            sources = self.settings.sources
            credential, source = resolve_bilibili_credential(
                own_dir,
                share_bilibili_login=bool(getattr(sources, "bilibili_share_login", True)),
                manual_sessdata=str(getattr(sources, "bilibili_sessdata", "") or ""),
            )
            route_key = f"{route_key}:{credential_fingerprint(credential, source)}"
        return route_key

    def _chunk_limit(self, mode: SummaryMode) -> int:
        summary = self.settings.summary
        return min(summary.max_chunks, summary.auto_max_chunks) if mode == "auto" else summary.max_chunks

    async def summarize_text(self, ctx: Any, *, title: str, text: str, source_key: str) -> SummaryResult:
        content = ExtractedContent(source_type=SourceType.CHAT, source_key=source_key, title=title, text=text)
        async with self._semaphore:
            return await Summarizer(self.settings.summary).summarize(ctx, content)

    async def _compute(
        self, ctx: Any, route: Route, generation: int, group_id: str = "", mode: SummaryMode = "manual",
    ) -> SummaryResult:
        async with self._semaphore:
            request = ExtractionRequest(
                target=route.target,
                stream_id=route.stream_id,
                group_id=group_id,
                message_limit=self.settings.sources.chat_message_limit,
                window_minutes=self.settings.sources.chat_window_minutes,
            )
            route_key = self._cache_route_key(ctx, route)
            limit = self._chunk_limit(mode)
            summary_settings = self.settings.summary.model_copy(update={"max_chunks": limit})
            content: ExtractedContent = await self._extractor(route).extract(ctx, request)
            summary = await Summarizer(summary_settings).summarize(ctx, content)
        if route.source_type is not SourceType.CHAT and generation == self.config_generation and route_key == self._cache_route_key(ctx, route):
            self.cache.put(
                (f"{route_key}:c{limit}", generation),
                summary,
                ttl_seconds=self.settings.trigger.cache_ttl_seconds,
            )
        return summary

    async def process(
        self, ctx: Any, target: str, stream_id: str, *, group_id: str = "", mode: SummaryMode = "manual",
    ) -> SummaryResult:
        route = self._route(target, stream_id, group_id=group_id)
        route_key = f"{self._cache_route_key(ctx, route)}:c{self._chunk_limit(mode)}"
        cooldown_key = (stream_id, route_key, mode)
        cooldown_seconds = self.settings.trigger.cooldown_seconds
        if cooldown_seconds > 0 and not self.cooldowns.remember_once(
            cooldown_key, True, ttl_seconds=cooldown_seconds
        ):
            raise RateLimited(source_type=route.source_type.value, stage="cooldown")
        generation = self.config_generation
        if route.source_type is not SourceType.CHAT:
            cached = self.cache.get((route_key, generation))
            if cached is not None:
                return cached
        key = (route_key, generation)
        task = self.inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._compute(ctx, route, generation, group_id, mode))
            self.inflight[key] = task

            def cleanup(done: asyncio.Task[SummaryResult]) -> None:
                if self.inflight.get(key) is done:
                    self.inflight.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(cleanup)
        if mode == "auto":
            return await asyncio.shield(task)
        return await task
