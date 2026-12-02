"""Text extraction for PDF, Word (.docx), and HTML files (D-111)."""

from __future__ import annotations

import codecs
from dataclasses import dataclass
from html.parser import HTMLParser
import io
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

from loguru import logger

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_PDF_PAGES = 1000
MAX_DOCX_XML_BYTES = 50 * 1024 * 1024
MAX_TEXT_CHARS = 2_000_000
EXTRACTED_SUFFIXES = (".pdf", ".docx", ".html", ".htm")

_TRUNCATED_NOTE = "文字超过 200 万字，只保留了前面部分。"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_W_BODY = f"{{{_W_NS}}}body"
_W_P = f"{{{_W_NS}}}p"
_W_PPR = f"{{{_W_NS}}}pPr"
_W_PSTYLE = f"{{{_W_NS}}}pStyle"
_W_VAL = f"{{{_W_NS}}}val"
_W_T = f"{{{_W_NS}}}t"
_W_TAB = f"{{{_W_NS}}}tab"
_W_BR = f"{{{_W_NS}}}br"
_W_TBL = f"{{{_W_NS}}}tbl"
_W_TR = f"{{{_W_NS}}}tr"
_W_TC = f"{{{_W_NS}}}tc"
_DOCX_HEADING_RE = re.compile(r"^(?:heading|标题)([1-3])$")
_META_CHARSET_RE = re.compile(
    rb"<meta[^>]+charset\s*=\s*[\"']?\s*([A-Za-z0-9._-]+)",
    re.IGNORECASE,
)


class DocumentTextError(ValueError):
    """User-facing extraction error with a read stage label and Chinese message."""

    stage = "read"

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class ExtractedText:
    text: str
    kind: str  # 'pdf' | 'markdown'
    pages: tuple[tuple[int, str], ...] = ()  # (page_number, page_text) for pdf
    notes: tuple[str, ...] = ()  # Chinese notes for the user
    truncated: bool = False


def extract_file(path: str | Path) -> ExtractedText:
    """Read a file within the size limit and extract its text."""
    file_path = Path(path)
    if file_path.stat().st_size > MAX_FILE_BYTES:
        raise DocumentTextError("文件超过 20 MB，不能处理。")
    data = file_path.read_bytes()
    return extract(data, file_path.suffix)


def extract(data: bytes, suffix: str) -> ExtractedText:
    """Dispatch text extraction by file suffix."""
    if len(data) > MAX_FILE_BYTES:
        raise DocumentTextError("文件超过 20 MB，不能处理。")
    ext = suffix.lower()
    if ext == ".pdf":
        return _extract_pdf(data)
    if ext == ".docx":
        return _extract_docx(data)
    if ext in (".html", ".htm"):
        return _extract_html(data)
    raise DocumentTextError(f"不支持的文件格式：{suffix}")


def _truncate_text(text: str, notes: list[str]) -> tuple[str, bool]:
    if len(text) <= MAX_TEXT_CHARS:
        return text, False
    notes.append(_TRUNCATED_NOTE)
    return text[:MAX_TEXT_CHARS], True


def _extract_pdf(data: bytes) -> ExtractedText:
    import pypdf

    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
    except DocumentTextError:
        raise
    except Exception as exc:
        logger.warning("PDF parse failed: {}", type(exc).__name__)
        raise DocumentTextError("PDF 文件无法解析。") from exc

    if reader.is_encrypted:
        try:
            decrypted = reader.decrypt("")
        except Exception as exc:
            logger.warning("PDF decrypt failed: {}", type(exc).__name__)
            raise DocumentTextError("这个 PDF 加了密码，不能处理。") from exc
        if not decrypted:
            raise DocumentTextError("这个 PDF 加了密码，不能处理。")

    try:
        total_pages = len(reader.pages)
    except Exception as exc:
        if reader.is_encrypted:
            raise DocumentTextError("这个 PDF 加了密码，不能处理。") from exc
        logger.warning("PDF page count failed: {}", type(exc).__name__)
        raise DocumentTextError("PDF 文件无法解析。") from exc

    if total_pages > MAX_PDF_PAGES:
        raise DocumentTextError("PDF 超过 1000 页，不能处理。")

    raw_pages: list[tuple[int, str]] = []
    empty_pages: list[int] = []
    notes: list[str] = []

    for page_num in range(1, total_pages + 1):
        try:
            page_text = (reader.pages[page_num - 1].extract_text() or "").strip()
        except Exception as exc:
            logger.warning("PDF page {} extraction failed: {}", page_num, type(exc).__name__)
            notes.append(f"第 {page_num} 页提取失败（{type(exc).__name__}）。")
            raw_pages.append((page_num, ""))
            continue
        raw_pages.append((page_num, page_text))
        if not page_text:
            empty_pages.append(page_num)

    if not any(page_text for _, page_text in raw_pages):
        raise DocumentTextError("这个 PDF 没有可提取的文字（可能是扫描件），目前不支持文字识别。")

    if empty_pages:
        if len(empty_pages) > 10:
            listed = "、".join(str(n) for n in empty_pages[:10])
            notes.append(f"第 {listed} 等页没有可提取的文字。")
        else:
            listed = "、".join(str(n) for n in empty_pages)
            notes.append(f"第 {listed} 页没有可提取的文字。")

    # Keep pages and combined text in sync when enforcing MAX_TEXT_CHARS.
    remaining = MAX_TEXT_CHARS
    has_non_empty = False
    truncated = False
    bounded_pages: list[tuple[int, str]] = []
    for page_num, page_text in raw_pages:
        if not page_text:
            bounded_pages.append((page_num, ""))
            continue
        sep = 2 if has_non_empty else 0
        if remaining <= sep:
            truncated = True
            break
        remaining -= sep
        if len(page_text) <= remaining:
            bounded_pages.append((page_num, page_text))
            remaining -= len(page_text)
            has_non_empty = True
        else:
            bounded_pages.append((page_num, page_text[:remaining]))
            remaining = 0
            has_non_empty = True
            truncated = True
            break

    if truncated:
        notes.append(_TRUNCATED_NOTE)

    full_text = "\n\n".join(page_text for _, page_text in bounded_pages if page_text)
    return ExtractedText(
        text=full_text,
        kind="pdf",
        pages=tuple(bounded_pages),
        notes=tuple(notes),
        truncated=truncated,
    )


def _docx_paragraph_text(elem: ET.Element) -> str:
    parts: list[str] = []
    for node in elem.iter():
        if node.tag == _W_T and node.text:
            parts.append(node.text)
        elif node.tag == _W_TAB:
            parts.append("\t")
        elif node.tag == _W_BR:
            parts.append("\n")
    return "".join(parts).strip()


def _docx_heading_level(p_elem: ET.Element) -> int | None:
    p_pr = p_elem.find(_W_PPR)
    if p_pr is None:
        return None
    p_style = p_pr.find(_W_PSTYLE)
    if p_style is None:
        return None
    val = p_style.attrib.get(_W_VAL, "")
    normalized = re.sub(r"\s+", "", val).lower()
    match = _DOCX_HEADING_RE.match(normalized)
    return int(match.group(1)) if match else None


def _extract_docx(data: bytes) -> ExtractedText:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            try:
                info = zf.getinfo("word/document.xml")
            except KeyError as exc:
                raise DocumentTextError("Word 文件无法解析。") from exc
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise DocumentTextError("Word 文件解压后太大，不能处理。")
            with zf.open(info) as stream:
                xml_bytes = stream.read(MAX_DOCX_XML_BYTES + 1)
    except DocumentTextError:
        raise
    except Exception as exc:
        logger.warning("DOCX zip open failed: {}", type(exc).__name__)
        raise DocumentTextError("Word 文件无法解析。") from exc

    if len(xml_bytes) > MAX_DOCX_XML_BYTES:
        raise DocumentTextError("Word 文件解压后太大，不能处理。")

    lower_xml = xml_bytes.lower()
    if b"<!doctype" in lower_xml or b"<!entity" in lower_xml:
        raise DocumentTextError("Word 文件无法解析。")

    try:
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        logger.warning("DOCX XML parse failed: {}", type(exc).__name__)
        raise DocumentTextError("Word 文件无法解析。") from exc

    body = root.find(_W_BODY)
    if body is None:
        raise DocumentTextError("Word 文件里没有文字。")

    blocks: list[str] = []
    for child in body:
        if child.tag == _W_P:
            text = _docx_paragraph_text(child)
            if not text:
                continue
            level = _docx_heading_level(child)
            if level is not None:
                heading_text = re.sub(r"\s+", " ", text).strip()
                blocks.append(f"{'#' * level} {heading_text}")
            else:
                blocks.append(text)
        elif child.tag == _W_TBL:
            for row in child.findall(_W_TR):
                cells: list[str] = []
                for cell in row.findall(_W_TC):
                    cell_parts = [
                        _docx_paragraph_text(p)
                        for p in cell.findall(_W_P)
                    ]
                    cell_text = " ".join(part for part in cell_parts if part)
                    cells.append(cell_text)
                if any(cells):
                    blocks.append(" | ".join(cells))

    full_text = "\n\n".join(blocks).strip()
    if not full_text:
        raise DocumentTextError("Word 文件里没有文字。")

    notes: list[str] = []
    full_text, truncated = _truncate_text(full_text, notes)
    return ExtractedText(
        text=full_text,
        kind="markdown",
        notes=tuple(notes),
        truncated=truncated,
    )


class _HtmlToMarkdownParser(HTMLParser):
    _SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})
    _HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3}
    _BLOCK_TAGS = frozenset({"p", "div", "li", "tr", "br", "h4", "h5", "h6", "section", "article"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._heading_level: int | None = None
        self._heading_buf: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if name in self._HEADING_TAGS:
            self._flush_heading()
            self._heading_level = self._HEADING_TAGS[name]
            self._heading_buf = []
        elif name == "br":
            if self._heading_level is not None:
                self._heading_buf.append(" ")
            else:
                self._parts.append("\n")
        elif name == "li":
            self._parts.append("\n- ")
        elif name in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if name in self._HEADING_TAGS and self._heading_level == self._HEADING_TAGS[name]:
            self._flush_heading()
        elif name in self._BLOCK_TAGS and name != "br":
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._heading_level is not None:
            self._heading_buf.append(data)
        else:
            self._parts.append(data)

    def _flush_heading(self) -> None:
        if self._heading_level is None:
            return
        text = re.sub(r"\s+", " ", "".join(self._heading_buf)).strip()
        if text:
            self._parts.append(f"\n\n{'#' * self._heading_level} {text}\n\n")
        self._heading_level = None
        self._heading_buf = []

    def get_markdown(self) -> str:
        self._flush_heading()
        raw = "".join(self._parts).replace("\r\n", "\n").replace("\r", "\n")
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.split("\n")]
        normalized = "\n".join(lines)
        normalized = re.sub(r"\n{3,}", "\n\n", normalized)
        return normalized.strip()


def _decode_html(data: bytes) -> str:
    encoding = "utf-8"
    match = _META_CHARSET_RE.search(data[:4096])
    if match:
        candidate = match.group(1).decode("ascii", errors="ignore").strip()
        if candidate:
            try:
                codecs.lookup(candidate)
                encoding = candidate
            except LookupError:
                pass
    text = data.decode(encoding, errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


def _extract_html(data: bytes) -> ExtractedText:
    html_text = _decode_html(data)
    parser = _HtmlToMarkdownParser()
    parser.feed(html_text)
    parser.close()
    full_text = parser.get_markdown()
    if not full_text:
        raise DocumentTextError("网页文件里没有文字。")

    notes: list[str] = []
    full_text, truncated = _truncate_text(full_text, notes)
    return ExtractedText(
        text=full_text,
        kind="markdown",
        notes=tuple(notes),
        truncated=truncated,
    )
