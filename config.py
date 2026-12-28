from typing import Literal
from urllib.parse import urlsplit

from maibot_sdk import Field, PluginConfigBase
from pydantic import model_validator


class PluginSettings(PluginConfigBase):
    """控制插件总开关和配置格式版本。"""

    __ui_label__ = "基础设置"
    __ui_order__ = 0

    enabled: bool = Field(
        default=True, description="启用省流助手入口。", json_schema_extra={"label": "启用插件"}
    )
    config_version: str = Field(
        default="1.0.0",
        description="由插件维护的配置格式版本，请勿手动修改。",
        json_schema_extra={"label": "配置版本", "disabled": True},
    )


class TriggerSettings(PluginConfigBase):
    """设置主动触发入口和一期计划采用的执行限额。"""

    __ui_label__ = "触发与限流"
    __ui_order__ = 1

    command_enabled: bool = Field(
        default=True, description="允许通过省流命令使用入口。", json_schema_extra={"label": "启用命令入口"}
    )
    tool_enabled: bool = Field(
        default=False, description="允许模型调用省流工具，默认关闭。", json_schema_extra={"label": "启用模型工具"}
    )
    cooldown_seconds: int = Field(
        default=30, ge=0, le=3600,
        description="同一会话重复请求的冷却时间，零表示不冷却。",
        json_schema_extra={"label": "重复请求冷却（秒）"},
    )
    cache_ttl_seconds: int = Field(
        default=600, ge=0, le=86400,
        description="公开来源摘要的内存缓存时长，零表示不缓存。",
        json_schema_extra={"label": "公开摘要缓存时长（秒）"},
    )
    max_concurrent: int = Field(
        default=1, ge=1, le=2,
        description="每个插件进程同时处理的摘要任务上限。",
        json_schema_extra={"label": "同时执行任务上限"},
    )
    admin_users: list[str] = Field(
        default_factory=list,
        description="允许在私聊执行 /省流 登录、/省流 退出登录和 /省流 状态的管理员 QQ 号。",
        json_schema_extra={"label": "插件管理员"},
    )


    auto_link_enabled: bool = Field(default=True, description="是否启用群聊与私聊中的自动链接省流。", json_schema_extra={"label": "启用自动链接省流"})
    auto_link_allowed_groups: list[str] = Field(
        default_factory=list, description="允许自动链接省流的 QQ 群号（也兼容聊天流标识）；留空表示所有群聊默认生效，不影响私聊和手动 /省流。",
        json_schema_extra={"label": "自动省流生效群号（留空全部）", "hint": "留空则所有群聊均可自动省流；填写 QQ 群号后仅在指定群生效。"},
    )
    auto_link_group_cooldown_seconds: int = Field(
        default=15, ge=0, le=3600, description="同一群聊内两次自动链接省流的最短间隔（秒），0 表示不限制；不影响私聊和手动 /省流。",
        json_schema_extra={"label": "同群自动省流间隔（秒）"},
    )
    auto_link_web_blacklist: list[str] = Field(
        default_factory=list, description="群聊自动省流跳过的普通网页域名及其子域名（例如 example.com）；不影响私聊和手动 /省流。",
        json_schema_extra={"label": "自动省流忽略网页域名", "hint": "每项填写域名（如 baidu.com），群聊自动省流时跳过该域名及其子域名。"},
    )
    auto_link_bilibili: bool = Field(default=True, description="是否自动处理哔哩哔哩视频、专栏、图文动态与小程序分享链接。", json_schema_extra={"label": "自动省流 B 站与小程序"})
    auto_link_wechat: bool = Field(default=True, description="是否自动处理微信公众号文章链接。", json_schema_extra={"label": "自动省流微信公众号"})
    auto_link_tieba: bool = Field(default=True, description="是否自动处理百度贴吧帖子链接。", json_schema_extra={"label": "自动省流百度贴吧"})
    auto_link_weibo: bool = Field(default=True, description="是否自动处理微博正文、分享和头条文章链接。", json_schema_extra={"label": "自动省流微博"})
    auto_link_nga: bool = Field(default=True, description="是否自动处理 NGA 论坛帖子链接。", json_schema_extra={"label": "自动省流 NGA 帖子"})
    auto_link_xiaoheihe: bool = Field(default=True, description="是否自动处理小黑盒帖子和分享链接。", json_schema_extra={"label": "自动省流小黑盒帖子"})
    auto_link_xiaohongshu: bool = Field(default=True, description="是否自动处理小红书笔记和分享短链。", json_schema_extra={"label": "自动省流小红书笔记"})
    auto_link_github: bool = Field(default=True, description="是否自动处理 GitHub 仓库链接。", json_schema_extra={"label": "自动省流 GitHub 仓库"})
    auto_link_web: bool = Field(default=True, description="是否自动处理普通网页链接。", json_schema_extra={"label": "自动省流普通网页"})


class SourceSettings(PluginConfigBase):
    """控制一期的公开内容来源和独立授权的群聊来源。"""

    __ui_label__ = "数据源开关"
    __ui_order__ = 2
    model_config = {"hide_input_in_errors": True}

    bilibili_enabled: bool = Field(
        default=True, description="允许处理哔哩哔哩视频、专栏和图文动态。",
        json_schema_extra={"label": "启用哔哩哔哩"},
    )
    bilibili_share_login: bool = Field(
        default=True, description="共用同级 Bilibili 插件的登录状态。",
        json_schema_extra={"label": "共用 Bilibili 插件登录状态"},
    )
    bilibili_sessdata: str = Field(
        default="", description="可选的 B 站 SESSDATA；优先级低于扫码和共用登录状态。",
        json_schema_extra={"label": "B 站 SESSDATA（可选）", "x-widget": "password"},
    )
    wechat_enabled: bool = Field(default=True, description="允许读取微信公众号公开文章。", json_schema_extra={"label": "启用微信公众号"})
    tieba_enabled: bool = Field(default=True, description="允许读取百度贴吧主楼和精选回复。", json_schema_extra={"label": "启用百度贴吧"})
    weibo_enabled: bool = Field(default=True, description="允许读取微博正文、转发和头条文章。", json_schema_extra={"label": "启用微博"})
    weibo_cookie: str = Field(
        default="", max_length=2048, repr=False,
        description="留空默认免登录读取公开微博与头条文章，填写自己的微博 Cookie 可提升风控时的成功率。",
        json_schema_extra={"label": "微博 Cookie（可选）", "x-widget": "password", "placeholder": "留空即可免登录读取公开微博"},
    )
    nga_enabled: bool = Field(default=True, description="允许读取 NGA 公开版块帖子与楼层链接。", json_schema_extra={"label": "启用 NGA 帖子"})
    nga_cookie: str = Field(
        default="", max_length=2048, repr=False,
        description="可选的 NGA 网页 Cookie（如 ngaPassportUid=...; ngaPassportCid=...）；留空默认免登录读取公开版块，填写后可读取水区等需登录版块。",
        json_schema_extra={"label": "NGA Cookie（可选）", "x-widget": "password", "placeholder": "留空即可免登录读取公开版块"},
    )
    xiaoheihe_enabled: bool = Field(
        default=True, description="允许读取小黑盒公开帖子与资讯链接。",
        json_schema_extra={"label": "启用小黑盒帖子"},
    )
    xiaoheihe_token: str = Field(
        default="", max_length=512, repr=False,
        description="可选的小黑盒 x_xhh_tokenid Cookie；留空默认免登录读取正文，填写后可尝试补充热门评论。",
        json_schema_extra={"label": "小黑盒 Token（可选）", "x-widget": "password", "placeholder": "留空即可免登录读取帖子正文"},
    )
    xiaohongshu_enabled: bool = Field(
        default=True, description="允许读取小红书公开笔记与分享链接。",
        json_schema_extra={"label": "启用小红书笔记"},
    )
    xiaohongshu_cookie: str = Field(
        default="", max_length=2048, repr=False,
        description="可选的小红书网页 Cookie；留空默认免登录读取带分享令牌的公开笔记，填写后可提升无令牌或风控链接的成功率。",
        json_schema_extra={"label": "小红书 Cookie（可选）", "x-widget": "password", "placeholder": "留空即可免登录读取分享笔记"},
    )
    web_enabled: bool = Field(
        default=True, description="允许抽取公开网页的正文。", json_schema_extra={"label": "启用通用网页"}
    )
    github_enabled: bool = Field(
        default=True, description="允许读取公开仓库的说明、语言构成和正式发布信息。",
        json_schema_extra={"label": "启用 GitHub 仓库"},
    )
    chat_enabled: bool = Field(
        default=False, description="仅在已获同意的群聊中启用摘要，默认关闭。",
        json_schema_extra={"label": "启用群聊爬楼"},
    )
    chat_allowed_streams: list[str] = Field(
        default_factory=list, description="允许执行 /省流 群聊 的 QQ 群号白名单（也兼容宿主聊天流标识），留空则禁止所有群聊。",
        json_schema_extra={"label": "群聊白名单（QQ 群号）", "hint": "直接填写 QQ 群号即可（例如 123456789），兼容原有聊天流标识。"},
    )
    chat_message_limit: int = Field(
        default=80, ge=1, le=300, description="一次群聊归纳最多读取的消息数。",
        json_schema_extra={"label": "群聊消息上限（条）"},
    )
    chat_window_minutes: int = Field(
        default=60, ge=1, le=1440, description="一次群聊归纳最多回溯的时间。",
        json_schema_extra={"label": "群聊回溯上限（分钟）"},
    )


class NetworkSettings(PluginConfigBase):
    """设置公开来源请求的代理、超时和重试策略。"""

    __ui_label__ = "网络与代理"
    __ui_order__ = 3
    model_config = {"hide_input_in_errors": True}

    proxy_url: str = Field(
        default="", max_length=512, repr=False,
        description="可选的 HTTP/HTTPS 代理地址，留空不启用。仅在直连超时或连接失败时自动切换使用。",
        json_schema_extra={
            "label": "代理地址", "placeholder": "例如：http://127.0.0.1:7890",
            "hint": "支持 http:// 或 https:// 代理，如 Clash 或 v2rayN 的 HTTP 代理端口。",
        },
    )
    timeout_seconds: int = Field(
        default=10, ge=2, le=120,
        description="单次网络请求的超时上限。直连超时且已配置代理时，自动改用代理重试。",
        json_schema_extra={"label": "请求超时（秒）", "placeholder": "默认 10 秒", "hint": "可设置为 2 至 120 秒。"},
    )
    retry_count: int = Field(
        default=2, ge=0, le=5,
        description="超时或临时网络异常后的最大重试次数，不含首次请求，默认 2 次。",
        json_schema_extra={"label": "失败重试次数", "placeholder": "默认 2 次", "hint": "可设置为 0 至 5 次，0 表示不重试。"},
    )

    @model_validator(mode="after")
    def validate_proxy(self) -> "NetworkSettings":
        proxy = self.proxy_url.strip()
        if proxy:
            try:
                parsed = urlsplit(proxy)
                port = parsed.port
            except ValueError:
                raise ValueError("代理地址的主机名或端口无效") from None
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or any(
                char.isspace() for char in parsed.hostname
            ):
                raise ValueError("代理地址必须使用 http:// 或 https:// 并包含有效主机名")
            if port == 0 or parsed.netloc.endswith(":"):
                raise ValueError("代理地址的端口必须在 1 至 65535 之间")
        object.__setattr__(self, "proxy_url", proxy)
        return self


class SummarySettings(PluginConfigBase):
    """配置宿主模型路由、摘要提示和内容预算。"""

    __ui_label__ = "摘要模型与提示词"
    __ui_order__ = 4

    task_name: str = Field(
        default="utils", max_length=128, description="复用宿主配置中的模型任务，留空使用宿主默认路由。",
        json_schema_extra={"label": "模型任务", "placeholder": "留空使用宿主默认路由"},
    )
    model_name: str = Field(
        default="", max_length=128, description="可选，填写宿主模型配置中的名称以直选模型。",
        json_schema_extra={"label": "指定模型", "hint": "填写宿主中定义的名称，不需要填写接口密钥。"},
    )
    prompt: str = Field(
        default="", max_length=2000, description="留空使用默认提示；自定义内容只追加为摘要偏好。",
        json_schema_extra={"label": "摘要提示词", "x-widget": "textarea", "rows": 5,
                           "placeholder": "例如：优先归纳结论、行动项和未决问题。"},
    )
    chunk_chars: int = Field(
        default=3500, ge=500, le=16000, description="分块时每块的字符预算，实际调用还需核对模型上下文上限。",
        json_schema_extra={"label": "分块字符预算"},
    )
    chunk_overlap_chars: int = Field(
        default=200, ge=0, le=1000, description="相邻内容块允许重复的字符数，须小于分块字符预算。",
        json_schema_extra={"label": "相邻块重叠字符数"},
    )
    max_chunks: int = Field(
        default=8, ge=1, le=24, description="每次摘要最多处理的内容块数，超出时须标明覆盖不足。",
        json_schema_extra={"label": "内容块上限"},
    )
    auto_max_chunks: int = Field(
        default=2, ge=1, le=24, description="自动链接省流时最多处理的内容块数（用于控制长文自动触发的响应速度与模型开销），不影响手动 /省流。",
        json_schema_extra={"label": "自动省流内容块上限"},
    )
    max_output_tokens: int = Field(
        default=1500, ge=128, le=4096, description="最终摘要生成的输出词元预算。",
        json_schema_extra={"label": "输出词元上限"},
    )

    @model_validator(mode="after")
    def validate_overlap(self) -> "SummarySettings":
        if self.chunk_overlap_chars >= self.chunk_chars:
            raise ValueError("相邻块重叠字符数必须小于分块字符预算")
        return self


class CardSettings(PluginConfigBase):
    """设置摘要图片的外观，渲染不可用时由调用方回退到文字。"""

    __ui_label__ = "卡片输出样式"
    __ui_order__ = 5

    enabled: bool = Field(
        default=True, description="在支持图片的命令会话中优先考虑发送图片卡片。",
        json_schema_extra={"label": "启用图片卡片"},
    )
    min_card_chars: int = Field(
        default=0, ge=0, le=1000, description="摘要正文少于该字数时直接发纯文本、不渲染大卡片；设为 0 表示始终优先发卡片。",
        json_schema_extra={"label": "卡片最小字数阈值（字）", "hint": "设为 0 始终发卡片；例如设为 120 时，短摘要直接发文字更省屏。"},
    )
    theme: Literal["清爽浅色", "沉静深色"] = Field(
        default="清爽浅色", description="选择卡片的背景和文字配色。", json_schema_extra={"label": "卡片主题"}
    )
    width: int = Field(
        default=720, ge=360, le=1200, description="卡片渲染视口宽度，以像素计。",
        json_schema_extra={"label": "卡片宽度（像素）"},
    )
    show_source: bool = Field(
        default=True, description="在图片卡片底部显示公开原文链接。",
        json_schema_extra={"label": "卡片内显示来源链接"},
    )
    show_source_text: bool = Field(
        default=True,
        description="在发送消息末尾附带「来源：链接」文字；关闭后卡片模式仅发图片，纯文本模式也不附带来源行。",
        json_schema_extra={"label": "消息末尾附带来源文字"},
    )
    forward_long_text: bool = Field(
        default=True, description="纯文本摘要或卡片降级为文字时，若字数超过阈值则改用合并转发消息发送（不支持转发的平台自动回退为普通文字）。",
        json_schema_extra={"label": "长文本改用合并转发"},
    )
    forward_threshold_chars: int = Field(
        default=200, ge=50, le=2000, description="触发合并转发的文字长度阈值（字）；仅在开启「长文本改用合并转发」时生效。",
        json_schema_extra={"label": "合并转发字数阈值（字）"},
    )


class TldrConfig(PluginConfigBase):
    """省流助手的完整配置。"""

    model_config = {"hide_input_in_errors": True}

    plugin: PluginSettings = Field(
        default_factory=PluginSettings, description="插件开关和配置版本。", json_schema_extra={"label": "基础设置"}
    )
    trigger: TriggerSettings = Field(
        default_factory=TriggerSettings, description="触发入口和执行限额。", json_schema_extra={"label": "触发与限流"}
    )
    sources: SourceSettings = Field(
        default_factory=SourceSettings, description="来源开关和群聊访问范围。", json_schema_extra={"label": "数据源开关"}
    )
    network: NetworkSettings = Field(
        default_factory=NetworkSettings, description="公开来源的代理、请求超时与失败重试。",
        json_schema_extra={"label": "网络与代理"},
    )
    summary: SummarySettings = Field(
        default_factory=SummarySettings, description="模型、提示和内容预算。",
        json_schema_extra={"label": "摘要模型与提示词"},
    )
    card: CardSettings = Field(
        default_factory=CardSettings, description="图片卡片的外观和来源标注。",
        json_schema_extra={"label": "卡片输出样式"},
    )
