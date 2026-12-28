import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core.auto_link import extract_auto_link_target
from tldr_core.errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import ExtractionRequest, XiaohongshuExtractor
from tldr_core.extractors.xiaohongshu import QQ_HEADER, _extract_initial_state
from tldr_core.http_safe import SafeHttpClient
from tldr_core.models import SourceType
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target


NOTE_ID = "67ab12cd34ef567890abcdef"
ORIGIN = "https://www.xiaohongshu.com"
NOTE = f"{ORIGIN}/explore/{NOTE_ID}"
SHARE = f"{ORIGIN}/discovery/item/{NOTE_ID}?xsec_token=abc%2B%3D&xsec_source=qq&extra=1"
SHORT = "http://xhslink.com/a/xyz"


def page(state):
    return {"body": f"<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script>"}


def discovery(note, comments=None):
    return page({"noteData": {"data": {"noteData": note, "commentData": {"comments": comments}}}})


def extract(fetcher, target=NOTE, cookie=""):
    settings = SourceSettings(xiaohongshu_cookie=cookie)
    extractor = XiaohongshuExtractor(SafeHttpClient(fetcher), settings=settings)
    return asyncio.run(extractor.extract(None, ExtractionRequest(target=target)))


@pytest.mark.parametrize("host_path", [
    "xiaohongshu.com/explore", "www.xiaohongshu.com/discovery/item", "m.xiaohongshu.com/search_result",
    "xiaohongshu.com/user/profile/test-user", "rednote.com/explore", "www.rednote.com/explore",
])
@pytest.mark.parametrize("note_id", [NOTE_ID, "Ab01" * 4, "f" * 32])
def test_note_routes(host_path, note_id):
    bare = f"{host_path}/{note_id}?xsec_token=abc%2B%3D&xsec_source=qq&extra=1"
    for url in (bare, "https://" + bare):
        route = route_target(url, SourceSettings())
        assert route.source_type is SourceType.XIAOHONGSHU
        assert route.target == "https://" + bare
        assert XiaohongshuExtractor.normalize(url) == (note_id, "abc+=", "qq", f"{ORIGIN}/explore/{note_id}")
        assert TldrPipeline._canonical_route_key(route) == f"xiaohongshu:{note_id}"


@pytest.mark.parametrize("host", ["xhslink.com", "xhslink.cn"])
def test_short_routes(host):
    bare = f"{host}/a/xyz?from=qq"
    for scheme in ("", "http://", "https://"):
        route = route_target(scheme + bare, SourceSettings())
        assert route.source_type is SourceType.XIAOHONGSHU
        assert route.target == (scheme or "https://") + bare
        assert XiaohongshuExtractor.normalize(route.target) == ("short", "", "", route.target)
        assert TldrPipeline._canonical_route_key(route) == f"xiaohongshu:short:{host}/a/xyz"


@pytest.mark.parametrize("target", [
    "xhslink.com/", "https://xhslink.cn?test=1", ORIGIN, ORIGIN + "/explore", ORIGIN + "/404",
    ORIGIN + "/404/sec_123", ORIGIN + "/explore/ordinaryenglishwords", ORIGIN + "/explore/" + "a" * 15,
    ORIGIN + "/explore/" + "a" * 33, NOTE + "/other", "rednote.com/search_result", "other.xiaohongshu.com/explore/" + NOTE_ID,
])
def test_invalid_routes_do_not_fall_through(target):
    with pytest.raises(UnsupportedSource) as caught:
        route_target(target, SourceSettings())
    assert caught.value.log_fields() == {"source_type": "xiaohongshu", "stage": "route"}


@pytest.mark.parametrize("target", [SHORT, NOTE, ORIGIN])
def test_disabled(target):
    with pytest.raises(PermissionDenied) as caught:
        route_target(target, SourceSettings(xiaohongshu_enabled=False))
    assert caught.value.log_fields() == {"source_type": "xiaohongshu", "stage": "route"}


def test_initial_state_only_replaces_js_outside_strings():
    text = 'undefined "new Set([])" new Map([]) new Date(0) \\ )'
    raw = ('{"missing":undefined,"pendingNoteIds":new Set([]),"map":new Map([]),"date":new Date(1),'
           '"nested":new Map([["text)",new Date("2026-12-28")]]),"desc":' + json.dumps(text) + '}')
    state = _extract_initial_state(f"<script>window.__INITIAL_STATE__={raw}</script>")
    assert state == dict(missing=None, pendingNoteIds=None, map=None, date=None, nested=None, desc=text)
    assert _extract_initial_state('<script>window.__INITIAL_STATE__={"desc":bad}</script>') is None


def test_discovery_video_and_comments():
    note = {
        "title": "七夕游记", "desc": "去了海边 #七夕[话题]#", "type": "video", "user": {"nickName": "小夏"},
        "tagList": [{"name": "旅行"}], "interactInfo": {"likedCount": "20", "collectedCount": 3, "commentCount": 6, "shareCount": 0},
    }
    comments = [{"content": f"评论{index}", "userInfo": {"nickName": "小明"}} for index in range(6)]
    fetcher = AsyncMock(return_value=discovery(note, comments))
    content = extract(fetcher, SHARE)
    fetcher.assert_awaited_once()
    parsed = urlsplit(fetcher.await_args.args[0])
    assert parsed.path == f"/discovery/item/{NOTE_ID}"
    assert parse_qs(parsed.query) == {"xsec_token": ["abc+="], "xsec_source": ["qq"]}
    assert fetcher.await_args.kwargs["headers"] == QQ_HEADER
    assert content.title == "七夕游记" and content.source_url == NOTE
    assert content.partial and content.coverage_note == "视频画面未解析，仅依据笔记标题、文案与评论"
    assert all(item in content.text for item in (
        "作者：小夏", "点赞 20", "收藏 3", "评论 6", "分享 0", "标签：旅行", "去了海边 #七夕",
        "以下热门评论仅代表网友观点，非笔记正文：", "小明：评论4",
    ))
    assert "[话题]" not in content.text and "评论5" not in content.text


@pytest.mark.parametrize("failed", [
    [{"status": 302, "redirect_url": "/404/sec_test"}, discovery({"title": "失效页"})],
    [SourceUnavailable(stage="timeout")], [{"status": 403}], [page({"noteData": {}})],
    [{"body": '<div class="notFoundPage"></div>' + discovery({"title": "失效页"})["body"]}],
    [page({"notFoundPage": True, "noteData": {"data": {"noteData": {"title": "失效页"}}}})],
])
def test_explore_fallback(failed):
    note = {"desc": "游" * 65 + "\n第二行", "user": {"nickname": "桌面作者"}, "type": "normal", "video": {"id": 1}}
    fetcher = AsyncMock(side_effect=[*failed, page({"note": {"noteDetailMap": {NOTE_ID: {"note": note}}}})])
    content = extract(fetcher, NOTE + "?xsec_token=abc")
    first, last = fetcher.await_args_list[0], fetcher.await_args_list[-1]
    assert parse_qs(urlsplit(first.args[0]).query) == {"xsec_source": ["pc_share"], "xsec_token": ["abc"]}
    assert last.args[0].startswith(NOTE + "?")
    assert parse_qs(urlsplit(last.args[0]).query) == {"xsec_source": ["pc_feed"], "xsec_token": ["abc"]}
    assert "Windows" in last.kwargs["headers"]["User-Agent"]
    assert content.title == "游" * 60 and not content.partial
    assert "桌面作者" in content.text and "第二行" in content.text


@pytest.mark.parametrize("failure", [{"status": 404}, {"body": "notFoundPage"}, page({"notFoundPage": True})])
def test_blocked(failure):
    fetcher = AsyncMock(return_value=failure)
    with pytest.raises(SourceUnavailable) as caught:
        extract(fetcher)
    assert fetcher.await_count == 2
    assert caught.value.log_fields() == {"source_type": "xiaohongshu", "stage": "fetch"}


@pytest.mark.parametrize("target", [NOTE, SHORT])
@pytest.mark.parametrize("error", [PermissionDenied(source_type="web", stage="dns"), asyncio.CancelledError()])
def test_denial_and_cancellation_propagate_without_fallback(target, error):
    fetcher = AsyncMock(side_effect=error)
    with pytest.raises(type(error)) as caught:
        extract(fetcher, target)
    assert caught.value is error
    fetcher.assert_awaited_once()


def test_insufficient_and_rate_limit():
    with pytest.raises(InsufficientContent) as caught:
        extract(AsyncMock(return_value=discovery({"title": " ", "desc": "", "user": {"nickName": "作者"}})))
    assert caught.value.log_fields() == {"source_type": "xiaohongshu", "stage": "extract"}
    fetcher = AsyncMock(return_value={"status": 429})
    with pytest.raises(RateLimited):
        extract(fetcher)
    fetcher.assert_awaited_once()


def test_short_redirect_and_cookie_scope():
    fetcher = AsyncMock(side_effect=[
        {"status": 302, "redirect_url": SHARE}, {"body": "landing"},
        {"status": 302, "redirect_url": "https://example.org/"}, discovery({"title": "外站"}),
        page({"note": {"noteDetailMap": {NOTE_ID: {"note": {"desc": "正文\n第二行", "video": {"id": 1}}}}}}),
    ])
    content = extract(fetcher, SHORT, "session=test-private; other=1\r\nX-Unsafe: injected")
    assert content.title == "正文" and content.partial and content.source_url == NOTE
    short, landing, primary, external, desktop = fetcher.await_args_list
    assert short.args[0] == SHORT and short.kwargs["headers"] == QQ_HEADER
    assert landing.args[0] == SHARE
    assert all("Cookie" not in call.kwargs["headers"] for call in (short, landing, external))
    for call in (primary, desktop):
        assert call.args[0].startswith(ORIGIN + "/")
        assert parse_qs(urlsplit(call.args[0]).query) == {"xsec_token": ["abc+="], "xsec_source": ["qq"]}
        assert call.kwargs["headers"]["Cookie"] == "session=test-private; other=1"


@pytest.mark.parametrize("landing", [ORIGIN + "/404/sec_test", ORIGIN + "/explore", f"https://example.org/explore/{NOTE_ID}"])
def test_refuse_bad_landing(landing):
    fetcher = AsyncMock(side_effect=[{"status": 302, "redirect_url": landing}, {"body": "404"}])
    with pytest.raises(SourceUnavailable) as caught:
        extract(fetcher, SHORT, "session=test-private")
    assert caught.value.stage == "redirect"
    assert all("Cookie" not in call.kwargs["headers"] for call in fetcher.await_args_list)


def test_cookie_redaction_and_cache():
    cookie = "session=test-private"
    with pytest.raises(SourceUnavailable) as caught:
        extract(AsyncMock(side_effect=RuntimeError(cookie)), cookie=cookie)
    assert caught.value.__context__ is None
    assert cookie not in repr(caught.value) + str(caught.value) + str(caught.value.log_fields())
    assert cookie not in repr(TldrConfig(sources={"xiaohongshu_cookie": cookie}))
    with pytest.raises(ValidationError) as invalid:
        TldrConfig(sources={"xiaohongshu_cookie": cookie * 150})
    assert cookie not in str(invalid.value) + repr(invalid.value)
    pipeline = TldrPipeline(TldrConfig())
    route = pipeline._route(SHARE, "")
    assert pipeline._extractor(route).http is pipeline._http
    keys = set()
    for value in ("", cookie, cookie + "2"):
        pipeline.update_settings(TldrConfig(sources={"xiaohongshu_cookie": value}))
        key = pipeline._cache_route_key(None, route)
        assert cookie not in key and key == pipeline._cache_route_key(None, pipeline._route(NOTE, ""))
        keys.add(key)
    assert len(keys) == 3


@pytest.mark.parametrize("mark", ["，", "！", "；"])
def test_app_share(mark):
    for field in ("processed_plain_text", "text", "message"):
        assert extract_auto_link_target({field: f"来看看 {SHORT}{mark}复制本条信息"}) == SHORT


def test_raw_card_images_are_not_link_targets():
    card = {"meta": {"detail_1": {"preview": "https://cdn.example/preview", "icon": "https://cdn.example/icon"}}}
    message = {"raw_message": json.dumps(card)}
    assert extract_auto_link_target(message) is None
    message["processed_plain_text"] = f"来看看 {SHORT}，复制本条信息"
    assert extract_auto_link_target(message) == SHORT


def test_qq_card_and_trigger():
    card = {"meta": {"detail_1": {"qqdocurl": SHARE.replace("&", "&amp;")}}}
    message = {"raw_message": {"type": "json", "data": json.dumps(card)}, "stream_id": "group"}
    assert extract_auto_link_target(message) == SHARE
    plugin = create_plugin()
    plugin._set_context(SimpleNamespace(logger=Mock()))
    plugin._run = AsyncMock(return_value="摘要")
    plugin._send_summary = AsyncMock()
    for enabled in (False, True):
        settings = TldrConfig(trigger={"auto_link_xiaohongshu": enabled, "auto_link_web": False})
        plugin.set_plugin_config(settings.model_dump())
        asyncio.run(plugin._auto_link_worker(message, settings, {}, "user", "bot"))
        assert plugin._run.await_count == int(enabled)
    plugin._run.assert_awaited_once_with(SHARE, "group", group_id="", mode="auto")
    plugin._send_summary.assert_awaited_once_with("摘要", "group", account_id="bot")


def test_old_config_and_schema():
    plugin = create_plugin()
    config = plugin.get_default_config()
    config["trigger"].pop("auto_link_xiaohongshu")
    config["sources"].pop("xiaohongshu_enabled")
    config["sources"].pop("xiaohongshu_cookie")
    plugin.set_plugin_config(config)
    assert plugin.config.trigger.auto_link_xiaohongshu and plugin.config.sources.xiaohongshu_enabled
    assert plugin.config.sources.xiaohongshu_cookie == ""
    sections = plugin.get_webui_config_schema()["sections"]
    assert sections["trigger"]["fields"]["auto_link_xiaohongshu"]["label"] == "自动省流小红书笔记"
    fields = sections["sources"]["fields"]
    assert fields["xiaohongshu_enabled"]["label"] == "启用小红书笔记"
    assert fields["xiaohongshu_cookie"]["label"] == "小红书 Cookie（可选）"
