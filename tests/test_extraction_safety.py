"""
Resume text extraction safety: hidden PDF/DOCX text is kept out of parsing and
scoring and shown as a warning; scanned PDFs fail with a clear message; user-facing
errors don't name environment variables or exception types.
"""
import io
from unittest.mock import AsyncMock, patch

import docx
import pytest
from docx.enum.style import WD_STYLE_TYPE
from docx.shared import Pt, RGBColor
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from app.utils.file_utils import (SCANNED_PDF_MESSAGE, UnreadableDocument, extract_document,
                                  hidden_text_flag, read_file)
from tests.conftest import create_owned_job


def make_pdf(stream: bytes) -> bytes:
    """A one-page US Letter PDF with Helvetica as /F1 and the given content stream."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> "
            b"/Contents 5 0 R >>",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"]
    out, offsets = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out


def line(y: int, text: bytes, pre: bytes = b"", size: bytes = b"12") -> bytes:
    return b"BT " + pre + b" /F1 " + size + b" Tf 72 %d Td (" % y + text + b") Tj ET\n"


# Black visible text plus each kind of hidden text
STUFFED = make_pdf(
    line(700, b"Jane Doe Python developer")
    + line(680, b"Kubernetes Terraform", pre=b"3 Tr") + b"BT 0 Tr ET\n"            # invisible
    + line(660, b"Golang Rust", pre=b"1 1 1 rg") + b"0 0 0 rg\n"                 # white on the page
    + line(640, b"Haskell Elixir", size=b"1.5")                                  # tiny
    + b"BT /F1 12 Tf 900 620 Td (Scala Kotlin) Tj ET\n"                         # off the page
    + line(600, b"Skills: SQL") )


class TestPdfHiddenText:
    def test_hidden_text_is_separated_from_visible_text(self):
        doc = extract_document("r.pdf", STUFFED)
        text = doc.text
        assert "Jane Doe Python developer" in text and "Skills: SQL" in text
        for word in ("Kubernetes", "Terraform", "Golang", "Rust", "Haskell", "Elixir", "Scala", "Kotlin"):
            assert word not in text, word
            assert word in doc.hidden, word
        assert "Kubernetes" not in read_file("r.pdf", STUFFED)

    def test_hidden_run_inside_a_visible_line(self):
        pdf = make_pdf(b"BT /F1 12 Tf 72 700 Td (Skills: SQL) Tj 3 Tr ( AWS GCP) Tj 0 Tr ( Excel) Tj ET")
        doc = extract_document("r.pdf", pdf)
        assert doc.text == "Skills: SQL Excel" and "AWS GCP" in doc.hidden

    def test_normal_designs_are_not_hidden(self):
        pdf = make_pdf(
            # 1 pt font scaled up by the text matrix, and by the CTM: prints at 12 pt
            b"BT /F1 1 Tf 12 0 0 12 72 700 Tm (Scaled text) Tj ET\n"
            b"q 10 0 0 10 0 0 cm BT /F1 1.2 Tf 7 68 Td (CTM text) Tj ET Q\n"
            # White name on a dark header band
            b"0.1 0.2 0.5 rg 60 600 300 30 re f\n"
            + line(610, b"White on band", pre=b"1 1 1 rg"))
        doc = extract_document("r.pdf", pdf)
        assert doc.hidden == ""
        assert "Scaled text" in doc.text and "CTM text" in doc.text and "White on band" in doc.text

    def test_ocr_layer_over_a_scan_is_kept(self):
        # A scanned page (full-page image) with an invisible OCR text layer is a real text PDF
        pdf = make_pdf(b"q 612 0 0 792 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q\n"
                       + line(700, b"OCR layer words", pre=b"3 Tr"))
        doc = extract_document("r.pdf", pdf)
        assert doc.text == "OCR layer words" and doc.hidden == ""

    def test_plain_pdf_keeps_pdfplumber_text(self):
        doc = extract_document("r.pdf", make_pdf(line(700, b"Plain resume")))
        assert doc.pages == ["Plain resume"] and doc.hidden == ""

    def test_scanned_pdf_raises_a_clear_message(self):
        image_only = make_pdf(b"q 612 0 0 792 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q")
        with pytest.raises(UnreadableDocument) as exc:
            extract_document("scan.pdf", image_only)
        assert str(exc.value) == SCANNED_PDF_MESSAGE

    def test_hidden_check_failure_keeps_the_resume(self):
        with patch("app.utils.file_utils._scan_pdf", side_effect=RuntimeError("pdfium broke")):
            doc = extract_document("r.pdf", STUFFED)
        assert "Jane Doe" in doc.text and doc.hidden == ""


def _docx_bytes(build) -> bytes:
    d = docx.Document()
    build(d)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def _shade(paragraph, fill="1F3864"):
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:fill"), fill)
    paragraph._p.get_or_add_pPr().append(shd)


class TestDocxHiddenText:
    def test_hidden_runs_are_separated(self):
        def build(d):
            p = d.add_paragraph("Python developer")
            p.add_run(" Kubernetes").font.hidden = True
            p.add_run(" Golang").font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            p.add_run(" Haskell").font.size = Pt(1)
            p.add_run(" and SQL")
        doc = extract_document("r.docx", _docx_bytes(build))
        assert doc.text == "Python developer and SQL"
        assert all(w in doc.hidden for w in ("Kubernetes", "Golang", "Haskell"))

    def test_style_defined_hidden_text(self):
        def build(d):
            base = d.styles.add_style("Ghost base", WD_STYLE_TYPE.CHARACTER)
            base.font.hidden = True
            ghost = d.styles.add_style("Ghost", WD_STYLE_TYPE.CHARACTER)
            ghost.base_style = base
            pale = d.styles.add_style("Pale", WD_STYLE_TYPE.PARAGRAPH)
            pale.font.color.rgb = RGBColor(0xFA, 0xFA, 0xFA)
            p = d.add_paragraph("Visible ")
            p.add_run("Terraform", style="Ghost")
            d.add_paragraph("Elixir Scala", style="Pale")
        doc = extract_document("r.docx", _docx_bytes(build))
        assert "Terraform" not in doc.text and "Elixir" not in doc.text and "Visible" in doc.text
        assert "Terraform" in doc.hidden and "Elixir Scala" in doc.hidden

    def test_white_text_on_shading_and_unhidden_override_are_visible(self):
        def build(d):
            p = d.add_paragraph()
            p.add_run("Jane Doe").font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            _shade(p)
            hidden_style = d.styles.add_style("Hid", WD_STYLE_TYPE.CHARACTER)
            hidden_style.font.hidden = True
            r = d.add_paragraph().add_run("Shown anyway", style="Hid")
            r.font.hidden = False  # the run's own setting wins over its style
        doc = extract_document("r.docx", _docx_bytes(build))
        assert "Jane Doe" in doc.text and "Shown anyway" in doc.text and doc.hidden == ""


class TestHiddenTextFlag:
    def test_threshold(self):
        assert hidden_text_flag("") is None
        assert hidden_text_flag(" . • ") is None
        assert hidden_text_flag("ab") is None
        assert hidden_text_flag("AWS")["chars"] == 3

    def test_excerpt_is_sanitised_and_short(self):
        flag = hidden_text_flag("Kuber\x00netes‮  \n Go " + "x" * 500)
        assert flag["excerpt"].startswith("Kubernetes Go x")
        assert "\x00" not in flag["excerpt"] and "‮" not in flag["excerpt"]
        assert len(flag["excerpt"]) <= 201 and flag["excerpt"].endswith("…")


async def _queued_task(mock_db, tmp_path, name, content):
    (tmp_path / name).write_bytes(content)
    task = {"task_id": "t1", "job_id": "j1", "owner_uid": "test-user", "filename": name, "status": "processing"}
    await mock_db.tasks.insert_one(dict(task))
    return task


class TestPipeline:
    async def test_hidden_text_not_parsed_and_recorded(self, mock_db, tmp_path, sample_parsed_resume):
        from app.routes.resume import process_resume_task
        task = await _queued_task(mock_db, tmp_path, "t1_resume.pdf", STUFFED)
        parse = AsyncMock(return_value=sample_parsed_resume)
        with patch("app.routes.resume.parse_resume", new=parse), \
             patch("app.services.cover_letter_service.classify", new=AsyncMock(return_value="resume")), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.routes.resume._run_unified_verification", new=AsyncMock()):
            await process_resume_task(task)
        parsed_text = parse.await_args.args[0]
        assert "Python developer" in parsed_text and "Kubernetes" not in parsed_text
        cand = await mock_db.candidates.find_one({"candidate_id": "t1"})
        assert cand["hidden_text"]["chars"] > 30 and "Kubernetes" in cand["hidden_text"]["excerpt"]

    async def test_clean_resume_has_no_flag(self, mock_db, tmp_path, sample_parsed_resume):
        from app.routes.resume import process_resume_task
        task = await _queued_task(mock_db, tmp_path, "t1_resume.pdf", make_pdf(line(700, b"Jane Doe resume")))
        with patch("app.routes.resume.parse_resume", new=AsyncMock(return_value=sample_parsed_resume)), \
             patch("app.services.cover_letter_service.classify", new=AsyncMock(return_value="resume")), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.routes.resume._run_unified_verification", new=AsyncMock()):
            await process_resume_task(task)
        assert (await mock_db.candidates.find_one({"candidate_id": "t1"}))["hidden_text"] is None

    async def test_scanned_pdf_fails_with_clear_message(self, mock_db, tmp_path):
        from app.routes.resume import process_resume_task
        scan = make_pdf(b"q 612 0 0 792 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q")
        task = await _queued_task(mock_db, tmp_path, "t1_scan.pdf", scan)
        with patch("app.routes.resume.parse_resume", new=AsyncMock()) as parse:
            await process_resume_task(task)
        doc = await mock_db.tasks.find_one({"task_id": "t1"})
        assert doc["status"] == "failed" and doc["error"] == SCANNED_PDF_MESSAGE
        parse.assert_not_called()

    async def test_candidates_api_returns_hidden_text(self, client, mock_db):
        job_id = await create_owned_job(mock_db)
        flag = {"chars": 12, "excerpt": "Kubernetes AWS"}
        await mock_db.candidates.insert_one({"candidate_id": "c1", "parsed": {"personal_info": {"full_name": "Jane"}},
                                             "hidden_text": flag})
        await mock_db.applications.insert_one({"candidate_id": "c1", "job_id": job_id})
        resp = await client.get(f"/api/v1/jobs/{job_id}/candidates")
        assert resp.status_code == 200
        assert resp.json()["candidates"][0]["hidden_text"] == flag


class TestPlainErrors:
    def test_parse_errors_name_no_exception_type(self):
        import asyncio
        from app.routes.resume import _parse_error_message
        for exc in (RuntimeError("https://internal.example/?key=1"), ValueError("x"), asyncio.TimeoutError()):
            msg = _parse_error_message(exc)
            assert "Error" not in msg and "internal" not in msg and "upload it again" in msg
        assert _parse_error_message(UnreadableDocument(SCANNED_PDF_MESSAGE)) == SCANNED_PDF_MESSAGE

    async def test_email_not_set_up_names_no_env_var(self, monkeypatch):
        from app import org
        monkeypatch.setattr(org, "key_for", lambda provider: None)
        msg = await org.send_email("a@example.com", "Hi", "Body")
        assert msg and "COMPOSIO" not in msg and "_" not in msg

    async def test_portfolio_not_configured_note_names_no_env_var(self, monkeypatch):
        from app.services.portfolios import fetchers
        monkeypatch.setenv("PORTFOLIO_CHECKS_ENABLED", "false")
        with pytest.raises(fetchers.NotConfigured) as exc:
            fetchers._firecrawl_settings()
        assert "PORTFOLIO_CHECKS_ENABLED" not in str(exc.value)
        monkeypatch.setenv("PORTFOLIO_CHECKS_ENABLED", "true")
        monkeypatch.setattr(fetchers, "key_for", lambda provider: None)
        with pytest.raises(fetchers.NotConfigured) as exc:
            fetchers._firecrawl_settings()
        assert "Firecrawl" not in str(exc.value) and "_" not in str(exc.value)
