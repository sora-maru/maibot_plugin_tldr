from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF
from maibot_sdk.context import PluginContext

from config import CardSettings, TldrConfig
from plugin import HELP_TEXT, create_plugin, format_summary
from tldr_core.errors import SourceUnavailable
from tldr_core.auto_link import extract_auto_link_target
from tldr_core.models import ExtractedContent, SourceType, SummaryResult


def run(value):
    return asyncio.run(value)


def summary():
    return SummaryResult(source_type=SourceType.WEB, title="标题", overview="概览", key_points=["要点"], source_url="https://example.com")


def setup_plugin(*, card=True, tool=True):
    plugin = create_plugin()
    send_text = AsyncMock(return_value=True)
    send_hybrid = AsyncMock(return_value={"sent": True})
    render = AsyncMock(return_value="base64")
    ctx = SimpleNamespace(
        send=SimpleNamespace(text=send_text, hybrid=send_hybrid),
        render=SimpleNamespace(html2png=AsyncMock(return_value={"image_base64": "base64"})),
        logger=Mock(),
    )
    plugin._set_context(ctx)
    config = plugin.get_default_config()
    config["trigger"].update(tool_enabled=tool, cooldown_seconds=0)
    config["card"]["enabled"] = card
    plugin.set_plugin_config(config)
    return plugin, ctx, send_text, send_hybrid, render


def test_command_help_and_card_fallbacks():
    async def exercise():
        plugin, ctx, send_text, send_hybrid, _ = setup_plugin()
        assert await plugin.handle_tldr(stream_id="s", matched_groups={}) == (True, HELP_TEXT, 2)
        send_text.assert_awaited_once_with(HELP_TEXT, "s")
        with patch.object(plugin, "_run", AsyncMock(return_value=summary())):
            assert await plugin.handle_tldr(stream_id="s", matched_groups={"target": "https://example.com"}) == (True, "标题\n概览\n- 要点\n来源：https://example.com", 2)
        send_hybrid.assert_awaited_once()
        assert send_hybrid.await_args.kwargs["return_details"] is True

        send_hybrid.reset_mock()
        send_text.reset_mock()
        ctx.render.html2png = AsyncMock(return_value={"success": False})
        with patch.object(plugin, "_run", AsyncMock(return_value=summary())):
            assert (await plugin.handle_tldr(stream_id="s2", matched_groups={"target": "https://example.com"}))[0] is True
        send_text.assert_awaited_once()

        send_hybrid.reset_mock()
        send_text.reset_mock()
        ctx.render.html2png = AsyncMock(return_value={"image_base64": "x"})
        send_hybrid.return_value = {"sent": False}
        with patch.object(plugin, "_run", AsyncMock(return_value=summary())):
            await plugin.handle_tldr(stream_id="s3", matched_groups={"target": "https://example.com"})
        send_text.assert_awaited_once()

        send_hybrid.reset_mock()
        send_text.reset_mock()
        send_hybrid.side_effect = TimeoutError()
        with patch.object(plugin, "_run", AsyncMock(return_value=summary())):
            assert await plugin.handle_tldr(stream_id="s4", matched_groups={"target": "https://example.com"}) == (False, "", 0)
        send_text.assert_not_awaited()

    run(exercise())


def test_source_text_setting_defaults_and_formatting():
    assert CardSettings().show_source_text is True
    field = CardSettings.model_fields["show_source_text"]
    assert field.json_schema_extra["label"] == "消息末尾附带来源文字"
    assert "来源：https://example.com" in format_summary(summary())
    assert "来源：" not in format_summary(summary(), show_source=False)


@pytest.mark.parametrize("show_source_text", [False, True])
@pytest.mark.parametrize("show_source", [False, True])
@pytest.mark.parametrize("mode", ["card", "text", "render_fallback", "send_fallback"])
def test_source_text_setting_controls_output(show_source_text, show_source, mode):
    async def exercise():
        plugin, _, send_text, send_hybrid, render = setup_plugin()
        config = plugin.get_default_config()
        config["card"].update(
            enabled=mode != "text", show_source=show_source, show_source_text=show_source_text,
        )
        plugin.set_plugin_config(config)
        render.return_value = None if mode == "render_fallback" else "base64"
        if mode == "send_fallback":
            send_hybrid.return_value = {"sent": False}
        with patch.object(type(plugin._renderer), "render_png", render):
            sent, reply = await plugin._send_summary(summary(), "s")
        expected_text = format_summary(summary(), show_source=show_source_text)
        assert (sent, reply) == (True, expected_text)
        if mode != "text":
            assert render.await_args.kwargs["show_source"] is show_source
        if mode in {"card", "send_fallback"}:
            segments = [{"type": "image", "content": "base64"}]
            if show_source_text:
                segments.append({"type": "text", "content": "来源：https://example.com"})
            send_hybrid.assert_awaited_once_with(segments, "s", return_details=True)
        if mode == "card":
            send_text.assert_not_awaited()
        else:
            send_text.assert_awaited_once_with(expected_text, "s")
            assert ("来源：" in expected_text) is show_source_text

    run(exercise())


def test_tool_structured_no_send_and_permission():
    async def exercise():
        plugin, ctx, send_text, send_hybrid, _ = setup_plugin()
        with patch.object(plugin, "_run", AsyncMock(return_value=summary())):
            result = await plugin.summarize_content("https://example.com", stream_id="s")
        assert result["success"] and result["summary"]["source_url"] == "https://example.com"
        send_text.assert_not_awaited()
        send_hybrid.assert_not_awaited()
        plugin, *_ = setup_plugin(tool=False)
        assert (await plugin.summarize_content("https://example.com", stream_id="s"))["success"] is False

    run(exercise())


def test_cooldown_cache_inflight_generation_and_unload():
    async def exercise():
        plugin, _, send_text, _, _ = setup_plugin(card=False)
        config = plugin.get_default_config()
        config["trigger"]["cooldown_seconds"] = 60
        plugin.set_plugin_config(config)
        calls = 0

        async def work(*args):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            return summary()

        plugin._get_pipeline()
        with patch.object(plugin.pipeline, "_compute", work):
            first = await plugin.handle_tldr(stream_id="s", matched_groups={"target": "https://example.com"})
            second = await plugin.handle_tldr(stream_id="s", matched_groups={"target": "https://example.com"})
        assert first[0] and second == (False, "", 0) and calls == 1

        plugin.pipeline.cache.put(("web:https://example.com", 0), summary(), ttl_seconds=100)
        assert plugin.pipeline.cache.get(("web:https://example.com", 0)) is not None
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, {}, "2")
        assert plugin.pipeline.cache.get(("web:https://example.com", 0)) is None
        await plugin.on_unload()
        assert not plugin.pipeline.inflight

    run(exercise())


def test_chat_never_public_cache():
    plugin, _, _, _, _ = setup_plugin(card=False)
    plugin.config.sources.chat_enabled = True
    plugin.config.sources.chat_allowed_streams = ["a"]
    assert plugin.pipeline is None
    plugin._get_pipeline()
    assert plugin.pipeline is not None
    assert plugin.pipeline.cache.get(("chat:chat", 0)) is None


def test_real_concurrent_inflight_and_canonical_keys():
    async def exercise():
        plugin, ctx, *_ = setup_plugin(card=False)
        plugin._get_pipeline()
        calls = 0

        async def compute(*args):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.02)
            return summary()

        plugin.pipeline._compute = compute
        first, second = await asyncio.gather(
            plugin.pipeline.process(ctx, "BV1AbCd?p=1", "s1"),
            plugin.pipeline.process(ctx, "https://www.bilibili.com/video/BV1AbCd?p=1", "s2"),
        )
        assert calls == 1 and first == second

    run(exercise())


def test_old_generation_does_not_refill_cache_and_chat_isolated():
    async def exercise():
        plugin, ctx, *_ = setup_plugin(card=False)
        plugin._get_pipeline()
        started = asyncio.Event()
        release = asyncio.Event()

        async def compute(*args):
            started.set()
            await release.wait()
            return summary()

        plugin.pipeline._compute = compute
        task = asyncio.create_task(plugin.pipeline.process(ctx, "https://example.com/a", "s"))
        await started.wait()
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, {}, "3")
        release.set()
        await task
        assert not plugin.pipeline.cache.get(("web:https://example.com/a", 1))

        plugin.config.sources.chat_enabled = True
        plugin.config.sources.chat_allowed_streams = ["a"]
        plugin.pipeline.update_settings(plugin.config)
        plugin.pipeline._compute = compute
        with pytest.raises(Exception):
            await plugin.pipeline.process(ctx, "chat", "b")
        assert plugin.pipeline.cache.get(("chat:a", plugin.pipeline.config_generation)) is None

    run(exercise())


def test_chat_tool_and_denied_commands_only_read_authorized_stream():
    async def exercise():
        plugin, ctx, *_ = setup_plugin(card=False)
        plugin.config.sources.chat_enabled = True
        plugin.config.sources.chat_allowed_streams = ["123456789"]
        ctx.message = SimpleNamespace(
            get_recent=AsyncMock(return_value=[{"processed_plain_text": "讨论内容"}]),
            build_readable=AsyncMock(return_value="讨论内容"),
        )
        for metadata in ({}, {"group_id": "999", "message": {"group_info": {"group_id": "123456789"}}}):
            result = await plugin.handle_tldr(stream_id="host", matched_groups={"target": "群聊"}, text="/省流 群聊", **metadata)
            assert "没有权限" in result[1]
        denied = await plugin.summarize_content("chat", stream_id="host")
        assert denied["code"] == "PERMISSION_DENIED"
        ctx.message.get_recent.assert_not_awaited()
        with patch("tldr_core.pipeline.Summarizer.summarize", AsyncMock(return_value=summary())):
            result = await plugin.summarize_content("chat", stream_id="host", group_id=123456789)
        assert result["success"]
        ctx.message.get_recent.assert_awaited_once_with("host", plugin.config.sources.chat_message_limit)

    run(exercise())


@pytest.mark.parametrize("allowed, metadata", [
    ("trusted", {}),
    ("123456789", {"group_id": 123456789}),
    ("123456789", {"message": {"group_id": "123456789"}}),
    ("123456789", {"message": {"group_info": {"group_id": 123456789}}}),
    ("123456789", {"message": {"group_info": None, "message_info": {"group_info": {"group_id": "123456789"}}}}),
])
def test_real_plugin_context_chat_rpc_end_to_end(allowed, metadata):
    async def exercise():
        calls = []

        async def rpc(method, plugin_id, payload, **kwargs):
            calls.append((method, payload))
            capability = payload["capability"]
            if capability == "message.get_recent":
                assert payload["args"]["chat_id"] == "trusted"
                return {"success": True, "messages": [{"message_id": "m1", "timestamp": "9999999999", "platform": "mock", "message_info": {}, "processed_plain_text": "讨论内容"}]}
            if capability == "message.build_readable":
                return {"success": True, "text": "讨论内容"}
            if capability == "llm.generate":
                return {"success": True, "response": "{\"overview\":\"群聊概览\",\"key_points\":[\"结论\"]}"}
            if capability == "render.html2png":
                return {"success": True, "result": {"image_base64": "img"}}
            if capability == "send.hybrid":
                return {"success": True, "sent": True, "message_id": "m1"}
            raise AssertionError(capability)

        ctx = PluginContext("github.sora-maru.tldr", rpc_call=rpc)
        plugin = create_plugin()
        plugin._set_context(ctx)
        config = plugin.get_default_config()
        config["sources"].update(chat_enabled=True, chat_allowed_streams=[allowed])
        config["trigger"].update(cooldown_seconds=0)
        plugin.set_plugin_config(config)
        result = await plugin.handle_tldr(stream_id="trusted", matched_groups={"target": "群聊"}, text="/省流 群聊", **metadata)
        assert result[0] and result[2] == 2
        capabilities = [payload["capability"] for _, payload in calls]
        assert {"message.get_recent", "message.build_readable", "llm.generate", "render.html2png", "send.hybrid"} <= set(capabilities)

    run(exercise())


def test_auto_link_guards_nested_session_and_empty_message_id():
    async def exercise():
        plugin, ctx, send_text, *_ = setup_plugin(card=False)
        plugin._run = AsyncMock(return_value=summary())
        plugin._send_summary = AsyncMock(return_value=(True, "ok"))
        assert await plugin.handle_tldr(stream_id="s", matched_groups={"target": "https://example.com"}, group_id="g1", text="省流 一下") == (False, "", 0)
        allowed = await plugin.handle_tldr(stream_id="s", matched_groups={"target": "https://example.com"}, group_id="g1", text="@机器人 省流 https://example.com", is_at=True)
        assert allowed[0]
        ctx.chat = SimpleNamespace(open_session=AsyncMock(return_value={"success": True, "stream": {"session_id": "opened-s"}}))
        await plugin.tldr_auto_link({"message_id": "", "processed_plain_text": "https://example.com", "group_info": {"group_id": "g1"}})
        await asyncio.sleep(0)
        await plugin.tldr_auto_link({"message_id": "", "processed_plain_text": "https://example.com/2", "group_info": {"group_id": "g1"}})
        await asyncio.sleep(0)
        assert ctx.chat.open_session.await_count == 2
        plugin._run.assert_awaited_with("https://example.com", "opened-s", group_id="g1", mode="auto")
        assert plugin._run.await_count == 2
        await plugin.on_unload()

    run(exercise())


def test_auto_link_self_skip_and_at_command_skip():
    async def exercise():
        plugin, _, *_ = setup_plugin(card=False)
        plugin._run = AsyncMock(return_value=summary())
        plugin._send_summary = AsyncMock(return_value=(True, "ok"))
        await plugin.tldr_auto_link({"message_id": "m1", "account_id": "bot", "user_id": "bot", "processed_plain_text": "https://example.com"})
        await plugin.tldr_auto_link({"message_id": "m2", "processed_plain_text": "@机器人 省流 https://example.com"})
        await asyncio.sleep(0)
        plugin._run.assert_not_awaited()
        await plugin.on_unload()

    run(exercise())


def test_auto_link_card_json_and_later_url():
    assert extract_auto_link_target({"raw_message": {"type": "json", "data": '{"qqdocurl":"https://b23.tv/mini"}'}}) == "https://b23.tv/mini"
    assert extract_auto_link_target({"processed_plain_text": "cover https://cdn.example/a.jpg then https://b23.tv/video"}) == "https://b23.tv/video"
