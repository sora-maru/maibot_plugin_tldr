import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from config import SourceSettings
from tldr_core.errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import BilibiliExtractor, ExtractionRequest
from tldr_core.http_safe import SafeHttpClient
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target

SPI = {"json": {"code": 0, "data": {"b_3": "device3", "b_4": "device4"}}}
OPUS = "https://www.bilibili.com/opus/123"
DYNAMIC = "https://t.bilibili.com/123"
COLUMN = "https://www.bilibili.com/read/cv123"


def state(**data):
    return {"body": "<script>window.__INITIAL_STATE__ = " + json.dumps(data) + ";(function(){})();</script>"}


def item(kind="WORD", text="动态配文", **major):
    return {"type": "DYNAMIC_TYPE_" + kind, "modules": {
        "module_author": {"name": "动态作者", "pub_ts": 1700000000},
        "module_dynamic": {"desc": {"text": text}, "major": major}, "module_stat": {"like": {"count": 5}},
    }}


def detail(entry):
    return {"json": {"code": 0, "data": {"item": entry}}}


def extract(url, *responses, logged_in=False):
    fetcher = AsyncMock(side_effect=responses)
    settings = SourceSettings(bilibili_sessdata="manual" if logged_in else "")
    extractor = BilibiliExtractor(SafeHttpClient(fetcher), settings)
    result = asyncio.run(extractor.extract(None, ExtractionRequest(url)))
    return result, fetcher.await_args_list


@pytest.mark.parametrize("target,key", [
    ("cv123", "cv123"), (COLUMN, "cv123"), ("m.bilibili.com/read/cv123", "cv123"),
    (OPUS, "opus:123"), ("m.bilibili.com/opus/123", "opus:123"), (DYNAMIC, "dynamic:123"),
    ("m.bilibili.com/dynamic/123", "dynamic:123"), ("www.bilibili.com/dynamic/123", "dynamic:123"),
    ("av123", "av123:p1"), ("b23.tv/test", "short:b23.tv/test:p1"), ("b23.tv/next?p=2", "short:b23.tv/next:p2"),
])
def test_bilibili_keys(target, key):
    route = route_target(target, SourceSettings())
    assert TldrPipeline._canonical_route_key(route) == "bilibili:" + key


@pytest.mark.parametrize("url", [OPUS, COLUMN])
@pytest.mark.parametrize("logged_in", [True, False])
def test_module_article(url, logged_in):
    paragraphs = [
        {"text": {"nodes": [{"word": {"words": "正文}"}}, {"rich": {"text": "#话题#"}}]}},
        {"pic": {"pics": [{"desc": "图注", "url": "不要泄露"}]}}, {"code": {"content": "print()"}},
        {"blockquote": {"paragraphs": [{"text": {"nodes": [{"text": "引用"}]}}]}},
        {"list": {"items": [{"text": "列表内容"}]}},
    ]
    modules = [{"module_type": "MODULE_TYPE_" + kind.upper(), "module_" + kind: payload} for kind, payload in (
        ("title", {"text": "图文标题"}), ("author", {"name": "图文作者"}), ("content", {"paragraphs": paragraphs}),
        ("stat", {"like": {"count": 123}, "comment": {"count": 3}}))]
    result, calls = extract(url, SPI, state(detail={"modules": modules}), logged_in=logged_in)
    assert calls[0].args[0].endswith("/finger/spi") and "Cookie" not in calls[0].kwargs["headers"]
    assert "Chrome/" in calls[0].kwargs["headers"]["User-Agent"]
    assert calls[1].args[0] == url
    headers = calls[1].kwargs["headers"]
    assert "Chrome/" in headers["User-Agent"]
    assert headers["Accept-Encoding"] == "identity"
    assert headers["Accept"] == "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    assert "buvid3=device3; buvid4=device4" in headers["Cookie"] and ("SESSDATA=manual" in headers["Cookie"]) == logged_in
    assert headers["Accept-Language"] == "zh-CN,zh;q=0.9"
    assert result.title == "图文标题" and "不要泄露" not in result.text
    assert all(part in result.text for part in ("图文作者", "正文}#话题#", "图注", "print()", "引用", "列表内容", "点赞：123", "评论：3"))


@pytest.mark.parametrize("url", [COLUMN, OPUS])
@pytest.mark.parametrize("typed", [True, False])
def test_protobuf_modules_with_null_siblings(url, typed):
    empty = dict.fromkeys(("module_title", "module_author", "module_content", "module_stat"))
    modules = []
    for kind, payload in (
        ("title", {"text": "真实图文"}), ("author", {"name": "图文作者"}),
        ("content", {"paragraphs": [{"text": {"nodes": [{"word": {"words": "正文段落"}}]}}]}),
        ("stat", {"like": {"count": 12}}), ("title", None), ("author", None), ("stat", None),
    ):
        module = {**empty, f"module_{kind}": payload}
        if typed:
            module["module_type"] = f"MODULE_TYPE_{kind.upper()}"
        modules.append(module)
    result, calls = extract(url, SPI, state(detail={"modules": modules}))
    assert len(calls) == 2 and result.title == "真实图文"
    assert all(part in result.text for part in ("图文作者", "正文段落", "点赞：12"))


def test_legacy_and_dynamic_to_full_article():
    entry = dict(item("ARTICLE"), rid_str="456")
    result, calls = extract(DYNAMIC, SPI, detail(entry), state(readInfo={
        "title": "旧专栏", "author": {"name": "专栏作者"}, "content": "<p>第一段</p><p>第二段</p><script>坏</script>",
    }))
    assert calls[2].args[0].endswith("/read/cv456")
    assert "专栏作者" in result.text and "第一段\n第二段" in result.text and "坏" not in result.text
    assert result.title == "旧专栏" and not result.partial


@pytest.mark.parametrize("destination", [COLUMN, OPUS, DYNAMIC, "https://m.bilibili.com/dynamic/123"])
@pytest.mark.parametrize("domain", ["b23.tv", "bili2233.cn"])
def test_short_link_dispatch(destination, domain):
    article = destination in (COLUMN, OPUS)
    final = state(readInfo={"content": "正文内容"}) if article else detail(item())
    result, calls = extract(f"https://{domain}/abc", {"status": 302, "redirect_url": destination}, SPI, final)
    assert len(calls) == 3 and calls[1].args[0].endswith("/finger/spi")
    assert all("Cookie" not in call.kwargs["headers"] for call in calls[:2])
    assert "buvid3=device3; buvid4=device4" in calls[-1].kwargs["headers"]["Cookie"]
    assert ("正文内容" if article else "动态配文") in result.text


@pytest.mark.parametrize("location,error", [("http://127.0.0.1/", PermissionDenied),
                                           ("https://example.org/opus/123", UnsupportedSource)])
def test_short_link_rejects_untrusted_redirect(location, error):
    with pytest.raises(error):
        extract("https://b23.tv/abc", {"status": 302, "headers": {"Location": location}}, logged_in=True)


def test_opus_fallback_to_forward_and_archive():
    original = item("AV", "原文", archive={"title": "视频标题", "desc": "视频简介", "bvid": "BV123"})
    entry = dict(item("FORWARD", "转发评语"), orig=original)
    result, calls = extract(OPUS, SPI, {"body": "无初始数据"}, detail(entry))
    assert calls[2].args[0] == "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail?id=123"
    assert all(part in result.text for part in ("动态作者", "转发评语", "原动态", "原文", "视频标题", "视频简介", "点赞：5"))
    assert result.partial and result.coverage_note


def test_draw_and_article_excerpt():
    opus = {"title": "动态标题", "summary": {"text": "图文摘要"}}
    for kind in ("DRAW", "ARTICLE"):
        result, calls = extract(DYNAMIC, SPI, detail(item(kind, opus=opus)), {"status": 503})
        assert result.title == "动态标题" and "图文摘要" in result.text and "动态配文" in result.text
        assert result.partial == (kind == "ARTICLE")
        assert calls[1].kwargs["headers"]["Cookie"] == "buvid3=device3; buvid4=device4"
        headers = calls[1].kwargs["headers"]
        assert "Chrome/131.0.0.0 " in headers["User-Agent"] and headers["Referer"] == "https://www.bilibili.com/"
        assert headers["Accept-Language"] == "zh-CN,zh;q=0.9"
        assert headers["Accept"] == "application/json, text/plain, */*"


def test_concurrent_buvid_initialization_and_retry():
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = []

        async def fetch(url):
            attempts.append(url)
            if len(attempts) == 1:
                raise SourceUnavailable()
            if len(attempts) == 2:
                started.set()
                await release.wait()
                return SPI
            raise SourceUnavailable()

        extractor = BilibiliExtractor(SafeHttpClient(fetch))
        assert await extractor._get_buvid() == ("", "")
        first = asyncio.create_task(extractor._get_buvid())
        await asyncio.wait_for(started.wait(), timeout=2)
        second = asyncio.create_task(extractor._get_buvid())
        await asyncio.sleep(0)
        release.set()
        assert await asyncio.gather(first, second) == [("device3", "device4")] * 2
        assert await extractor._get_buvid() == ("device3", "device4")
        assert len(attempts) == 2

    asyncio.run(run())


@pytest.mark.parametrize("original", [None, {}, {"type": "DYNAMIC_TYPE_NONE"}, item(text="\u200b "), item(text="[图片]")])
def test_forward_without_usable_original(original):
    entry = dict(item("FORWARD", "转发评语"), orig=original)
    result, _ = extract(DYNAMIC, SPI, detail(entry))
    assert "转发评语" in result.text and result.partial and "原动态不可用" in result.coverage_note


@pytest.mark.parametrize("response,code", [
    ({"status": 429, "headers": {"Location": COLUMN}}, 429), ({"status": 412}, 412),
    ({"json": {"code": -412}}, -412), ({"body": '{"code": "-509"}'}, -509),
    ({"status": 302, "redirect_url": OPUS, "json": {"code": -352}}, -352),
])
def test_short_link_rate_limits(response, code):
    with pytest.raises(RateLimited) as caught:
        extract("https://b23.tv/abc", response)
    assert caught.value.stage == "redirect" and caught.value.status_code == code


@pytest.mark.parametrize("url,response,error", [
    (COLUMN, {"status": 302, "redirect_url": "/read/error"}, SourceUnavailable),
    (COLUMN, state(readInfo={"title": "仅标题"}), InsufficientContent), (OPUS, {"status": 412}, RateLimited),
    (DYNAMIC, {"json": {"code": -412}}, RateLimited), (DYNAMIC, {"json": {"code": -101}}, PermissionDenied),
    (DYNAMIC, {"json": {"code": -352}}, RateLimited),
    (DYNAMIC, {"json": {"code": -404}}, SourceUnavailable), (DYNAMIC, detail(item(text="")), InsufficientContent),
])
def test_bilibili_errors(url, response, error):
    with pytest.raises(error):
        extract(url, SPI, response, {})


@pytest.mark.parametrize("error", [PermissionDenied(), asyncio.CancelledError()])
def test_article_supplement_propagates(error):
    with pytest.raises(type(error)) as caught:
        extract(DYNAMIC, SPI, detail(dict(item("ARTICLE"), rid_str="456")), error)
    assert caught.value is error
