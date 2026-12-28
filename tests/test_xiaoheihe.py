import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core.auto_link import extract_auto_link_target
from tldr_core.errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import ExtractionRequest, XiaoheiheExtractor
from tldr_core.extractors.xiaoheihe import get_hkey
from tldr_core.http_safe import SafeHttpClient
from tldr_core.models import SourceType
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target

POST = "https://www.xiaoheihe.cn/app/bbs/link/201399520"
SHARE = "https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?from=qq&link_id=201399520&ref=1"
APP_SHARE = "https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=4e4973171293&new_post_share_style_v2=1"
SHORT = '<title>小黑盒 - 八千万游戏玩家社区</title><div class="article-content">今天开测了！</div>'
TREE = "/bbs/app/link/tree"
VIEW = "/bbs/app/link/web/view"


def extract(fetcher, token=""):
    extractor = XiaoheiheExtractor(SafeHttpClient(fetcher), settings=SourceSettings(xiaoheihe_token=token))
    return asyncio.run(extractor.extract(None, ExtractionRequest(target=SHARE)))


def test_hkey_v2():
    assert get_hkey(TREE, 1784856352, "4043F843B703AE9B7A13D06C62BBFCC2") == "1VT1D83"
    assert get_hkey("bbs//app/link/web/view/", 1784856352, "0123456789ABCDEF" * 2) == "T2SXY65"


@pytest.mark.parametrize("target", [
    POST, SHARE, "xiaoheihe.cn/app/bbs/link/201399520", "m.xiaoheihe.cn/app/bbs/link/201399520/?from=qq",
    "www.xiaoheihe.cn/bbs/link/201399520#comments", "api.xiaoheihe.cn/maxnews/app/share/detail/201399520",
    "api.xiaoheihe.cn/bbs/app/link/web/view?link_id=201399520",
    "xiaoheihe.cn/bbs/post_share?link_id=201399520", "https://www.xiaoheihe.cn/bbs/post_share?link_id=201399520",
    "m.xiaoheihe.cn/bbs/post_share?link_id=201399520",
])
@pytest.mark.parametrize("link_id", ["201399520", "a901BCf", "12345", "4e4973171293"])
def test_post_routes(target, link_id):
    target = target.replace("201399520", link_id)
    route = route_target(target, SourceSettings(web_enabled=False))
    assert route.source_type is SourceType.XIAOHEIHE
    assert route.target == (target if "://" in target else "https://" + target)
    assert XiaoheiheExtractor.normalize(route.target) == (link_id, POST.replace("201399520", link_id))


@pytest.mark.parametrize("target", [
    "www.xiaoheihe.cn/app/bbs/home", POST + "-wrong", POST + "/extra", SHARE + "&link_id=2",
    "https://api.xiaoheihe.cn/bbs/app/link/web/view", "www.xiaoheihe.cn/?link_id=2",
    POST.replace("201399520", "latest"), POST.replace("201399520", "BV1234"),
    SHARE.replace("201399520", "BV1234"), SHARE.replace("201399520", "a12f"),
    "api.xiaoheihe.cn/maxnews/app/share/detail/1234",
    "xiaoheihe.cn/bbs/post_share", "m.xiaoheihe.cn/bbs/post_share?link_id=12345&link_id=67890",
])
def test_route_errors(target):
    for enabled, error in [(True, UnsupportedSource), (False, PermissionDenied)]:
        with pytest.raises(error) as caught:
            route_target(target if enabled else POST, SourceSettings(xiaoheihe_enabled=enabled))
        assert caught.value.log_fields() == {"source_type": "xiaoheihe", "stage": "route"}


def test_group_app_share_json_view():
    target = extract_auto_link_target({"processed_plain_text": f"[小黑盒] 游戏攻略 链接: {APP_SHARE}"})
    assert target == APP_SHARE
    route = route_target(target, SourceSettings(web_enabled=False))
    assert route.source_type is SourceType.XIAOHEIHE
    link = {
        "title": "游戏攻略", "poster": {"username": "发帖人"}, "topics": [{"name": "攻略区"}],
        "description": "不重复摘要",
        "content": [
            {"type": "text", "text": '查看<a href="heybox://game/123">游戏</a>[cube_smile]'},
            {"type": "html", "html": "<p>升级<b>装备</b></p>"},
            {"type": "img", "description": "路线图"},
        ],
    }
    fetcher = AsyncMock(return_value={"body": json.dumps({"status": "ok", "result": {"link": link}})})
    extractor = XiaoheiheExtractor(SafeHttpClient(fetcher))
    content = asyncio.run(extractor.extract(None, ExtractionRequest(target=route.target)))
    fetcher.assert_awaited_once()
    url = urlsplit(fetcher.await_args.args[0])
    assert url.path == VIEW and "Cookie" not in fetcher.await_args.kwargs["headers"]
    assert {"link_id": ["4e4973171293"], "return_json": ["1"]}.items() <= parse_qs(url.query).items()
    assert content.title == "游戏攻略"
    assert content.text.splitlines() == ["作者：发帖人", "社区：攻略区", "查看游戏", "升级装备", "配图说明：路线图"]


def test_json_view_uses_description_when_blocks_have_no_text():
    link = {"user": {"username": "玩家"}, "content": [{"type": "img"}], "description": "<p>短帖[cube_1]</p>"}
    fetcher = AsyncMock(return_value={"json": {"status": "ok", "result": {"link": link}}})
    assert extract(fetcher).text.splitlines() == ["作者：玩家", "短帖"]


def test_anonymous_view():
    page = """
    <title>备用标题</title><div class="article-header"><div class="title"><span class="text">攻略</span></div></div>
    <span class="user-name">盒友</span><span class="medal-name level">Lv.8</span>
    <div class="topic-wrapper"><span class="topic-name">单机</span><span class="topic-name">攻略区</span></div>
    <article id="post-content"><h2>准备</h2><p>收集<b>素材</b>[cube_smile]</p><img data-description="地图">
    <img data-description=" "><ul><li>升级</li></ul><blockquote>注意</blockquote><script>噪声</script></article>
    """
    fetcher = AsyncMock(return_value={"body": page})
    content = extract(fetcher)
    fetcher.assert_awaited_once()
    url = urlsplit(fetcher.await_args.args[0])
    assert (url.scheme, url.netloc, url.path) == ("https", "api.xiaoheihe.cn", VIEW)
    assert "Cookie" not in fetcher.await_args.kwargs["headers"]
    params = dict(parse_qs(url.query, keep_blank_values=True))
    nonce = params.pop("nonce")[0]
    stamp = int(params.pop("_time")[0])
    assert re.fullmatch("[A-F0-9]{32}", nonce)
    assert params.pop("hkey") == [get_hkey(VIEW, stamp, nonce)]
    assert params == {
        "link_id": ["201399520"], "app": ["heybox"], "os_type": ["web"], "x_app": ["heybox_website"],
        "x_client_type": ["web"], "x_os_type": ["Windows"], "x_client_version": [""], "client_type": ["web"],
        "web_version": ["3.0"], "version": ["999.0.4"], "return_json": ["1"],
    }
    assert content.source_type is SourceType.XIAOHEIHE
    assert content.source_key == "xiaoheihe:201399520" and content.source_url == POST
    assert content.title == "攻略"
    assert content.text.splitlines() == ["作者：盒友（Lv.8）", "社区：单机、攻略区", "准备", "收集素材", "配图说明：地图", "升级", "注意"]


def test_short_post_and_image_post():
    assert extract(lambda url: {"body": SHORT}).text == "今天开测了！"
    short = '<div class="article-header"><div class="title"><span class="text">标题短帖</span></div></div>'
    assert extract(lambda url: {"body": short}).text == "标题短帖"
    image = '<title>游戏截图</title><div class="post-box"><div id="post-content"><img src="pic.jpg"></div></div>'
    assert extract(lambda url: {"body": image}).title == "游戏截图"


@pytest.mark.parametrize("page", [
    '<title>小黑盒 - 八千万游戏玩家社区</title><div class="user-name">作者</div>',
    '<title>Loading</title><div id="app"></div>',
    '<title>标题短帖</title>',
    '<title>Loading</title><div class="article-content">[cube_smile]</div>',
])
def test_empty_shell(page):
    with pytest.raises(InsufficientContent) as caught:
        extract(lambda url: {"body": page})
    assert caught.value.log_fields() == {"source_type": "xiaoheihe", "stage": "extract"}


@pytest.mark.parametrize("status, error", [(200, SourceUnavailable), (401, PermissionDenied), (403, PermissionDenied),
                                           (429, RateLimited), (500, SourceUnavailable)])
def test_api_errors(status, error):
    with pytest.raises(error) as caught:
        extract(lambda url: {"status": status, "headers": {"Content-Type": "application/json"},
                             "body": '{"status":"failed","msg":"帖子不存在"}'})
    assert caught.value.stage == "api" and caught.value.source_type == "xiaoheihe"


@pytest.mark.parametrize("body", [
    "<p>图文正文</p>", '[{"type":"html","text":"<p>图文正文</p>"}]', {"blocks": [{"text": "图文正文"}]},
    {"content": [{"type": "text", "data": "图文正文"}]}, [{"type": "paragraph", "content": "图文正文"}],
])
def test_token_tree(body):
    link = {"title": "新作", "user": {"username": "作者甲"}, "topics": [{"name": "游戏"}],
            "text": body, "video": {"description": "预告片"}}
    groups = [{"comment": [{"text": f"评论{index}[cube_1]", "user": {"username": "玩家"}}, {"text": "回复"}]}
              for index in range(6)]
    fetcher = AsyncMock(return_value={"body": json.dumps({"status": "ok", "result": {"link": link, "comments": groups}})})
    content = extract(fetcher, "x_xhh_tokenid=test-token\r\nX-Unsafe: yes; extra=bad")
    fetcher.assert_awaited_once()
    url = urlsplit(fetcher.await_args.args[0])
    assert url.path == TREE and "test-token" not in url.query
    assert "return_json" not in parse_qs(url.query)
    assert fetcher.await_args.kwargs["headers"] == {"Cookie": "x_xhh_tokenid=test-token"}
    assert {"page": ["1"], "is_first": ["1"], "limit": ["20"], "owner_only": ["0"], "index": ["1"]}.items() <= parse_qs(url.query).items()
    assert content.title == "新作"
    assert all(part in content.text for part in ("作者甲", "游戏", "图文正文", "预告片", "仅代表玩家观点", "玩家：评论4"))
    assert not any(part in content.text for part in ("评论5", "回复", "cube_", "test-token"))


@pytest.mark.parametrize("failed", [{"json": {"status": "show_captcha"}}, {"status": 403}, {"body": "invalid"},
                                    {"json": {"status": "ok", "result": {}}}, SourceUnavailable(stage="timeout")])
def test_tree_failure_falls_back_without_cookie(failed):
    fetcher = AsyncMock(side_effect=[failed, {"body": SHORT}])
    assert extract(fetcher, "test-token; other=secret").text == "今天开测了！"
    first, second = fetcher.await_args_list
    assert urlsplit(first.args[0]).path == TREE and first.kwargs["headers"]["Cookie"] == "x_xhh_tokenid=test-token"
    assert urlsplit(second.args[0]).path == VIEW and "Cookie" not in second.kwargs["headers"]


def test_title_only_tree_falls_back_to_public_body():
    tree = {"status": "ok", "result": {"link": {"title": "仅有标题"}, "comments": []}}
    fetcher = AsyncMock(side_effect=[{"json": tree}, {"body": SHORT}])
    assert extract(fetcher, "test-token").text == "今天开测了！"
    assert [urlsplit(call.args[0]).path for call in fetcher.await_args_list] == [TREE, VIEW]


def test_tree_with_comments_without_body():
    tree = {"status": "ok", "result": {"link": {"title": "新作"}, "comments": [{"text": "值得期待"}]}}
    fetcher = AsyncMock(return_value={"json": tree})
    assert "值得期待" in extract(fetcher, "test-token").text
    fetcher.assert_awaited_once()


def test_failed_requests_do_not_expose_token():
    fetcher = AsyncMock(side_effect=[RuntimeError("sensitive-value"), {"status": 403}])
    with pytest.raises(PermissionDenied) as caught:
        extract(fetcher, "sensitive-value")
    assert caught.value.__context__ is None
    assert "sensitive-value" not in repr(caught.value) + str(caught.value) + str(caught.value.log_fields())


def test_cross_origin_redirect_and_redaction():
    fetcher = AsyncMock(side_effect=[{"status": 302, "redirect_url": "https://example.org/"},
                                    {"body": "{}"}, {"body": SHORT}])
    extract(fetcher, "sensitive-value")
    assert "Cookie" not in fetcher.await_args_list[1].kwargs["headers"]
    assert "sensitive-value" not in repr(SourceSettings(xiaoheihe_token="sensitive-value"))
    for model in (SourceSettings, TldrConfig):
        values = {"xiaoheihe_token": "sensitive-value" * 50}
        with pytest.raises(ValidationError) as caught:
            model.model_validate(values if model is SourceSettings else {"sources": values})
        assert "sensitive-value" not in str(caught.value) + repr(caught.value)


def test_auto_link_preserves_query_names():
    url = "https://example.com/?from=qq&copy=1&notion=2"
    assert extract_auto_link_target({"text": url}) == url
    assert extract_auto_link_target({"text": url.replace("&", "&amp;")}) == url


@pytest.mark.parametrize("card", [True, False])
def test_auto_link(card):
    escaped = SHARE.replace("&", "&amp;")
    message = {"stream_id": "group", "group_id": "123"}
    if card:
        message["raw_message"] = {"type": "json", "data": json.dumps({"meta": {"detail_1": {"qqdocurl": escaped}}})}
    else:
        message["processed_plain_text"] = f"看看 {escaped}。"
    assert extract_auto_link_target(message) == SHARE
    plugin = create_plugin()
    plugin._set_context(SimpleNamespace(logger=Mock()))
    plugin._run = AsyncMock(return_value="摘要")
    plugin._send_summary = AsyncMock()
    for enabled in (False, True):
        settings = TldrConfig(trigger={"auto_link_xiaoheihe": enabled, "auto_link_web": False})
        plugin.set_plugin_config(settings.model_dump())
        asyncio.run(plugin._auto_link_worker(message, settings, {}, "user", "bot"))
        assert plugin._run.await_count == int(enabled)
    plugin._send_summary.assert_awaited_once_with("摘要", "group", account_id="bot")


def test_pipeline_and_old_config():
    plugin = create_plugin()
    config = plugin.get_default_config()
    for section, field in [("trigger", "auto_link_xiaoheihe"), ("sources", "xiaoheihe_enabled"), ("sources", "xiaoheihe_token")]:
        config[section].pop(field)
    plugin.set_plugin_config(config)
    assert plugin.config.trigger.auto_link_xiaoheihe and plugin.config.sources.xiaoheihe_enabled
    assert plugin.config.sources.xiaoheihe_token == ""
    sections = plugin.get_webui_config_schema()["sections"]
    assert sections["trigger"]["fields"]["auto_link_xiaoheihe"]["label"] == "自动省流小黑盒帖子"
    assert sections["sources"]["fields"]["xiaoheihe_token"]["label"] == "小黑盒 Token（可选）"
    assert sections["sources"]["fields"]["xiaoheihe_enabled"]["label"] == "启用小黑盒帖子"
    pipeline = TldrPipeline(plugin.config)
    route = pipeline._route(SHARE, "")
    assert pipeline._extractor(route).http is pipeline._http
    assert pipeline._canonical_route_key(route) == "xiaoheihe:201399520"
    keys = set()
    for token in ("", "sensitive-first", "sensitive-other"):
        pipeline.update_settings(TldrConfig(sources={"xiaoheihe_token": token}))
        key = pipeline._cache_route_key(None, route)
        assert "sensitive" not in key and key == pipeline._cache_route_key(None, pipeline._route(POST, ""))
        keys.add(key)
    assert len(keys) == 3
