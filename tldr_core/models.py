from enum import Enum

from pydantic import BaseModel, ConfigDict, Field


class SourceType(str, Enum):
    BILIBILI = "bilibili"
    WECHAT = "wechat"
    TIEBA = "tieba"
    WEIBO = "weibo"
    NGA = "nga"
    XIAOHEIHE = "xiaoheihe"
    XIAOHONGSHU = "xiaohongshu"
    WEB = "web"
    GITHUB = "github"
    CHAT = "chat"


class ExtractedContent(BaseModel):
    """从来源取得、尚未归纳的不可信文本。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source_type: SourceType
    source_key: str = Field(min_length=1)
    title: str = Field(min_length=1)
    text: str = Field(min_length=1, repr=False)
    source_url: str | None = None
    coverage_note: str = ""
    partial: bool = False


class SummaryResult(BaseModel):
    """面向命令、工具和卡片的统一摘要。"""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source_type: SourceType
    title: str = Field(min_length=1)
    overview: str = Field(min_length=1)
    key_points: tuple[str, ...] = ()
    action_items: tuple[str, ...] = ()
    open_questions: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    source_url: str | None = None
    coverage_note: str = ""
    partial: bool = False
