import re

from app.config import (
    CHUNK_MAX_SIZE,
    CHUNK_MIN_SIZE,
    CHUNK_SIZE,
    CHUNK_OVERLAP,
)
from app.schemas.kb import ChunkDraft

HEADING_RE = re.compile(r"(?m)^(#{1,6})[ \t]+(.*?)[ \t]*$")  # 识别 Markdown 标题
PARAGRAPH_RE = re.compile(r"\n[ \t]*\n")  # 识别段落
SENTENCE_RE = re.compile(r"[。！？!?；;]")  # 识别句子结束符


def split_text(text: str, title: str | None = None) -> list[ChunkDraft]:
    """把规范化文本切成带绝对位置的知识库 chunk。"""
    if not text or not text.strip():
        return []

    chunks: list[ChunkDraft] = []
    for heading, start, end in _split_sections(text, title):
        start, end = _trim(text, start, end)
        if start >= end:
            continue
        spans = _split_units(text, start, end)
        spans = _merge_short_spans(_accumulate(text, spans, start))
        for chunk_start, chunk_end in spans:
            content = text[chunk_start:chunk_end]
            if not content.strip():
                continue
            chunks.append(
                ChunkDraft(
                    content=content,
                    chunk_index=len(chunks),
                    heading=heading,
                    char_start=chunk_start,
                    char_end=chunk_end,
                    token_count=_estimate_tokens(content),
                )
            )
    return chunks


def _split_sections(text: str, title: str | None) -> list[tuple[str, int, int]]:
    """把文本按标题切成段落，返回每个段落的标题、起止位置"""
    sections: list[tuple[str, int, int]] = []
    stack: list[tuple[int, str]] = []
    last_start = 0

    for match in HEADING_RE.finditer(text):
        if last_start < match.start():
            sections.append((_heading_path(stack, title), last_start, match.start()))

        level = len(match.group(1))
        heading = match.group(2).strip()
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, heading))

        last_start = match.end()
        if last_start < len(text) and text[last_start] == "\n":
            last_start += 1

    if last_start < len(text):
        sections.append((_heading_path(stack, title), last_start, len(text)))
    return sections


def _heading_path(stack: list[tuple[int, str]], title: str | None) -> str:
    """返回当前标题路径"""
    if not stack:
        return title[:255] if title is not None else ""
    return " - ".join(item for _, item in stack)[:255]


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    """去掉文本首尾的空格"""
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _split_units(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """把文本按段落切分成单位，返回每个单位的起止位置"""
    units: list[tuple[int, int]] = []
    cursor = start
    for match in PARAGRAPH_RE.finditer(text, start, end):
        _append_paragraph_units(text, units, cursor, match.start())
        cursor = match.end()
    _append_paragraph_units(text, units, cursor, end)
    return units


def _append_paragraph_units(
    text: str, units: list[tuple[int, int]], start: int, end: int
) -> None:
    """把段落按句子切分成单位，返回每个单位的起止位置"""
    start, end = _trim(text, start, end)
    if start >= end:
        return
    if end - start <= CHUNK_MAX_SIZE:
        units.append((start, end))
        return

    cursor = start
    for match in SENTENCE_RE.finditer(text, start, end):
        sentence_end = match.end()
        _append_hard_units(text, units, cursor, sentence_end)
        cursor = sentence_end
    _append_hard_units(text, units, cursor, end)


def _append_hard_units(
    text: str, units: list[tuple[int, int]], start: int, end: int
) -> None:
    """把文本按硬性单位切分成单位，返回每个单位的起止位置"""
    unit_size = max(1, CHUNK_MAX_SIZE - CHUNK_OVERLAP)
    start, end = _trim(text, start, end)
    while start < end:
        unit_end = min(start + unit_size, end)
        units.append((start, unit_end))
        start = unit_end
        while start < end and text[start].isspace():
            start += 1


def _accumulate(
    text: str, units: list[tuple[int, int]], section_start: int
) -> list[tuple[int, int]]:
    """累计单位，返回chunk范围"""
    if not units:
        return []

    chunks: list[tuple[int, int]] = []
    current_start, current_end = units[0]

    for start, end in units[1:]:
        current_length = current_end - current_start
        if current_length >= CHUNK_SIZE or end - current_start > CHUNK_MAX_SIZE:
            chunks.append((current_start, current_end))
            overlap_start = max(section_start, current_end - CHUNK_OVERLAP)
            while overlap_start < start and text[overlap_start].isspace():
                overlap_start += 1
            current_start = min(overlap_start, start)
            current_end = end
            if current_end - current_start > CHUNK_MAX_SIZE:
                current_start = current_end - CHUNK_MAX_SIZE
        else:
            current_end = end

    chunks.append((current_start, current_end))
    return chunks


def _merge_short_spans(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """合并过短的span"""
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged:
            previous_start, previous_end = merged[-1]
            new_content = max(0, end - max(start, previous_end))
            if new_content < CHUNK_MIN_SIZE and end - previous_start <= CHUNK_MAX_SIZE:
                merged[-1] = (previous_start, end)
                continue
        merged.append((start, end))
    return merged


def _estimate_tokens(text: str) -> int:
    """估算token数量，中文按字符数，英文按单词数"""
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    words = len(re.findall(r"[A-Za-z0-9_]+", text))
    return max(1, cjk + words)
