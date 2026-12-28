import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from config import SourceSettings
from tldr_core.errors import InsufficientContent, RateLimited, SourceUnavailable
from tldr_core.extractors import ExtractionRequest, TiebaExtractor
from tldr_core.http_safe import SafeHttpClient
from tldr_core.pipeline import TldrPipeline
from tldr_core.router import route_target


@pytest.mark.parametrize("host", ["tieba.baidu.com", "c.tieba.baidu.com", "tiebac.baidu.com", "wapp.baidu.com", "m.tieba.com"])
def test_tieba_aliases(host):
    routes = [route_target(f"http://{host}/p/123?pid=111&{suffix}", SourceSettings())
              for suffix in ("pn=1", "pn=2", "see_lz=1&pn=2")]
    assert [route.target for route in routes] == ["https://tieba.baidu.com/p/123" + suffix
                                                   for suffix in ("", "?pn=2", "?pn=2&see_lz=1")]
    assert len({TldrPipeline._canonical_route_key(route) for route in routes}) == 3


def extract(response, target="tieba.baidu.com/p/123"):
    fetcher = AsyncMock(return_value=response)
    result = asyncio.run(TiebaExtractor(SafeHttpClient(fetcher)).extract(None, ExtractionRequest(target)))
    return result, fetcher.await_args


def test_thread_and_top_replies():
    blocks = [{"type": kind, "text": text} for kind, text in [
        (0, "正文"), (1, "链接"), ("2", "坏"), (3, "坏"), (4, "@作者"), (9, "电话"), (10, "坏"), (18, "#话题#")]]
    posts = [{"floor": "1", "author": {"name_show": "楼主"}, "time": 1700000000, "title": "楼主题目", "content": blocks}]
    posts.extend({"floor": floor, "author": {"name": "网友"}, "agree": {"agree_num": 99 if floor == 12 else 0},
                  "content": [{"type": 0, "text": f"回复{floor}。" + "字" * 500}]} for floor in range(2, 13))
    data = {"forum": {"name": "测试吧"}, "thread": {"reply_num": 22}, "post_list": posts}
    result, call = extract({"body": json.dumps({"no": "0", "data": data})})
    assert call.args[0] == "https://tieba.baidu.com/mg/p/getPbData?kz=123&pn=1&rn=10"
    assert "iPhone" in call.kwargs["headers"]["User-Agent"] and "Cookie" not in call.kwargs["headers"]
    assert result.title == "楼主题目" and result.partial and result.coverage_note
    assert all(part in result.text for part in ("正文链接[图片]@作者电话[语音]#话题#", "2023-11-15", "测试吧", "22",
                                                 "楼主", "网友", "回复2。", "回复12。", "99赞"))
    assert "坏" not in result.text and "字" * 401 not in result.text and result.text.count("精选回复") == 8


@pytest.mark.parametrize("length", [400, 401])
def test_selected_reply_truncation_marks_coverage(length):
    posts = [{"floor": 1, "content": [{"text": "主楼正文"}]},
             {"floor": 2, "content": [{"text": "字" * length}]}]
    data = {"thread": {"reply_num": 1}, "post_list": posts}
    result, _ = extract({"json": {"data": data}})
    assert result.partial == (length > 400)
    assert ("长回复已截断" in result.coverage_note) == (length > 400)
    assert result.text.count("字") == 400


def test_unselected_long_reply_does_not_mark_truncation():
    posts = [{"floor": floor, "content": [{"text": "楼层内容"}]} for floor in range(1, 10)]
    posts.append({"floor": 10, "content": [{"text": "字" * 401}]})
    result, _ = extract({"json": {"data": {"post_list": posts}}})
    assert result.partial and "截断" not in result.coverage_note


def test_page_without_main_is_not_relabelled():
    data = {"thread": {"title": "帖子标题"}, "page": {"total_num": 32},
            "post_list": [{"floor": 11, "content": [{"type": 0, "text": "实际回复"}]}]}
    result, call = extract({"json": {"data": data}}, "tieba.baidu.com/p/123?pn=2&see_lz=1")
    assert call.args[0].endswith("kz=123&pn=2&rn=10&see_lz=1")
    assert "主楼正文" not in result.text and "11楼" in result.text and "32" in result.text
    assert result.title == "帖子标题" and result.partial and "只看楼主" in result.coverage_note


@pytest.mark.parametrize("response,error", [
    ({"body": "<html>百度安全验证</html>"}, RateLimited), ({"body": "bad"}, SourceUnavailable),
    ({"json": {"no": 1}}, SourceUnavailable), ({"json": {"data": {"post_list": []}}}, SourceUnavailable),
    ({"json": {"data": {"post_list": [{"content": [{"type": 3}]}]}}}, InsufficientContent),
])
def test_tieba_errors(response, error):
    with pytest.raises(error):
        extract(response)
