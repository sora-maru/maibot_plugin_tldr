from __future__ import annotations

import asyncio
import inspect
import ipaddress
import socket
import zlib
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlsplit, urlunsplit

from .errors import PermissionDenied, SourceUnavailable, UnsupportedSource

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 10 * 1024 * 1024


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


async def resolve_public(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses or any(not _public_ip(address) for address in addresses):
        raise PermissionDenied(source_type="web", stage="dns")
    return addresses


def _decompress_limited(raw: bytes, encoding: str, maximum: int) -> bytes:
    encoding = encoding.strip().lower().split(";", 1)[0]
    if not encoding or encoding == "identity":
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
    ) -> None:
        self.fetcher = fetcher
        self.resolver = resolver
        self.max_redirects = max_redirects
        self.max_response_bytes = max_response_bytes
        self.max_decompressed_bytes = max_decompressed_bytes

    async def fetch(self, url: str, *, headers: dict[str, str] | None = None) -> dict[str, Any]:
        current = validate_public_url(url)
        for _ in range(self.max_redirects + 1):
            if self.fetcher is not None:
                response = await self._call_fetcher(current, headers)
            else:
                response = await self._aiohttp_fetch(current, headers)
            if not isinstance(response, dict):
                raise SourceUnavailable(source_type="web", stage="fetch")
            status = int(response.get("status", 200))
            response_headers = {str(key).lower(): str(value) for key, value in response.get("headers", {}).items()}
            location = response.get("redirect_url") or response_headers.get("location")
            if status in {301, 302, 303, 307, 308} and location:
                redirected = validate_public_url(urljoin(current, str(location)))
                if urlsplit(redirected).netloc.lower() != urlsplit(current).netloc.lower() or urlsplit(redirected).scheme != urlsplit(current).scheme:
                    headers = {key: value for key, value in (headers or {}).items() if key.lower() not in {"cookie", "authorization"}}
                current = redirected
                continue
            body = response.get("body", b"")
            if isinstance(body, str):
                body = body.encode("utf-8")
            if len(body) > self.max_response_bytes:
                raise SourceUnavailable(source_type="web", stage="body", status_code=status)
            encoding = response_headers.get("content-encoding", str(response.get("content_encoding", "")).lower())
            response["body"] = _decompress_limited(body, encoding.lower(), self.max_decompressed_bytes)
            response["url"] = current
            response["headers"] = response_headers
            return response
        raise SourceUnavailable(source_type="web", stage="redirect")

    async def _call_fetcher(self, url: str, headers: dict[str, str] | None) -> Any:
        if self.resolver is not None:
            addresses = await self.resolver(urlsplit(url).hostname or "", urlsplit(url).port or 443)
            if any(not _public_ip(address) for address in addresses):
                raise PermissionDenied(source_type="web", stage="dns")
        try:
            result = self.fetcher(url, headers=headers)
        except TypeError:
            result = self.fetcher(url)
        if inspect.isawaitable(result):
            return await result
        return result

    async def _aiohttp_fetch(self, url: str, headers: dict[str, str] | None) -> dict[str, Any]:
        import aiohttp

        addresses: dict[str, list[str]] = {}

        class Resolver(aiohttp.abc.AbstractResolver):
            async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[dict[str, Any]]:
                if self_outer.resolver is not None:
                    values = await self_outer.resolver(host, port)
                else:
                    values = await resolve_public(host, port)
                addresses[host] = values
                return [{"hostname": host, "host": value, "port": port, "family": family, "proto": 0, "flags": 0} for value in values]

            async def close(self) -> None:
                return None

        self_outer = self
        timeout = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)
        connector = aiohttp.TCPConnector(resolver=Resolver(), use_dns_cache=False)
        request_headers = dict(headers or {})
        if not any(key.lower() == "accept-encoding" for key in request_headers):
            request_headers["Accept-Encoding"] = "gzip, deflate"
        async with aiohttp.ClientSession(timeout=timeout, connector=connector, auto_decompress=False) as session:
            async with session.get(url, headers=request_headers, allow_redirects=False) as response:
                body = await self._read_limited_body(response.content, response.status)
                return {
                    "status": response.status,
                    "headers": dict(response.headers),
                    "body": body,
                    "content_type": response.headers.get("Content-Type", ""),
                }

    async def _read_limited_body(self, content: Any, status: int) -> bytes:
        chunks = bytearray()
        async for chunk in content.iter_chunked(65536):
            chunks.extend(chunk)
            if len(chunks) > self.max_response_bytes:
                raise SourceUnavailable(source_type="web", stage="body", status_code=status)
        return bytes(chunks)
