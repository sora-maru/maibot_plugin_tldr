import asyncio
import gzip
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
import pytest

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core.auto_link import extract_auto_link_target
from tldr_core.errors import PermissionDenied, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import ExtractionRequest
from tldr_core.http_safe import SafeHttpClient
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target


SOURCES = [
    ("wechat", "微信公众号", "https://mp.weixin.qq.com/s/abc-123"),
    ("tieba", "百度贴吧", "https://tieba.baidu.com/p/123?pn=2"),
    ("weibo", "微博", "https://weibo.com/123/P5kWdcfDe"),
    ("bilibili", "", "https://www.bilibili.com/read/cv123"),
    ("bilibili", "", "https://t.bilibili.com/123"),
    ("bilibili", "", "https://m.bilibili.com/opus/123"),
]


@pytest.mark.parametrize("source,label,url", SOURCES)
def test_source_controls_and_share_links(source, label, url):
    plugin = create_plugin()
    plugin._set_context(SimpleNamespace(logger=Mock()))
    plugin._run = AsyncMock(return_value="摘要")
    plugin._send_summary = AsyncMock()
    trigger, switch = "auto_link_" + source, source + "_enabled"
    assert getattr(TldrConfig().trigger, trigger) and getattr(SourceSettings(), switch)
    assert route_target(url, SourceSettings(web_enabled=False)).source_type.value == source
    with pytest.raises(PermissionDenied) as error:
        route_target(url, SourceSettings(**{switch: False}))
    assert (error.value.source_type, error.value.stage) == (source, "route")
    for mark in "，。！】）？》":
        message = {"text": f"分享：{url}{mark}点击查看", "stream_id": "group"}
        assert extract_auto_link_target(message) == url
    for enabled in (False, True):
        settings = TldrConfig(trigger={trigger: enabled, "auto_link_web": False})
        plugin.set_plugin_config(settings.model_dump())
        asyncio.run(plugin._auto_link_worker(message, settings, {}, "user", "bot"))
        assert plugin._run.await_count == int(enabled)
    plugin._run.assert_awaited_once_with(url, "group", group_id="", mode="auto")
    sections = plugin.get_webui_config_schema()["sections"]
    if label:
        assert sections["sources"]["fields"][switch]["label"] == "启用" + label
        assert sections["trigger"]["fields"][trigger]["label"] == "自动省流" + label
    else:
        assert "专栏" in sections["sources"]["fields"][switch]["description"]
        assert "动态" in sections["trigger"]["fields"][trigger]["description"]


@pytest.mark.parametrize("source,label,url", SOURCES)
@pytest.mark.parametrize("error", [PermissionDenied(stage="dns"), asyncio.CancelledError()])
def test_injected_client_propagates(source, label, url, error):
    pipeline = TldrPipeline(TldrConfig())
    pipeline._http.fetcher = AsyncMock(side_effect=error)
    route = pipeline._route(url, "")
    extractor = pipeline._extractor(route)
    assert extractor.http is pipeline._http
    with pytest.raises(type(error)) as caught:
        asyncio.run(extractor.extract(None, ExtractionRequest(route.target)))
    assert caught.value is error


@pytest.mark.parametrize("source,url", [
    ("wechat", "mp.weixin.qq.com/mp/profile_ext"), ("wechat", "mp.weixin.qq.com/s?idx=1"),
    ("tieba", "tieba.baidu.com/f?kw=1"), ("tieba", "wapp.baidu.com/p/12xx"),
    ("weibo", "weibo.com/"), ("weibo", "s.weibo.com/weibo?q=1"), ("weibo", "weibo.com/u/123"),
    ("bilibili", "www.bilibili.com/read/cv123abc"), ("bilibili", "www.bilibili.com/other/cv123"),
])
def test_no_web_fallback(source, url):
    with pytest.raises(UnsupportedSource) as error:
        route_target(url, SourceSettings())
    assert (error.value.source_type, error.value.stage) == (source, "route")


def test_unrelated_links_untouched():
    for url in ("https://t.cn/123", "https://example.org/攻略（上篇）/cv123", "https://example.org/av123"):
        assert route_target(url, SourceSettings()).source_type.value == "web"
        assert extract_auto_link_target({"text": url}) == url
    assert extract_auto_link_target({"text": "cv123"}) is None


def test_single_hop_still_checks_url_dns_and_proxy_fallback():
    resolver = AsyncMock(side_effect=[["10.0.0.1"], ["1.1.1.1"]])
    fetcher = AsyncMock(side_effect=[TimeoutError(), {"status": 302, "headers": {"Location": "https://other.example/"}}])
    client = SafeHttpClient(fetcher, resolver=resolver, proxy_url="http://proxy.example", retry_count=1)
    for url in ("http://127.0.0.1/", "https://example.org/"):
        with pytest.raises(PermissionDenied):
            asyncio.run(client.fetch(url, follow_redirects=False))
    result = asyncio.run(client.fetch("https://example.org/", follow_redirects=False))
    assert result["status"] == 302 and result["url"] == "https://example.org/"
    assert result["headers"]["location"] == "https://other.example/"
    assert [call.kwargs["proxy"] for call in fetcher.await_args_list] == [None, "http://proxy.example"]
    assert resolver.await_count == 2


def test_per_request_stream_and_decompression_limits(monkeypatch):
    body = b"a" * 100
    zipped = gzip.compress(body)
    session = MagicMock()
    request = MagicMock()
    session.return_value.__aenter__.return_value.get = request
    response = MagicMock()
    request.return_value.__aenter__.return_value = response
    response.status = 200
    response.headers = {"Content-Encoding": "gzip"}
    response.content.iter_chunked.return_value.__aiter__.return_value = [zipped[:5], zipped[5:]]
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    monkeypatch.setattr(aiohttp, "TCPConnector", Mock())
    client = SafeHttpClient(max_response_bytes=5, max_decompressed_bytes=20)
    url = "https://example.org/"
    result = asyncio.run(client.fetch(url, max_response_bytes=len(zipped), max_decompressed_bytes=len(body)))
    assert result["body"] == body
    for limits, stage in [({}, "body"), ({"max_response_bytes": len(zipped)}, "decompress")]:
        with pytest.raises(SourceUnavailable) as caught:
            asyncio.run(client.fetch(url, **limits))
        assert caught.value.stage == stage
    client.fetcher = AsyncMock(return_value={"body": b"1234"})
    with pytest.raises(SourceUnavailable):
        asyncio.run(client.fetch(url, max_response_bytes=3))
