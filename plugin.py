from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from maibot_sdk import CONFIG_RELOAD_SCOPE_SELF, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

if __package__:
    from .config import TldrConfig
    from .tldr_core.cache import MemoryCache
    from .tldr_core.errors import RateLimited, TldrError, UnsupportedSource
    from .tldr_core.models import SummaryResult
    from .tldr_core.pipeline import SummaryMode, TldrPipeline
    from .tldr_core.extractors import ChatExtractor
    from .tldr_core.auto_link import extract_auto_link_target, ignored_domains, quoted_target, quoted_text, reply_id
    from .tldr_core.models import SourceType
    from .tldr_core.router import Route, route_target
    from .tldr_core.bili_auth import BiliCredentialStore, BiliLoginError, BiliQrLoginClient, resolve_bilibili_credential
else:
    from config import TldrConfig
    from tldr_core.cache import MemoryCache
    from tldr_core.errors import RateLimited, TldrError, UnsupportedSource
    from tldr_core.models import SummaryResult
    from tldr_core.pipeline import SummaryMode, TldrPipeline
    from tldr_core.extractors import ChatExtractor
    from tldr_core.auto_link import extract_auto_link_target, ignored_domains, quoted_target, quoted_text, reply_id
    from tldr_core.models import SourceType
    from tldr_core.router import Route, route_target
    from tldr_core.bili_auth import BiliCredentialStore, BiliLoginError, BiliQrLoginClient, resolve_bilibili_credential


_HOST_REPLY = (
    r"(?>\[回复了(?:一条消息，但原消息已无法访问|(?>[^\r\n]{1,128}?的消息: )(?s:.*))\])\s++"
)
_MENTION = r"@\S++\s++"
COMMAND_PATTERN = (
    rf"\A\s*+(?:{_HOST_REPLY}(?:{_MENTION})?)?"
    r"/?省流(?:[^\S\r\n]++(?P<target>\S[^\r\n]*+))?\s*+\Z"
)
HELP_TEXT = "用法：/省流 链接、BV/AV 视频编号、cv 专栏编号，或 /省流 群聊；也可回复包含链接或长文的消息并发送 /省流。管理员可私聊 /省流 登录 或 /省流 状态。"
QUOTE_MISSING = "未在近期消息中找到被引用内容，或引用消息不包含可省流的链接或长文本。"
HISTORY_UNAVAILABLE = "无法读取历史消息，请稍后再试或直接发送 /省流 链接。"


def _command_body(text: str) -> tuple[str, bool]:
    text, leading = re.subn(r"\A" + _MENTION, "", text.lstrip(), count=1)
    text, quoted = re.subn(r"\A" + _HOST_REPLY, "", text, count=1)
    if quoted:
        text, trailing = re.subn(r"\A" + _MENTION, "", text, count=1)
        return text, bool(leading or trailing)
    return text, bool(leading)


def _auto_allowed(settings: TldrConfig, route: Route, group_id: str, stream_id: str = "") -> bool:
    trigger = settings.trigger
    if not settings.plugin.enabled or not trigger.auto_link_enabled or route.source_type is SourceType.CHAT:
        return False
    source = route.source_type.value
    if not getattr(settings.sources, f"{source}_enabled") or not getattr(trigger, f"auto_link_{source}"):
        return False
    if group_id:
        allowed = trigger.auto_link_allowed_groups
        if stream_id and allowed and not any(item.strip() in {group_id, stream_id} for item in allowed):
            return False
        if route.source_type is SourceType.WEB:
            host = (urlsplit(route.target).hostname or "").lower().strip(".")
            domains = ignored_domains(trigger.auto_link_web_blacklist)
            if any(host == domain or host.endswith("." + domain) for domain in domains):
                return False
    return True


def _version() -> str:
    try:
        version = json.loads(Path(__file__).with_name("_manifest.json").read_text(encoding="utf-8"))["version"]
        if isinstance(version, str) and re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
            return version
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return "0.1.10"


def _proxy_status(proxy: str) -> str:
    if not proxy.strip():
        return "未配置（直连）"
    try:
        parsed = urlsplit(proxy)
        host = parsed.hostname or ""
        if "@" in parsed.path + parsed.query + parsed.fragment:
            return "已配置"
        if parsed.scheme not in {"http", "https"} or not re.fullmatch(r"[a-zA-Z0-9.:-]+", host):
            return "已配置"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return "已配置"
    if ":" in host:
        host = f"[{host}]"
    return f"已配置（{parsed.scheme}://{host}:{port}）"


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
        self._auto_group_cooldown: MemoryCache[bool] = MemoryCache(max_entries=512)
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
        self._auto_group_cooldown.clear()
        if self.pipeline is not None:
            self.pipeline.cancel()
        self.cache.clear()

    async def on_config_update(self, scope: str, config_data: dict[str, object], version: str) -> None:
        if scope == CONFIG_RELOAD_SCOPE_SELF:
            for task in tuple(self._auto_tasks):
                task.cancel()
            self._auto_group_cooldown.clear()
            pipeline = self._get_pipeline()
            pipeline.config_generation += 1
            pipeline.clear()
            self.cache.clear()
            self.ctx.logger.info("省流助手配置已更新：版本 %s", version)

    async def _run(
        self, target: str, stream_id: str, *, group_id: str = "", mode: SummaryMode = "manual",
    ) -> SummaryResult:
        return await self._get_pipeline().process(self.ctx, target, stream_id, group_id=group_id, mode=mode)

    async def _reply(self, text: str, stream_id: str) -> tuple[bool, str, int]:
        sent = await self.ctx.send.text(text, stream_id)
        return (True, text, 2) if sent else (False, "", 0)

    async def _summarize_quote(self, stream_id: str, group_id: str, reply_to: str) -> SummaryResult | str:
        get_recent = getattr(getattr(self.ctx, "message", None), "get_recent", None)
        if not callable(get_recent):
            return HISTORY_UNAVAILABLE
        try:
            recent = await get_recent(stream_id, 50)
        except Exception:
            return HISTORY_UNAVAILABLE
        if not isinstance(recent, list):
            return HISTORY_UNAVAILABLE
        for quoted in recent:
            if not isinstance(quoted, dict):
                continue
            info = quoted.get("message_info")
            nested_id = info.get("message_id") if isinstance(info, dict) else None
            ids = (quoted.get("message_id"), nested_id)
            if not any(str(value).strip() == reply_to for value in ids if value is not None):
                continue
            text = ChatExtractor._text(quoted)
            if not text:
                for key in ("text", "message", "raw_message"):
                    if isinstance(quoted.get(key), str) and quoted[key].strip():
                        text = quoted[key].strip()
                        break
            target = quoted_target(quoted, text)
            if target:
                try:
                    return await self._run(target, stream_id, group_id=group_id)
                except UnsupportedSource as err:
                    if err.stage != "route":
                        raise
            try:
                redacted = ChatExtractor._redact(quoted_text(quoted, text)).strip()
            except ValueError:
                return QUOTE_MISSING
            if len(redacted) >= 60:
                return await self._get_pipeline().summarize_text(
                    self.ctx, title="引用消息省流", text=redacted, source_key=f"quote:{stream_id}:{reply_to}",
                )
            break
        return QUOTE_MISSING

    def _clear_login_cache(self) -> None:
        self.cache.clear()
        if self.pipeline is not None:
            self.pipeline.config_generation += 1
            self.pipeline.clear()

    def _login_status(self, settings: TldrConfig) -> str:
        credential, source = resolve_bilibili_credential(
            getattr(getattr(self.ctx, "paths", None), "data_dir", None),
            share_bilibili_login=settings.sources.bilibili_share_login,
            manual_sessdata=settings.sources.bilibili_sessdata,
        )
        labels = {"own_qr": "本插件扫码登录", "shared_bilibili": "共用 Bilibili 插件登录", "manual_config": "手动 SESSDATA"}
        return labels.get(source, "未登录") if credential else "未登录"

    def _status_report(self, settings: TldrConfig) -> str:
        def switch(enabled: bool) -> str:
            return "开启" if enabled else "关闭"

        def configured(value: str) -> str:
            return "已配置" if value.strip() else "未配置"

        trigger, sources, network, card = settings.trigger, settings.sources, settings.network, settings.card
        platforms = {
            "B 站": sources.bilibili_enabled, "微信公众号": sources.wechat_enabled,
            "百度贴吧": sources.tieba_enabled, "微博": sources.weibo_enabled, "NGA": sources.nga_enabled,
            "小黑盒": sources.xiaoheihe_enabled, "小红书": sources.xiaohongshu_enabled,
            "GitHub": sources.github_enabled, "通用网页": sources.web_enabled, "群聊爬楼": sources.chat_enabled,
        }
        groups = {item.strip() for item in trigger.auto_link_allowed_groups if item.strip()}
        domains = ignored_domains(trigger.auto_link_web_blacklist)
        return "\n".join([
            f"省流助手 v{_version()} 状态自检",
            f"总开关：{switch(settings.plugin.enabled)}｜命令：{switch(trigger.command_enabled)}｜工具：{switch(trigger.tool_enabled)}",
            "【数据源】", "、".join(f"{name}：{switch(enabled)}" for name, enabled in platforms.items()),
            "【凭据】", f"B 站登录状态：{self._login_status(settings)}",
            f"小黑盒 Token：{configured(sources.xiaoheihe_token)}｜小红书 Cookie：{configured(sources.xiaohongshu_cookie)}",
            f"NGA Cookie：{configured(sources.nga_cookie)}｜微博 Cookie：{configured(sources.weibo_cookie)}",
            "【网络】", f"代理：{_proxy_status(network.proxy_url)}｜超时：{network.timeout_seconds} 秒｜重试：{network.retry_count} 次",
            "【自动省流与输出】", f"自动链接：{switch(trigger.auto_link_enabled)}｜同群间隔：{trigger.auto_link_group_cooldown_seconds} 秒",
            f"允许群数：{len(groups)}｜忽略网页域名数：{len(domains)}｜自动内容块上限：{settings.summary.auto_max_chunks}",
            f"卡片：{switch(card.enabled)}｜卡片最小字数：{card.min_card_chars} 字",
            f"长文本合并转发：{switch(card.forward_long_text)}｜阈值：{card.forward_threshold_chars} 字",
        ])

    def _is_delivered(self, result: object, channel: str) -> bool:
        if not isinstance(result, dict):
            return result is True
        errors = result.get("post_delivery_errors")
        if isinstance(errors, (list, tuple, set)) and errors:
            self.ctx.logger.warning(f"{channel} 后置处理错误：{len(errors)} 项")
        return result.get("sent") is True

    async def _login_worker(self, stream_id: str) -> None:
        reply = "二维码已过期或登录超时，请重新执行 /省流 登录。"
        try:
            client = BiliQrLoginClient()
            qr = await client.generate_qrcode()
            sent = await self.ctx.send.hybrid([
                {"type": "image", "content": qr.image_b64},
                {"type": "text", "content": "请用 B 站客户端扫码确认，有效期 3 分钟。"},
            ], stream_id, return_details=True)
            if not self._is_delivered(sent, "send.hybrid 登录二维码"):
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
                if self._is_delivered(result, "send.forward 合并转发"):
                    return True, text
                self.ctx.logger.warning("省流合并转发未送达，回退为普通文字")
        sent = await self.ctx.send.text(text, stream_id)
        return bool(sent), text if sent else ""

    async def _send_summary(self, summary: SummaryResult, stream_id: str, *, account_id: str = "") -> tuple[bool, str]:
        settings = cast(TldrConfig, self.config)
        text = format_summary(summary, show_source=settings.card.show_source_text)
        threshold = settings.card.min_card_chars
        if threshold > 0 and len(format_summary(summary, show_source=False)) < threshold:
            sent = await self.ctx.send.text(text, stream_id)
            return bool(sent), text if sent else ""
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
            if self._is_delivered(result, "send.hybrid 摘要卡片"):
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
        message = kwargs.get("message")
        if not isinstance(message, dict):
            message = {}
        raw_text = str(kwargs.get("text") or message.get("processed_plain_text") or "")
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
        body, prefixed_at = _command_body(raw_text)
        if group_id and not body.startswith("/"):
            raw_message = message.get("raw_message", kwargs.get("raw_message", ""))
            mentioned = bool(prefixed_at or message.get("is_at") or message.get("is_mentioned") or kwargs.get("is_at") or kwargs.get("is_mentioned"))
            if isinstance(raw_message, str):
                mentioned = mentioned or "type='at'" in raw_message or 'type="at"' in raw_message or "AtComponent" in raw_message
            elif isinstance(raw_message, (list, tuple)):
                mentioned = mentioned or any(isinstance(item, dict) and item.get("type") == "at" for item in raw_message)
            if not mentioned:
                return False, "", 0
        target = ((matched_groups or {}).get("target") or "").strip()
        command = target.strip()
        if command in {"登录", "扫码登录", "退出登录", "登录状态", "状态"}:
            user_info = kwargs.get("user_info") if isinstance(kwargs.get("user_info"), dict) else {}
            user_id = str(user_info.get("user_id") or kwargs.get("user_id") or "")
            is_admin = kwargs.get("is_local_operator") is True or (bool(user_id) and user_id in settings.trigger.admin_users)
            if command == "登录状态":
                return await self._reply(f"B 站登录状态：{self._login_status(settings)}", stream_id)
            if not is_admin:
                return await self._reply("仅插件管理员可执行此命令。", stream_id)
            if group_id:
                reply = "状态自检命令仅支持私聊。" if command == "状态" else "登录管理命令仅支持私聊。"
                return await self._reply(reply, stream_id)
            if command == "状态":
                return await self._reply(self._status_report(settings), stream_id)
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
        try:
            if target:
                summary = await self._run(target, stream_id, group_id=group_id)
            else:
                reply_to = reply_id(message, kwargs)
                if not reply_to:
                    return await self._reply(HELP_TEXT, stream_id)
                summary = await self._summarize_quote(stream_id, group_id, reply_to)
                if isinstance(summary, str):
                    return await self._reply(summary, stream_id)
            account_id = str(
                kwargs.get("account_id") or message.get("account_id")
                or message_info.get("account_id") or ""
            )
            sent, reply = await self._send_summary(summary, stream_id, account_id=account_id)
            return (True, reply, 2) if sent else (False, "", 0)
        except TldrError as err:
            if isinstance(err, RateLimited) and err.stage == "cooldown":
                return False, "", 0
            self.ctx.logger.warning("省流请求失败：%s", err.log_fields())
            return await self._reply(err.user_message, stream_id)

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
        body, _ = _command_body(processed)
        if message.get("is_notify") or message.get("is_command") or re.fullmatch(COMMAND_PATTERN, body):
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
            group_info = message.get("group_info") or (info.get("group_info") if isinstance(info, dict) else {}) or {}
            group_id = str(group_info.get("group_id") or message.get("group_id") or "") if isinstance(group_info, dict) else ""
            group_id = group_id.strip()
            stream_id = str(message.get("session_id") or message.get("stream_id") or "").strip()
            if not _auto_allowed(settings, route, group_id, stream_id):
                return
            if not stream_id and hasattr(self.ctx, "chat") and hasattr(self.ctx.chat, "open_session"):
                opened = await self.ctx.chat.open_session(
                    str(message.get("platform") or "qq"), "group" if group_id else "private",
                    user_id=user_id, group_id=group_id, account_id=account_id,
                    scope=str(message.get("scope") or ""),
                )
                if isinstance(opened, dict):
                    stream = opened.get("stream") if isinstance(opened.get("stream"), dict) else opened
                    stream_id = str(stream.get("stream_id") or stream.get("session_id") or "").strip()
                if not _auto_allowed(settings, route, group_id, stream_id):
                    return
            if not stream_id:
                return
            msg_id = str(message.get("message_id") or (info.get("message_id") if isinstance(info, dict) else "") or "")
            if msg_id and not self._auto_seen.remember_once((stream_id, msg_id), True, ttl_seconds=300):
                return
            interval = settings.trigger.auto_link_group_cooldown_seconds
            if group_id and interval > 0 and not self._auto_group_cooldown.remember_once(stream_id, True, ttl_seconds=interval):
                return
            summary = await self._run(target, stream_id, group_id=group_id, mode="auto")
            if not _auto_allowed(cast(TldrConfig, self.config), route, group_id, stream_id):
                return
            await self._send_summary(summary, stream_id, account_id=account_id)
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
        except TldrError as err:
            if isinstance(err, RateLimited) and err.stage == "cooldown":
                return {"success": False, "status": "cooldown", "message": "相同目标请求过于频繁，请稍后再试。"}
            return {"success": False, "code": err.code.value, "message": err.user_message}


def create_plugin() -> TldrPlugin:
    return TldrPlugin()
