from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..models import ExtractedContent, SourceType
from .base import BaseExtractor, ExtractionRequest
from ..errors import InsufficientContent, SourceUnavailable, RateLimited, UnsupportedSource
from ..http_safe import SafeHttpClient

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


class GitHubExtractor(BaseExtractor):
    """预留公开仓库的说明、语言统计和最新正式发布解析。"""

    source_type = SourceType.GITHUB

    def __init__(self, http_client: SafeHttpClient | None = None) -> None:
        self.http = http_client or SafeHttpClient()

    async def extract(self, ctx: "PluginContext", request: ExtractionRequest) -> ExtractedContent:
        p = urlsplit(request.target if "://" in request.target else "https://" + request.target)
        parts = [x for x in p.path.split("/") if x]
        if (p.hostname or "").lower() not in {"github.com", "www.github.com"} or len(parts) != 2 or not all(parts):
            raise UnsupportedSource(source_type="github", stage="route")
        owner, repo = parts[0], parts[1].removesuffix(".git")
        base = f"https://api.github.com/repos/{owner}/{repo}"
        async def get(path: str) -> tuple[int, Any]:
            result = await self.http.fetch(base + path, headers={"Accept": "application/vnd.github+json", "User-Agent": "MaiBot TLDR/1.0"})
            if not isinstance(result, dict): return 599, None
            status = int(result.get("status", 200)); data = result.get("json")
            if data is None:
                import json
                try: data = json.loads(result.get("body", b"{}"))
                except Exception: data = {}
            return status, data
        status, meta = await get("")
        if status == 404: raise SourceUnavailable(source_type="github", stage="metadata", status_code=404)
        if status in (403, 429): raise RateLimited(source_type="github", stage="metadata", status_code=status)
        if status >= 400: raise SourceUnavailable(source_type="github", stage="metadata", status_code=status)
        partial = False
        notes: list[str] = []
        lang_status, languages = await get("/languages")
        if lang_status >= 400:
            partial = True
            notes.append("语言统计暂不可用")
            languages = {}
        default_branch = (meta or {}).get("default_branch", "main")
        readme_status, readme = await get("/readme")
        readme_text = ""
        if readme_status < 400 and isinstance(readme, dict):
            import base64
            try: readme_text = base64.b64decode(readme.get("content", "")).decode("utf-8", "replace")
            except Exception: readme_text = str(readme.get("content", ""))
        else: partial = True; notes.append("README 暂不可用")
        rel_status, release = await get("/releases/latest")
        if rel_status == 404:
            release_text = "暂无正式 Release"
        elif rel_status < 400 and isinstance(release, dict):
            release_text = (
                f"最新 Release：{release.get('tag_name', '')}；"
                f"发布日期：{release.get('published_at') or '未知'}；"
                f"链接：{release.get('html_url') or '未知'}"
            )
        else:
            release_text = "Release 信息暂不可用"
        if rel_status >= 400 and rel_status != 404:
            partial = True
            notes.append("Release 信息暂不可用")
        title = (meta or {}).get("name") or f"{owner}/{repo}"
        description = str((meta or {}).get("description") or "").strip()
        if not description and not languages and not readme_text:
            raise InsufficientContent(source_type="github", stage="extract")
        total_bytes = sum(int(value) for value in (languages or {}).values() if isinstance(value, (int, float)))
        language_items = []
        for name, value in sorted((languages or {}).items(), key=lambda item: item[1], reverse=True):
            if not isinstance(value, (int, float)):
                continue
            percent = value / total_bytes * 100 if total_bytes else 0
            language_items.append(f"{name} {value} 字节（{percent:.1f}%）")
        language_text = "、".join(language_items) or "暂无"
        text = f"仓库：{owner}/{repo}\n描述：{description or '无'}\n默认分支：{default_branch}\n仓库语言统计（字节占比/排行）：{language_text}\n{release_text}\nREADME 说明文档：\n{readme_text or '暂无'}"
        return ExtractedContent(source_type=SourceType.GITHUB, source_key=f"github:{owner}/{repo}", title=title, text=text, source_url=f"https://github.com/{owner}/{repo}", partial=partial, coverage_note="；".join(notes))
