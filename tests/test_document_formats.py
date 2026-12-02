"""Offline tests for PDF, Word (.docx), and HTML document formats (D-111)."""

from __future__ import annotations

import base64
import io
import math
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

import httpx
from langchain_core.documents import Document
import pypdf
import pytest

from app.agent.citations import CitationLedger
from app.api.app import STATIC, create_app
from app.config import Settings
from app.schemas.rag import RetrievedDocument
from app.services import document_text
from app.services.conversation_archive import ConversationArchive
from app.services.document_splitter_service import DocumentSplitterService
from app.services.document_text import DocumentTextError, extract, extract_file
from app.services.knowledge_builder import KnowledgeBuilder
from app.services.rag_agent_service import RagAgentService
from app.services.rag_context_builder import ContextBuilder
from app.services.vector_index_service import VectorIndexService

TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


# ---- Runtime sample builders (no binary fixtures in repo) -------------------------------


def _pdf_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def make_pdf(pages: list[str]) -> bytes:
    """Build a minimal valid PDF with one Helvetica text stream per page."""
    # Objects: 1=Catalog, 2=Pages, 3=Font, then (4+2i)=Page, (5+2i)=Content stream.
    objects: list[bytes] = []
    page_ids = [4 + 2 * i for i in range(len(pages))]
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode("ascii"))
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    for idx, text in enumerate(pages):
        content_id = 5 + 2 * idx
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode("ascii")
        )
        if text:
            stream = f"BT /F1 12 Tf 72 720 Td ({_pdf_escape(text)}) Tj ET".encode("ascii")
        else:
            stream = b""
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for obj_num, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)


def make_encrypted_pdf(pages: list[str], password: str = "pw") -> bytes:
    reader = pypdf.PdfReader(io.BytesIO(make_pdf(pages)))
    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(password)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def make_docx(document_xml: str) -> bytes:
    """Build a minimal valid .docx zip archive in memory."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
            'Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr("word/document.xml", document_xml)
    return buf.getvalue()


SAMPLE_DOCX_XML = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading1"/></w:pPr>
      <w:r><w:t>Chapter One</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading 2"/></w:pPr>
      <w:r><w:t>Section Details</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:pStyle w:val="标题3"/></w:pPr>
      <w:r><w:t>中文三级标题</w:t></w:r>
    </w:p>
    <w:p>
      <w:pPr><w:pStyle w:val="Heading4"/></w:pPr>
      <w:r><w:t>Fourth level stays plain</w:t></w:r>
    </w:p>
    <w:p>
      <w:r><w:t>Body text</w:t><w:tab/><w:t>after tab</w:t><w:br/><w:t>next line</w:t></w:r>
    </w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>Col A</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>Col B</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:t>Val 1</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>Val 2</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
  </w:body>
</w:document>
"""


# ---- PDF extraction tests ---------------------------------------------------------------


def test_pdf_extract_pages_and_roundtrip():
    data = make_pdf(["Hello page one", "Second page text"])
    # Sanity-check our hand-crafted PDF with pypdf directly.
    reader = pypdf.PdfReader(io.BytesIO(data))
    assert len(reader.pages) == 2
    assert "Hello page one" in (reader.pages[0].extract_text() or "")

    res = extract(data, ".pdf")
    assert res.kind == "pdf"
    assert res.truncated is False
    assert res.notes == ()
    assert len(res.pages) == 2
    assert res.pages[0][0] == 1 and "Hello page one" in res.pages[0][1]
    assert res.pages[1][0] == 2 and "Second page text" in res.pages[1][1]
    assert res.text == f"{res.pages[0][1]}\n\n{res.pages[1][1]}"


def test_pdf_blank_pages_emit_note_and_cap_list_at_ten():
    data = make_pdf(["Page one", "", "Page three", "", "Page five"])
    res = extract(data, ".pdf")
    assert res.notes == ("第 2、4 页没有可提取的文字。",)
    assert len(res.pages) == 5 and res.pages[1] == (2, "") and res.pages[3] == (4, "")

    many_blanks = make_pdf(["Only text"] + [""] * 12)
    res_many = extract(many_blanks, ".pdf")
    assert len(res_many.notes) == 1
    assert res_many.notes[0].startswith("第 2、3、4、5、6、7、8、9、10、11 等")


def test_pdf_all_blank_raises_scan_message():
    data = make_pdf(["", ""])
    with pytest.raises(DocumentTextError) as err:
        extract(data, ".pdf")
    assert err.value.stage == "read"
    assert err.value.message == "这个 PDF 没有可提取的文字（可能是扫描件），目前不支持文字识别。"


def test_pdf_exceeds_max_pages(monkeypatch):
    monkeypatch.setattr(document_text, "MAX_PDF_PAGES", 2)
    data = make_pdf(["One", "Two", "Three"])
    with pytest.raises(DocumentTextError) as err:
        extract(data, ".pdf")
    assert err.value.message == "PDF 超过 1000 页，不能处理。"


def test_pdf_encrypted_and_corrupt():
    enc = make_encrypted_pdf(["Secret"], password="pw")
    with pytest.raises(DocumentTextError) as err:
        extract(enc, ".pdf")
    assert err.value.message == "这个 PDF 加了密码，不能处理。"

    with pytest.raises(DocumentTextError) as bad:
        extract(b"not a pdf at all", ".pdf")
    assert bad.value.message == "PDF 文件无法解析。"
    assert bad.value.__cause__ is not None


def test_pdf_truncation_syncs_pages_and_file_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(document_text, "MAX_TEXT_CHARS", 12)
    res = extract(make_pdf(["1234567890", "abcdefghij"]), ".pdf")
    assert res.truncated is True
    assert len(res.text) <= 12
    assert "文字超过 200 万字，只保留了前面部分。" in res.notes
    assert "\n\n".join(t for _, t in res.pages if t) == res.text

    monkeypatch.setattr(document_text, "MAX_FILE_BYTES", 10)
    big_file = tmp_path / "big.pdf"
    big_file.write_bytes(b"0" * 11)
    with pytest.raises(DocumentTextError) as err:
        extract_file(big_file)
    assert err.value.message == "文件超过 20 MB，不能处理。"


# ---- Word (.docx) extraction tests ------------------------------------------------------


def test_docx_headings_chinese_style_paragraphs_and_table():
    res = extract(make_docx(SAMPLE_DOCX_XML), ".docx")
    assert res.kind == "markdown"
    assert res.notes == ()
    assert "# Chapter One" in res.text
    assert "## Section Details" in res.text
    assert "### 中文三级标题" in res.text
    assert "#### Fourth level" not in res.text
    assert "Fourth level stays plain" in res.text
    assert "Body text\tafter tab\nnext line" in res.text
    assert "Col A | Col B" in res.text
    assert "Val 1 | Val 2" in res.text


def test_docx_rejects_xxe_bomb_corrupt_and_empty(monkeypatch):
    xxe = make_docx('<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY x "y">]><w:document/>')
    with pytest.raises(DocumentTextError) as err:
        extract(xxe, ".docx")
    assert err.value.message == "Word 文件无法解析。"

    with pytest.raises(DocumentTextError) as bad:
        extract(b"not a zip", ".docx")
    assert bad.value.message == "Word 文件无法解析。"

    empty_xml = (
        '<?xml version="1.0"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p/></w:body></w:document>"
    )
    with pytest.raises(DocumentTextError) as empty:
        extract(make_docx(empty_xml), ".docx")
    assert empty.value.message == "Word 文件里没有文字。"

    monkeypatch.setattr(document_text, "MAX_DOCX_XML_BYTES", 50)
    with pytest.raises(DocumentTextError) as big:
        extract(make_docx(SAMPLE_DOCX_XML), ".docx")
    assert big.value.message == "Word 文件解压后太大，不能处理。"


# ---- HTML extraction tests --------------------------------------------------------------


def test_html_strips_scripts_converts_headings_and_honors_meta_charset():
    html_utf8 = (
        "\ufeff<html><head><style>body{color:red}</style>"
        "<script>alert('hidden')</script><noscript>nojs</noscript>"
        "<template>ignored</template></head>"
        "<body><h1>Main Title</h1><h2>Sub</h2><h3>Third</h3>"
        "<p>Paragraph one.</p><ul><li>Item A</li><li>Item B</li></ul></body></html>"
    ).encode("utf-8")
    res = extract(html_utf8, ".html")
    assert res.kind == "markdown"
    assert "# Main Title" in res.text
    assert "## Sub" in res.text
    assert "### Third" in res.text
    assert "Paragraph one." in res.text
    assert "- Item A" in res.text and "- Item B" in res.text
    for hidden in ("alert", "color:red", "nojs", "ignored"):
        assert hidden not in res.text

    gbk_html = '<html><head><meta charset="gbk"></head><body><h1>中文标题</h1><p>你好世界</p></body></html>'
    res_gbk = extract(gbk_html.encode("gbk"), ".htm")
    assert "# 中文标题" in res_gbk.text and "你好世界" in res_gbk.text

    with pytest.raises(DocumentTextError) as empty:
        extract(b"<html><script>var x=1;</script></html>", ".html")
    assert empty.value.message == "网页文件里没有文字。"


# ---- Splitting & ContextBuilder tests ---------------------------------------------------


def test_split_extracted_pdf_word_html_and_markdown_unchanged():
    splitter = DocumentSplitterService()

    pdf_ext = extract(make_pdf(["Alpha first page", "", "Beta third page"]), ".pdf")
    pdf_docs = splitter.split_extracted(pdf_ext, "/docs/guide.pdf")
    assert len(pdf_docs) == 2
    assert [d.metadata["page"] for d in pdf_docs] == [1, 3]
    assert pdf_docs[0].metadata["_file_name"] == "guide.pdf"
    assert pdf_docs[0].metadata["_extension"] == ".pdf"

    docx_ext = extract(make_docx(SAMPLE_DOCX_XML), ".docx")
    docx_docs = splitter.split_extracted(docx_ext, "/docs/spec.docx")
    assert docx_docs
    assert any(d.metadata.get("h1") == "Chapter One" for d in docx_docs)
    assert any(d.metadata.get("h2") == "Section Details" for d in docx_docs)
    assert any(d.metadata.get("h3") == "中文三级标题" for d in docx_docs)

    html_ext = extract(b"<h1>Top</h1><h2>Inner</h2><p>Content here.</p>", ".html")
    html_docs = splitter.split_extracted(html_ext, "/docs/page.html")
    assert html_docs
    assert html_docs[0].metadata.get("h1") == "Top"
    assert html_docs[0].metadata.get("h2") == "Inner"

    # Byte limit applies to split_extracted too.
    tight = DocumentSplitterService(max_chunk_bytes=20)
    with pytest.raises(ValueError, match="块超过长度上限"):
        tight.split_extracted(extract(make_pdf(["X" * 50]), ".pdf"), "/docs/big.pdf")

    # Existing Markdown splitting behavior stays identical.
    md = "# Title\n\n## Sub\n\nParagraph text."
    md_docs = splitter.split_document(md, "/docs/readme.md")
    assert len(md_docs) == 1
    assert md_docs[0].metadata == {
        "h1": "Title",
        "h2": "Sub",
        "start_index": 0,
        "_source": "/docs/readme.md",
        "_extension": ".md",
        "_file_name": "readme.md",
    }


def test_context_builder_includes_page_and_citations_parser_accepts_it():
    doc_page_only = Document(
        page_content="PDF body text.",
        metadata={"_file_name": "manual.pdf", "_source": "/docs/manual.pdf", "page": 4},
    )
    doc_heading_and_page = Document(
        page_content="Combined heading and page.",
        metadata={"_file_name": "manual.pdf", "_source": "/docs/manual.pdf", "h1": "概览", "page": 2},
    )
    built = ContextBuilder(token_budget=2000).build(
        [
            RetrievedDocument(document=doc_page_only, distance=0.1),
            RetrievedDocument(document=doc_heading_and_page, distance=0.2),
        ],
        final_top_k=2,
    )
    assert built.citations[0].heading_path == "第 4 页"
    assert built.citations[1].heading_path == "概览 > 第 2 页"
    assert "heading: 第 4 页\ncontent:\nPDF body text." in built.context
    assert "heading: 概览 > 第 2 页\ncontent:\nCombined heading and page." in built.context

    ledger = CitationLedger()
    raw_citations = [
        {
            "ref_id": c.ref_id,
            "file_name": c.file_name,
            "source": c.source,
            "heading_path": c.heading_path,
            "start_line": c.start_line,
            "end_line": c.end_line,
        }
        for c in built.citations
    ]
    _, updated, aligned = ledger.renumber_evidence(built.context, raw_citations)
    assert aligned is True
    assert [c["heading_path"] for c in updated] == ["第 4 页", "概览 > 第 2 页"]
    assert ledger.entry(1)["heading_path"] == "第 4 页"


# ---- Indexing & KnowledgeBuilder tests --------------------------------------------------


class InMemoryStore:
    def __init__(self) -> None:
        self.sources: dict[str, int] = {}
        self.docs: dict[str, list[Document]] = {}

    def source_counts(self) -> dict[str, int]:
        return dict(self.sources)

    def replace_source(self, source: str, documents: list[Document]) -> int:
        self.docs[source] = list(documents)
        self.sources[source] = len(documents)
        return len(documents)


def test_config_default_extensions_include_new_formats():
    settings = Settings(_env_file=None)
    assert settings.rag_supported_extensions == (
        ".md", ".txt", ".py", ".json", ".pdf", ".docx", ".html", ".htm",
    )


def test_vector_index_and_knowledge_preview_with_new_formats(tmp_path):
    root = tmp_path / "kb"
    root.mkdir()
    (root / "good.pdf").write_bytes(make_pdf(["First page", "", "Third page"]))
    (root / "bad.pdf").write_bytes(b"corrupt pdf")
    (root / "doc.docx").write_bytes(make_docx(SAMPLE_DOCX_XML))
    (root / "page.html").write_text("<h1>Title</h1><p>Hello web</p>", encoding="utf-8")

    store = InMemoryStore()
    index_svc = VectorIndexService(splitter=DocumentSplitterService(), store_manager=store)

    assert index_svc.count_chunks(root / "good.pdf") == 2
    assert index_svc.index_single_file(root / "good.pdf") == 2
    assert index_svc.index_single_file(root / "doc.docx") >= 1
    assert index_svc.index_single_file(root / "page.html") >= 1

    # Directory indexing isolates the corrupt PDF.
    dir_result = index_svc.index_directory(str(root))
    assert dir_result.total_files == 4
    assert dir_result.success_count == 3
    assert dir_result.fail_count == 1
    assert str((root / "bad.pdf").resolve()) in dir_result.failed_files

    # KnowledgeBuilder.preview attaches notes to file items.
    builder = KnowledgeBuilder(index_service=index_svc)
    preview = builder.preview(root)
    by_path = {f["path"]: f for f in preview["files"]}
    assert by_path["good.pdf"]["notes"] == ["第 2 页没有可提取的文字。"]
    assert by_path["doc.docx"]["notes"] == []
    assert by_path["bad.pdf"]["error"] is not None
    assert by_path["bad.pdf"]["notes"] == []

    # A PDF without any text says why, in preview and in the CLI dry run (fixed text only).
    (root / "scan.pdf").write_bytes(make_pdf(["", ""]))
    scan = {f["path"]: f for f in builder.preview(root)["files"]}["scan.pdf"]
    assert scan["error"] == "读取或切块失败：这个 PDF 没有可提取的文字（可能是扫描件），目前不支持文字识别。"
    from app.knowledge.__main__ import run as knowledge_run
    lines = []
    knowledge_run(SimpleNamespace(directory=str(root), confirm=False, prune=False, exclude=[]),
                  service=index_svc, out=lines.append)
    assert "  无法切块：scan.pdf（读取或切块失败：这个 PDF 没有可提取的文字（可能是扫描件），目前不支持文字识别。）" in lines
    (root / "scan.pdf").unlink()

    # Fallback _count_file for a fake index service without count_chunks_with_notes.
    fake_svc = SimpleNamespace(
        supported_files=VectorIndexService.supported_files,
        count_chunks=lambda p: 1,
        _store_manager=store,
    )
    fallback_builder = KnowledgeBuilder(index_service=fake_svc)
    fb_preview = fallback_builder.preview(root)
    assert fb_preview["failed"] == 0
    assert fb_preview["total_chars"] > 0


# ---- Attachment API tests ---------------------------------------------------------------


class ApiHarness:
    def __init__(self, tmp_path: Path, *, archive: bool = True) -> None:
        self.memory_dir = tmp_path if archive else ""
        self.service = RagAgentService(
            model=AsyncMock(),
            mcp_servers=(),
            include_knowledge=False,
            memory_directory=self.memory_dir,
        )
        self.app = create_app(self.service, user_id="local", access_token=TOKEN)

    async def __aenter__(self):
        await self.service.__aenter__()
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url="http://test",
            headers=AUTH,
        )
        return self

    async def __aexit__(self, *exc):
        await self.client.aclose()
        await self._lifespan.__aexit__(*exc)
        await self.service.__aexit__(*exc)


@pytest.mark.asyncio
async def test_attachment_file_api_validation_auth_and_save(tmp_path, monkeypatch):
    async with ApiHarness(tmp_path) as web:
        url = "/api/sessions/s1/attachments/file"

        # Token required.
        unauth = await web.client.post(
            url,
            json={"name": "a.pdf", "data": base64.b64encode(make_pdf(["Hi"])).decode("ascii")},
            headers={"Authorization": ""},
        )
        assert unauth.status_code == 401

        # Oversized base64 payload -> 413.
        max_b64 = math.ceil(document_text.MAX_FILE_BYTES / 3) * 4
        too_big = await web.client.post(url, json={"name": "big.pdf", "data": "A" * (max_b64 + 4)})
        assert too_big.status_code == 413
        assert too_big.json()["code"] == "attachment_too_large"
        assert too_big.json()["message"] == "文件超过 20 MB。"

        # Invalid base64 -> 400.
        bad_b64 = await web.client.post(url, json={"name": "a.pdf", "data": "%%%not-base64%%%"})
        assert bad_b64.status_code == 400

        # Unsupported extension -> 400.
        bad_ext = await web.client.post(
            url,
            json={"name": "data.bin", "data": base64.b64encode(b"1234").decode("ascii")},
        )
        assert bad_ext.status_code == 400
        assert "PDF、Word" in bad_ext.json()["message"]

        # Extraction failure -> 400 with Chinese message.
        bad_pdf = await web.client.post(
            url,
            json={"name": "scan.pdf", "data": base64.b64encode(make_pdf([""])).decode("ascii")},
        )
        assert bad_pdf.status_code == 400
        assert "扫描件" in bad_pdf.json()["message"]

        # Successful PDF with blank-page note.
        pdf_bytes = make_pdf(["Hello attachment", "", "Page three"])
        ok_pdf = await web.client.post(
            url,
            json={"name": "report.pdf", "data": base64.b64encode(pdf_bytes).decode("ascii")},
        )
        assert ok_pdf.status_code == 201
        body = ok_pdf.json()
        assert body["name"] == "report.pdf"
        assert body["chars"] > 0
        assert body["notes"] == ["第 2 页没有可提取的文字。"]

        # Verify archived artifact text and metadata.
        archive = ConversationArchive(
            web.service._archive_root("local"),
            web.service._archive_label("local", "s1"),
        )
        saved_text = archive.read_text(body["ref"])
        assert "Hello attachment" in saved_text and "Page three" in saved_text

        # Successful DOCX and HTML uploads.
        ok_docx = await web.client.post(
            url,
            json={"name": "notes.docx", "data": base64.b64encode(make_docx(SAMPLE_DOCX_XML)).decode("ascii")},
        )
        assert ok_docx.status_code == 201 and ok_docx.json()["notes"] == []

        ok_html = await web.client.post(
            url,
            json={"name": "index.html", "data": base64.b64encode(b"<h1>Web</h1><p>Body</p>").decode("ascii")},
        )
        assert ok_html.status_code == 201

        # Extracted text exceeding MAX_ATTACHMENT_CHARS -> 400.
        from app.services import rag_agent_service as ras
        monkeypatch.setattr(ras, "MAX_ATTACHMENT_CHARS", 5)
        too_long = await web.client.post(
            url,
            json={"name": "long.html", "data": base64.b64encode(b"<p>1234567890</p>").decode("ascii")},
        )
        assert too_long.status_code == 400
        assert "提取出的文字超过" in too_long.json()["message"]


@pytest.mark.asyncio
async def test_attachment_file_api_without_archive_returns_400(tmp_path):
    async with ApiHarness(tmp_path, archive=False) as web:
        resp = await web.client.post(
            "/api/sessions/s1/attachments/file",
            json={"name": "a.html", "data": base64.b64encode(b"<p>Hi</p>").decode("ascii")},
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "attachments_unavailable"


# ---- Frontend static checks -------------------------------------------------------------


def test_frontend_attachments_and_preview_notes_static_safety():
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    js = (STATIC / "app.js").read_text(encoding="utf-8")

    assert 'id="attach-input" type="file" multiple hidden' in html
    assert "/attachments/file" in js
    assert "arrayBuffer" in js
    assert "f.notes" in js

    for forbidden in ("localStorage", "innerHTML", "outerHTML", "eval("):
        assert forbidden not in js, forbidden
    cleaned_js = js.replace("'http://www.w3.org/2000/svg'", "")
    assert "http://" not in cleaned_js and "https://" not in cleaned_js

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not available on PATH")
    result = subprocess.run([node, "--check", str(STATIC / "app.js")], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
