"""
Bounds on reading one uploaded file: page count, extracted text, unpacked DOCX size,
and a deadline that really stops the work (extraction runs in a child process).
"""
import io
import multiprocessing
import time
import zipfile
from unittest.mock import patch

import docx
import pytest

from app.utils import file_utils
from app.utils.file_utils import (SCANNED_PDF_MESSAGE, TOO_LARGE_DOCX_MESSAGE, TOO_MANY_PAGES_MESSAGE,
                                  TOO_MUCH_TEXT_MESSAGE, Extracted, UnreadableDocument, extract_document,
                                  extract_document_bounded)
from tests.test_extraction_safety import STUFFED, line, make_pdf


def pages_pdf(count: int, stream: bytes) -> bytes:
    """A PDF with `count` pages that all draw the same content stream."""
    page_ids = range(4, 4 + count)
    stream_id = 4 + count
    objs = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % i for i in page_ids), count),
            3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            stream_id: b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"}
    for i in page_ids:
        objs[i] = (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                   b"/Contents %d 0 R >>" % stream_id)
    out, offsets = b"%PDF-1.4\n", []
    for i in sorted(objs):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + objs[i] + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def docx_with_body(paragraphs: int) -> bytes:
    """A valid DOCX whose document.xml repeats one paragraph (it compresses very well)."""
    buf = io.BytesIO()
    docx.Document().save(buf)
    src = zipfile.ZipFile(io.BytesIO(buf.getvalue()))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "word/document.xml":
                head, tail = data.split(b"<w:body>", 1)
                para = b"<w:p><w:r><w:t>Experienced Python developer</w:t></w:r></w:p>"
                data = head + b"<w:body>" + para * paragraphs + tail
            dst.writestr(item.filename, data, compresslevel=9)
    return out.getvalue()


class TestPageLimit:
    def test_pdf_over_page_limit_is_refused_before_reading_pages(self):
        pdf = pages_pdf(file_utils.MAX_DOCUMENT_PAGES + 10, line(700, b"Jane Doe resume") * 200)
        started = time.monotonic()
        with pytest.raises(UnreadableDocument) as exc:
            extract_document("r.pdf", pdf)
        assert str(exc.value) == TOO_MANY_PAGES_MESSAGE
        assert time.monotonic() - started < 5

    def test_pdf_within_page_limit_is_read(self):
        doc = extract_document("r.pdf", pages_pdf(3, line(700, b"Jane Doe resume")))
        assert len(doc.pages) == 3 and "Jane Doe" in doc.text


class TestTextLimit:
    def test_pdf_with_too_much_text_is_refused(self):
        with patch.object(file_utils, "MAX_EXTRACTED_CHARS", 100):
            with pytest.raises(UnreadableDocument) as exc:
                extract_document("r.pdf", pages_pdf(5, line(700, b"Jane Doe Python developer resume") * 5))
        assert str(exc.value) == TOO_MUCH_TEXT_MESSAGE

    def test_docx_with_too_much_text_is_refused(self):
        with patch.object(file_utils, "MAX_EXTRACTED_CHARS", 100):
            with pytest.raises(UnreadableDocument) as exc:
                extract_document("r.docx", docx_with_body(20))
        assert str(exc.value) == TOO_MUCH_TEXT_MESSAGE


class TestDocxSize:
    def test_highly_compressed_docx_is_refused_before_parsing(self):
        bomb = docx_with_body(60000)
        with patch("app.utils.file_utils.docx.Document") as parse:
            with pytest.raises(UnreadableDocument) as exc:
                extract_document("r.docx", bomb)
        assert str(exc.value) == TOO_LARGE_DOCX_MESSAGE
        parse.assert_not_called()

    def test_docx_over_unpacked_size_is_refused(self):
        with patch.object(file_utils, "MAX_DOCX_UNCOMPRESSED_MB", 0):
            with pytest.raises(UnreadableDocument):
                extract_document("r.docx", docx_with_body(5))

    def test_normal_docx_is_read(self):
        assert "Python developer" in extract_document("r.docx", docx_with_body(50)).text


class TestChildProcess:
    """The real child-process path (conftest turns it off for other tests)."""

    @pytest.fixture(autouse=True)
    def _isolated(self):
        with patch.object(file_utils, "ISOLATE_EXTRACTION", True):
            yield

    async def test_text_and_hidden_text_come_back_from_the_child(self):
        doc = await extract_document_bounded("r.pdf", STUFFED, 60)
        assert isinstance(doc, Extracted)
        assert "Jane Doe" in doc.text and "Kubernetes" not in doc.text and "Kubernetes" in doc.hidden

    async def test_unreadable_document_message_is_kept(self):
        scan = make_pdf(b"q 612 0 0 792 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q")
        with pytest.raises(UnreadableDocument) as exc:
            await extract_document_bounded("scan.pdf", scan, 60)
        assert str(exc.value) == SCANNED_PDF_MESSAGE

    async def test_limits_apply_in_the_child(self):
        pdf = pages_pdf(file_utils.MAX_DOCUMENT_PAGES + 1, line(700, b"Jane Doe resume"))
        with pytest.raises(UnreadableDocument) as exc:
            await extract_document_bounded("r.pdf", pdf, 60)
        assert str(exc.value) == TOO_MANY_PAGES_MESSAGE

    async def test_deadline_stops_the_child(self):
        # Far shorter than starting a process takes, so the deadline always passes first
        with pytest.raises(TimeoutError):
            await extract_document_bounded("r.pdf", STUFFED, 0.001)
        assert multiprocessing.active_children() == []
        assert not file_utils._PDFIUM_LOCK.locked()
