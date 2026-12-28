import asyncio
import socket
import traceback
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import aiohttp
import pytest
from pydantic import ValidationError

from config import NetworkSettings, TldrConfig
from tldr_core.errors import PermissionDenied, SourceUnavailable, UnsupportedSource
from tldr_core.http_safe import SafeHttpClient, resolve_public
from tldr_core.models import SourceType
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import Route


URL = "https://api.github.com/repos/example/test"
PROXY = "http://proxy-user:proxy-secret@127.0.0.1:7890"


def test_proxy_normalization():
    settings = NetworkSettings(proxy_url="  " + PROXY + "  ")
    assert settings.proxy_url == PROXY
    assert "proxy-secret" not in repr(settings)
    settings.proxy_url = " HTTPS://[::1]:7890 "
    assert settings.proxy_url == "HTTPS://[::1]:7890"
    settings.proxy_url = "   "
    assert settings.proxy_url == ""


@pytest.mark.parametrize("address", [
    "socks5://proxy:1234", "http://:1234", "https://[bad", "http://bad host",
    "http://host:65536", "http://host:0", "http://proxy-secret@host:bad",
])
def test_invalid_proxy(address):
    with pytest.raises(ValidationError, match="代理地址") as error:
        TldrConfig(network={"proxy_url": address})
    assert "proxy-secret" not in str(error.value)


def test_fallback_remembers_only_successful_host_and_expires(monkeypatch):
    now = 0.0
    resolver = AsyncMock(side_effect=TimeoutError())
    fetcher = AsyncMock(side_effect=lambda *args, **kwargs: {"body": b"ok"})
    client = SafeHttpClient(fetcher, resolver=resolver, proxy_url=PROXY, proxy_host_ttl_seconds=5)
    monkeypatch.setattr(client._proxy_hosts, "_clock", lambda: now)
    result = asyncio.run(client.fetch(URL, headers={"Accept": "text/plain"}))
    assert result["body"] == b"ok" and "proxy-secret" not in repr(result)
    fetcher.assert_awaited_once_with(URL, headers={"Accept": "text/plain"}, proxy=PROXY)
    asyncio.run(client.fetch("https://API.GITHUB.COM/other"))
    assert resolver.await_count == 1
    asyncio.run(client.fetch("https://other.example.com/"))
    assert resolver.await_count == 2
    now = 5.0
    asyncio.run(client.fetch(URL))
    assert resolver.await_count == 3


@pytest.mark.parametrize("failure, retries, stage", [
    (TimeoutError, 0, "timeout"), (aiohttp.ServerTimeoutError, 2, "timeout"),
    (aiohttp.ClientConnectionError, 1, "fetch"), (ConnectionError, 3, "fetch"),
])
def test_exhaustion_does_not_expose_proxy(failure, retries, stage, caplog):
    attempts = []

    async def fetcher(url, *, proxy):
        attempts.append(proxy)
        raise failure(str(proxy))

    with pytest.raises(SourceUnavailable) as caught:
        asyncio.run(SafeHttpClient(fetcher, proxy_url=PROXY, retry_count=retries).fetch(URL))
    assert attempts == [None] + [PROXY] * retries
    error = caught.value
    assert (error.source_type, error.stage) == ("web", stage)
    diagnostic = caplog.text + repr(error.log_fields()) + "".join(traceback.format_exception(error))
    assert "proxy-secret" not in diagnostic and "proxy-user" not in diagnostic
    assert error.__context__ is None


def test_no_proxy_timeout_and_retry():
    calls = []

    async def fetcher(url, **kwargs):
        calls.append(kwargs["proxy"])
        if len(calls) == 1:
            await asyncio.sleep(1)
        return {"status": 200}

    client = SafeHttpClient(fetcher, timeout_seconds=0.05)
    assert asyncio.run(client.fetch(URL))["status"] == 200
    assert calls == [None, None]


@pytest.mark.parametrize("status", [403, 429, 503])
def test_http_status_does_not_trigger_fallback(status):
    fetcher = AsyncMock(return_value={"status": status})
    assert asyncio.run(SafeHttpClient(fetcher, proxy_url=PROXY).fetch(URL))["status"] == status
    fetcher.assert_awaited_once_with(URL, proxy=None, headers=None)


@pytest.mark.parametrize("error", [
    PermissionDenied(), UnsupportedSource(), SourceUnavailable(stage="body"), asyncio.CancelledError(), TypeError(),
])
def test_non_transport_errors_propagate_unchanged(error):
    fetcher = Mock(side_effect=error)
    with pytest.raises(type(error)) as caught:
        asyncio.run(SafeHttpClient(fetcher, proxy_url=PROXY).fetch(URL))
    assert caught.value is error
    fetcher.assert_called_once()


def test_failed_cached_proxy_reverts_to_direct_next_time():
    fetcher = AsyncMock(side_effect=[OSError(), {}, TimeoutError(), ConnectionError(), {}])
    client = SafeHttpClient(fetcher, proxy_url=PROXY, retry_count=1)
    asyncio.run(client.fetch(URL))
    with pytest.raises(SourceUnavailable) as caught:
        asyncio.run(client.fetch(URL))
    assert caught.value.stage == "fetch"
    asyncio.run(client.fetch(URL))
    assert [call.kwargs["proxy"] for call in fetcher.await_args_list] == [None, PROXY, PROXY, PROXY, None]


@pytest.mark.parametrize("host", [
    "127.0.0.1", "10.0.0.1", "[::1]", "localhost", "sub.localhost", "host.LOCAL.", "db.internal", "single",
])
def test_proxy_target_denied_before_proxy_request(host):
    fetcher = AsyncMock(side_effect=TimeoutError())
    client = SafeHttpClient(fetcher, proxy_url=PROXY)
    with pytest.raises(PermissionDenied) as caught:
        asyncio.run(client.fetch(f"https://{host}/"))
    assert (caught.value.source_type, caught.value.stage) == ("web", "url")
    assert all(call.kwargs["proxy"] is None for call in fetcher.await_args_list)
    assert fetcher.await_count <= 1


def test_redirect_restarts_attempts_and_checks_target():
    fetcher = AsyncMock(side_effect=[
        TimeoutError(), {"status": 302, "redirect_url": "https://example.org/"},
        TimeoutError(), {"status": 302, "redirect_url": "http://192.168.1.1/"},
    ])
    client = SafeHttpClient(fetcher, proxy_url=PROXY, retry_count=1)
    with pytest.raises(PermissionDenied):
        asyncio.run(client.fetch(URL, headers={"Authorization": "example"}))
    assert [call.kwargs["proxy"] for call in fetcher.await_args_list] == [None, PROXY, None, PROXY]
    assert fetcher.await_args.kwargs["headers"] == {}


@pytest.mark.parametrize("address", ["198.18.0.15", "198.19.255.254", "2001::1"])
@pytest.mark.parametrize("proxy_url", ["", PROXY], ids=["direct", "proxy"])
@pytest.mark.parametrize("builtin", [True, False])
def test_poison_only_never_connects_directly(monkeypatch, address, proxy_url, builtin):
    if builtin:
        lookup = AsyncMock(return_value=[(0, 0, 0, "", (address, 443))])
        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
        resolver = resolve_public
    else:
        lookup = resolver = AsyncMock(return_value=[address])
    fetcher = AsyncMock(return_value={"body": b"ok"})
    client = SafeHttpClient(fetcher, resolver=resolver, proxy_url=proxy_url)
    if proxy_url:
        assert asyncio.run(client.fetch(URL))["body"] == b"ok"
        fetcher.assert_awaited_once_with(URL, headers=None, proxy=PROXY)
    else:
        with pytest.raises(PermissionDenied) as caught:
            asyncio.run(client.fetch(URL))
        assert (caught.value.source_type, caught.value.stage) == ("web", "dns")
        fetcher.assert_not_awaited()
    lookup.assert_awaited_once()


@pytest.mark.parametrize("proxy_url", ["", PROXY], ids=["direct", "proxy"])
@pytest.mark.parametrize("addresses", [
    ["199.16.158.12", "127.0.0.1"], ["199.16.158.12", "169.254.169.254"],
    ["::ffff:127.0.0.1"], ["::ffff:198.18.0.15"], ["198.18.0.15", "10.0.0.1"],
    ["2001::1", "fd00::1"], ["fe80::1"], ["100.64.0.1"], ["224.0.0.1"], ["::"], [],
])
def test_unsafe_dns_denied_without_retry_or_proxy(addresses, proxy_url):
    resolver = AsyncMock(return_value=addresses)
    fetcher = AsyncMock()
    client = SafeHttpClient(fetcher, resolver=resolver, proxy_url=proxy_url)
    with pytest.raises(PermissionDenied) as caught:
        asyncio.run(client.fetch(URL))
    assert (caught.value.source_type, caught.value.stage) == ("web", "dns")
    resolver.assert_awaited_once_with("api.github.com", 443)
    fetcher.assert_not_awaited()


@pytest.mark.parametrize("encoding", ["", "identity"])
def test_uncompressed_body_limit(encoding):
    client = SafeHttpClient(lambda url: {"body": b"1234", "content_encoding": encoding})
    assert asyncio.run(client.fetch(URL, max_decompressed_bytes=4))["body"] == b"1234"
    with pytest.raises(SourceUnavailable) as caught:
        asyncio.run(client.fetch(URL, max_decompressed_bytes=3))
    assert (caught.value.source_type, caught.value.stage) == ("web", "body")


@pytest.mark.parametrize("builtin", [True, False])
@pytest.mark.parametrize("version", ["3.9.5", "3.10.0"])
def test_aiohttp_connector_and_timeout(monkeypatch, builtin, version):
    monkeypatch.setattr(aiohttp, "__version__", version)
    addresses = ["199.16.158.12", "2001::1", "2606:4700:4700::1111"]
    if builtin:
        lookup = AsyncMock(return_value=[(0, 0, 0, "", (address, 443)) for address in addresses])
        monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", lookup)
        resolver = None
    else:
        resolver = AsyncMock(return_value=addresses)
    connector = Mock()
    session = MagicMock()
    request = MagicMock()
    session.return_value.__aenter__.return_value.get = request
    response = MagicMock(status=200, headers={})
    response.content.iter_chunked.return_value.__aiter__.return_value = [b"ok"]
    context = MagicMock()
    context.__aenter__.return_value = response

    async def direct_connect():
        records = await connector.call_args.kwargs["resolver"].resolve("api.github.com", 443)
        assert [record["host"] for record in records] == ["199.16.158.12", "2606:4700:4700::1111"]
        assert [record["family"] for record in records] == [socket.AF_INET, socket.AF_INET6]
        raise TimeoutError()

    direct = MagicMock()
    direct.__aenter__.side_effect = direct_connect
    request.side_effect = [direct, context]
    monkeypatch.setattr(aiohttp, "TCPConnector", connector)
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    client = SafeHttpClient(resolver=resolver, proxy_url=PROXY, timeout_seconds=7)
    assert asyncio.run(client.fetch(URL))["body"] == b"ok"
    assert "resolver" in connector.call_args_list[0].kwargs
    assert connector.call_args_list[0].kwargs.get("happy_eyeballs_delay") == (0.25 if version == "3.10.0" else None)
    assert connector.call_args.kwargs == {"use_dns_cache": False}
    assert [call.kwargs["proxy"] for call in request.call_args_list] == [None, PROXY]
    timeout = session.call_args.kwargs["timeout"]
    assert timeout.total == timeout.connect == timeout.sock_connect == timeout.sock_read == 7


@pytest.mark.parametrize("addresses,ordered", [
    (["14.215.182.28", "1.1.1.1", "240e:ff:e020:9b0:0:ff:b0c3:d627", "2001::1"],
     ["14.215.182.28", "240e:ff:e020:9b0:0:ff:b0c3:d627", "1.1.1.1"]),
    (["2606:4700:4700::1111", "1.1.1.1"], ["2606:4700:4700::1111", "1.1.1.1"]),
    (["14.215.182.28", "1.1.1.1"], ["14.215.182.28", "1.1.1.1"]),
])
def test_direct_read_timeout_rotates_validated_addresses(monkeypatch, addresses, ordered):
    resolver = AsyncMock(return_value=addresses)
    connector = Mock()
    session = MagicMock()
    request = MagicMock()
    session.return_value.__aenter__.return_value.get = request
    attempts = []

    async def read_chunks(size):
        if len(attempts) == 1:
            raise asyncio.TimeoutError()
        yield b"ok"

    async def connect():
        records = await connector.call_args.kwargs["resolver"].resolve("tieba.baidu.com", 443)
        attempts.append([record["host"] for record in records])
        return SimpleNamespace(status=200, headers={}, content=SimpleNamespace(iter_chunked=read_chunks))

    request.return_value.__aenter__.side_effect = connect
    monkeypatch.setattr(aiohttp, "TCPConnector", connector)
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    client = SafeHttpClient(resolver=resolver, retry_count=1)
    assert asyncio.run(client.fetch("https://tieba.baidu.com/"))["body"] == b"ok"
    assert resolver.await_count == 2
    assert attempts == [ordered, ordered[1:] + ordered[:1]]


def test_pipeline_shares_client_and_reloads_network():
    settings = TldrConfig(network={"proxy_url": PROXY, "timeout_seconds": 9, "retry_count": 1})
    pipeline = TldrPipeline(settings)
    client = pipeline._http
    assert (client.proxy_url, client.timeout_seconds, client.retry_count) == (PROXY, 9, 1)
    for source in (SourceType.BILIBILI, SourceType.GITHUB, SourceType.WEB):
        assert pipeline._extractor(Route(source, URL)).http is client
    client.fetcher = AsyncMock(side_effect=[TimeoutError(), {}, {}, TimeoutError(), {}, {}])
    asyncio.run(client.fetch(URL))
    pipeline.update_settings(TldrConfig(network={"proxy_url": "https://proxy.test", "timeout_seconds": 3, "retry_count": 4}))
    assert pipeline._http is client
    assert (client.proxy_url, client.timeout_seconds, client.retry_count) == ("https://proxy.test", 3, 4)
    asyncio.run(client.fetch(URL))
    asyncio.run(client.fetch(URL))
    pipeline.clear()
    asyncio.run(client.fetch(URL))
    assert [call.kwargs["proxy"] for call in client.fetcher.await_args_list] == [
        None, PROXY, None, None, "https://proxy.test", None,
    ]
    legacy = SimpleNamespace(trigger=settings.trigger, sources=settings.sources)
    pipeline.update_settings(legacy)
    assert (client.proxy_url, client.timeout_seconds, client.retry_count) == ("", 10, 2)
    assert TldrPipeline(legacy)._http.proxy_url == ""
