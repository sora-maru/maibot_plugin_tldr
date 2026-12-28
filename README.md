# MaiBot 长内容省流助手

面向 MaiBot 的长内容摘要插件，支持公开来源抽取、结构化摘要和卡片/文本双重输出。

- 插件 ID：`github.sora-maru.tldr`
- 当前版本：`0.1.7`
- 适用环境：`MaiBot 1.4.8 – 1.5.x / 插件 SDK 2.23 – 2.24`

## 一、功能概览

- **微信公众号**：读取 `mp.weixin.qq.com/s` 文章；图片消息仅有描述时标注覆盖范围。
- **哔哩哔哩**：支持视频（BV/AV）、专栏（如 `/省流 cv12345`）、图文与动态，以及 `b23.tv`、`bili2233.cn` 短链和小程序。公开图文默认免登录，沿用 B 站开关和登录设置。
- **百度贴吧**：读取指定页的主楼和最多 8 条精选回复，支持分页与只看楼主。
- **微博**：免登录读取公开微博、长微博、转发和头条文章。遇到访问限制时可在「数据源开关」填写自己的微博 Cookie；仅在允许分享内容的会话启用。
- **NGA 玩家社区**：支持帖子、分页与指定楼层，如 `/省流 bbs.nga.cn/read.php?tid=48184672`。公开版块免登录；需登录的版块可在「数据源开关」填写 NGA Cookie。启用前请确认允许将摘要发到当前会话。
- **小黑盒**：支持帖子、资讯链接和 QQ 分享卡片。默认免登录读取正文和配图说明；可在「数据源开关」填写自己的 `x_xhh_tokenid`，尝试补充最多 5 条热门评论。遇到验证码或请求失败时改读公开正文。
- **小红书**：支持公开笔记、`xhslink.com` / `xhslink.cn` 短链和 QQ 分享卡片。默认免登录读取带分享令牌的笔记，最多附 5 条热评；视频仅归纳文字。无令牌或读取受限时，可在「数据源开关」填写自己的小红书网页 Cookie。
- **公开网页**：安全抓取公开网页正文，进行正文去噪并防 SSRF。
- **GitHub 公开仓库**：归纳仓库 README、主要语言和最新 Release。
- **授权群聊**：仅在已授权范围内抓取近期消息，归纳群聊话题、结论与待跟进事项。
- 摘要默认渲染为 PNG 图片卡片，渲染失败时回退为纯文本；长内容采用分块 Map–Reduce 摘要，并通过冷却与缓存减少重复请求和刷屏。

## 二、安装与配置

在「卡片输出样式」中可分别控制卡片和文字的来源链接。关闭图片或卡片降级时，超过 200 字的摘要默认按段落合并转发（QQ）；可关闭或调整阈值（50–2000 字）。平台不支持或转发失败时改发普通文字。

可在 MaiBot WebUI 的插件页直接上传 ZIP；也可以将插件目录解压到 `plugins/`。运行依赖：

- `aiohttp>=3.9,<4`
- `beautifulsoup4>=4.12,<5`

插件加载后，可在 WebUI 查看 6 组中文配置。默认开启命令和自动链接省流，默认关闭群聊爬楼与模型工具；模型调用复用宿主模型路由，无需额外填写密钥。默认输出词元上限为 `1500`。

「网络与代理」默认直连，单次请求超时 10 秒，失败最多重试 2 次（设为 0 则不重试）。代理地址留空即禁用；填写可信的 HTTP/HTTPS 代理后，直连超时或连接失败才切换代理，并记住代理访问成功的主机 10 分钟。

## 三、触发方式与命令

| 入口 | 用法与说明 |
| --- | --- |
| `/省流` | 查看命令用法。 |
| `/省流 <链接或BV/AV/cv编号>` | 摘要指定内容；可省略协议，如 `/省流 tieba.baidu.com/p/12345`。 |
| `@机器人 省流 <目标>` | 在提及机器人时，按目标内容执行摘要。 |
| `/省流 群聊` | 摘要当前已授权群聊的近期消息；需开启群聊爬楼并在白名单填写 QQ 群号，也兼容原有聊天流 ID。 |
| 自动链接与 B 站小程序省流 | 群聊和私聊均可触发；在「触发与限流」按平台开关。 |
| `summarize_content(target)` | 模型工具入口，默认关闭；开启后可供模型按需调用。 |

群聊内不响应既没有 `/` 前缀、又没有 `@机器人` 的裸词“省流”。

### B 站登录

默认只读共用同级 `github.sora-maru.bilibili` 插件登录态，支持旧版 `subscriptions.json`；也可关闭共用或手动配置 SESSDATA。凭据按“本插件扫码 → 共用 → 手动配置”选取，登录后即时生效。

- `/省流 登录`（或 `扫码登录`）：管理员私聊扫码；在“插件管理员”填写 QQ 号，本地操作员也可使用。
- `/省流 登录状态`：仅显示脱敏来源。
- `/省流 退出登录`：管理员私聊清除本插件凭据，不影响共用插件或手动配置。

有登录态时优先读取 AI 字幕，再尝试官方 AI 总结与章节大纲；均不可用才依据简介／评论并标注。扫码依赖 `qrcode`、`Pillow`，加密存储依赖 `pycryptodomex`（也兼容 `pycryptodome` / `cryptography`），均按需导入。凭据采用 AES-256-GCM，备份时须同时保留 `credential.key` 与 `credential.bin`；可用 base64 编码的 32 字节 `BILI_MASTER_KEY` 覆盖密钥。

## 四、排障与本地测试

<details>
<summary>常见问题与本地测试</summary>

- **群聊爬楼没有结果**：确认已开启群聊爬楼，且白名单包含当前 QQ 群号或聊天流 ID。白名单留空时禁止所有群聊。
- **B 站没有字幕**：插件会回退到视频简介或热评，并在摘要中附带覆盖说明。
- **网页或超长文档摘要不完整**：在 WebUI 适当调大输出词元上限，再重新发起摘要。
- **运行本地测试**：从工作区根目录在已安装 pytest、Pydantic 和 msgpack 的 Python 环境执行：

  ```powershell
  $env:MAIBOT_PLUGIN_SDK_PATH = (Resolve-Path work/maibot-sdk-v2.24.0).Path
  $env:PYTHONPATH = "$env:MAIBOT_PLUGIN_SDK_PATH;$(Resolve-Path outputs/maibot_plugin_tldr)"
  python -m pytest -o cache_dir=outputs/maibot_plugin_tldr/.pytest_cache outputs/maibot_plugin_tldr/tests/test_smoke.py -q
  ```

设计与实施说明见 [DESIGN.md](DESIGN.md)。

小黑盒请求签名参考 [butlanys/xiaoheihe-telegraph-bot 的 hkey_v2.py](https://github.com/butlanys/xiaoheihe-telegraph-bot/blob/26b54e21ea321a59597c0abedec576d3106b79a4/hkey_v2.py)，Copyright (c) 2026 butlanys，适用随包 [MIT 许可条款](LICENSE)。

</details>
