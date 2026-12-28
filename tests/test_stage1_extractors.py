from __future__ import annotations

import asyncio
import gzip
import time
import zlib

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config import SourceSettings
from tldr_core.errors import (
    InsufficientContent,
    PermissionDenied,
    RateLimited,
    SourceUnavailable,
    UnsupportedSource,
)
from tldr_core.extractors import (
    BilibiliExtractor,
    ChatExtractor,
    ExtractionRequest,
    GitHubExtractor,
    WebExtractor,
)
from tldr_core.http_safe import SafeHttpClient, _decompress_limited, resolve_public, validate_public_url
from tldr_core.models import SourceType
from tldr_core.router import route_target


def run(awaitable):
    return asyncio.run(awaitable)


def response(body=b"", *, status=200, content_type="text/html", json=None, headers=None):
    result = {"status": status, "body": body, "content_type": content_type, "headers": headers or {}}
    if json is not None:
        result["json"] = json
    return result


def test_chat_whitelist_requires_enabled_and_trusted_stream():
    settings = SourceSettings(chat_enabled=True, chat_allowed_streams=[" 123456789 ", "  ", "legacy"])
    route = route_target("群聊", settings, trusted_stream_id="host-stream", trusted_group_id="123456789")
    assert route.source_type is SourceType.CHAT and route.stream_id == "host-stream"
    assert route_target("chat", settings, trusted_stream_id="legacy").stream_id == "legacy"
    for stream_id, group_id in [("", "123456789"), ("host-stream", "999"), ("private", "")]:
        with pytest.raises(PermissionDenied):
            route_target("群聊", settings, trusted_stream_id=stream_id, trusted_group_id=group_id)
    settings.chat_enabled = False
    with pytest.raises(PermissionDenied):
        route_target("chat", settings, trusted_stream_id="host-stream", trusted_group_id="123456789")


def test_router_priority_switches_and_targets():
    settings = SourceSettings(chat_enabled=True, chat_allowed_streams=["trusted"])
    assert route_target("chat", settings, trusted_stream_id="trusted").source_type is SourceType.CHAT
    assert route_target("BV1AbC", settings).source_type is SourceType.BILIBILI
    assert route_target("https://github.com/acme/demo", settings).source_type is SourceType.GITHUB
    assert route_target("https://example.com/?q=bilibili.com", settings).source_type is SourceType.WEB
    assert route_target("www.baidu.com", settings).target == "https://www.baidu.com"
    assert route_target("docs.python.org/3/whatsnew/3.13.html", settings).target == "https://docs.python.org/3/whatsnew/3.13.html"
    assert route_target("github.com/octocat/Hello-World", settings) == route_target("https://github.com/octocat/Hello-World", settings)
    assert route_target("b23.tv/abc123", settings).target == "https://b23.tv/abc123"
    with pytest.raises(UnsupportedSource):
        route_target("你好世界", settings)
    with pytest.raises(UnsupportedSource):
        route_target("justwords", settings)
    with pytest.raises(UnsupportedSource):
        route_target("https://example.com/a https://example.com/b", settings)
    with pytest.raises(UnsupportedSource):
        route_target("chat https://example.com", settings, trusted_stream_id="trusted")
    disabled = SourceSettings(bilibili_enabled=False, github_enabled=False, web_enabled=False)
    with pytest.raises(PermissionDenied):
        route_target("BV1AbC", disabled)
    with pytest.raises(PermissionDenied):
        route_target("https://github.com/acme/demo/issues/1", disabled)
    with pytest.raises(UnsupportedSource):
        route_target("https://github.com/acme/demo/issues/1", settings)
    with pytest.raises(UnsupportedSource):
        route_target("https://github.com/acme", settings)


def test_safe_http_rejects_ssrf_credentials_ports_and_redirects():
    for url in ("http://127.0.0.1/", "http://169.254.1.2/", "http://[::1]/", "http://[fc00::1]/", "http://user:pass@example.com/", "http://example.com:8080/"):
        with pytest.raises((PermissionDenied, UnsupportedSource)):
            validate_public_url(url)

    async def resolver(host, port):
        return ["10.0.0.1"]

    with pytest.raises(PermissionDenied):
        run(SafeHttpClient(lambda url: response(b"ok"), resolver=resolver).fetch("https://example.com"))

    calls = []

    async def fetcher(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            return response(status=302, headers={"Location": "/private"})
        return response(b"ok")

    result = run(SafeHttpClient(fetcher, resolver=lambda h, p: asyncio.sleep(0, result=["8.8.8.8"])).fetch("https://example.com/start"))
    assert result["url"] == "https://example.com/private"


def test_safe_http_limits_body_and_streams_gzip():
    with pytest.raises(SourceUnavailable):
        run(SafeHttpClient(lambda url: response(b"x" * 20), max_response_bytes=10).fetch("https://example.com"))
    compressed = gzip.compress(b"expanded" * 100)
    with pytest.raises(SourceUnavailable):
        run(SafeHttpClient(lambda url: response(compressed, headers={"Content-Encoding": "gzip"}), max_decompressed_bytes=20).fetch("https://example.com"))


def test_aiohttp_fetch_reads_all_stream_chunks_and_stops_over_limit():
    class Content:
        def __init__(self, chunks):
            self.chunks = chunks
            self.iterated = 0

        async def iter_chunked(self, size):
            for chunk in self.chunks:
                self.iterated += 1
                yield chunk

    class Response:
        status = 200
        headers = {"Content-Type": "text/html"}
        def __init__(self, chunks):
            self.content = Content(chunks)

    async def fetch(chunks, limit):
        client = SafeHttpClient(max_response_bytes=limit)
        response_obj = Response(chunks)
        body = await client._read_limited_body(response_obj.content, response_obj.status)
        return body, response_obj.content.iterated

    body, count = run(fetch([b"first-", b"second-", b"third"], 32))
    assert body == b"first-second-third" and count == 3
    with pytest.raises(SourceUnavailable):
        run(fetch([b"1234", b"5678", b"9"], 8))

def test_safe_http_brotli_and_unknown_encoding_are_safe():
    payload = b"brotli payload" * 20
    pytest.importorskip("brotli")
    import brotli
    assert _decompress_limited(brotli.compress(payload), "br", len(payload) + 1) == payload
    with pytest.raises(SourceUnavailable):
        _decompress_limited(payload, "compress", 1000)


def test_bilibili_subtitle_and_partition_normalization():
    requests = []

    async def fetcher(url, **kwargs):
        requests.append(url)
        if "view?" in url:
            return response(json={"code": 0, "data": {"aid": 9, "title": "标题", "desc": "简介", "pages": [{"cid": 101}, {"cid": 202}]}})
        if "player/v2" in url:
            return response(json={"code": 0, "data": {"subtitle": {"subtitles": [{"lan": "en", "subtitle_url": "//cdn.example/sub.json"}, {"lan": "zh-CN", "subtitle_url": "https://cdn.example/sub.json"}]}}})
        return response(json={"body": [{"from": 12, "content": "中文句子"}]}, content_type="application/json")

    extractor = BilibiliExtractor(SafeHttpClient(fetcher))
    content = run(extractor.extract(None, ExtractionRequest("BV1AbCd?p=2")))
    assert content.source_key == "BV1AbCd:p2:cid202"
    assert "[012.0s]" in content.text
    assert requests[0].endswith("bvid=BV1AbCd")


def test_bilibili_short_fallback_and_failures():
    async def fetcher(url, **kwargs):
        if "b23.tv" in url:
            return response(status=302, headers={"Location": "https://www.bilibili.com/video/av9?p=1"})
        if "view?" in url:
            return response(json={"code": 0, "data": {"aid": 9, "title": "标题", "desc": "这是足够长的简介内容", "pages": [{"cid": 1}]}})
        if "player/v2" in url:
            return response(json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        if "reply/main" in url:
            return response(json={"code": 0, "data": {"replies": [{"content": {"message": "观众观点"}}]}})
        return response(json={"code": -101})

    content = run(BilibiliExtractor(SafeHttpClient(fetcher)).extract(None, ExtractionRequest("https://b23.tv/x")))
    assert content.partial and "观众观点" in content.text and "观众观点" in content.text
    assert content.coverage_note == "未读取视频内容，仅依据简介／评论"

    async def empty_fetcher(url, **kwargs):
        return response(json={"code": 0, "data": {"aid": 9, "title": "仅标题", "desc": "", "pages": [{"cid": 1}]}})

    with pytest.raises(InsufficientContent):
        run(BilibiliExtractor(SafeHttpClient(empty_fetcher)).extract(None, ExtractionRequest("av9")))

def test_bilibili_requests_use_browser_headers():
    requests = []

    async def fetcher(url, **kwargs):
        requests.append((url, kwargs.get("headers", {})))
        if "b23.tv" in url:
            return response(status=302, headers={"Location": "https://www.bilibili.com/video/BV1AbCd?p=2"})
        if "www.bilibili.com/video" in url:
            return response(status=200)
        if "view?" in url:
            return response(json={"code": 0, "data": {"aid": 9, "title": "title", "desc": "long description content", "pages": [{"cid": 1}, {"cid": 2}]}})
        if "player/v2" in url:
            return response(json={"code": 0, "data": {"subtitle": {"subtitles": []}}})
        if "reply/main" in url:
            return response(json={"code": 0, "data": {"replies": []}})
        raise AssertionError(url)

    content = run(BilibiliExtractor(SafeHttpClient(fetcher)).extract(None, ExtractionRequest("https://b23.tv/abc?p=2&from=share")))
    assert content.source_key == "BV1AbCd:p2:cid2"
    assert all(headers["Referer"] == "https://www.bilibili.com/" for _, headers in requests)
    assert all(headers["User-Agent"].startswith("Mozilla/5.0") for _, headers in requests)


def test_web_noise_query_and_content_type():
    html = "<html><head><title>文章标题</title></head><body><nav>菜单</nav><main><h1>文章标题</h1><p>这是正文第一段，包含足够的公开内容。</p><p>这是正文第二段，用于确认抽取和去噪行为。</p></main><script>bad</script></body></html>".encode()
    extractor = WebExtractor(SafeHttpClient(lambda url, **kwargs: response(html)))
    content = run(extractor.extract(None, ExtractionRequest("https://example.com/doc?keep=1&utm_source=x#frag")))
    assert content.title == "文章标题" and "菜单" not in content.text
    assert content.source_key == "https://example.com/doc?keep=1"

    with pytest.raises(InsufficientContent):
        run(WebExtractor(SafeHttpClient(lambda url, **kwargs: response("<title>标题</title>".encode()))).extract(None, ExtractionRequest("https://example.com")))
    with pytest.raises(UnsupportedSource):
        run(WebExtractor(SafeHttpClient(lambda url, **kwargs: response(b"\x00\x01", content_type="application/pdf"))).extract(None, ExtractionRequest("https://example.com/a.pdf")))

def test_web_charset_from_content_type():
    text = "\u8fd9\u662f\u8db3\u591f\u957f\u7684\u6b63\u6587\u5185\u5bb9\uff0c\u7528\u4e8e\u9a8c\u8bc1\u7f51\u9875\u7f16\u7801\u68c0\u6d4b\u80fd\u591f\u6b63\u786e\u89e3\u7801\u3002"
    html = f"<html><head><title>\u6807\u9898</title></head><body><main><p>{text}</p><p>{text}</p></main></body></html>".encode("gbk")
    result = run(WebExtractor(SafeHttpClient(lambda url, **kwargs: response(html, content_type="text/html; charset=gbk"))).extract(None, ExtractionRequest("https://example.com/gbk")))
    assert "\u8fd9\u662f\u8db3\u591f\u957f\u7684\u6b63\u6587\u5185\u5bb9" in result.text


def test_github_sections_release_and_errors():
    async def fetcher(url, **kwargs):
        if url.endswith("/languages"):
            return response(json={"Python": 100})
        if url.endswith("/readme"):
            import base64
            return response(json={"content": base64.b64encode("# README\n说明文档".encode()).decode()})
        if url.endswith("/releases/latest"):
            return response(status=404, json={})
        return response(json={"name": "demo", "description": "公开仓库", "default_branch": "main"})

    content = run(GitHubExtractor(SafeHttpClient(fetcher)).extract(None, ExtractionRequest("https://WWW.GITHUB.COM/acme/demo.git")))
    assert "仓库语言统计" in content.text and "README 说明文档" in content.text and "暂无正式 Release" in content.text
    assert not content.partial

    async def not_found(url, **kwargs):
        return response(status=404, json={})

    with pytest.raises(SourceUnavailable):
        run(GitHubExtractor(SafeHttpClient(not_found)).extract(None, ExtractionRequest("https://github.com/a/b")))

    async def limited(url, **kwargs):
        return response(status=429, json={})

    with pytest.raises(RateLimited):
        run(GitHubExtractor(SafeHttpClient(limited)).extract(None, ExtractionRequest("https://github.com/a/b")))


def test_chat_host_dict_sort_filter_redact_and_errors():
    settings = SimpleNamespace(chat_enabled=True, chat_allowed_streams=["trusted"], chat_message_limit=10)
    now = time.time()
    messages = [
        {"message_id": "old", "timestamp": str(now - 7200), "processed_plain_text": "过期"},
        {"message_id": "b", "timestamp": str(now - 10), "raw_message": [{"type": "text", "data": "第二条"}]},
        {"message_id": "a", "timestamp": str(now - 20), "processed_plain_text": "第一条 email@example.com token=abc"},
        {"message_id": "cmd", "timestamp": str(now - 5), "is_command": True, "processed_plain_text": "/tldr"},
        {"message_id": "dup", "timestamp": str(now - 4), "processed_plain_text": "第二条"},
        {"message_id": "image", "timestamp": str(now - 3), "raw_message": [{"type": "image", "data": "x"}]},
    ]
    api = SimpleNamespace(get_recent=AsyncMock(return_value=messages), build_readable=AsyncMock(return_value="第一条 email@example.com token=abc\n第二条"))
    ctx = SimpleNamespace(config=SimpleNamespace(sources=settings), stream_id="wrong", message=api)
    content = run(ChatExtractor().extract(ctx, ExtractionRequest("chat", stream_id="trusted", window_minutes=60)))
    assert "邮箱已脱敏" in content.text and "token=[已脱敏]" in content.text
    assert content.source_url is None
    api.build_readable.assert_awaited_once()
    assert api.build_readable.await_args.kwargs["replace_bot_name"] is True
    assert api.get_recent.await_args.args == ("trusted", 10)

    denied_ctx = SimpleNamespace(config=SimpleNamespace(sources=settings), stream_id="trusted", message=api)
    with pytest.raises(PermissionDenied):
        run(ChatExtractor().extract(denied_ctx, ExtractionRequest("chat", stream_id="other")))

    api.get_recent = AsyncMock(return_value={"success": False, "error": "denied"})
    with pytest.raises(SourceUnavailable):
        run(ChatExtractor().extract(denied_ctx, ExtractionRequest("chat", stream_id="trusted")))
