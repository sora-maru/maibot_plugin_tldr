from __future__ import annotations

import asyncio
import re
import time
from typing import Any, cast

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

if __package__:
    from .config import TldrConfig
    from .tldr_core.cache import MemoryCache
    from .tldr_core.errors import RateLimited, TldrError
    from .tldr_core.models import SummaryResult
    from .tldr_core.pipeline import TldrPipeline
    from .tldr_core.auto_link import extract_auto_link_target
    from .tldr_core.models import SourceType
    from .tldr_core.router import route_target
    from .tldr_core.bili_auth import BiliCredentialStore, BiliLoginError, BiliQrLoginClient, resolve_bilibili_credential
else:
    from config import TldrConfig
    from tldr_core.cache import MemoryCache
    from tldr_core.errors import RateLimited, TldrError
    from tldr_core.models import SummaryResult
    from tldr_core.pipeline import TldrPipeline
    from tldr_core.auto_link import extract_auto_link_target
    from tldr_core.models import SourceType
    from tldr_core.router import route_target
    from tldr_core.bili_auth import BiliCredentialStore, BiliLoginError, BiliQrLoginClient, resolve_bilibili_credential


COMMAND_PATTERN = r"^\s*/?省流(?:[^\S\r\n]+(?P<target>\S[^\r\n]*))?\s*$"
HELP_TEXT = "用法：/省流 链接、BV/AV 视频编号、cv 专栏编号，或 /省流 群聊；管理员可私聊 /省流 登录。"


def _summary_sections(summary: SummaryResult, show_source: bool) -> list[str]:
    sections = [f"{summary.title}\n{summary.overview}"]
    if summary.key_points:
        sections.append("\n".join(f"- {point}" for point in summary.key_points))
    lines = []
    if summary.action_items:
        lines.append("行动项：")
        lines.extend(f"- {item}" for item in summary.action_items)
    if summary.open_questions:
        lines.append("待确认：")
        lines.extend(f"- {question}" for question in summary.open_questions)
    if lines:
        sections.append("\n".join(lines))
    lines = []
    if summary.coverage_note:
        lines.append(f"覆盖说明：{summary.coverage_note}")
    if show_source and summary.source_url:
        lines.append(f"来源：{summary.source_url}")
    if lines:
        sections.append("\n".join(lines))
    return sections


def format_summary(summary: SummaryResult, *, show_source: bool = True) -> str:
    return "\n".join(_summary_sections(summary, show_source))


def build_forward_nodes(
    summary: SummaryResult, *, show_source: bool = True, user_id: str = "", nickname: str = "省流助手",
) -> list[dict[str, Any]]:
    return [
        {"user_id": user_id, "user_nickname": nickname, "content": [{"type": "text", "content": section}]}
        for section in _summary_sections(summary, show_source)
    ]


class TldrPlugin(MaiBotPlugin):
    config_model = TldrConfig

    def __init__(self) -> None:
        super().__init__()
        self.cache: MemoryCache[SummaryResult] = MemoryCache()
        self.pipeline: TldrPipeline | None = None
        self._auto_tasks: set[asyncio.Task[Any]] = set()
        self._auto_seen: MemoryCache[bool] = MemoryCache(max_entries=512)
        self._login_lock = asyncio.Lock()
        self._login_task: asyncio.Task[Any] | None = None

    def _get_pipeline(self) -> TldrPipeline:
        settings = cast(TldrConfig, self.config)
        if self.pipeline is None:
            self.pipeline = TldrPipeline(settings)
        elif self.pipeline.settings is not settings:
            self.pipeline.update_settings(settings)
        self.cache = self.pipeline.cache
        return self.pipeline

    async def on_load(self) -> None:
        self._get_pipeline()
        self.ctx.logger.info("省流助手已加载")

    async def on_unload(self) -> None:
        for task in tuple(self._auto_tasks):
            if not task.done():
                task.cancel()
        if self._auto_tasks:
            await asyncio.gather(*self._auto_tasks, return_exceptions=True)
        self._auto_tasks.clear()
        if self._login_task and not self._login_task.done():
            self._login_task.cancel()
            await asyncio.gather(self._login_task, return_exceptions=True)
        self._auto_seen.clear()
        if self.pipeline is not None:
            self.pipeline.cancel()
        self.cache.clear()

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            pipeline = self._get_pipeline()
            pipeline.config_generation += 1
            pipeline.clear()
            self.cache.clear()
            self.ctx.logger.info("省流助手配置已更新：版本 %s", version)

    async def _run(self, target: str, stream_id: str, *, group_id: str = "") -> SummaryResult:
        return await self._get_pipeline().process(self.ctx, target, stream_id, group_id=group_id)

    def _clear_login_cache(self) -> None:
        self.cache.clear()
        if self.pipeline is not None:
            self.pipeline.config_generation += 1
            self.pipeline.clear()

    async def _login_worker(self, stream_id: str) -> None:
        reply = "二维码已过期或登录超时，请重新执行 /省流 登录。"
        try:
            client = BiliQrLoginClient()
            qr = await client.generate_qrcode()
            sent = await self.ctx.send.hybrid([
                {"type": "image", "content": qr.image_b64},
                {"type": "text", "content": "请用 B 站客户端扫码确认，有效期 3 分钟。"},
            ], stream_id, return_details=True)
            if not (sent is True or isinstance(sent, dict) and sent.get("sent") is True):
                raise BiliLoginError("二维码发送失败，请重新执行 /省流 登录。")
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                await asyncio.sleep(2)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = await asyncio.wait_for(client.poll(), timeout=remaining)
                if result.is_done:
                    BiliCredentialStore(self.ctx.paths.data_dir).save(result.credential or {})
                    self._clear_login_cache()
                    reply = "B 站扫码登录成功。"
                    break
                if result.login_state_code == 86038:
                    break
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            pass
        except BiliLoginError as exc:
            reply = str(exc)
        except Exception:
            reply = "B 站扫码登录失败，请检查网络及加密、二维码依赖后重试。"
        try:
            await self.ctx.send.text(reply, stream_id)
        except Exception:
            self.ctx.logger.warning("B 站登录结果发送失败")

    async def _send_text_or_forward(
        self, summary: SummaryResult, text: str, stream_id: str, *, account_id: str = "",
    ) -> tuple[bool, str]:
        card = cast(TldrConfig, self.config).card
        if card.forward_long_text and len(text) > card.forward_threshold_chars and hasattr(self.ctx.send, "forward"):
            nodes = build_forward_nodes(summary, show_source=card.show_source_text, user_id=account_id)
            try:
                result = await self.ctx.send.forward(
                    nodes, stream_id, return_details=True, processed_plain_text=f"[省流转发] {summary.title}",
                )
            except Exception as exc:
                self.ctx.logger.warning("省流合并转发失败，回退为普通文字：%s", type(exc).__name__)
            else:
                if result is True or (isinstance(result, dict) and result.get("sent") is True):
                    return True, text
                self.ctx.logger.warning("省流合并转发未送达，回退为普通文字")
        sent = await self.ctx.send.text(text, stream_id)
        return bool(sent), text if sent else ""

    async def _send_summary(self, summary: SummaryResult, stream_id: str, *, account_id: str = "") -> tuple[bool, str]:
        settings = cast(TldrConfig, self.config)
        text = format_summary(summary, show_source=settings.card.show_source_text)
        if not settings.card.enabled:
            return await self._send_text_or_forward(summary, text, stream_id, account_id=account_id)
        try:
            image = await self._renderer.render_png(
                self.ctx, summary, width=settings.card.width,
                dark=settings.card.theme == "沉静深色", show_source=settings.card.show_source,
            )
        except Exception as exc:
            self.ctx.logger.warning("省流卡片渲染失败：%s", type(exc).__name__)
            image = None
        if image:
            segments: list[dict[str, str]] = [{"type": "image", "content": image}]
            if settings.card.show_source_text and summary.source_url:
                segments.append({"type": "text", "content": f"来源：{summary.source_url}"})
            try:
                result = await self.ctx.send.hybrid(segments, stream_id, return_details=True)
            except Exception as exc:
                self.ctx.logger.warning("省流卡片投递状态不明：%s", type(exc).__name__)
                return False, ""
            delivered = result is True or (isinstance(result, dict) and result.get("sent") is True)
            if delivered:
                return True, text
        return await self._send_text_or_forward(summary, text, stream_id, account_id=account_id)

    @property
    def _renderer(self):
        if not hasattr(self, "__renderer"):
            if __package__:
                from .tldr_core.renderer import CardRenderer
            else:
                from tldr_core.renderer import CardRenderer
            self.__renderer = CardRenderer()
        return self.__renderer

    @Command("shengliu", description="长内容省流助手（支持 /省流 或 @机器人 省流）", pattern=COMMAND_PATTERN)
    async def handle_tldr(
        self, stream_id: str = "", matched_groups: dict[str, str | None] | None = None, **kwargs: object
    ) -> tuple[bool, str, int]:
        settings = cast(TldrConfig, self.config)
        if not settings.plugin.enabled or not settings.trigger.command_enabled or not stream_id:
            return False, "", 0
        raw_text = str(kwargs.get("text") or "")
        message = kwargs.get("message")
        if not isinstance(message, dict):
            message = {}
        message_info = message.get("message_info")
        if not isinstance(message_info, dict):
            message_info = {}
        group_info = message.get("group_info")
        nested_group_info = message_info.get("group_info")
        group_id = str(
            kwargs.get("group_id") or message.get("group_id")
            or (group_info.get("group_id") if isinstance(group_info, dict) else "")
            or (nested_group_info.get("group_id") if isinstance(nested_group_info, dict) else "") or ""
        )
        if group_id and not raw_text.lstrip().startswith("/"):
            raw_message = message.get("raw_message", kwargs.get("raw_message", ""))
            mentioned = bool(message.get("is_at") or message.get("is_mentioned") or kwargs.get("is_at") or kwargs.get("is_mentioned") or raw_text.lstrip().startswith("@"))
            if isinstance(raw_message, str):
                mentioned = mentioned or "type='at'" in raw_message or 'type="at"' in raw_message or "AtComponent" in raw_message
            elif isinstance(raw_message, (list, tuple)):
                mentioned = mentioned or any(isinstance(item, dict) and item.get("type") == "at" for item in raw_message)
            if not mentioned:
                return False, "", 0
        target = ((matched_groups or {}).get("target") or "").strip()
        command = target.strip()
        if command in {"登录", "扫码登录", "退出登录", "登录状态"}:
            user_info = kwargs.get("user_info") if isinstance(kwargs.get("user_info"), dict) else {}
            user_id = str(user_info.get("user_id") or kwargs.get("user_id") or "")
            is_admin = bool(kwargs.get("is_local_operator")) or user_id in {str(item) for item in settings.trigger.admin_users}
            if command == "登录状态":
                credential, source = resolve_bilibili_credential(self.ctx.paths.data_dir, share_bilibili_login=settings.sources.bilibili_share_login, manual_sessdata=settings.sources.bilibili_sessdata)
                label = {"own_qr": "本插件扫码登录", "shared_bilibili": "共用 Bilibili 插件登录", "manual_config": "手动 SESSDATA", "anonymous": "未登录"}.get(source, "未登录")
                reply = f"B 站登录状态：{label}" if credential else "B 站登录状态：未登录"
                sent = await self.ctx.send.text(reply, stream_id)
                return bool(sent), reply if sent else "", 2 if sent else 0
            if not is_admin:
                reply = "仅插件管理员可执行此命令。"
                sent = await self.ctx.send.text(reply, stream_id)
                return bool(sent), reply if sent else "", 2 if sent else 0
            if group_id:
                reply = "登录管理命令仅支持私聊。"
                sent = await self.ctx.send.text(reply, stream_id)
                return bool(sent), reply if sent else "", 2 if sent else 0
            if command == "退出登录":
                if self._login_task and not self._login_task.done():
                    self._login_task.cancel()
                    await asyncio.gather(self._login_task, return_exceptions=True)
                BiliCredentialStore(self.ctx.paths.data_dir).clear()
                self._clear_login_cache()
                _, remaining_source = resolve_bilibili_credential(self.ctx.paths.data_dir, share_bilibili_login=settings.sources.bilibili_share_login)
                reply = "已清除本插件扫码登录凭据。" + ("仍存在共用的 Bilibili 插件登录态。" if remaining_source == "shared_bilibili" else "未发现共用的 Bilibili 插件登录态。")
                if settings.sources.bilibili_sessdata.strip():
                    reply += "仍保留手动配置的 SESSDATA。"
                sent = await self.ctx.send.text(reply, stream_id)
                return bool(sent), reply if sent else "", 2 if sent else 0
            async with self._login_lock:
                if self._login_task and not self._login_task.done():
                    reply = "扫码登录正在进行，请稍候。"
                else:
                    self._login_task = asyncio.create_task(self._login_worker(stream_id))
                    reply = "正在生成 B 站登录二维码……"
                sent = await self.ctx.send.text(reply, stream_id)
                return bool(sent), reply if sent else "", 2 if sent else 0
        if not target:
            sent = await self.ctx.send.text(HELP_TEXT, stream_id)
            return bool(sent), HELP_TEXT if sent else "", 2 if sent else 0
        try:
            summary = await self._run(target, stream_id, group_id=group_id)
            account_id = str(
                kwargs.get("account_id") or message.get("account_id")
                or message_info.get("account_id") or ""
            )
            sent, reply = await self._send_summary(summary, stream_id, account_id=account_id)
            return (True, reply, 2) if sent else (False, "", 0)
        except RateLimited:
            return False, "", 0
        except TldrError as err:
            self.ctx.logger.warning("省流请求失败：%s", err.log_fields())
            sent = await self.ctx.send.text(err.user_message, stream_id)
            return bool(sent), err.user_message if sent else "", 2 if sent else 0

    @HookHandler("chat.receive.after_process", name="tldr_auto_link", mode=HookMode.OBSERVE)
    async def tldr_auto_link(self, message=None, **kwargs):
        settings = cast(TldrConfig, self.config)
        if not settings.plugin.enabled or not settings.trigger.auto_link_enabled or not isinstance(message, dict):
            return
        info = message.get("message_info") or {}
        user_info = message.get("user_info") or (info.get("user_info") if isinstance(info, dict) else {}) or {}
        user_id = str(user_info.get("user_id") or message.get("user_id") or "") if isinstance(user_info, dict) else ""
        account_id = str(message.get("account_id") or "")
        if account_id and user_id == account_id:
            return
        processed = str(message.get("processed_plain_text") or "")
        stripped = re.sub(r"^@\S+\s+", "", processed.lstrip())
        if message.get("is_notify") or message.get("is_command") or re.fullmatch(COMMAND_PATTERN, processed) or re.fullmatch(COMMAND_PATTERN, stripped):
            return
        task = asyncio.create_task(self._auto_link_worker(message, settings, info, user_id, account_id))
        self._auto_tasks.add(task)
        task.add_done_callback(self._auto_tasks.discard)

    async def _auto_link_worker(self, message, settings, info, user_id, account_id):
        target = extract_auto_link_target(message)
        if not target:
            return
        try:
            route = route_target(target, settings.sources)
            if route.source_type is SourceType.CHAT: return
            if route.source_type is SourceType.BILIBILI and not settings.trigger.auto_link_bilibili: return
            if route.source_type is SourceType.WECHAT and not settings.trigger.auto_link_wechat: return
            if route.source_type is SourceType.TIEBA and not settings.trigger.auto_link_tieba: return
            if route.source_type is SourceType.WEIBO and not settings.trigger.auto_link_weibo: return
            if route.source_type is SourceType.NGA and not settings.trigger.auto_link_nga: return
            if route.source_type is SourceType.XIAOHEIHE and not settings.trigger.auto_link_xiaoheihe: return
            if route.source_type is SourceType.XIAOHONGSHU and not settings.trigger.auto_link_xiaohongshu: return
            if route.source_type is SourceType.GITHUB and not settings.trigger.auto_link_github: return
            if route.source_type is SourceType.WEB and not settings.trigger.auto_link_web: return
            group_info = message.get("group_info") or (info.get("group_info") if isinstance(info, dict) else {}) or {}
            group_id = str(group_info.get("group_id") or message.get("group_id") or "") if isinstance(group_info, dict) else ""
            stream_id=str(message.get("session_id") or message.get("stream_id") or "")
            if not stream_id and hasattr(self.ctx, "chat") and hasattr(self.ctx.chat, "open_session"):
                opened = await self.ctx.chat.open_session(
                    str(message.get("platform") or "qq"), "group" if group_id else "private",
                    user_id=user_id, group_id=group_id, account_id=account_id,
                    scope=str(message.get("scope") or ""),
                )
                if isinstance(opened, dict):
                    stream = opened.get("stream") if isinstance(opened.get("stream"), dict) else opened
                    stream_id = str(stream.get("stream_id") or stream.get("session_id") or "")
            if not stream_id:
                return
            msg_id = str(message.get("message_id") or "")
            if msg_id and not self._auto_seen.remember_once((stream_id, msg_id), True, ttl_seconds=300):
                return
            await self._send_summary(await self._run(target, stream_id), stream_id, account_id=account_id)
        except TldrError as err:
            self.ctx.logger.info("auto link skipped: %s",err.log_fields())
        except Exception as err:
            self.ctx.logger.info("auto link skipped: %s",type(err).__name__)

    @Tool(
        "summarize_content",
        description="归纳公开链接、B 站视频或专栏编号、当前授权群聊。",
        parameters=[ToolParameterInfo(name="target", param_type=ToolParamType.STRING, description="公开链接、BV/AV/cv 编号或 chat。", required=True)],
    )
    async def summarize_content(self, target: str, **kwargs: object) -> dict[str, object]:
        settings = cast(TldrConfig, self.config)
        if not settings.plugin.enabled or not settings.trigger.tool_enabled:
            return {"success": False, "code": "PERMISSION_DENIED", "message": "省流模型工具未启用。"}
        stream_id = str(kwargs.get("stream_id") or kwargs.get("chat_id") or "")
        group_id = str(kwargs.get("group_id") or "")
        try:
            summary = await self._run(target, stream_id, group_id=group_id)
            return {"success": True, "message": format_summary(summary), "summary": summary.model_dump(mode="json")}
        except RateLimited:
            return {"success": False, "status": "cooldown", "message": "相同目标请求过于频繁，请稍后再试。"}
        except TldrError as err:
            return {"success": False, "code": err.code.value, "message": err.user_message}


def create_plugin() -> TldrPlugin:
    return TldrPlugin()
