import asyncio
from unittest.mock import AsyncMock

import pytest

from config import SourceSettings
from tldr_core.errors import InsufficientContent, RateLimited, SourceUnavailable
from tldr_core.extractors import ExtractionRequest, WechatExtractor
from tldr_core.http_safe import SafeHttpClient
from tldr_core.router import route_target


def extract(page):
    client = SafeHttpClient(lambda url: {"body": page}, max_response_bytes=1)
    client.fetch = AsyncMock(wraps=client.fetch)
    result = asyncio.run(WechatExtractor(client).extract(None, ExtractionRequest("mp.weixin.qq.com/s/abc_D-1?scene=2")))
    return result, client.fetch.await_args


def test_wechat_route_and_markup():
    query = "sn=123&chksm=z&idx=1&mid=222&__biz=ABC%3D%3D&from=x&scene=2&poc_token=bad&mpshare=1"
    route = route_target("http://mp.weixin.qq.com/s?" + query, SourceSettings())
    assert route.target == "https://mp.weixin.qq.com/s?__biz=ABC%3D%3D&mid=222&idx=1&sn=123"
    result, call = extract('''<h1 id="activity-name">文章</h1><a id="js_name">公众号名字</a>
        <span id="publish_time">昨天</span><div id="js_content" style="visibility:hidden">
        <p>段落&nbsp;一\u200b<strong>文本</strong></p><h2>标题</h2><li>列表</li><blockquote>引用</blockquote>
        <script>坏</script><style>坏</style><noscript>坏</noscript><p style="display: none!important"><i hidden>坏</i>坏</p>
        <p style="visibility: hidden;">坏</p><p>环境异常是本文讨论的话题</p></div>''')
    assert result.source_url == call.args[0] == "https://mp.weixin.qq.com/s/abc_D-1"
    assert call.kwargs["max_response_bytes"] == 10 * 1024**2
    assert call.kwargs["max_decompressed_bytes"] == 16 * 1024**2
    assert call.kwargs["headers"]["Accept-Language"] == "zh-CN,zh;q=0.9"
    assert result.title == "文章" and "公众号名字" in result.text and "昨天" in result.text
    assert "段落 一文本\n标题\n列表\n引用" in result.text and "坏" not in result.text and not result.partial


def test_wechat_description_and_js():
    result, _ = extract('''<script>var nickname = "作者"; var msg_title = '文章标题';
        var ct = "1700000000"; var msg_desc = '图片内容说明';</script><div id="js_content"><img></div>''')
    assert result.title == "文章标题" and result.partial and result.coverage_note
    assert all(part in result.text for part in ("作者", "2023-11-15", "图片内容说明"))
    result, _ = extract('<meta property="og:title" content="题目"><meta property="og:description" content="描述描述"><a id="profileBt">帐号</a>')
    assert result.partial and result.title == "题目" and "帐号" in result.text


@pytest.mark.parametrize("script,expected", [
    ('var ct = "1542814826"', "2018-11-21 23:40:26"),
    ('create_time = "1542814826" * 1', "2018-11-21 23:40:26"),
    ("create_time: '1542814826' * 1", "2018-11-21 23:40:26"),
    ("create_time: '2018-11-21 23:40'", "2018-11-21 23:40"),
    ('"create_timestamp": 154281482', "1974-11-21 23:58:02"),
    ("ct = 10000000000", "2286-11-21 01:46:40"),
    ("ct = 0; create_time: '2018-13-45 22:00'; create_timestamp: 123456789012", ""),
])
def test_publish_time_and_double_escaped_spaces(script, expected):
    result, _ = extract(f'''<span id="publish_time">0</span><script>
        create_time: allData.ori_create_time * 1 || 0; var ct = "0"; {script};
        </script><div id="js_content"><p>第一段&amp;nbsp;内容&nbsp;正文</p></div>''')
    prefix = f"发布时间：{expected}\n" if expected else ""
    assert result.text == prefix + "第一段 内容 正文"


def test_visible_time_and_four_character_body_take_priority():
    result, _ = extract('''<span id="publish_time">昨天</span><script>var ct = "1542814826";</script>
        <meta property="og:description" content="备选说明"><div id="js_content">一，二。三 四</div>''')
    assert not result.partial and result.text == "发布时间：昨天\n一，二。三 四"


@pytest.mark.parametrize("body,extra,expected", [
    ("图", '<meta property="og:description" content="图片描述">', "图片描述"),
    ("图文", '<meta property="og:description" content="短"><script>var msg_desc="描述文本";</script>', "描述文本"),
    ('一二三<img alt="图片说明">', '<script>var msg_desc="太短";</script>', "图片说明"),
])
def test_short_body_tries_all_fallbacks(body, extra, expected):
    result, _ = extract(f'{extra}<div id="js_content">{body}</div>')
    assert result.partial and result.coverage_note and result.text == expected


@pytest.mark.parametrize("page,error", [("环境异常", RateLimited), ("wappoc_appmsgcaptcha", RateLimited),
    ("访问过于频繁", RateLimited), ("该内容已被发布者删除", SourceUnavailable), ("此内容因违规无法查看", SourceUnavailable),
    ('<div id="js_content">&nbsp;\u200b</div>', InsufficientContent)])
def test_wechat_errors(page, error):
    with pytest.raises(error) as caught:
        extract(page)
    assert caught.value.source_type == "wechat"
    assert caught.value.stage == ("extract" if error is InsufficientContent else "fetch")
