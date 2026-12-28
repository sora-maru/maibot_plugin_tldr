import asyncio
import hashlib
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core.errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import ExtractionRequest, WeiboExtractor
from tldr_core.http_safe import SafeHttpClient
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target

STATUS = "https://m.weibo.cn/detail/P5kWdcfDe"
ARTICLE = "https://weibo.com/ttarticle/p/show?id=123"
SHARE = "https://mapp.api.weibo.cn/fx/abc.html"


def reply(**data):
    return {"json": {"ok": 1, "data": data}}


def extract(*responses, target=STATUS, cookie=""):
    fetcher = AsyncMock(side_effect=responses)
    extractor = WeiboExtractor(SafeHttpClient(fetcher), settings=SourceSettings(weibo_cookie=cookie))
    result = asyncio.run(extractor.extract(None, ExtractionRequest(target)))
    return result, fetcher.await_args_list


@pytest.mark.parametrize("path", ["weibo.com/123/", "www.weibo.com/123/", "m.weibo.cn/123/", "m.weibo.cn/status/",
                                 "m.weibo.cn/detail/", "weibo.cn/status/", "weibo.cn/detail/"])
def test_aliases(path):
    assert route_target(path + "P5kWdcfDe?ref=test", SourceSettings()).target == STATUS
    for url in (path + "5234367615996775", "weibo.com/tv/show/123:456?mid=5234367615996775"):
        assert route_target(url, SourceSettings()).target == "https://m.weibo.cn/detail/5234367615996775"


def test_long_status_and_repost():
    result, calls = extract(reply(id=123, isLongText=True, text="摘要", created_at="今天", user={"screen_name": "作者"},
                                  reposts_count=1, comments_count=2, attitudes_count=3,
                                  retweeted_status={"user": {"screen_name": "原作者"}, "text": "原文<span>内容</span>"}),
                            reply(longTextContent='长微博<br /><a href="/">全文</a>\u200b'))
    assert calls[0].args[0].startswith("https://m.weibo.cn/statuses/show?id=P5kWdcfDe&_=")
    assert calls[1].args[0] == "https://m.weibo.cn/statuses/extend?id=123"
    for call in calls:
        headers = call.kwargs["headers"]
        assert "Cookie" not in headers and "iPhone" in headers["User-Agent"]
        assert headers["Referer"] == STATUS and headers["Origin"] == "https://m.weibo.cn"
        assert headers["MWeibo-Pwa"] == "1" and headers["X-Requested-With"] == "XMLHttpRequest"
        assert headers["Sec-Fetch-Site"] == "same-origin" and headers["Sec-Fetch-Mode"] == "cors"
        assert headers["Sec-Fetch-Dest"] == "empty" and headers["Accept"].startswith("application/json")
    assert not result.partial and "摘要" not in result.text
    assert all(part in result.text for part in ("长微博\n全文", "作者", "今天", "原作者", "原文内容", "转发：1", "评论：2", "点赞：3"))


@pytest.mark.parametrize("url", [ARTICLE, "https://weibo.com/ttarticle/x/m/show#/id=123", "https://card.weibo.com/article/m/show/id/123"])
def test_share_article_and_scoped_cookie(url):
    assert route_target(url, SourceSettings()).target == ARTICLE
    result, calls = extract({"status": 302, "headers": {"Location": url}},
                            reply(title="文章", userinfo={"screen_name": "姓名"}, create_at="昨天", content="<p>段落一</p><p>段落二\u200b</p>"),
                            target=SHARE, cookie="key=one")
    assert len(calls) == 2 and "Cookie" not in calls[0].kwargs["headers"]
    assert calls[1].args[0].startswith("https://card.weibo.com/article/m/aj/detail?id=123&_t=")
    assert calls[1].kwargs["headers"]["Cookie"] == "key=one" and calls[1].kwargs["headers"]["Referer"] == "https://weibo.com/"
    assert result.source_url == ARTICLE and result.title == "文章" and "段落一\n段落二" in result.text
    assert "昨天" in result.text and "姓名" in result.text and "\u200b" not in result.text


@pytest.mark.parametrize("failure", [{"status": 503}, {"status": 302, "redirect_url": "https://passport.weibo.com/login"},
                                     {"json": {"ok": 0}}, {"body": "<html>Sina Visitor System</html>"}])
def test_extend_fallback_and_cookie(failure):
    result, calls = extract(reply(id="123", text="原预览", isLongText=True), failure, cookie="key=one")
    assert result.partial and "原预览" in result.text and result.coverage_note
    assert all(call.kwargs["headers"]["Cookie"] == "key=one" for call in calls)
    _, calls = extract(reply(text="短微博"), cookie="bad\r\nHeader: bad")
    assert "Cookie" not in calls[0].kwargs["headers"]


@pytest.mark.parametrize("error", [PermissionDenied(), asyncio.CancelledError()])
def test_extend_propagates(error):
    with pytest.raises(type(error)) as caught:
        extract(reply(id="123", text="原预览", isLongText=True), error)
    assert caught.value is error


@pytest.mark.parametrize("response,error", [
    ({"status": 302, "redirect_url": "https://passport.weibo.com/login"}, RateLimited),
    ({"status": 401}, PermissionDenied), ({"json": {"data": {"text": "缺少状态"}}}, SourceUnavailable),
    ({"body": "<html>Sina Visitor System</html>"}, RateLimited), ({"json": {"ok": 0}}, SourceUnavailable),
    (reply(text="<br>"), InsufficientContent),
])
def test_weibo_errors(response, error):
    with pytest.raises(error):
        extract(response, cookie="key=one")


@pytest.mark.parametrize("url,error", [("https://example.com/", UnsupportedSource), (SHARE, UnsupportedSource),
                                       ("http://127.0.0.1/", PermissionDenied)])
def test_no_arbitrary_share_destination(url, error):
    with pytest.raises(error):
        extract({"status": 302, "redirect_url": url}, target=SHARE, cookie="key=one")


def test_rate_limited_share_is_not_followed():
    with pytest.raises(RateLimited) as error:
        extract({"status": 429, "headers": {"Location": STATUS}}, target=SHARE)
    assert error.value.stage == "redirect" and error.value.status_code == 429


def test_weibo_cookie_schema_and_cache():
    pipeline = TldrPipeline(TldrConfig())
    route = pipeline._route(STATUS, "")
    assert pipeline._cache_route_key(None, route).endswith(":anonymous")
    for cookie in ("key=one", "key=two"):
        pipeline.update_settings(TldrConfig(sources={"weibo_cookie": cookie}))
        key = pipeline._cache_route_key(None, route)
        assert key.endswith(hashlib.sha256(cookie.encode()).hexdigest()[:24])
        assert cookie not in key + repr(pipeline.settings)
    with pytest.raises(ValidationError):
        SourceSettings(weibo_cookie="x" * 2049)
    assert SourceSettings.model_fields["weibo_cookie"].json_schema_extra["x-widget"] == "password"
    field = create_plugin().get_webui_config_schema()["sections"]["sources"]["fields"]["weibo_cookie"]
    assert field["label"] == "微博 Cookie（可选）"
