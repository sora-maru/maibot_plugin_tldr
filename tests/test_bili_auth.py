from __future__ import annotations

import asyncio
import base64
import builtins
import hashlib
import importlib
import importlib.util
import json
from http.cookies import SimpleCookie
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from multidict import CIMultiDict

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core import bili_auth
from tldr_core.bili_auth import (
    BiliCredentialStore, BiliLoginError, BiliQrLoginClient, LoginPollResult,
    QrCodeInfo, build_cookie_header, credential_fingerprint, resolve_bilibili_credential,
)
from tldr_core.extractors import BilibiliExtractor, ExtractionRequest
from tldr_core.errors import PermissionDenied, RateLimited, SourceUnavailable
from tldr_core.http_safe import SafeHttpClient
from tldr_core.models import ExtractedContent, SourceType
from tldr_core.pipeline import TldrPipeline


CREDENTIAL = {"sessdata": "test-session", "bili_jct": "test-jct", "dedeuserid": "123", "buvid3": "", "buvid4": "", "ac_time_value": "refresh"}


@pytest.fixture(autouse=True)
def no_master_key(monkeypatch):
    monkeypatch.delenv("BILI_MASTER_KEY", raising=False)


def crypto_backend():
    try:
        return BiliCredentialStore._aes()
    except RuntimeError:
        pytest.skip("当前环境未安装加密库")


def test_read_only_never_creates_or_changes_files(tmp_path):
    missing = tmp_path / "missing"
    assert BiliCredentialStore(missing).load() is None
    assert not missing.exists()
    shared = tmp_path / "github.sora-maru.bilibili"
    shared.mkdir()
    (shared / "credential.bin").write_bytes(b"x" * 40)
    original = (shared / "credential.bin").read_bytes()
    assert resolve_bilibili_credential(tmp_path / "own", share_bilibili_login=True) == (None, "anonymous")
    assert sorted(path.name for path in shared.iterdir()) == ["credential.bin"]
    assert (shared / "credential.bin").read_bytes() == original
    assert not (tmp_path / "own").exists()


def test_crypto_round_trip_tampering_and_atomic_cleanup(tmp_path):
    crypto_backend()
    store = BiliCredentialStore(tmp_path / "own")
    store.save(CREDENTIAL)
    assert store.load() == CREDENTIAL
    assert len(store.key_path.read_bytes()) == 32
    assert not list(store.data_dir.glob(".credential-*"))
    raw = store.credential_path.read_bytes()
    store.credential_path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(Exception):
        store.load()
    store.clear()
    assert store.load() is None and store.key_path.exists()


def test_atomic_replace_failure_preserves_previous_credentials(tmp_path, monkeypatch):
    crypto_backend()
    store = BiliCredentialStore(tmp_path)
    store.save(CREDENTIAL)
    original = store.credential_path.read_bytes()
    monkeypatch.setattr("tldr_core.bili_auth.os.replace", Mock(side_effect=OSError("replace failed")))
    with pytest.raises(OSError):
        store.save({"sessdata": "new"})
    assert store.credential_path.read_bytes() == original
    assert store.load() == CREDENTIAL
    assert not list(tmp_path.glob(".credential-*"))


@pytest.mark.parametrize("backend", ["Cryptodome", "Crypto", "cryptography"])
def test_three_backend_pycryptodome_byte_format(tmp_path, monkeypatch, backend):
    pytest.importorskip(backend)
    if backend == "cryptography":
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        selected = ("cryptography", AESGCM)
    else:
        selected = ("pycrypto", importlib.import_module(f"{backend}.Cipher.AES"))
    monkeypatch.setattr(BiliCredentialStore, "_aes", staticmethod(lambda: selected))
    store = BiliCredentialStore(tmp_path)
    store.save(CREDENTIAL)
    raw = store.credential_path.read_bytes()
    key = store.key_path.read_bytes()
    plaintext = json.dumps(CREDENTIAL, ensure_ascii=False).encode("utf-8")
    aes_module = None
    for name in ("Cryptodome.Cipher.AES", "Crypto.Cipher.AES"):
        try:
            aes_module = importlib.import_module(name)
            break
        except ImportError:
            pass
    if aes_module is None:
        pytest.skip("需要 PyCryptodome 校验落盘字节互通")
    cipher = aes_module.new(key, aes_module.MODE_GCM, nonce=raw[:12])
    ciphertext, tag = cipher.encrypt_and_digest(plaintext)
    assert raw == raw[:12] + tag + ciphertext
    assert store.load() == CREDENTIAL
    cipher = aes_module.new(key, aes_module.MODE_GCM, nonce=b"n" * 12)
    ciphertext, tag = cipher.encrypt_and_digest(plaintext)
    store.credential_path.write_bytes(b"n" * 12 + tag + ciphertext)
    assert store.load() == CREDENTIAL


def test_master_key_validation_and_missing_key(tmp_path, monkeypatch):
    crypto_backend()
    store = BiliCredentialStore(tmp_path / "own")
    for invalid in ("bad!", base64.b64encode(b"short").decode()):
        monkeypatch.setenv("BILI_MASTER_KEY", invalid)
        with pytest.raises(ValueError, match="32"):
            store.save(CREDENTIAL)
    monkeypatch.setenv("BILI_MASTER_KEY", base64.b64encode(b"k" * 32).decode())
    store.save(CREDENTIAL)
    assert store.load() == CREDENTIAL and not store.key_path.exists()
    monkeypatch.delenv("BILI_MASTER_KEY")
    with pytest.raises(ValueError):
        store.load()
    assert not store.key_path.exists()


def test_lazy_import_and_backend_fallback(monkeypatch):
    original_import = builtins.__import__

    def without_crypto(name, *args, **kwargs):
        if name.split(".")[0] in {"Cryptodome", "Crypto", "cryptography"}:
            raise ImportError("intentionally missing")
        return original_import(name, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(builtins, "__import__", without_crypto)
        spec = importlib.util.spec_from_file_location("tldr_core.bili_auth", bili_auth.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with pytest.raises(RuntimeError, match="加密库"):
            module.BiliCredentialStore._aes()


@pytest.mark.parametrize("blocked,expected", [({"Cryptodome"}, "Crypto.Cipher.AES"), ({"Cryptodome", "Crypto"}, "cryptography.hazmat.primitives.ciphers.aead")])
def test_backend_selection_order(monkeypatch, blocked, expected):
    module = pytest.importorskip(expected)
    original_import = builtins.__import__

    def selected_import(name, *args, **kwargs):
        if name.split(".")[0] in blocked:
            raise ImportError("intentionally missing")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", selected_import)
    _, backend = BiliCredentialStore._aes()
    assert backend is (module.AESGCM if expected.startswith("cryptography") else module)


def test_shared_priority_legacy_corruption_and_manual(tmp_path):
    crypto_backend()
    own = tmp_path / "tldr"
    shared = tmp_path / "github.sora-maru.bilibili"
    shared.mkdir()
    legacy = {"credential": {"sessdata": "legacy"}}
    (shared / "subscriptions.json").write_text(json.dumps(legacy), encoding="utf-8-sig")
    resolver = lambda **kwargs: resolve_bilibili_credential(own, share_bilibili_login=True, manual_sessdata=" manual ", **kwargs)
    before = (shared / "subscriptions.json").read_bytes()
    assert resolver() == ({"sessdata": "legacy"}, "shared_bilibili")
    assert not (shared / "credential.key").exists()
    BiliCredentialStore(shared).save({"sessdata": "shared"})
    assert resolver() == ({"sessdata": "shared"}, "shared_bilibili")
    BiliCredentialStore(own).save({"sessdata": "own"})
    assert resolver() == ({"sessdata": "own"}, "own_qr")
    BiliCredentialStore(own).clear()
    (shared / "credential.bin").write_bytes(b"broken")
    assert resolver() == ({"sessdata": "manual"}, "manual_config")
    assert (shared / "subscriptions.json").read_bytes() == before
    assert resolve_bilibili_credential(own, share_bilibili_login=False) == (None, "anonymous")
    assert resolve_bilibili_credential(None, share_bilibili_login=True, manual_sessdata=" manual ") == ({"sessdata": "manual"}, "manual_config")


def test_shared_candidate_order_and_no_escaping_symlinks(tmp_path):
    for plugin_id in ("maibot_plugin_bilibili", "local.bilibili", "sora-maru.bilibili", "github.sora-maru.bilibili"):
        directory = tmp_path / plugin_id
        directory.mkdir()
        (directory / "subscriptions.json").write_text(json.dumps({"credential": {"sessdata": plugin_id}}), encoding="utf-8")
    assert resolve_bilibili_credential(tmp_path / "own", share_bilibili_login=True)[0]["sessdata"] == "github.sora-maru.bilibili"


def test_shared_resolved_path_escape_is_rejected(tmp_path, monkeypatch):
    candidate = tmp_path / "github.sora-maru.bilibili"
    candidate.mkdir()
    (candidate / "subscriptions.json").write_text('{"credential":{"sessdata":"outside"}}', encoding="utf-8")
    original = Path.resolve

    def resolve(path, *args, **kwargs):
        if path == candidate:
            return tmp_path.parent / "outside"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert resolve_bilibili_credential(tmp_path / "own", share_bilibili_login=True) == (None, "anonymous")


def test_shared_corrupt_candidate_skips_to_next_without_writes(tmp_path):
    first = tmp_path / "github.sora-maru.bilibili"
    first.mkdir()
    (first / "credential.bin").write_bytes(b"bad")
    second = tmp_path / "sora-maru.bilibili"
    second.mkdir()
    (second / "subscriptions.json").write_text('{"credential":{"sessdata":"second"}}', encoding="utf-8-sig")
    assert resolve_bilibili_credential(tmp_path / "own", share_bilibili_login=True) == ({"sessdata": "second"}, "shared_bilibili")
    assert sorted(path.name for path in first.iterdir()) == ["credential.bin"]
    assert sorted(path.name for path in second.iterdir()) == ["subscriptions.json"]


def test_cookie_filtering_and_fingerprints():
    header = build_cookie_header({**CREDENTIAL, "sessdata": "test\r\n;value", "other": "ignore"}, fallback_buvid3="device3", fallback_buvid4="device4")
    assert "\r" not in header and "\n" not in header
    assert "SESSDATA=testvalue" in header and "buvid3=device3" in header and "buvid4=device4" in header
    assert "other" not in header and "ac_time_value" not in header
    assert credential_fingerprint(None, "anonymous") == "anon"
    hashed = credential_fingerprint(CREDENTIAL, "own_qr")
    assert len(hashed) == 16 and CREDENTIAL["sessdata"] not in hashed
    assert hashed != credential_fingerprint(CREDENTIAL, "shared_bilibili")
    assert CREDENTIAL["sessdata"] not in repr(LoginPollResult(0, "", CREDENTIAL))


class FakeResponse:
    def __init__(self, payload=None, headers=None, history=()):
        self.payload = payload or {}
        self.headers = CIMultiDict(headers or {})
        self.history = history

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def json(self):
        return self.payload


class FakeSession(FakeResponse):
    def __init__(self, responses, cookies=()):
        super().__init__()
        self.responses = iter(responses)
        self.cookie_jar = cookies
        self.requests = []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return next(self.responses)


def test_qr_in_memory_png_and_direct_query_login(monkeypatch):
    pytest.importorskip("qrcode")
    pytest.importorskip("PIL")
    client = BiliQrLoginClient()
    session = FakeSession([FakeResponse({"code": 0, "data": {"url": "https://www.bilibili.com/qr?test=1", "qrcode_key": "qr-key"}})])
    monkeypatch.setattr(client, "_create_session", lambda: session)
    qr = asyncio.run(client.generate_qrcode())
    assert base64.b64decode(qr.image_b64).startswith(b"\x89PNG\r\n\x1a\n")
    assert qr.qrcode_key == client.qrcode_key == "qr-key"
    url = "https://www.bilibili.com/?" + urlencode({"SESSDATA": "test-session", "bili_jct": "test-jct", "DedeUserID": "123"})
    session = FakeSession([FakeResponse({"code": 0, "data": {"code": 0, "url": url, "refresh_token": "refresh"}})])
    monkeypatch.setattr(client, "_create_session", lambda: session)
    result = asyncio.run(client.poll())
    assert result.is_done and result.credential["sessdata"] == "test-session"
    assert result.credential["ac_time_value"] == "refresh"


@pytest.mark.parametrize("hostname", ["passport.bilibili.com", "passport.biligame.com"])
def test_qr_cross_domain_headers_and_cookie_jar(monkeypatch, hostname):
    client = BiliQrLoginClient()
    client.qrcode_key = "key"
    poll = FakeResponse({"code": 0, "data": {"code": 0, "url": f"https://{hostname}/crossDomain?ticket=test"}})
    history = FakeResponse(headers=[("Set-Cookie", "SESSDATA=test-session; Path=/"), ("Set-Cookie", "bili_jct=test-jct; Path=/")])
    cookies = SimpleCookie("DedeUserID=123; buvid3=device3")
    session = FakeSession([poll, FakeResponse(history=(history,))], cookies.values())
    monkeypatch.setattr(client, "_create_session", lambda: session)
    result = asyncio.run(client.poll())
    assert result.is_done and result.credential["dedeuserid"] == "123"
    assert result.credential["bili_jct"] == "test-jct" and result.credential["buvid3"] == "device3"


@pytest.mark.parametrize("data,done", [({"code": 86101}, False), ({"code": 86038}, False)])
def test_qr_waiting_states(monkeypatch, data, done):
    client = BiliQrLoginClient()
    client.qrcode_key = "key"
    session = FakeSession([FakeResponse({"code": 0, "data": data})])
    monkeypatch.setattr(client, "_create_session", lambda: session)
    result = asyncio.run(client.poll())
    assert result.is_done is done
    assert result.is_timeout == (data["code"] == 86038)


def test_qr_missing_dependency_and_incomplete_credentials(monkeypatch):
    original_import = builtins.__import__

    def missing_qrcode(name, *args, **kwargs):
        if name == "qrcode":
            raise ImportError("missing")
        return original_import(name, *args, **kwargs)

    client = BiliQrLoginClient()
    with monkeypatch.context() as context:
        context.setattr(builtins, "__import__", missing_qrcode)
        with pytest.raises(BiliLoginError, match="qrcode"):
            asyncio.run(client.generate_qrcode())
    client.qrcode_key = "key"
    session = FakeSession([FakeResponse({"code": 0, "data": {"code": 0, "url": "https://www.bilibili.com/?SESSDATA=test"}})])
    monkeypatch.setattr(client, "_create_session", lambda: session)
    with pytest.raises(BiliLoginError, match="不完整"):
        asyncio.run(client.poll())


def test_qr_rejects_untrusted_cross_domain_host(monkeypatch):
    client = BiliQrLoginClient()
    client.qrcode_key = "key"
    session = FakeSession([FakeResponse({"code": 0, "data": {"code": 0, "url": "https://passport.bilibili.com.evil.example/crossDomain?ticket=test"}})])
    monkeypatch.setattr(client, "_create_session", lambda: session)
    with pytest.raises(BiliLoginError, match="跳转地址无效"):
        asyncio.run(client.poll())
    assert len(session.requests) == 1


def test_wbi_standard_signature(monkeypatch):
    monkeypatch.setattr("tldr_core.extractors.bilibili.time.time", lambda: 1702204169)
    mixin = "ea1db124af3c7062474693fa704f4ff8"
    params = parse_qs(BilibiliExtractor._sign({"foo": "114", "bar": "514", "baz": "1919810!"}, mixin))
    expected = hashlib.md5(("bar=514&baz=1919810&foo=114&wts=1702204169" + mixin).encode()).hexdigest()
    assert params["w_rid"] == [expected]
    assert params["baz"] == ["1919810"]


def test_credential_store_interoperates_with_reference_plugin(tmp_path):
    pytest.importorskip("Cryptodome.Cipher.AES")
    import os
    reference = os.getenv("BILI_REFERENCE_STORE", "")
    if not reference:
        pytest.skip("未指定 BILI_REFERENCE_STORE 参考实现")
    spec = importlib.util.spec_from_file_location("reference_bili_credential_store", reference)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    reference_store = module.CredentialStore(tmp_path)
    store = BiliCredentialStore(tmp_path)
    store.save(CREDENTIAL)
    assert reference_store.load() == CREDENTIAL
    reference_store.save({**CREDENTIAL, "sessdata": "from-reference"})
    assert store.load() == {**CREDENTIAL, "sessdata": "from-reference"}


def test_wbi_known_mixin_key_and_expiry(monkeypatch):
    requests = []
    extractor = BilibiliExtractor(SafeHttpClient(bili_fetcher(requests)))
    now = [100.0]
    monkeypatch.setattr("tldr_core.extractors.bilibili.time.monotonic", lambda: now[0])
    assert asyncio.run(extractor._get_wbi_key(CREDENTIAL)) == "ea1db124af3c7062474693fa704f4ff8"
    asyncio.run(extractor._get_wbi_key(CREDENTIAL))
    assert len(requests) == 1
    now[0] += 1801
    asyncio.run(extractor._get_wbi_key(CREDENTIAL))
    assert len(requests) == 2


def bili_fetcher(requests, *, subtitle=True, ai_summary=True, need_login=False, fail_wbi=False):
    async def fetch(url, **kwargs):
        requests.append((url, kwargs.get("headers", {})))
        if "/view?" in url:
            data = {"aid": 9, "cid": 10, "owner": {"mid": 11}, "desc": "这是足够长的视频简介兜底内容", "title": "测试视频"}
        elif "/spi" in url:
            data = {"b_3": "device3", "b_4": "device4"}
        elif "/nav" in url:
            data = {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png", "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"}}
        elif "player/" in url:
            if fail_wbi and "player/wbi" in url:
                return {"json": {"code": -400}}
            data = {"need_login_subtitle": need_login, "subtitle": {"subtitles": [{"lan": "en", "subtitle_url": "https://i0.hdslb.com/en.json"}, {"lan": "ai-zh", "subtitle_url": "https://i0.hdslb.com/zh.json"}] if subtitle else []}}
        elif "hdslb.com" in url:
            return {"json": {"body": [{"from": 1, "content": "这是优先读取的完整中文字幕内容"}]}}
        elif "conclusion/get" in url:
            data = {"model_result": {"summary": "这是官方 AI 对视频内容生成的总结", "outline": [{"title": "章节一", "part_outline": [{"timestamp": 12, "content": "章节内容重点"}]}]}} if ai_summary else {}
        elif "reply/main" in url:
            data = {"replies": []}
        else:
            raise AssertionError(url)
        return {"json": {"code": 0, "data": data}}
    return fetch


def test_wbi_ai_subtitles_dynamic_credentials_and_cache(tmp_path, monkeypatch):
    crypto_backend()
    requests = []
    extractor = BilibiliExtractor(SafeHttpClient(bili_fetcher(requests)), settings=SourceSettings())
    ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path / "own"))
    first = asyncio.run(extractor.extract(ctx, ExtractionRequest("av9")))
    assert not first.partial
    assert not any("/nav" in url for url, _ in requests)
    BiliCredentialStore(tmp_path / "own").save(CREDENTIAL)
    requests.clear()
    for _ in range(2):
        result = asyncio.run(extractor.extract(ctx, ExtractionRequest("av9")))
        assert not result.partial and result.coverage_note == ""
    assert sum("/nav" in url for url, _ in requests) == 1
    assert sum("/spi" in url for url, _ in requests) == 1
    assert any("player/wbi/v2" in url and "aid=9" in url and "w_rid=" in url for url, _ in requests)
    assert all("Cookie" not in headers for url, headers in requests if "hdslb.com" in url)
    assert all("/zh.json" in url for url, _ in requests if "hdslb.com" in url)
    assert any("buvid3=device3" in headers.get("Cookie", "") for _, headers in requests)


@pytest.mark.parametrize("ai_summary,expected_partial", [(True, False), (False, True)])
def test_official_ai_conclusion_waterfall(ai_summary, expected_partial):
    requests = []
    extractor = BilibiliExtractor(SafeHttpClient(bili_fetcher(requests, subtitle=False, ai_summary=ai_summary)), settings=SourceSettings(bilibili_sessdata="manual"))
    result = asyncio.run(extractor.extract(None, ExtractionRequest("BV1AbCd")))
    assert result.partial is expected_partial
    if ai_summary:
        assert "官方 AI" in result.coverage_note and "[12s]" in result.text and "章节一" in result.text
        assert not any("reply/main" in url for url, _ in requests)
    else:
        assert result.coverage_note == "未读取视频内容，仅依据简介／评论"
    assert any("conclusion/get" in url and headers.get("Cookie") for url, headers in requests)


def test_unsigned_fallback_and_need_login_hint():
    requests = []
    extractor = BilibiliExtractor(SafeHttpClient(bili_fetcher(requests, fail_wbi=True)), settings=SourceSettings(bilibili_sessdata="manual"))
    assert not asyncio.run(extractor.extract(None, ExtractionRequest("av9"))).partial
    assert any("/player/v2" in url for url, _ in requests)
    anonymous = BilibiliExtractor(SafeHttpClient(bili_fetcher([], subtitle=False, need_login=True)))
    result = asyncio.run(anonymous.extract(None, ExtractionRequest("av9")))
    assert result.coverage_note == "未读取视频内容，仅依据简介／评论（未登录 B 站，可共用 Bilibili 插件或私聊 /省流 登录 读字幕）"


@pytest.mark.parametrize("endpoint", ["/spi", "/nav", "/player/wbi/", "/player/v2", "hdslb.com", "conclusion/get", "reply/main"])
@pytest.mark.parametrize("error_type", [PermissionDenied, RateLimited, asyncio.CancelledError])
def test_video_supplements_propagate_original_error(endpoint, error_type):
    error = error_type()
    original = bili_fetcher([], subtitle=endpoint == "hdslb.com", ai_summary=False, fail_wbi=endpoint == "/player/v2")

    async def fetch(url, **kwargs):
        if endpoint in url:
            raise error
        return await original(url, **kwargs)

    extractor = BilibiliExtractor(SafeHttpClient(fetch), settings=SourceSettings(bilibili_sessdata="manual"))
    with pytest.raises(error_type) as caught:
        asyncio.run(extractor.extract(None, ExtractionRequest("av9")))
    assert caught.value is error


@pytest.mark.parametrize("failure", [SourceUnavailable(), {"json": {"body": [{"from": "bad", "content": "坏时间"}]}}])
def test_unavailable_or_malformed_subtitle_uses_summary(failure):
    original = bili_fetcher([])

    async def fetch(url, **kwargs):
        if "hdslb.com" in url:
            if isinstance(failure, Exception):
                raise failure
            return failure
        return await original(url, **kwargs)

    extractor = BilibiliExtractor(SafeHttpClient(fetch), settings=SourceSettings(bilibili_sessdata="manual"))
    result = asyncio.run(extractor.extract(None, ExtractionRequest("av9")))
    assert "官方 AI" in result.coverage_note


def test_optional_network_failures_do_not_abort_fallback():
    requests = []
    original = bili_fetcher(requests, subtitle=False)

    async def fetch(url, **kwargs):
        if any(endpoint in url for endpoint in ("/spi", "/nav", "player/", "reply/main")):
            raise TimeoutError("network failure")
        return await original(url, **kwargs)

    extractor = BilibiliExtractor(SafeHttpClient(fetch), settings=SourceSettings(bilibili_sessdata="manual"))
    result = asyncio.run(extractor.extract(None, ExtractionRequest("av9")))
    assert result.partial and "简介" in result.text


def test_cookie_removed_on_redirect_and_short_link():
    requests = []

    async def fetch(url, **kwargs):
        requests.append((url, kwargs.get("headers", {})))
        if urlsplit(url).hostname == "api.bilibili.com":
            return {"status": 302, "redirect_url": "https://third.example/result"}
        return {"json": {"code": 0, "data": {}}}

    extractor = BilibiliExtractor(SafeHttpClient(fetch))
    asyncio.run(extractor._api("https://api.bilibili.com/test", CREDENTIAL))
    assert requests[0][1]["Cookie"] and "Cookie" not in requests[1][1]
    requests.clear()
    asyncio.run(extractor._api("https://b23.tv/test", CREDENTIAL))
    assert "Cookie" not in requests[0][1]


def test_logged_in_short_link_does_not_receive_cookies():
    requests = []
    original = bili_fetcher(requests)

    async def fetch(url, **kwargs):
        if "b23.tv" in url:
            requests.append((url, kwargs.get("headers", {})))
            return {"status": 302, "redirect_url": "https://www.bilibili.com/video/av9"}
        if "www.bilibili.com/video" in url:
            requests.append((url, kwargs.get("headers", {})))
            return {"status": 200}
        return await original(url, **kwargs)

    extractor = BilibiliExtractor(SafeHttpClient(fetch), settings=SourceSettings(bilibili_sessdata="manual"))
    assert not asyncio.run(extractor.extract(None, ExtractionRequest("https://b23.tv/test"))).partial
    assert all("Cookie" not in headers for url, headers in requests if urlsplit(url).hostname != "api.bilibili.com")


def make_plugin(tmp_path):
    plugin = create_plugin()
    config = plugin.get_default_config()
    config["trigger"]["admin_users"] = ["admin"]
    plugin.set_plugin_config(config)
    ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path / "own"), send=SimpleNamespace(text=AsyncMock(return_value=True), hybrid=AsyncMock(return_value={"sent": True})), logger=Mock())
    plugin._set_context(ctx)
    return plugin, ctx


def test_login_permissions_group_restriction_and_redacted_status(tmp_path):
    async def exercise():
        plugin, ctx = make_plugin(tmp_path)
        assert "管理员" in (await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录"}, user_id="nobody"))[1]
        assert "私聊" in (await plugin.handle_tldr(stream_id="s", matched_groups={"target": "扫码登录"}, user_id="admin", group_id="g", text="/省流 登录"))[1]
        assert plugin._login_task is None
        plugin.config.sources.bilibili_sessdata = "secret-sessdata"
        result = await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录状态"})
        assert "手动 SESSDATA" in result[1] and "secret-sessdata" not in str(ctx.send.text.await_args_list)
    asyncio.run(exercise())


def test_login_success_logout_and_cache_clear(tmp_path, monkeypatch):
    crypto_backend()

    async def exercise():
        plugin, ctx = make_plugin(tmp_path)
        client = SimpleNamespace(generate_qrcode=AsyncMock(return_value=QrCodeInfo("url", "key", "image-base64")), poll=AsyncMock(return_value=LoginPollResult(0, "", CREDENTIAL)))
        monkeypatch.setattr("plugin.BiliQrLoginClient", lambda: client)
        monkeypatch.setattr("plugin.asyncio.sleep", AsyncMock())
        pipeline = plugin._get_pipeline()
        pipeline.cache.put("stale", "old", ttl_seconds=60)
        assert (await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录"}, user_id="admin"))[0]
        await plugin._login_task
        assert BiliCredentialStore(ctx.paths.data_dir).load() == CREDENTIAL
        assert pipeline.cache.get("stale") is None
        assert ctx.send.hybrid.await_args.args[0][0]["content"] == "image-base64"
        shared = tmp_path / "github.sora-maru.bilibili"
        BiliCredentialStore(shared).save(CREDENTIAL)
        result = await plugin.handle_tldr(stream_id="s", matched_groups={"target": "退出登录"}, is_local_operator=True)
        assert "仍存在共用" in result[1]
        assert BiliCredentialStore(ctx.paths.data_dir).load() is None
        assert BiliCredentialStore(shared).load() == CREDENTIAL
    asyncio.run(exercise())


def test_login_concurrent_guard_and_unload_cancels(tmp_path, monkeypatch):
    async def exercise():
        plugin, _ = make_plugin(tmp_path)
        entered = asyncio.Event()

        async def generate():
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("plugin.BiliQrLoginClient", lambda: SimpleNamespace(generate_qrcode=generate))
        await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录"}, is_local_operator=True)
        await entered.wait()
        assert "正在进行" in (await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录"}, is_local_operator=True))[1]
        await plugin.on_unload()
        assert plugin._login_task.cancelled()
    asyncio.run(exercise())


def test_pipeline_login_fingerprint_cache_isolation(tmp_path):
    async def exercise():
        settings = TldrConfig(trigger={"cooldown_seconds": 0}, sources={"bilibili_sessdata": ""})
        pipeline = TldrPipeline(settings)
        ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path / "own"), llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": '{"overview":"概览","key_points":["核心"]}'})))
        content = ExtractedContent(source_type=SourceType.BILIBILI, source_key="av9", title="标题", text="内容正文足够长且无需网络")
        extractor = SimpleNamespace(extract=AsyncMock(return_value=content))
        pipeline._extractor = lambda route: extractor
        await pipeline.process(ctx, "av9", "s")
        await pipeline.process(ctx, "av9", "s")
        assert extractor.extract.await_count == 1
        settings.sources.bilibili_sessdata = "new-session"
        await pipeline.process(ctx, "av9", "s")
        await pipeline.process(ctx, "av9", "s")
        assert extractor.extract.await_count == 2
    asyncio.run(exercise())


def test_login_error_never_echoes_raw_network_exception(tmp_path, monkeypatch):
    async def exercise():
        plugin, ctx = make_plugin(tmp_path)
        client = SimpleNamespace(generate_qrcode=AsyncMock(side_effect=RuntimeError("SESSDATA=private-cookie")))
        monkeypatch.setattr("plugin.BiliQrLoginClient", lambda: client)
        await plugin.handle_tldr(stream_id="s", matched_groups={"target": "登录"}, is_local_operator=True)
        await plugin._login_task
        assert "private-cookie" not in str(ctx.send.text.await_args_list)
    asyncio.run(exercise())


@pytest.mark.parametrize("sent", [True, False])
def test_login_post_delivery_errors(tmp_path, monkeypatch, sent):
    plugin, ctx = make_plugin(tmp_path)
    client = SimpleNamespace(
        generate_qrcode=AsyncMock(return_value=QrCodeInfo("url", "key", "image")),
        poll=AsyncMock(return_value=LoginPollResult(86038, "expired")),
    )
    monkeypatch.setattr("plugin.BiliQrLoginClient", lambda: client)
    monkeypatch.setattr("plugin.asyncio.sleep", AsyncMock())
    ctx.send.hybrid.return_value = {"sent": sent, "post_delivery_errors": ["private-detail"]}
    asyncio.run(plugin._login_worker("s"))
    ctx.send.hybrid.assert_awaited_once()
    assert client.poll.await_count == int(sent)
    ctx.send.text.assert_awaited_once()
    assert ("过期" if sent else "发送失败") in ctx.send.text.await_args.args[0]
    ctx.logger.warning.assert_called_once_with("send.hybrid 登录二维码 后置处理错误：1 项")


def test_login_expired_and_failed_delivery_never_saves(tmp_path, monkeypatch):
    async def exercise():
        plugin, ctx = make_plugin(tmp_path)
        client = SimpleNamespace(generate_qrcode=AsyncMock(return_value=QrCodeInfo("url", "key", "image")), poll=AsyncMock(return_value=LoginPollResult(86038, "expired")))
        monkeypatch.setattr("plugin.BiliQrLoginClient", lambda: client)
        monkeypatch.setattr("plugin.asyncio.sleep", AsyncMock())
        await plugin._login_worker("s")
        assert "过期" in ctx.send.text.await_args.args[0]
        assert not ctx.paths.data_dir.exists()
        ctx.send.hybrid.return_value = {"sent": False}
        client.poll.reset_mock()
        await plugin._login_worker("s")
        assert "发送失败" in ctx.send.text.await_args.args[0]
        client.poll.assert_not_awaited()
    asyncio.run(exercise())


def test_pipeline_shared_login_becomes_effective_without_restart(tmp_path):
    crypto_backend()

    async def exercise():
        settings = TldrConfig(trigger={"cooldown_seconds": 0})
        pipeline = TldrPipeline(settings)
        ctx = SimpleNamespace(paths=SimpleNamespace(data_dir=tmp_path / "own"), llm=SimpleNamespace(generate=AsyncMock(return_value={"success": True, "response": '{"overview":"概览","key_points":["核心"]}'})))
        content = ExtractedContent(source_type=SourceType.BILIBILI, source_key="av9", title="标题", text="足够长的离线字幕测试文本")
        extractor = SimpleNamespace(extract=AsyncMock(return_value=content))
        pipeline._extractor = lambda route: extractor
        await pipeline.process(ctx, "av9", "s")
        await pipeline.process(ctx, "av9", "s")
        assert extractor.extract.await_count == 1
        BiliCredentialStore(tmp_path / "maibot_plugin_bilibili").save(CREDENTIAL)
        await pipeline.process(ctx, "av9", "s")
        await pipeline.process(ctx, "av9", "s")
        assert extractor.extract.await_count == 2
    asyncio.run(exercise())
