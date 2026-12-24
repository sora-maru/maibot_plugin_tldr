from dataclasses import dataclass
from typing import TYPE_CHECKING

from .models import ExtractedContent, SummaryResult

if TYPE_CHECKING:
    from maibot_sdk import PluginContext


@dataclass(frozen=True)
class ChunkPlan:
    chunks: tuple[str, ...]
    truncated: bool


def plan_chunks(text: str, *, chunk_chars: int, overlap_chars: int, max_chunks: int) -> ChunkPlan:
    """生成有界字符块；尚未执行分词、模型调用或聚合。"""
    if not 0 <= overlap_chars < chunk_chars or max_chunks < 1:
        raise ValueError("分块预算无效")
    chunks: list[str] = []
    start = end = 0
    while start < len(text) and len(chunks) < max_chunks:
        end = min(start + chunk_chars, len(text))
        chunks.append(text[start:end])
        if end == len(text):
            break
        start = end - overlap_chars
    return ChunkPlan(tuple(chunks), truncated=end < len(text))


class Summarizer:
    async def summarize(self, ctx: "PluginContext", content: ExtractedContent) -> SummaryResult:
        """预留宿主模型的分块压缩和结构化聚合入口。"""
        raise NotImplementedError("分块摘要和模型聚合尚未接入")
