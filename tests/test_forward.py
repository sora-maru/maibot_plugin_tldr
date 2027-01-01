import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from maibot_sdk.context import PluginContext
from pydantic import ValidationError

from config import CardSettings
from plugin import build_forward_nodes, create_plugin, format_summary
from tldr_core.models import SourceType, SummaryResult


SUMMARY = SummaryResult(
    source_type=SourceType.XIAOHEIHE, title="游戏更新", overview="新版本上线。" * 40,
    key_points=("新增地图", "平衡性调整"), action_items=("更新游戏",), open_questions=("开放时间",),
    coverage_note="仅正文", source_url="https://www.xiaoheihe.cn/app/bbs/link/12345",
)


def setup_plugin(**options):
    plugin = create_plugin()
    send = SimpleNamespace(text=AsyncMock(return_value=True), forward=AsyncMock(return_value=True), hybrid=AsyncMock())
    plugin._set_context(SimpleNamespace(send=send, logger=Mock()))
    config = plugin.get_default_config()
    config["card"].pop("forward_long_text")
    config["card"].pop("forward_threshold_chars")
    config["card"].update({"enabled": False, **options})
    plugin.set_plugin_config(config)
    return plugin, send


@pytest.mark.parametrize("show_source, result", [(True, True), (False, {"sent": True})])
def test_command_forward_nodes(show_source, result):
    plugin, send = setup_plugin(show_source_text=show_source)
    plugin._run = AsyncMock(return_value=SUMMARY)
    send.forward.return_value = result
    reply = asyncio.run(plugin.handle_tldr(stream_id="group", matched_groups={"target": SUMMARY.source_url}, account_id="42"))
    text = format_summary(SUMMARY, show_source=show_source)
    assert reply == (True, text, 2)
    parts = [f"游戏更新\n{SUMMARY.overview}", "- 新增地图\n- 平衡性调整", "行动项：\n- 更新游戏\n待确认：\n- 开放时间", "覆盖说明：仅正文"]
    if show_source:
        parts[-1] += f"\n来源：{SUMMARY.source_url}"
    nodes = [{"user_id": "42", "user_nickname": "省流助手", "content": [{"type": "text", "content": part}]} for part in parts]
    send.forward.assert_awaited_once_with(nodes, "group", return_details=True, processed_plain_text="[省流转发] 游戏更新")
    send.text.assert_not_awaited()
    assert "\n".join(parts) == text


@pytest.mark.parametrize("kwargs, expected", [
    ({"message": {"account_id": "42", "message_info": {"account_id": "99"}}}, "42"),
    ({"message": {"message_info": {"account_id": "42"}}}, "42"),
    ({"account_id": "42", "message": {"account_id": "99"}}, "42"),
    ({"message": {"message_info": None}}, ""),
])
def test_command_forward_host_account(kwargs, expected):
    plugin, send = setup_plugin()
    plugin._run = AsyncMock(return_value=SUMMARY)
    asyncio.run(plugin.handle_tldr(stream_id="group", matched_groups={"target": SUMMARY.source_url}, **kwargs))
    send.forward.assert_awaited_once()
    assert {node["user_id"] for node in send.forward.await_args.args[0]} == {expected}


@pytest.mark.parametrize("options", [{"forward_long_text": False}, {"forward_threshold_chars": len(format_summary(SUMMARY))},
                                     {"forward_threshold_chars": 2000}])
def test_plain_text(options):
    plugin, send = setup_plugin(**options)
    assert asyncio.run(plugin._send_summary(SUMMARY, "group")) == (True, format_summary(SUMMARY))
    send.text.assert_awaited_once_with(format_summary(SUMMARY), "group")
    send.forward.assert_not_awaited()


@pytest.mark.parametrize("result", [False, {"sent": False}, {"sent": 1}, RuntimeError(), None])
def test_forward_fallback(result):
    plugin, send = setup_plugin()
    if result is None:
        del send.forward
    elif isinstance(result, Exception):
        send.forward.side_effect = result
    else:
        send.forward.return_value = result
    assert asyncio.run(plugin._send_summary(SUMMARY, "group")) == (True, format_summary(SUMMARY))
    send.text.assert_awaited_once_with(format_summary(SUMMARY), "group")
    if result is not None:
        plugin.ctx.logger.warning.assert_called_once()


@pytest.mark.parametrize("mode", ["render_error", "not_sent", "delivered"])
def test_card_then_forward(mode):
    plugin, send = setup_plugin(enabled=True)
    plugin.ctx.render = SimpleNamespace(html2png=AsyncMock(return_value={"image_base64": "image"}))
    if mode == "render_error":
        plugin.ctx.render.html2png.side_effect = RuntimeError()
    send.hybrid.return_value = {"sent": mode == "delivered"}
    assert asyncio.run(plugin._send_summary(SUMMARY, "group")) == (True, format_summary(SUMMARY))
    assert send.hybrid.await_count == int(mode != "render_error")
    assert send.forward.await_count == int(mode != "delivered")
    send.text.assert_not_awaited()


@pytest.mark.parametrize("channel", ["hybrid", "forward"])
@pytest.mark.parametrize("sent", [True, False])
def test_summary_post_delivery_errors(channel, sent):
    card = channel == "hybrid"
    plugin, send = setup_plugin(enabled=card, forward_long_text=not card)
    plugin.ctx.render = SimpleNamespace(html2png=AsyncMock(return_value={"image_base64": "image"}))
    delivery = getattr(send, channel)
    delivery.return_value = {"sent": sent, "post_delivery_errors": ["private-detail"]}
    text = format_summary(SUMMARY)
    assert asyncio.run(plugin._send_summary(SUMMARY, "group")) == (True, text)
    delivery.assert_awaited_once()
    assert send.hybrid.await_count + send.forward.await_count == 1
    if sent:
        send.text.assert_not_awaited()
    else:
        send.text.assert_awaited_once_with(text, "group")
    warnings = plugin.ctx.logger.warning.call_args_list
    assert sum(f"send.{channel}" in call.args[0] and "1 项" in call.args[0] for call in warnings) == 1
    assert "private-detail" not in str(warnings)


def test_real_sdk_forward_rpc():
    plugin, _ = setup_plugin()
    rpc = AsyncMock(return_value={"success": True, "sent": True, "message_id": "m1"})
    plugin._set_context(PluginContext("github.sora-maru.tldr", rpc_call=rpc))
    assert asyncio.run(plugin._send_summary(SUMMARY, "group", account_id="42")) == (True, format_summary(SUMMARY))
    rpc.assert_awaited_once()
    assert rpc.await_args.args[2] == {
        "capability": "send.forward",
        "args": {"messages": build_forward_nodes(SUMMARY, user_id="42"), "stream_id": "group",
                 "return_details": True, "processed_plain_text": "[省流转发] 游戏更新"},
    }


def test_forward_legacy_defaults_and_limits():
    plugin, _ = setup_plugin()
    assert plugin.config.card.forward_long_text and plugin.config.card.forward_threshold_chars == 200
    for threshold in (49, 2001):
        with pytest.raises(ValidationError):
            CardSettings(forward_threshold_chars=threshold)
    simple = SummaryResult(source_type=SourceType.WEB, title="标题", overview="概览")
    assert build_forward_nodes(simple, nickname="助手") == [
        {"user_id": "", "user_nickname": "助手", "content": [{"type": "text", "content": "标题\n概览"}]},
    ]
