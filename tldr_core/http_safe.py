from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
import zlib
from itertools import zip_longest
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

from .cache import MemoryCache
from .errors import PermissionDenied, SourceUnavailable, TldrError, UnsupportedSource

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 10 * 1024 * 1024
_NON_LOCAL_POISON_NETS = (
    ipaddress.IPv6Network("2001::/32"),
    ipaddress.IPv4Network("198.18.0.0/15"),
)


class _ProxyFallbackDnsError(OSError):
    pass


def _is_poison_or_fake_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    return any(address in network for network in _NON_LOCAL_POISON_NETS)


def _public_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_unspecified


def validate_public_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise UnsupportedSource(source_type="web", stage="url") from exc
    if parsed.scheme.lower() not in {"http", "https"}:
        raise PermissionDenied(source_type="web", stage="url")
    if parsed.username is not None or parsed.password is not None:
        raise PermissionDenied(source_type="web", stage="url")
    if port not in (None, 80, 443) or not parsed.hostname:
        raise PermissionDenied(source_type="web", stage="url")
    try:
        literal = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        literal = None
    if literal is not None and not _public_ip(str(literal)):
        raise PermissionDenied(source_type="web", stage="url")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc, parsed.path or "/", parsed.query, ""))


def _validate_proxy_target(url: str) -> None:
    from yarl import URL

    host = (URL(url).raw_host or "").lower().rstrip(".")
    if _public_ip(host):
        return
    if "." not in host or host.endswith((".localhost", ".local", ".internal")) or "%" in host:
        raise PermissionDenied(source_type="web", stage="url")
    try:
        socket.inet_aton(host)
    except OSError:
        return
    raise PermissionDenied(source_type="web", stage="url")


def _filter_public_addresses(addresses: list[str], *, allow_proxy_fallback: bool) -> list[str]:
    public_addresses = []
    saw_poison_or_fake = False
    for address in addresses:
        if _public_ip(address):
            public_addresses.append(address)
        elif _is_poison_or_fake_ip(address):
            saw_poison_or_fake = True
        else:
            raise PermissionDenied(source_type="web", stage="dns")
    if public_addresses:
        return public_addresses
    if saw_poison_or_fake and allow_proxy_fallback:
        raise _ProxyFallbackDnsError("dns poisoned or fake ip")
    raise PermissionDenied(source_type="web", stage="dns")


async def resolve_public(host: str, port: int, *, allow_proxy_fallback: bool = False) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    return _filter_public_addresses(addresses, allow_proxy_fallback=allow_proxy_fallback)


def _retry_addresses(values: list[str], attempt: int) -> list[str]:
    if len(values) < 2:
        return values
    first_is_ipv6 = ":" in values[0]
    primary, alternate = [], []
    for address in values:
        family = primary if (":" in address) == first_is_ipv6 else alternate
        family.append(address)
    ordered = [address for pair in zip_longest(primary, alternate) for address in pair if address is not None]
    shift = attempt % len(ordered)
    return ordered[shift:] + ordered[:shift]


def _decompress_limited(raw: bytes, encoding: str, maximum: int) -> bytes:
    encoding = encoding.strip().lower().split(";", 1)[0]
    if not encoding or encoding == "identity":
        if len(raw) > maximum:
            raise SourceUnavailable(source_type="web", stage="body")
        return raw
    if encoding == "gzip":
        decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif encoding == "deflate":
        decompressor = zlib.decompressobj(zlib.MAX_WBITS)
    elif encoding == "br":
        try:
            import brotli
        except ImportError as exc:
            raise SourceUnavailable(source_type="web", stage="decompress") from exc
        decompressor = brotli.Decompressor()
        output = bytearray()
        try:
            for offset in range(0, len(raw), 65536):
                output.extend(decompressor.process(raw[offset:offset + 65536]))
                if len(output) > maximum:
                    raise SourceUnavailable(source_type="web", stage="decompress")
        except SourceUnavailable:
            raise
        except Exception as exc:
            raise SourceUnavailable(source_type="web", stage="decompress") from exc
        return bytes(output)
    else:
        raise SourceUnavailable(source_type="web", stage="decompress")
    output = bytearray()
    for offset in range(0, len(raw), 65536):
        output.extend(decompressor.decompress(raw[offset:offset + 65536], maximum - len(output) + 1))
        if len(output) > maximum:
            raise SourceUnavailable(source_type="web", stage="decompress")
    output.extend(decompressor.flush(maximum - len(output) + 1))
    if len(output) > maximum:
        raise SourceUnavailable(source_type="web", stage="decompress")
    return bytes(output)


class _ValidatedResolver:
    def __init__(self, addresses: dict[str, list[str]]) -> None:
        self.addresses = addresses

    async def resolve(self, host: str, port: int) -> list[str]:
        addresses = await resolve_public(host, port)
        self.addresses[host] = addresses
        return addresses


class SafeHttpClient:
    def __init__(
        self,
        fetcher: Callable[..., Awaitable[Any]] | None = None,
        *,
        resolver: Callable[[str, int], Awaitable[list[str]]] | None = None,
        max_redirects: int = MAX_REDIRECTS,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
        proxy_url: str = "",
        timeout_seconds: float = 10.0,
        retry_count: int = 2,
        proxy_host_ttl_seconds: float = 600.0,
    ) -> None:
        self.fetcher = fetcher
        self.resolver = resolver
        self.max_redirects = max_redirects
        self.max_response_bytes = max_response_bytes
        self.max_decompressed_bytes = max_decompressed_bytes
        self.proxy_host_ttl_seconds = proxy_host_ttl_seconds
        self.proxy_url = ""
        self._proxy_hosts: MemoryCache[bool] = MemoryCache()
        self.update_network(proxy_url=proxy_url, timeout_seconds=timeout_seconds, retry_count=retry_count)

    def update_network(
        self, *, proxy_url: str = "", timeout_seconds: float = 10.0, retry_count: int = 2,
    ) -> None:
        proxy_url = proxy_url.strip()
        if self.proxy_url != proxy_url:
            self.clear_proxy_cache()
        self.proxy_url = proxy_url
        self.timeout_seconds = float(timeout_seconds)
        self.retry_count = int(retry_count)

    def clear_proxy_cache(self) -> None:
        self._proxy_hosts = MemoryCache()

    async def _fetch_hop(self, url: str, headers: dict[str, str] | None, response_limit: int) -> dict[str, Any]:
        import aiohttp

        host = (urlsplit(url).hostname or "").lower()
        proxy_hosts = self._proxy_hosts
        proxy_url = self.proxy_url
        use_proxy = bool(proxy_url and proxy_hosts.get(host))
        total_attempts = 1 + max(0, int(self.retry_count))
        for attempt in range(total_attempts):
            if use_proxy:
                _validate_proxy_target(url)
            proxy = proxy_url if use_proxy else None
            try:
                if self.fetcher is not None:
                    response = await asyncio.wait_for(
                        self._call_fetcher(url, headers, proxy), timeout=self.timeout_seconds,
                    )
                else:
                    response = await self._aiohttp_fetch(url, headers, proxy, response_limit, attempt)
            except (TldrError, asyncio.CancelledError):
                raise
            except (TimeoutError, asyncio.TimeoutError, aiohttp.ServerTimeoutError):
                stage = "timeout"
            except (aiohttp.ClientError, OSError):
                stage = "fetch"
            else:
                if not isinstance(response, dict):
                    raise SourceUnavailable(source_type="web", stage="fetch")
                if use_proxy:
                    proxy_hosts.put(host, True, ttl_seconds=self.proxy_host_ttl_seconds)
                return response
            use_proxy = bool(proxy_url)
        proxy_hosts.put(host, False, ttl_seconds=0)
        raise SourceUnavailable(source_type="web", stage=stage)

    async def fetch(
        self, url: str, *, headers: dict[str, str] | None = None, follow_redirects: bool = True,
        max_response_bytes: int | None = None, max_decompressed_bytes: int | None = None,
    ) -> dict[str, Any]:
        current = validate_public_url(url)
        response_limit = self.max_response_bytes if max_response_bytes is None else max_response_bytes
        decompressed_limit = self.max_decompressed_bytes if max_decompressed_bytes is None else max_decompressed_bytes
        if response_limit < 0 or decompressed_limit < 0:
            raise ValueError("响应与解压上限不能为负数")
        for _ in range(self.max_redirects + 1):
            response = await self._fetch_hop(current, headers, response_limit)
            status = int(response.get("status", 200))
            response_headers = {str(key).lower(): str(value) for key, value in response.get("headers", {}).items()}
            location = response.get("redirect_url") or response_headers.get("location")
            if follow_redirects and status in {301, 302, 303, 307, 308} and location:
                redirected = validate_public_url(urljoin(current, str(location)))
                if urlsplit(redirected).netloc.lower() != urlsplit(current).netloc.lower() or urlsplit(redirected).scheme != urlsplit(current).scheme:
                    headers = {key: value for key, value in (headers or {}).items() if key.lower() not in {"cookie", "authorization"}}
                current = redirected
                continue
            body = response.get("body", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            if len(body) > response_limit:
                raise SourceUnavailable(source_type="web", stage="body", status_code=status)
            encoding = response_headers.get("content-encoding", str(response.get("content_encoding", "")).lower())
            response["body"] = _decompress_limited(body, encoding.lower(), decompressed_limit)
            response["url"] = current
            response["headers"] = response_headers
            return response
        raise SourceUnavailable(source_type="web", stage="redirect")

    async def _resolve_direct(self, host: str, port: int) -> list[str]:
        if self.resolver is None or self.resolver is resolve_public:
            return await resolve_public(host, port, allow_proxy_fallback=bool(self.proxy_url))
        addresses = await self.resolver(host, port)
        return _filter_public_addresses(addresses, allow_proxy_fallback=bool(self.proxy_url))

    async def _call_fetcher(self, url: str, headers: dict[str, str] | None, proxy: str | None) -> Any:
        if not proxy and self.resolver is not None:
            parsed = urlsplit(url)
            await self._resolve_direct(parsed.hostname or "", parsed.port or (443 if parsed.scheme == "https" else 80))
        try:
            parameters = inspect.signature(self.fetcher).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_kwargs = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in parameters.values())
        options = {"headers": headers, "proxy": proxy}
        if not accepts_kwargs:
            options = {
                name: value for name, value in options.items()
                if name in parameters and parameters[name].kind in (
                    inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
                )
            }
        result = self.fetcher(url, **options)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _aiohttp_fetch(
        self, url: str, headers: dict[str, str] | None, proxy: str | None, response_limit: int, attempt: int = 0,
    ) -> dict[str, Any]:
        import aiohttp

        class Resolver(aiohttp.abc.AbstractResolver):
            async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict[str, Any]]:
                values = await self_outer._resolve_direct(host, port)
                return [
                    {"hostname": host, "host": value, "port": port,
                     "family": socket.AF_INET6 if ":" in value else socket.AF_INET,
                     "proto": socket.IPPROTO_TCP, "flags": socket.AI_NUMERICHOST}
                    for value in _retry_addresses(values, attempt)
                ]

            async def close(self) -> None:
                return None

        self_outer = self
        seconds = self.timeout_seconds
        timeout = aiohttp.ClientTimeout(total=seconds, connect=seconds, sock_connect=seconds, sock_read=seconds)
        if proxy:
            connector = aiohttp.TCPConnector(use_dns_cache=False)
        else:
            options = {}
            if tuple(map(int, aiohttp.__version__.split(".")[:2])) >= (3, 10):
                options["happy_eyeballs_delay"] = 0.25
            connector = aiohttp.TCPConnector(resolver=Resolver(), use_dns_cache=False, **options)
        request_headers = dict(headers or {})
        if not any(key.lower() == "accept-encoding" for key in request_headers):
            request_headers["Accept-Encoding"] = "gzip, deflate"
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, auto_decompress=False) as session:
            async with session.get(url, headers=request_headers, allow_redirects=False, proxy=proxy) as response:
                body = await self._read_limited_body(response.content, response.status, response_limit)
                return {
                    "status": response.status,
                    "headers": dict(response.headers),
                    "body": body,
                    "content_type": response.headers.get("Content-Type", ""),
                }

    async def _read_limited_body(self, content: Any, status: int, response_limit: int | None = None) -> bytes:
        if response_limit is None:
            response_limit = self.max_response_bytes
        chunks = bytearray()
        async for chunk in content.iter_chunked(65536):
            chunks.extend(chunk)
            if len(chunks) > response_limit:
                raise SourceUnavailable(source_type="web", stage="body", status_code=status)
        return bytes(chunks)
