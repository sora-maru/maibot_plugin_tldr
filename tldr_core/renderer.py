from html import escape
from typing import TYPE_CHECKING

from .models import SummaryResult

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class CardRenderer:
    def build_html(self, summary: SummaryResult, *, dark: bool = False, show_source: bool = True) -> str:
        background, foreground = ("#172234", "#f1f5f9") if dark else ("#f1f5f9", "#172234")
        points = "".join(f"<li>{escape(point)}</li>" for point in summary.key_points)
        source = f"<p>来源：{escape(summary.source_url)}</p>" if show_source and summary.source_url else ""
        note = summary.coverage_note or ("本摘要仅覆盖部分内容。" if summary.partial else "")
        coverage = f"<p>{escape(note)}</p>" if note else ""
        return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>省流摘要</title>
<style>
body {{ margin: 0; font: 18px/1.5 system-ui, 'Microsoft YaHei', sans-serif; }}
#card {{ box-sizing: border-box; padding: 28px; overflow-wrap: anywhere;
    background: {background}; color: {foreground}; }}
#card h1 {{ margin: 0 0 12px; font-size: 26px; }}
</style><body><article id="card"><h1>{escape(summary.title)}</h1>
<p>{escape(summary.overview)}</p><ul>{points}</ul>{source}{coverage}</article></body></html>"""

    async def render_png(
        self, ctx: "PluginContext", summary: SummaryResult, *, width: int = 720,
        dark: bool = False, show_source: bool = True,
    ) -> str | None:
        """返回可用于发送的图片数据；非图片响应交由上层回退为文字。"""
        result = await ctx.render.html2png(
            self.build_html(summary, dark=dark, show_source=show_source),
            selector="#card",
            viewport={"width": width, "height": 800},
            render_timeout_ms=5000,
            allow_network=False,
        )
        if not isinstance(result, dict) or result.get("success") is False:
            return None
        image = result.get("image_base64")
        return image if isinstance(image, str) and image.strip() else None
