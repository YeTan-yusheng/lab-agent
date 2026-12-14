import hashlib
import logging
import re
from pathlib import Path
from docx import Document as DocxDocument
from pypdf import PdfReader

logger = logging.getLogger(__name__)

SUPPORTED_KB_EXTENSIONS = frozenset({".md", ".txt", ".pdf", ".docx"})
MAX_KB_FILE_SIZE = 10 * 1024 * 1024
HASH_CHUNK_SIZE = 1024 * 1024


class KbParseError(Exception):
    """知识库文件验证或解析错误"""

    pass


def safe_filename(filename: str) -> str:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    if not name or name in {".", ".."}:
        raise KbParseError("文件名不合法")
    if len(name) > 255:
        raise KbParseError("文件名过长")
    return name


def _normalize_text(text: str) -> str:
    value = text.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t]+\n", "\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(HASH_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _extract_pdf(path: Path) -> str:
    try:
        reader = PdfReader(str(path))
        if reader.is_encrypted and reader.decrypt("") == 0:
            raise KbParseError("PDF 已加密，无法解析")
        pages = [page.extract_text() or "" for page in reader.pages]
    except KbParseError:
        raise
    except Exception as exc:
        logger.warning("kb_pdf_parse_failed", exc_info=exc)
        raise KbParseError("PDF 文件解析失败") from exc
    return "\n\n".join(pages)


def _extract_docx(path: Path) -> str:
    try:
        document = DocxDocument(str(path))
    except Exception as exc:
        logger.warning("kb_docx_parse_failed", exc_info=exc)
        raise KbParseError("DOCX 文件解析失败") from exc

    parts = [
        paragraph.text for paragraph in document.paragraphs if paragraph.text.strip()
    ]
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def parse_document(path: str | Path) -> str:
    """解析知识库文件内容"""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix in {".md", ".txt"}:
        try:
            text = file_path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise KbParseError("文件编码必须为 UTF-8") from exc
        except OSError as exc:
            raise KbParseError("文件读取失败") from exc
    elif suffix == ".pdf":
        text = _extract_pdf(file_path)
    elif suffix == ".docx":
        text = _extract_docx(file_path)
    else:
        raise KbParseError("不支持的文件类型")
    return _normalize_text(text)
