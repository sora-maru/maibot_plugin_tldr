import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF
from maibot_sdk.context import PluginContext
from pydantic import ValidationError

from config import TldrConfig
from plugin import COMMAND_PATTERN, HELP_TEXT, create_plugin, format_summary
from tldr_core.auto_link import extract_auto_link_target, quoted_target, strip_host_reply_prefix
from tldr_core.cache import MemoryCache
from tldr_core.errors import PermissionDenied, RateLimited, SourceUnavailable
from tldr_core.extractors import ExtractionRequest, WebExtractor
from tldr_core.models import ExtractedContent, SourceType, SummaryResult
from tldr_core.pipeline import TldrPipeline
from tools import check_live_sources as live


URL = "https://example.com/post"
SUMMARY = SummaryResult(source_type="web", title="标题", overview="短摘要", source_url=URL)
MODEL = {"success": True, "response": '{"overview":"总结","key_points":["要点"]}'}


def setup(**config):
    plugin = create_plugin()
    ctx = SimpleNamespace(
        logger=Mock(), message=SimpleNamespace(get_recent=AsyncMock(return_value=[])),
        send=SimpleNamespace(text=AsyncMock(return_value=True), hybrid=AsyncMock(return_value=True)),
        llm=SimpleNamespace(generate=AsyncMock(return_value=MODEL)),
    )
    plugin._set_context(ctx)
    config.setdefault("card", {"enabled": False})
    plugin.set_plugin_config(TldrConfig(**config).model_dump())
    return plugin, ctx


def command(plugin, target="", **kwargs):
    return asyncio.run(plugin.handle_tldr(
        stream_id="room", matched_groups={"target": target}, text=f"/省流 {target}", **kwargs,
    ))


async def automatic(plugin, url=URL, *, group="42", stream="room", message_id=""):
    info = {"group_info": {"group_id": group}}
    message = {"text": url, "stream_id": stream, "message_id": message_id, "message_info": info}
    await plugin._auto_link_worker(message, plugin.config, info, "user", "bot")


@pytest.mark.parametrize("group,stream,allowed", [
    (" 42 ", "room", True), ("90", " allowed ", True), ("90", "other", False), ("", "private", True),
])
def test_allowlist_manual_and_private(group, stream, allowed):
    plugin, ctx = setup(trigger={"auto_link_allowed_groups": [" 42", "allowed "]})
    plugin._run = AsyncMock(return_value=SUMMARY)
    asyncio.run(automatic(plugin, group=group, stream=stream))
    if allowed:
        plugin._run.assert_awaited_once_with(URL, stream.strip(), group_id=group.strip(), mode="auto")
    else:
        plugin._run.assert_not_awaited()
        ctx.send.text.assert_not_awaited()
    assert command(plugin, URL, group_id=group)[0]
    plugin._run.assert_awaited_with(URL, "room", group_id=group)


def assert_reply_hook(message, expected=None):
    plugin, ctx = setup(trigger={"auto_link_enabled": True})
    plugin._run = AsyncMock(return_value=SUMMARY)

    async def exercise():
        await plugin.tldr_auto_link(dict(message, stream_id="room", group_id="42"))
        await asyncio.gather(*plugin._auto_tasks)

    assert extract_auto_link_target(message) == expected
    asyncio.run(exercise())
    if expected:
        plugin._run.assert_awaited_once_with(expected, "room", group_id="42", mode="auto")
    else:
        plugin._run.assert_not_awaited()
        ctx.send.text.assert_not_awaited()


@pytest.mark.parametrize("old", [URL, "BV1GJ411x7h7", '{"meta":{"jumpUrl":"https://old.example/a"}}'])
def test_structured_reply_only_scans_current_author(old):
    reply = {"type": "Reply", "data": {"target_message_id": "old", "target_message_content": old}}
    message = {"raw_message": [reply, {"type": "text", "data": "哈哈"}],
               "processed_plain_text": f"[回复了小明的消息: {old}] 哈哈", "text": URL, "message": URL}
    assert_reply_hook(message)
    assert quoted_target(message, URL) is None
    message["raw_message"] = (reply, {"type": "text", "data": {"text": "看看 https://new.example/b"}})
    assert_reply_hook(message, "https://new.example/b")
    assert quoted_target(message, URL) == "https://new.example/b"


@pytest.mark.parametrize("key", ["reply", "reply_message", "target_message_content"])
def test_nested_reply_card_fields(key):
    assert extract_auto_link_target({"raw_message": {key: {"jumpUrl": URL}}}) is None


@pytest.mark.parametrize("text", ["BV1GJ411x7h7", "av123", '{"jumpUrl":"https://example.com/post"}'])
def test_structured_reply_own_id_or_card(text):
    raw = [{"type": "reply", "data": {"url": "https://old.example/a"}}, {"type": "text", "text": text}]
    assert extract_auto_link_target({"raw_message": raw}) == (URL if text.startswith("{") else text)


@pytest.mark.parametrize("text", [
    "[回复了小明的消息: 快看 https://www.bilibili.com/video/BV1GJ411x7h7] 哈哈",
    "[回复了小明的消息: [小黑盒] 标题 链接: https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=4e4973171293] 笑死",
    "[回复了一条作者未核验的消息: https://example.com/old] 同意",
    "[CQ:reply,id=123] 哈哈",
    "[回复了A的消息: [回复了B的消息: https://old.example/a] 嗯] 确实",
    "  @某人 [回复了一条消息，但原消息已无法访问] [回复了A的消息: BV1GJ411x7h7] 哈哈",
    "[回复了小明的消息: [未闭合 https://old.example/a] 哈哈",
    '[回复了小明的消息: [CQ:json,data={"jumpUrl":"https://old.example/a"}]] 哈哈',
])
def test_plain_reply_ignores_old_target(text):
    assert_reply_hook({"processed_plain_text": text})
    assert extract_auto_link_target({"raw_message": text, "message": text, "text": text}) is None


@pytest.mark.parametrize("prefix", ["", "[图片] "])
def test_plain_reply_preserves_new_target(prefix):
    body = "看这个新的 https://new.example/b [表情]"
    text = f"[回复了小明的消息: {prefix}https://old.example/a] {body}"
    assert strip_host_reply_prefix(text) == body
    assert_reply_hook({"processed_plain_text": text}, "https://new.example/b")


@pytest.mark.parametrize("segment", [
    {"type": "json", "data": {"text": f"分享 {URL}"}},
    {"type": "json", "data": json.dumps({"prompt": f"分享 {URL}"})},
    {"type": "card", "data": {"meta": {"desc": f"分享 {URL}"}}},
    {"type": "xml", "data": f'<msg href="{URL}" title="分享"/>'},
])
def test_nested_reply_card_auto_and_manual(segment):
    message = {"message_id": "1", "processed_plain_text": "[回复了甲的消息: https://old.example/a] [卡片]",
               "raw_message": [{"type": "reply", "data": {"url": "https://old.example/a"}}, segment]}
    assert_reply_hook(message, URL)
    plugin, ctx = setup()
    plugin._run = AsyncMock(return_value=SUMMARY)
    ctx.message.get_recent.return_value = [message]
    assert command(plugin, reply_to=1)[0]
    plugin._run.assert_awaited_once_with(URL, "room", group_id="")


@pytest.mark.parametrize("identifier", ["BV1GJ411x7h7", "av123"])
def test_reply_card_identifier(identifier):
    raw = [{"type": "reply"}, {"type": "json", "data": {"prompt": f"观看 {identifier}"}}]
    assert extract_auto_link_target({"raw_message": raw}) == identifier


def test_nested_reply_card_manual_long_text():
    plugin, ctx = setup()
    body = "长正文" * 30
    raw = [{"type": "reply", "data": {"text": URL}},
           {"type": "json", "data": json.dumps({"prompt": body, "preview": URL})}]
    ctx.message.get_recent.return_value = [{"message_id": "1", "raw_message": raw}]
    pipeline = plugin._get_pipeline()
    pipeline.summarize_text = AsyncMock(return_value=SUMMARY)
    assert command(plugin, reply_to=1)[0]
    pipeline.summarize_text.assert_awaited_once_with(ctx, title="引用消息省流", text=body, source_key="quote:room:1")


@pytest.mark.parametrize("text,body", [
    ("[回复了甲的消息: [没配平] https://new.example/b", "https://new.example/b"),
    ("[回复了甲的消息: 字] 后文 https://old.example/a] 哈哈", "哈哈"),
    ("[回复了甲的消息: 字] 后文 https://old.example/a] 哈哈 [表情]", "哈哈 [表情]"),
])
def test_unbalanced_reply(text, body):
    assert strip_host_reply_prefix(text) == body
    assert_reply_hook({"processed_plain_text": text}, body if body.startswith("https") else None)


@pytest.mark.parametrize("key", ["icon", "preview", "reply", "reply_message", "target_message_content"])
def test_json_skip_keys_no_plain_fallback(key):
    card = {key: {"jumpUrl": URL, "text": "BV1GJ411x7h7"}}
    for field in ("processed_plain_text", "text", "message"):
        for payload in (card, [card]):
            assert extract_auto_link_target({field: "[回复了甲的消息: 旧] " + json.dumps(payload)}) is None


def test_private_links_ignore_all_group_filters():
    plugin, ctx = setup(trigger={
        "auto_link_allowed_groups": ["42"], "auto_link_web_blacklist": ["example.com"],
        "auto_link_group_cooldown_seconds": 15,
    })
    plugin._run = AsyncMock(return_value=SUMMARY)
    for index, url in enumerate((URL, "https://sub.example.com/next", "https://other.test/page")):
        asyncio.run(automatic(plugin, url, group="", stream="private", message_id=str(index)))
    assert plugin._run.await_count == ctx.send.text.await_count == 3
    assert plugin._auto_group_cooldown.get("private") is None


def test_domain_boundaries_and_order():
    plugin, ctx = setup(trigger={"auto_link_web_blacklist": [
        " .ExAmPle.com. ", "HTTPS://Block.test./path?q=1", "abc.test/path", "github.com", "com", "[bad", "...",
    ]})
    plugin._run = AsyncMock(return_value=SUMMARY)
    for host in ("example.com", "a.B.EXAMPLE.com.", "block.test:443", "sub.abc.test"):
        asyncio.run(automatic(plugin, f"https://{host}/post", message_id="same"))
    ctx.send.text.assert_not_awaited()
    assert not plugin._auto_group_cooldown.get("room")
    for stream, host in enumerate(("notexample.com", "example.com.other", "github.com/python/cpython")):
        asyncio.run(automatic(plugin, f"https://{host}", stream="room" if not stream else str(stream), message_id="same"))
    assert plugin._run.await_count == 3
    assert command(plugin, URL)[0]


def test_atomic_interval_dedupe_and_cleanup():
    async def exercise():
        plugin, _ = setup()
        now = [0]
        plugin._auto_group_cooldown = MemoryCache(clock=lambda: now[0])

        async def delayed(*args, **kwargs):
            await asyncio.sleep(0)
            return SUMMARY

        plugin._run = AsyncMock(side_effect=delayed)
        await asyncio.gather(*(automatic(plugin, URL + str(index), message_id=str(index)) for index in range(20)))
        assert plugin._run.await_count == 1
        await automatic(plugin, stream="other")
        now[0] = 14
        await automatic(plugin)
        assert plugin._run.await_count == 2
        now[0] = 15
        await automatic(plugin, message_id="0")
        assert not plugin._auto_group_cooldown.get("room")
        await automatic(plugin, URL + "new")
        assert plugin._run.await_count == 3
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, {}, "2")
        assert not plugin._auto_group_cooldown.get("room")
        await automatic(plugin)
        assert plugin._run.await_count == 4
        await plugin.on_unload()
        assert not plugin._auto_group_cooldown.get("room")

    asyncio.run(exercise())


def test_zero_interval_preserves_message_dedupe():
    plugin, _ = setup(trigger={"auto_link_group_cooldown_seconds": 0})
    plugin._run = AsyncMock(return_value=SUMMARY)
    for message_id in ("1", "1", "2", "", ""):
        asyncio.run(automatic(plugin, message_id=message_id))
    assert plugin._run.await_count == 4


@pytest.mark.parametrize("version,prefix,suffix", [
    ("1.4.10", f"[回复了张三的消息: {URL}]", "/省流"),
    ("1.5.0", f"[回复了小明 [管理员]的消息: [图片]\n正文\n{URL}]", "\n/省流"),
    ("1.4.10", f"[回复了一条作者未核验的消息: {URL}]", "@机器人 省流"),
    ("1.5.0", "[回复了一条消息，但原消息已无法访问]", "@机器人 /省流"),
    ("1.5.0", f"[回复了小明的消息: [回复了张三的消息: {URL}] /省流]", "/省流"),
])
def test_host_reply_command_chain(version, prefix, suffix):
    async def exercise():
        plugin, ctx = setup()
        plugin._run = AsyncMock(return_value=SUMMARY)
        ctx.message.get_recent.return_value = [{"message_id": "old", "processed_plain_text": URL}]
        processed = " ".join([prefix, suffix])
        message = {
            "processed_plain_text": processed, "stream_id": "room", "group_info": {"group_id": "42"},
            "raw_message": [{"type": "reply", "data": {"target_message_id": "old"}}],
        }
        if version == "1.5.0":
            message["reply_to"] = "old"
        command_text = processed.strip()
        pattern = next(entry["metadata"]["command_pattern"] for entry in plugin.get_components() if entry["name"] == "shengliu")
        match = re.compile(pattern).search(command_text)
        assert match and match.groupdict() == {"target": None}
        assert re.fullmatch(pattern, command_text)
        await plugin.tldr_auto_link(message)
        assert not plugin._auto_tasks
        result = await plugin.handle_tldr(stream_id="room", matched_groups=match.groupdict(), text=processed, message=message)
        assert result == (True, format_summary(SUMMARY), 2)
        ctx.message.get_recent.assert_awaited_once_with("room", 50)
        plugin._run.assert_awaited_once_with(URL, "room", group_id="42")
        ctx.send.text.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("text", [
    "这个省流靠谱吗？", "有人说 /省流", "[回复了张三的消息: 原文] 请帮我省流一下",
    "[回复了张三的消息: /省流] 只是讨论省流", "[回复了张三的消息: 原文] @机器人 你能省流吗",
    "[普通聊天] /省流", "前一句\n[回复了张三的消息: 原文] /省流", "[回复了张三的消息: 原文] /省流一下",
    "[回复了张三的消息: 原文] 今天聊聊\n/省流", "[回复了张三的消息: 原文] /省流\n继续聊天",
    "[回复了张三的消息: [图片] /省流 cv123]",
])
def test_host_reply_not_a_command(text):
    assert not re.search(COMMAND_PATTERN, text)


def test_host_reply_long_input_and_group_bare_command():
    prefix = "[回复了张三的消息: " + "[文本] 的消息: \n" * 10000 + "] "
    assert not re.search(COMMAND_PATTERN, prefix + "这个省流不错")
    assert re.search(COMMAND_PATTERN, prefix + "/省流 cv123")["target"] == "cv123"
    plugin, ctx = setup()
    result = asyncio.run(plugin.handle_tldr(stream_id="room", group_id="42", text=prefix + "省流", reply_to="old"))
    assert result == (False, "", 0)
    ctx.message.get_recent.assert_not_awaited()


@pytest.mark.parametrize("section,changes", [
    ("plugin", {"enabled": False}), ("trigger", {"auto_link_enabled": False}),
    ("trigger", {"auto_link_web": False}), ("sources", {"web_enabled": False}),
    ("trigger", {"auto_link_allowed_groups": ["another"]}), ("trigger", {"auto_link_web_blacklist": ["example.com"]}),
])
def test_worker_rechecks_live_config_before_sending(section, changes):
    async def exercise():
        plugin, ctx = setup()
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed(*args, **kwargs):
            started.set()
            await release.wait()
            return SUMMARY

        plugin._run = delayed
        worker = asyncio.create_task(automatic(plugin))
        await asyncio.wait_for(started.wait(), 2)
        updated = plugin.config.model_dump()
        updated[section].update(changes)
        plugin.set_plugin_config(updated)
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, updated, "2")
        release.set()
        await worker
        ctx.send.text.assert_not_awaited()
        ctx.send.hybrid.assert_not_awaited()
        ctx.logger.info.assert_called_once()

    asyncio.run(exercise())


def test_reload_cancels_auto_worker_but_not_shared_manual_summary():
    async def exercise():
        plugin, ctx = setup(summary={"max_chunks": 2})
        pipeline = plugin._get_pipeline()
        started, release = asyncio.Event(), asyncio.Event()

        async def compute(*args):
            started.set()
            await release.wait()
            return SUMMARY

        pipeline._compute = AsyncMock(side_effect=compute)
        await plugin.tldr_auto_link({"processed_plain_text": URL, "stream_id": "room", "group_id": "42"})
        await asyncio.wait_for(started.wait(), 2)
        worker, = plugin._auto_tasks
        manual = asyncio.create_task(plugin._run(URL, "room"))
        await asyncio.sleep(0)
        updated = plugin.config.model_dump()
        updated["trigger"]["auto_link_enabled"] = False
        plugin.set_plugin_config(updated)
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, updated, "2")
        release.set()
        assert await manual == SUMMARY
        await asyncio.gather(worker, return_exceptions=True)
        assert worker.cancelled()
        pipeline._compute.assert_awaited_once()
        ctx.send.text.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize("metadata", [
    {"reply_to": 123}, {"message": {"reply_to": " 123 "}}, {"message": {"message_info": {"reply_to": 123}}},
    {"message": {"raw_message": [{"type": "reply", "target_message_id": "123"}]}},
    {"raw_message": [{"type": "reply", "data": 123}]}, {"raw_message": [{"type": "reply", "data": {"id": 123}}]},
    {"message": {"raw_message": [{"type": "reply", "data": {"target_message_id": "123"}}]}},
    {"message": {"raw_message": "[CQ:reply,id=123] /省流"}},
])
def test_quote_host_forms_and_selection(metadata):
    plugin, ctx = setup()
    plugin._run = AsyncMock(return_value=SUMMARY)
    ctx.message.get_recent.return_value = [None, {"message_id": "12", "text": "av12"}, {
        "message_info": {"message_id": 123}, "processed_plain_text": f"请看 {URL}",
    }]
    assert command(plugin, group_id="42", **metadata)[0]
    ctx.message.get_recent.assert_awaited_once_with("room", 50)
    plugin._run.assert_awaited_once_with(URL, "room", group_id="42")


@pytest.mark.parametrize("quoted,target", [
    ({"text": "cv1234"}, "cv1234"), ({"processed_plain_text": "BV1AbCd"}, "BV1AbCd"),
    ({"raw_message": [{"type": "text", "data": "av124"}]}, "av124"),
    ({"text": "github.com/python/cpython"}, "github.com/python/cpython"),
    ({"raw_message": [{"type": "json", "data": {"qqdocurl": URL}}], "text": "文" * 100}, URL),
])
def test_quote_targets(quoted, target):
    plugin, ctx = setup()
    plugin._run = AsyncMock(return_value=SUMMARY)
    ctx.message.get_recent.return_value = [{"message_id": "1", **quoted}]
    assert command(plugin, reply_to=1)[0]
    plugin._run.assert_awaited_once_with(target, "room", group_id="")
    ctx.llm.generate.assert_not_awaited()


def test_sdk_private_quote_redacted_and_never_cached():
    prompts = []
    phone = "1" + "3" * 10
    email = "reader" + "@example.test"

    async def rpc(method, plugin_id, payload, **kwargs):
        capability = payload["capability"]
        if capability == "message.get_recent":
            assert payload["args"]["limit"] == 50
            return {"success": True, "messages": [{"message_id": "7", "processed_plain_text": "文" * 60 + f" {phone} {email}"}]}
        if capability == "llm.generate":
            assert pipeline._semaphore.locked()
            prompts.append(str(payload))
            return MODEL
        assert capability == "send.text"
        return {"success": True, "sent": True}

    plugin, _ = setup()
    plugin._set_context(PluginContext("github.sora-maru.tldr", rpc_call=rpc))
    pipeline = plugin._get_pipeline()
    with patch.object(pipeline.cache, "put") as put, patch.object(pipeline.cache, "get") as get:
        for stream in ("room", "another"):
            result = asyncio.run(plugin.handle_tldr(stream_id=stream, message={"reply_to": "7"}))
            assert result[0] and "引用消息省流" in result[1]
        put.assert_not_called()
        get.assert_not_called()
    assert not pipeline.inflight and len(prompts) == 2
    assert all("脱敏" in prompt and phone not in prompt and email not in prompt for prompt in prompts)


def test_quote_invalid_card_falls_back_to_text_not_chat_history():
    plugin, ctx = setup(sources={"chat_enabled": True, "chat_allowed_streams": ["room"]})
    ctx.message.get_recent.return_value = [{
        "message_id": "7", "raw_message": [{"type": "json", "data": {"url": "chat"}}],
        "processed_plain_text": "正文" * 50,
    }]
    assert "引用消息省流" in command(plugin, reply_to="7")[1]
    ctx.message.get_recent.assert_awaited_once_with("room", 50)


def test_quote_threshold_after_redaction_and_history_failures():
    plugin, ctx = setup()
    assert command(plugin) == (True, HELP_TEXT, 2)
    ctx.message.get_recent.assert_not_awaited()
    for messages in ([], [{"message_id": "x", "text": URL}], [{"message_id": 1, "text": "字" * 59}],
                     [{"message_id": 1, "text": "字" * 30 + " password=" + "a" * 100}]):
        ctx.message.get_recent.return_value = messages
        assert command(plugin, reply_to="1") == (True, "未在近期消息中找到被引用内容，或引用消息不包含可省流的链接或长文本。", 2)
    ctx.llm.generate.assert_not_awaited()
    ctx.message.get_recent.return_value = [{"message_id": 1, "text": "字" * 60}]
    pipeline = plugin._get_pipeline()
    pipeline.summarize_text = AsyncMock(return_value=SUMMARY)
    assert command(plugin, reply_to=1)[0]
    pipeline.summarize_text.assert_awaited_once_with(ctx, title="引用消息省流", text="字" * 60, source_key="quote:room:1")
    for api in (None, SimpleNamespace(), SimpleNamespace(get_recent=AsyncMock(side_effect=RuntimeError())),
                SimpleNamespace(get_recent=AsyncMock(return_value={}))):
        ctx.message = api
        assert "无法读取历史消息" in command(plugin, reply_to="1")[1]


@pytest.mark.parametrize("threshold,render", [(0, True), (6, True), (7, False)])
def test_card_body_threshold(threshold, render):
    plugin, ctx = setup(card={"min_card_chars": threshold, "show_source_text": True})
    with patch("tldr_core.renderer.CardRenderer.render_png", new_callable=AsyncMock, return_value="img") as renderer:
        assert asyncio.run(plugin._send_summary(SUMMARY, "room")) == (True, format_summary(SUMMARY))
        assert renderer.await_count == ctx.send.hybrid.await_count == int(render)
        assert ctx.send.text.await_count == int(not render)


@pytest.mark.parametrize("manual,auto,expected", [(4, 2, 2), (2, 2, 1), (2, 8, 1)])
def test_budget_cache_and_inflight(manual, auto, expected):
    async def exercise():
        plugin, ctx = setup(trigger={"cooldown_seconds": 0}, summary={"chunk_chars": 500, "max_chunks": manual, "auto_max_chunks": auto})
        pipeline = plugin._get_pipeline()
        content = ExtractedContent(source_type=SourceType.WEB, title="长文", source_key="web", text="字" * 1600)
        extract = AsyncMock(return_value=content)
        pipeline._extractor = Mock(return_value=SimpleNamespace(extract=extract))
        light, full = await asyncio.gather(plugin._run(URL, "room", mode="auto"), plugin._run(URL, "room"))
        assert await plugin._run(URL, "other", mode="auto") == light
        assert await plugin._run(URL, "other") == full
        assert extract.await_count == expected
        assert ctx.llm.generate.await_count == (8 if expected == 2 else 3)
        assert "截断" in light.coverage_note and "失败" not in light.coverage_note
        assert full.partial == (manual < 4)
        assert plugin.config.summary.max_chunks == manual

    asyncio.run(exercise())


@pytest.mark.parametrize("stage", ["cooldown", "fetch", "metadata", None])
def test_command_tool_and_automatic_limits(stage):
    plugin, ctx = setup(trigger={"tool_enabled": True})
    error = RateLimited(stage=stage, status_code=429)
    plugin._run = AsyncMock(side_effect=error)
    reply = command(plugin, URL)
    tool = asyncio.run(plugin.summarize_content(URL, stream_id="room"))
    if stage == "cooldown":
        assert reply == (False, "", 0)
        assert tool == {"success": False, "status": "cooldown", "message": "相同目标请求过于频繁，请稍后再试。"}
        ctx.send.text.assert_not_awaited()
    else:
        assert reply == (True, error.user_message, 2) and "风控" in reply[1]
        ctx.send.text.assert_awaited_once_with(reply[1], "room")
        assert tool == {"success": False, "code": "RATE_LIMITED", "message": reply[1]}
    ctx.send.text.reset_mock()
    asyncio.run(automatic(plugin))
    ctx.send.text.assert_not_awaited()
    ctx.logger.info.assert_called_once()


def test_manual_after_auto_shares_cache_not_cooldown():
    async def exercise():
        plugin, ctx = setup(summary={"max_chunks": 2, "auto_max_chunks": 2})
        pipeline = plugin._get_pipeline()
        content = ExtractedContent(source_type="web", title="正文", source_key="web", text="资料")
        extract = AsyncMock(return_value=content)
        pipeline._extractor = Mock(return_value=SimpleNamespace(extract=extract))
        await automatic(plugin)
        request = {"stream_id": "room", "group_id": "42", "text": f"/省流 {URL}", "matched_groups": {"target": URL}}
        assert (await plugin.handle_tldr(**request))[0]
        assert await plugin.handle_tldr(**request) == (False, "", 0)
        with pytest.raises(RateLimited) as error:
            await plugin._run(URL, "room", mode="auto")
        assert error.value.stage == "cooldown"
        assert ctx.send.text.await_count == 2
        extract.assert_awaited_once()
        ctx.llm.generate.assert_awaited_once()

    asyncio.run(exercise())


@pytest.mark.parametrize("card_enabled,sent", [(True, True), (False, True), (True, False)])
def test_short_body_with_long_url_never_forwards(card_enabled, sent):
    plugin, ctx = setup(card={"enabled": card_enabled, "min_card_chars": 20, "forward_threshold_chars": 50})
    summary = SUMMARY.model_copy(update={"source_url": URL + "a" * 500})
    ctx.send.forward = AsyncMock(return_value=True)
    ctx.send.text.return_value = sent
    with patch("tldr_core.renderer.CardRenderer.render_png", new_callable=AsyncMock) as renderer:
        result = asyncio.run(plugin._send_summary(summary, "room"))
        assert result == (sent, format_summary(summary) if sent else "")
        renderer.assert_not_awaited()
    ctx.send.text.assert_awaited_once_with(format_summary(summary), "room")
    ctx.send.forward.assert_not_awaited()


def test_web_429_and_fetch_only_permissions():
    http = SimpleNamespace(fetch=AsyncMock(return_value={"status": 429}))
    with pytest.raises(RateLimited):
        asyncio.run(WebExtractor(http).extract(None, ExtractionRequest(URL)))
    for source in ("nga", "xiaohongshu", "weibo", "bilibili", "xiaoheihe"):
        assert "Cookie" in PermissionDenied(source_type=source, stage="fetch").user_message
        for stage in ("route", "url", "dns", "permission"):
            assert PermissionDenied(source_type=source, stage=stage).user_message == "没有权限读取该来源。"
    assert PermissionDenied(source_type="web", stage="fetch").user_message == "没有权限读取该来源。"


def test_status_private_admin_only_and_redaction():
    password = "private-" + "passphrase"
    sources = {name: "private-marker-" + name for name in (
        "bilibili_sessdata", "xiaoheihe_token", "xiaohongshu_cookie", "nga_cookie", "weibo_cookie",
    )}
    plugin, ctx = setup(
        trigger={"admin_users": ["99"], "auto_link_allowed_groups": ["781239"], "auto_link_web_blacklist": ["blocked.example"]},
        sources=sources, network={"proxy_url": f"https://private-name:{password}@proxy.example:9443/private-path?private-query"},
    )
    with patch("plugin.resolve_bilibili_credential") as resolve:
        assert command(plugin, "状态", user_id="98")[1] == "仅插件管理员可执行此命令。"
        assert command(plugin, "状态", user_id="99", message={"message_info": {"group_info": {"group_id": 1}}})[1] == "状态自检命令仅支持私聊。"
        resolve.assert_not_called()
    success, report, level = command(plugin, "状态", user_info={"user_id": "99"})
    assert success and level == 2
    assert not any(marker in report for marker in ("private-", "781239", "blocked.example", "@"))
    for label in ("v0.1.10", "手动 SESSDATA", "https://proxy.example:9443", "微信公众号", "百度贴吧", "微博", "NGA",
                  "小黑盒", "小红书", "GitHub", "通用网页", "群聊爬楼", "总开关", "命令", "工具", "超时", "重试",
                  "同群间隔：15", "允许群数：1", "忽略网页域名数：1", "自动内容块上限：2", "卡片最小字数：0", "阈值：200"):
        assert label in report
    assert report.count("已配置") == 5
    ctx.send.text.assert_awaited_with(report, "room")


def test_status_does_not_grant_anonymous_access():
    plugin, _ = setup(trigger={"admin_users": [""]})
    assert command(plugin, "状态", is_local_operator="false")[1] == "仅插件管理员可执行此命令。"


@pytest.mark.parametrize("source,label", [("own_qr", "扫码"), ("shared_bilibili", "共用"), ("anonymous", "未登录")])
def test_status_fallback_and_login_labels(source, label):
    plugin, _ = setup()
    with patch("plugin.Path.read_text", side_effect=OSError), patch("plugin.resolve_bilibili_credential", return_value=({"sessdata": "sensitive"}, source)):
        report = command(plugin, "状态", is_local_operator=True)[1]
    assert label in report and "未配置（直连）" in report and "0.1.10" in report and "sensitive" not in report


@pytest.mark.parametrize("section,key,default,label,bounds", [
    ("trigger", "auto_link_allowed_groups", [], "自动省流生效群号（留空全部）", None),
    ("trigger", "auto_link_group_cooldown_seconds", 15, "同群自动省流间隔（秒）", (0, 3600)),
    ("trigger", "auto_link_web_blacklist", [], "自动省流忽略网页域名", None),
    ("summary", "auto_max_chunks", 2, "自动省流内容块上限", (1, 24)),
    ("card", "min_card_chars", 0, "卡片最小字数阈值（字）", (0, 1000)),
])
def test_schema_and_legacy_defaults(section, key, default, label, bounds):
    plugin = create_plugin()
    assert plugin.get_default_config()[section][key] == default
    field = plugin.get_webui_config_schema()["sections"][section]["fields"][key]
    assert field["label"] == label and field["description"]
    if not bounds or section == "card":
        assert field["hint"]
    if bounds:
        for value in bounds:
            assert TldrConfig.model_validate({section: {key: value}}).model_dump()[section][key] == value
        for value in (bounds[0] - 1, bounds[1] + 1):
            with pytest.raises(ValidationError):
                TldrConfig.model_validate({section: {key: value}})


@pytest.mark.parametrize("timeout,attempt", [(2, 2), (20, 6), (60, 8)])
def test_live_network_retry_budget(timeout, attempt):
    with patch.object(live, "probe", return_value=100) as probe:
        assert asyncio.run(live.check(["tieba"], timeout)) == 0
        network = probe.await_args.args[0].settings.network
        assert (network.retry_count, network.timeout_seconds) == (2, attempt)


def test_live_cli_offline_routes_and_exit_codes(capsys):
    pipeline = TldrPipeline(TldrConfig())
    for source, url in live.SAMPLES.items():
        route = pipeline._route(url, "")
        assert pipeline._extractor(route).source_type.value == source
    with patch.object(live, "probe", side_effect=[75, SourceUnavailable(stage="fetch"), asyncio.TimeoutError(), 100]) as probe:
        assert live.main(["--only", "github,nga,wechat", "--timeout", "3"]) == 1
        assert live.main(["--only", "tieba"]) == 0
        assert [call.args[1] for call in probe.await_args_list] == ["github", "nga", "wechat", "tieba"]
    output = capsys.readouterr().out
    assert "SOURCE_UNAVAILABLE" in output and "超时" in output and "通过 1 项，失败 0 项" in output
    for args in (["--only", "unknown"], ["--timeout", "0"], ["--timeout", "nan"]):
        with pytest.raises(SystemExit) as error:
            live.main(args)
        assert error.value.code == 2
