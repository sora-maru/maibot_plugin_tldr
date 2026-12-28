import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config import SourceSettings, TldrConfig
from plugin import create_plugin
from tldr_core.auto_link import extract_auto_link_target
from tldr_core.errors import InsufficientContent, PermissionDenied, RateLimited, SourceUnavailable, UnsupportedSource
from tldr_core.extractors import ExtractionRequest, NgaExtractor
from tldr_core.http_safe import SafeHttpClient
from tldr_core.models import SourceType
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target


BASE = "https://bbs.nga.cn/read.php?"
THREAD = BASE + "tid=48184672"
FLOOR = BASE + "pid=82"
UA = {"User-Agent": "Nga_Official/80023"}
MAIN = {"pid": 0, "lou": 0, "authorid": 1, "content": "主楼内容"}
REPLY = {"pid": 82, "lou": 2, "authorid": 2, "content": "目标内容"}


def response(rows, **thread):
    data = {
        "__T": {"tid": 48184672, "subject": "标题", "author": "楼主名", "postdate": 1798418280,
                "replies": 13, **thread},
        "__F": {"name": "游戏版"}, "__U": {"1": {"username": "昵称"}, "2": {"username": "#anony_secret"}},
        "__R": rows,
    }
    return {"body": json.dumps({"data": data}, ensure_ascii=False).encode()}


def extract(*responses, target=THREAD, cookie=""):
    fetcher = AsyncMock(side_effect=responses)
    extractor = NgaExtractor(SafeHttpClient(fetcher), settings=SourceSettings(nga_cookie=cookie))
    result = asyncio.run(extractor.extract(None, ExtractionRequest(target)))
    return result, fetcher.await_args_list


@pytest.mark.parametrize("domain", ["bbs.nga.cn", "nga.178.com", "ngabbs.com", "bbs.ngacn.cc", "bbs.bigccq.cn", "g.nga.cn"])
@pytest.mark.parametrize("scheme", ["", "http://", "https://"])
def test_route(domain, scheme):
    target = f"{scheme}{domain}/read.php?tid=48184672&from=app&page=3#pid82"
    route = route_target(target, SourceSettings(web_enabled=False))
    assert route.source_type is SourceType.NGA
    assert route.target == THREAD + "&pid=82&page=3"
    assert NgaExtractor.normalize(target).url == route.target
    assert NgaExtractor.normalize(BASE + "#pid82").url == FLOOR


@pytest.mark.parametrize("path", ["thread.php?fid=-7", "read.php", "read.php?tid=0", "read.php?pid=-1",
                                  "read.php?tid=abc", "read.php?tid=1&page=0", "read.php?pid=2&pid=3"])
def test_rejected(path):
    with pytest.raises(UnsupportedSource) as error:
        route_target("nga.178.com/" + path, SourceSettings(web_enabled=True))
    assert (error.value.source_type, error.value.stage) == ("nga", "route")


def test_disabled():
    with pytest.raises(PermissionDenied) as error:
        route_target(THREAD, SourceSettings(nga_enabled=False))
    assert (error.value.source_type, error.value.stage) == ("nga", "route")


@pytest.mark.parametrize("mapping", [False, True])
def test_clean_and_select(mapping):
    content = ("[collapse=攻略][b]打法[/b]<br/>A&amp;B[/collapse][collapse]技巧[/collapse]"
               "[quote][pid=22]引用[/pid][/quote][url=https://hidden]文本[/url]<br>[url]https://link[/url]"
               "[img]secret.png[/img][s:笑][color=red][i]红色[/i][/color][list][*]要点[/list]")
    rows = [dict(MAIN, content=content, comment=[{"content": "主贴条"}]),
            dict(REPLY, comment={"0": {"content": "回复贴条", "authorid": 1}})]
    rows.extend({"lou": index, "pid": index, "content": f"回帖{index}。"} for index in range(3, 15))
    rows[-1]["hotreply"] = 1
    rows[-2]["score"] = 15
    rows[-3]["content"] = "[s:表情]"
    if mapping:
        rows = {str(index): row for index, row in enumerate(rows)}
    result, calls = extract(response(rows), target="http://bbs.ngacn.cc/read.php?tid=48184672&page=2")
    assert calls[0].args[0] == THREAD + "&__output=11&page=2"
    assert calls[0].kwargs["headers"] == UA
    for part in ("游戏版", "楼主名", "发帖时间", "13", "攻略", "打法\nA&B", "技巧", "> 引用", "文本", "https://link",
                 "[图片]", "红色", "要点", "主贴条", "回复贴条", "匿名用户", "昵称", "回帖14。", "回帖13。", "回帖3。"):
        assert part in result.text
    for part in ("hidden", "secret", "[pid", "[s:", "[color", "[collapse", "回帖11。"):
        assert part not in result.text
    assert result.text.count("精选回复") == 8
    assert result.partial and result.coverage_note


def test_pid_fetches_main_once():
    result, calls = extract(response({"2": REPLY}, replies=1), response([MAIN, REPLY]), target=FLOOR, cookie=" key=value ")
    assert [call.args[0] for call in calls] == [FLOOR + "&__output=11", THREAD + "&__output=11"]
    assert all(call.kwargs["headers"] == {**UA, "Cookie": "key=value"} for call in calls)
    assert "指定楼层" in result.text and "主楼内容" in result.text and result.text.count("目标内容") == 1
    assert not result.partial and result.source_url == FLOOR


@pytest.mark.parametrize("target", [FLOOR, THREAD + "&pid=82", THREAD + "#pid82"])
def test_target_present(target):
    result, calls = extract(response([MAIN, REPLY], author="#anony_secret"), target=target)
    assert len(calls) == 1 and calls[0].args[0] == (FLOOR if target == FLOOR else THREAD) + "&__output=11"
    assert "楼主：匿名用户" in result.text and "指定楼层" in result.text


def test_single_floor_and_cookie_filter():
    result, calls = extract(response([REPLY], tid=None), target=FLOOR, cookie="key=value\r\nX-Test: 1")
    assert result.partial and "单楼" in result.coverage_note
    assert calls[0].kwargs["headers"] == UA


def test_cache():
    pipeline = TldrPipeline(TldrConfig())
    routes = [pipeline._route(url, "") for url in (THREAD, THREAD + "&page=2", THREAD + "#pid82", FLOOR)]
    assert isinstance(pipeline._extractor(routes[0]), NgaExtractor)
    assert len({pipeline._canonical_route_key(route) for route in routes}) == 4
    assert pipeline._cache_route_key(None, routes[0]).endswith(":anonymous")
    for cookie in ("key=one", "key=two"):
        pipeline.update_settings(TldrConfig(sources={"nga_cookie": cookie}))
        key = pipeline._cache_route_key(None, routes[0])
        assert key.endswith(hashlib.sha256(cookie.encode()).hexdigest()[:24]) and cookie not in key


@pytest.mark.parametrize("reply,expected", [
    ({"status": 401}, PermissionDenied), ({"status": 403}, PermissionDenied), ({"status": 429}, RateLimited),
    ({"body": '{"error":["1:未登录"]}'}, PermissionDenied), ({"body": '{"code":12,"msg":"未登录"}'}, PermissionDenied),
    ({"body": '{"error":["访客不能直接访问"]}'}, PermissionDenied), ({"body": '{"error":["权限不足"]}'}, PermissionDenied),
    ({"body": '{"error":["帖子已删除"]}'}, SourceUnavailable), ({"status": 500}, SourceUnavailable),
    ({"body": "<html>"}, SourceUnavailable), ({"body": "{}"}, SourceUnavailable),
    (response([dict(MAIN, content="[img]x[/img]"), dict(REPLY, content="[s:笑]<br>")]), InsufficientContent),
])
def test_errors(reply, expected):
    with pytest.raises(expected) as error:
        extract(reply, cookie="private=value")
    assert error.value.source_type == "nga"
    assert error.value.stage == ("extract" if expected is InsufficientContent else "fetch")
    assert "private" not in str(error.value.log_fields()) + repr(error.value)


@pytest.mark.parametrize("error", [PermissionDenied(), asyncio.CancelledError()])
def test_propagates_on_second_request(error):
    with pytest.raises(type(error)) as raised:
        extract(response([REPLY]), error, target=FLOOR)
    assert raised.value is error


def test_share_trigger_and_settings():
    plugin = create_plugin()
    plugin._set_context(SimpleNamespace(logger=Mock()))
    plugin._run = AsyncMock(return_value="摘要")
    plugin._send_summary = AsyncMock()
    for mark in "，。！】）":
        message = {"text": f"分享自 NGA 玩家社区：{THREAD}{mark}点击查看", "stream_id": "group"}
        assert extract_auto_link_target(message) == THREAD
    for enabled in (False, True):
        settings = TldrConfig(trigger={"auto_link_nga": enabled, "auto_link_web": False})
        asyncio.run(plugin._auto_link_worker(message, settings, {}, "user", "bot"))
        assert plugin._run.await_count == int(enabled)
    plugin._run.assert_awaited_once_with(THREAD, "group")
    assert TldrConfig().trigger.auto_link_nga and SourceSettings().nga_enabled
    assert "secret" not in repr(SourceSettings(nga_cookie="secret"))
    sections = plugin.get_webui_config_schema()["sections"]
    assert sections["trigger"]["fields"]["auto_link_nga"]["label"] == "自动省流 NGA 帖子"
    fields = sections["sources"]["fields"]
    assert fields["nga_enabled"]["label"] == "启用 NGA 帖子"
    assert fields["nga_cookie"]["label"] == "NGA Cookie（可选）"
    assert SourceSettings.model_fields["nga_cookie"].json_schema_extra["x-widget"] == "password"
