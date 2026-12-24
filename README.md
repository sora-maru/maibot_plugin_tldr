# MaiBot 长内容省流助手

当前版本 **0.1.0**。支持公开来源抽取、结构化摘要、命令/工具双入口和卡片文字降级。

## 一期规划

- **哔哩哔哩视频**：支持 BV、AV、视频链接及 b23.tv 短链。优先使用可访问的字幕，无字幕时明确标注仅依据简介或热评。
- **通用网页与 GitHub**：网页抽取去噪；公开 GitHub 仓库优先归纳说明文档、技术栈与最近正式发布。
- **群聊防爬楼**：仅在获授权的当前群聊内，概括近期话题、已确认结论及待跟进事项。

## 安装与配置

1. 将插件目录放入 MaiBot 的 `plugins/` 下，保持 `_manifest.json` 与 `plugin.py` 位于目录根部。目标范围：Host 1.4.8–1.5.x、SDK 2.23–2.24，插件源码要求 Python 3.10 或更新版本。
2. 在 MaiBot 使用的 Python 环境确认 SDK 已安装且版本在上述范围内；本地开发时可用 `python -m pip install -r requirements-dev.txt`。Host 已管理 SDK 时不要在运行环境另装一份覆盖它。
3. 加载后由 Runner 生成 `config.toml`，可在 WebUI 查看五组中文配置。命令入口默认启用，模型工具和群聊摘要默认关闭。后续启用群聊时还需填写经授权的群聊流白名单；模型复用 Host 路由，不需要在插件里填模型密钥。

## 指令与调试

| 入口 | 当前行为 | 一期计划 |
|---|---|---|
| `/tldr` | 显示用法 | 显示支持的输入与限额 |
| `/tldr <链接或视频编号>` | 抽取并摘要 | 归纳公开视频、网页或仓库 |
| `/tldr chat` | 归纳当前授权群聊 | 需启用群聊与流白名单 |
| `summarize_content(target)` | 默认关闭 | 返回结构化摘要，不主动发送消息 |

从本工作区根目录用 PowerShell 运行冒烟测试（使用已安装 pytest、Pydantic 和 msgpack 的 Python 环境）：

```powershell
$env:MAIBOT_PLUGIN_SDK_PATH = (Resolve-Path work/maibot-sdk-v2.24.0).Path
$env:PYTHONPATH = "$env:MAIBOT_PLUGIN_SDK_PATH;$(Resolve-Path outputs/maibot_plugin_tldr)"
python -m pytest -o cache_dir=outputs/maibot_plugin_tldr/.pytest_cache outputs/maibot_plugin_tldr/tests/test_smoke.py -q
```

设计与实施顺序见 [DESIGN.md](DESIGN.md)。
# 命令：/省流 或 @机器人 省流；群聊与私聊支持自动链接省流，亦可调用 summarize_content。
