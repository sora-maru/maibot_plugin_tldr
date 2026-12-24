from typing import cast

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Command, MaiBotPlugin, Tool
from maibot_sdk.types import ToolParameterInfo, ToolParamType

if __package__:
    from .config import TldrConfig
    from .tldr_core.cache import MemoryCache
    from .tldr_core.models import SummaryResult
else:
    from config import TldrConfig
    from tldr_core.cache import MemoryCache
    from tldr_core.models import SummaryResult


COMMAND_PATTERN = r"^\s*/tldr(?:[^\S\r\n]+(?P<target>\S[^\r\n]*))?\s*$"
SCAFFOLD_NOTICE = "省流助手目前只有开发骨架，尚未接入内容读取与摘要生成。"
HELP_TEXT = "计划用法：/tldr 链接或视频编号；/tldr chat 归纳当前群聊。"


class TldrPlugin(MaiBotPlugin):
    config_model = TldrConfig

    def __init__(self) -> None:
        super().__init__()
        self.cache: MemoryCache[SummaryResult] = MemoryCache()

    async def on_load(self) -> None:
        self.ctx.logger.info("省流助手骨架已加载，内容读取与摘要生成尚未启用")

    async def on_unload(self) -> None:
        self.cache.clear()

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            self.cache.clear()
            self.ctx.logger.info("省流助手配置已更新：版本 %s", version)

    @Command("tldr", description="长内容省流助手（开发骨架）", pattern=COMMAND_PATTERN)
    async def handle_tldr(
        self, stream_id: str = "", matched_groups: dict[str, str | None] | None = None, **kwargs: object
    ) -> tuple[bool, str, int]:
        settings = cast(TldrConfig, self.config)
        if not settings.plugin.enabled or not settings.trigger.command_enabled or not stream_id:
            return False, "", 0
        target = (matched_groups or {}).get("target")
        text = SCAFFOLD_NOTICE if target else f"{SCAFFOLD_NOTICE}\n{HELP_TEXT}"
        sent = await self.ctx.send.text(text, stream_id)
        return bool(sent), text if sent else "", 2 if sent else 0

    @Tool(
        "summarize_content",
        description="开发骨架：尚不能读取或摘要链接及聊天记录。",
        parameters=[
            ToolParameterInfo(
                name="target", param_type=ToolParamType.STRING,
                description="计划支持公开链接、视频编号或当前群聊。", required=True,
            ),
        ],
    )
    async def summarize_content(self, target: str, **kwargs: object) -> dict[str, object]:
        settings = cast(TldrConfig, self.config)
        if not settings.plugin.enabled or not settings.trigger.tool_enabled:
            return {"success": False, "message": "省流模型工具未启用。"}
        return {"success": False, "message": SCAFFOLD_NOTICE}


def create_plugin() -> TldrPlugin:
    return TldrPlugin()
