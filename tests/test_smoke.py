import asyncio
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, MaiBotPlugin
from pydantic import ValidationError

from config import TldrConfig
from plugin import HELP_TEXT, create_plugin
from tldr_core import ExtractedContent, SourceType, SummaryResult
from tldr_core.errors import TldrError
from tldr_core.cache import MemoryCache
from tldr_core.extractors import (
    BaseExtractor,
    BilibiliExtractor,
    ChatExtractor,
    ExtractionRequest,
    ExtractorNotReady,
    GitHubExtractor,
    NgaExtractor,
    TiebaExtractor,
    WebExtractor,
    WechatExtractor,
    WeiboExtractor,
    XiaoheiheExtractor,
    XiaohongshuExtractor,
)
from tldr_core.http_safe import SafeHttpClient
from tldr_core.renderer import CardRenderer
from tldr_core.summarizer import Summarizer, plan_chunks


ROOT = Path(__file__).resolve().parents[1]
HAN = re.compile(r"[\u4e00-\u9fff]")


def test_default_config_and_chinese_schema():
    plugin = create_plugin()
    defaults = plugin.get_default_config()
    plugin.set_plugin_config(defaults)
    assert isinstance(plugin.config, TldrConfig)
    assert plugin.config.model_dump() == defaults
    assert defaults["plugin"] == {"enabled": True, "config_version": "1.0.0"}
    assert defaults["trigger"]["command_enabled"] is True
    assert defaults["trigger"]["tool_enabled"] is False
    assert all(defaults["trigger"][name] is True for name in ("auto_link_enabled", "auto_link_bilibili", "auto_link_github", "auto_link_web"))
    assert defaults["sources"]["chat_enabled"] is False
    assert defaults["sources"]["chat_allowed_streams"] == []
    assert defaults["network"] == {"proxy_url": "", "timeout_seconds": 10, "retry_count": 2}
    legacy = {key: value for key, value in defaults.items() if key != "network"}
    assert TldrConfig.model_validate(legacy).model_dump() == defaults
    assert defaults["summary"]["task_name"] == "utils"

    sections = plugin.get_webui_config_schema()["sections"]
    assert [section["title"] for section in sections.values()] == [
        "基础设置", "触发与限流", "数据源开关", "网络与代理", "摘要模型与提示词", "卡片输出样式",
    ]
    assert [section["order"] for section in sections.values()] == list(range(6))
    network = sections["network"]["fields"]
    assert [field["label"] for field in network.values()] == ["代理地址", "请求超时（秒）", "失败重试次数"]
    assert network["proxy_url"]["placeholder"] == "例如：http://127.0.0.1:7890"
    whitelist = sections["sources"]["fields"]["chat_allowed_streams"]
    assert whitelist["label"] == "群聊白名单（QQ 群号）"
    assert "留空则禁止所有群聊" in whitelist["description"]
    assert "123456789" in whitelist["hint"]
    assert sections.keys() == defaults.keys()
    for name, section in sections.items():
        assert section["fields"].keys() == defaults[name].keys()
        assert HAN.search(section["description"])
        for field in section["fields"].values():
            assert HAN.search(field["label"])
            assert HAN.search(field["description"])
            for key in ("hint", "placeholder"):
                assert field[key] is None or HAN.search(field[key])
    assert sections["card"]["fields"]["theme"]["choices"] == ["清爽浅色", "沉静深色"]


@pytest.mark.parametrize("invalid", [
    {"trigger": {"max_concurrent": 3}},
    {"sources": {"chat_message_limit": 0}},
    {"network": {"timeout_seconds": 1}},
    {"network": {"timeout_seconds": 121}},
    {"network": {"retry_count": -1}},
    {"network": {"retry_count": 6}},
    {"network": {"proxy_url": "http://" + "a" * 506}},
    {"summary": {"chunk_chars": 500, "chunk_overlap_chars": 500}},
    {"card": {"theme": "unknown"}},
])
def test_invalid_config_rejected(invalid):
    with pytest.raises(ValidationError):
        TldrConfig.model_validate(invalid)


def test_manifest_and_sdk_components():
    manifest = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 2
    assert manifest["version"] == "0.1.10"
    assert manifest["sdk"] == {"min_version": "2.23.0", "max_version": "2.99.99"}
    assert manifest["plugin_type"] == "tool"
    icon = manifest["display"]["icon"]
    assert icon == {"type": "local", "value": "assets/icon.png", "fallback": "file-text"}
    path = ROOT / icon["value"]
    assert path.is_file() and 0 < path.stat().st_size <= 512 * 1024
    assert manifest["i18n"]["default_locale"] == "zh-CN"
    assert set(manifest["capabilities"]) == {
        "send.text", "send.hybrid", "send.forward", "render.html2png", "llm.generate",
        "message.get_recent", "message.get_by_time_in_chat", "message.build_readable",
        "chat.open_session",
    }
    plugin = create_plugin()
    assert isinstance(plugin, MaiBotPlugin)
    components = {component["name"]: component for component in plugin.get_components()}
    assert {name: item["type"] for name, item in components.items()} == {
        "shengliu": "COMMAND", "summarize_content": "TOOL", "tldr_auto_link": "HOOK_HANDLER",
    }
    pattern = components["shengliu"]["metadata"]["command_pattern"]
    assert re.fullmatch(pattern, "/省流")
    assert re.fullmatch(pattern, "省流 chat")["target"] == "chat"
    assert not re.fullmatch(pattern, "/tldr")
    parameters = components["summarize_content"]["metadata"]["parameters"]
    assert [(item["name"], item["param_type"], item["required"]) for item in parameters] == [
        ("target", "string", True),
    ]


def test_import_with_runner_package_layout(monkeypatch):
    module_name = "_tldr_smoke_runner_entry"
    spec = importlib.util.spec_from_file_location(
        module_name, ROOT / "plugin.py", submodule_search_locations=[str(ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    try:
        spec.loader.exec_module(module)
        plugin = module.create_plugin()
        assert plugin.config_model.__module__ == f"{module_name}.config"
        assert len(plugin.get_components()) == 3
    finally:
        for name in tuple(sys.modules):
            if name.startswith(f"{module_name}."):
                sys.modules.pop(name)


def test_lifecycle_and_placeholders():
    async def exercise():
        send_text = AsyncMock(return_value=True)
        ctx = SimpleNamespace(logger=Mock(), send=SimpleNamespace(text=send_text))
        plugin = create_plugin()
        plugin._set_context(ctx)
        plugin.set_plugin_config({})
        await plugin.on_load()
        success, reply, priority = await plugin.handle_tldr(stream_id="demo", matched_groups={})
        assert (success, reply, priority) == (True, HELP_TEXT, 2)
        send_text.assert_awaited_once_with(HELP_TEXT, "demo")
        assert (await plugin.summarize_content("chat"))["success"] is False
        updated = plugin.get_default_config()
        updated["trigger"].update(tool_enabled=True, command_enabled=False)
        plugin.set_plugin_config(updated)
        assert (await plugin.summarize_content("chat"))["success"] is False
        assert await plugin.handle_tldr(stream_id="demo") == (False, "", 0)
        send_text.assert_awaited_once()
        cached = SummaryResult(source_type=SourceType.WEB, title="标记", overview="测试")
        plugin.cache.put("demo", cached, ttl_seconds=100)
        await plugin.on_config_update("model", {}, "0")
        assert plugin.cache.get("demo") == cached
        await plugin.on_config_update(CONFIG_RELOAD_SCOPE_SELF, {}, "1")
        assert plugin.cache.get("demo") is None
        plugin.cache.put("demo", cached, ttl_seconds=100)
        await plugin.on_unload()
        assert plugin.cache.get("demo") is None

    asyncio.run(exercise())


def test_models_and_extractor_placeholders():
    content = ExtractedContent(source_type="bilibili", source_key="video:1", title="示例", text="公开字幕")
    assert content.source_type is SourceType.BILIBILI
    assert content.model_dump(mode="json")["source_type"] == "bilibili"
    assert not content.partial
    with pytest.raises(ValidationError):
        ExtractedContent.model_validate({**content.model_dump(), "text": "  "})
    summary = SummaryResult(source_type=content.source_type, title=content.title, overview="概览", key_points=["要点"])
    assert summary.model_dump(mode="json")["key_points"] == ["要点"]

    extractors = (
        BilibiliExtractor(), WebExtractor(), GitHubExtractor(), ChatExtractor(),
        XiaoheiheExtractor(), XiaohongshuExtractor(), NgaExtractor(SafeHttpClient()),
        TiebaExtractor(SafeHttpClient()), WechatExtractor(SafeHttpClient()), WeiboExtractor(SafeHttpClient()),
    )
    assert {extractor.source_type for extractor in extractors} == set(SourceType)
    for extractor in extractors:
        assert isinstance(extractor, BaseExtractor)
        with pytest.raises((TldrError, ExtractorNotReady)):
            asyncio.run(extractor.extract(None, ExtractionRequest(target="示例")))
    from tldr_core.errors import ModelFailed
    with pytest.raises(ModelFailed):
        asyncio.run(Summarizer().summarize(None, content))


def test_bounded_chunk_plan_and_cache():
    assert plan_chunks("0123456789", chunk_chars=4, overlap_chars=1, max_chunks=2).truncated
    plan = plan_chunks("0123456789", chunk_chars=4, overlap_chars=1, max_chunks=3)
    assert plan.chunks == ("0123", "3456", "6789")
    assert not plan.truncated
    now = [0.0]
    cache = MemoryCache[str](max_entries=1, clock=lambda: now[0])
    assert cache.remember_once("first", "内容", ttl_seconds=2)
    assert not cache.remember_once("first", "内容", ttl_seconds=2)
    now[0] = 2.0
    assert cache.get("first") is None
    assert cache.remember_once("first", "内容", ttl_seconds=2)
    cache.put("next", "内容", ttl_seconds=2)
    assert cache.get("first") is None
    assert cache.get("next") == "内容"


def test_card_html_and_sdk_call_shape():
    summary = SummaryResult(
        source_type=SourceType.WEB, title="<script>坏内容</script>", overview="示例",
        key_points=["甲 & 乙"], source_url="https://example.com/source", partial=True,
    )
    render = CardRenderer()
    html = render.build_html(summary, show_source=False)
    assert "<script>" not in html and "&lt;script&gt;" in html and "甲 &amp; 乙" in html
    assert "example.com" not in html and "仅覆盖部分内容" in html
    html2png = AsyncMock(side_effect=[{"image_base64": "aW1hZ2U="}, {"success": False}])
    ctx = SimpleNamespace(render=SimpleNamespace(html2png=html2png))
    assert asyncio.run(render.render_png(ctx, summary)) == "aW1hZ2U="
    assert asyncio.run(render.render_png(ctx, summary)) is None
    assert html2png.await_args.kwargs["allow_network"] is False
    assert html2png.await_args.kwargs["selector"] == "#card"
