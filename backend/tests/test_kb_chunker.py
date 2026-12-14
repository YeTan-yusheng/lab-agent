from pathlib import Path

import pytest

from app.config import BASE_DIR, CHUNK_MAX_SIZE, CHUNK_MIN_SIZE
from app.core.kb_chunker import split_text
from app.core.kb_parser import parse_document


def assert_chunks_valid(text: str, chunks) -> None:
    assert [chunk.chunk_index for chunk in chunks] == list(range(len(chunks)))
    starts = [chunk.char_start for chunk in chunks]
    assert all(start < end for start, end in zip(starts, starts[1:]))
    assert len(starts) == len(set(starts))
    for chunk in chunks:
        assert chunk.content.strip()
        assert chunk.char_start >= 0
        assert chunk.char_end <= len(text)
        assert text[chunk.char_start : chunk.char_end] == chunk.content
        assert len(chunk.content) <= CHUNK_MAX_SIZE


def test_empty_and_whitespace_text():
    assert split_text("") == []
    assert split_text("  \n\n\t ") == []


def test_text_without_headings_uses_title():
    text = "这是没有标题的正文。"
    chunks = split_text(text, title="文档标题")

    assert len(chunks) == 1
    assert chunks[0].heading == "文档标题"
    assert chunks[0].content == text
    assert chunks[0].char_start == 0
    assert chunks[0].char_end == len(text)
    assert chunks[0].token_count > 0


def test_markdown_heading_path():
    text = (
        "前言内容。\n\n"
        "# 一级标题\n\n一级正文。\n\n"
        "## 二级标题\n\n二级正文。\n\n"
        "### 三级标题\n\n三级正文。\n\n"
        "## 另一个二级\n\n另一个正文。"
    )
    chunks = split_text(text, title="文档")

    assert chunks[0].heading == "文档"
    assert chunks[0].content == "前言内容。"
    headings = [chunk.heading for chunk in chunks]
    assert "一级标题" in headings
    assert "一级标题 - 二级标题" in headings
    assert "一级标题 - 二级标题 - 三级标题" in headings
    assert "一级标题 - 另一个二级" in headings
    assert_chunks_valid(text, chunks)


def test_long_heading_is_truncated_to_255_chars():
    long_heading = "超长标题" * 100
    text = f"# {long_heading}\n\n正文内容。"

    chunks = split_text(text)

    assert len(chunks) == 1
    assert chunks[0].heading == long_heading[:255]
    assert len(chunks[0].heading) == 255
    assert chunks[0].content == "正文内容。"
    assert_chunks_valid(text, chunks)


def test_offsets_are_unique_for_repeated_content():
    text = "## 标题\n\n" + "重复内容。" * 250
    chunks = split_text(text)

    assert len(chunks) > 1
    assert_chunks_valid(text, chunks)
    assert len({chunk.char_start for chunk in chunks}) == len(chunks)
    assert [chunk.char_start for chunk in chunks] == sorted(
        chunk.char_start for chunk in chunks
    )


def test_long_paragraph_is_split_and_overlaps():
    text = "## 标题\n\n" + "甲" * 1800
    chunks = split_text(text)

    assert len(chunks) > 1
    assert_chunks_valid(text, chunks)
    for previous, current in zip(chunks, chunks[1:]):
        assert current.char_start < previous.char_end


def test_short_trailing_chunk_is_merged():
    text = "## 标题\n\n" + "甲" * 520 + "\n\n" + "乙" * 10
    chunks = split_text(text)

    assert len(chunks) == 1
    assert CHUNK_MIN_SIZE <= len(chunks[0].content) <= CHUNK_MAX_SIZE
    assert chunks[0].content.endswith("乙" * 10)


def test_token_count_for_chinese_and_english():
    text = "预约规则 rules 2026"
    chunks = split_text(text)

    assert chunks[0].token_count >= 4


def test_chunking_is_deterministic():
    text = ("## 标题\n\n" + "测试内容。" * 200 + "\n\n") * 2
    first = split_text(text)
    second = split_text(text)

    assert [
        (
            chunk.content,
            chunk.heading,
            chunk.char_start,
            chunk.char_end,
            chunk.token_count,
        )
        for chunk in first
    ] == [
        (
            chunk.content,
            chunk.heading,
            chunk.char_start,
            chunk.char_end,
            chunk.token_count,
        )
        for chunk in second
    ]


@pytest.mark.parametrize(
    "path",
    sorted((BASE_DIR / "data" / "kb").glob("*.md")),
    ids=lambda path: Path(path).name,
)
def test_bundled_markdown_files(path):
    text = path.read_text(encoding="utf-8-sig")
    chunks = split_text(text)

    assert chunks
    assert_chunks_valid(text, chunks)


@pytest.mark.parametrize(
    "name",
    ["实验室安全手册.docx", "实验室预约与开放管理制度.pdf"],
)
def test_bundled_office_documents(name):
    path = BASE_DIR / "data" / "kb" / "documents" / name
    text = parse_document(path)
    chunks = split_text(text)

    assert chunks
    assert_chunks_valid(text, chunks)