"""
Resume text extraction safety: hidden PDF/DOCX text is kept out of parsing and
scoring and shown as a warning; scanned PDFs fail with a clear message; user-facing
errors don't name environment variables or exception types.
"""
import io
import os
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


def make_pdf(stream: bytes, resources: bytes = b"") -> bytes:
    """A one-page US Letter PDF with Helvetica as /F1 and the given content stream."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> "
            + resources + b" >> /Contents 5 0 R >>",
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

    @pytest.mark.parametrize("stream", [
        line(600, b"Kubernetes", pre=b"0.93 0.93 0.93 rg"),                                     # pale grey
        line(600, b"Kubernetes") + b"1 1 1 rg 40 590 400 30 re f\n",                          # covered by a box
        b"0 0 0 rg 40 590 400 30 re f\n" + line(600, b"Kubernetes"),                          # black on black
        b"q 0 0 1 1 re W n " + line(600, b"Kubernetes") + b"Q\n",                             # clipped away
        line(600, b"Kubernetes", size=b"2.5"),                                                # tiny
    ])
    def test_text_that_does_not_show_on_the_drawn_page_is_hidden(self, stream):
        doc = extract_document("r.pdf", make_pdf(line(700, b"Jane Doe, SQL.") + stream))
        assert doc.text == "Jane Doe, SQL." and "Kubernetes" in doc.hidden

    @pytest.mark.parametrize("alpha", [b"0", b"0.03"])
    def test_transparent_text_over_artwork_is_hidden(self, alpha):
        stripes = b"".join(b"0.1 0.2 0.5 rg %d 590 4 30 re f\n" % x for x in range(60, 300, 8))
        see_through = b"q /Clear gs " + line(600, b"Kubernetes", pre=b"0 0 0 rg") + b"Q\n"
        pdf = make_pdf(line(700, b"Jane Doe, SQL.") + stripes + see_through, b"/ExtGState << /Clear << /ca " + alpha + b" >> >>")
        doc = extract_document("r.pdf", pdf)
        assert "Kubernetes" in doc.hidden and "Kubernetes" not in doc.text and "Jane Doe, SQL." in doc.text

    def test_outlined_text_is_judged_by_its_outline(self):
        pdf = make_pdf(b"q /Clear gs " + line(700, b"Jane Doe", pre=b"1 Tr 0 0 0 RG", size=b"30") + b"Q", b"/ExtGState << /Clear << /ca 0 >> >>")
        assert extract_document("r.pdf", pdf).text == "Jane Doe"

    @pytest.mark.parametrize("hide", [b"1 1 1 rg", b"0.95 0.95 0.95 rg", b"3 Tr"])
    def test_hidden_text_joined_to_a_visible_letter(self, hide):
        for stream in (b"(X) Tj " + hide + b" (Kubernetes) Tj", hide + b" (Kubernetes) Tj 0 Tr 0 0 0 rg (X) Tj"):
            doc = extract_document("r.pdf", make_pdf(line(700, b"Jane Doe, SQL.") + b"BT /F1 12 Tf 72 600 Td " + stream + b" ET"))
            assert "ubernete" in doc.hidden and "ubernete" not in doc.text and "X" in doc.text

    def test_word_half_covered_by_a_box(self):
        doc = extract_document("r.pdf", make_pdf(line(700, b"XKubernetes") + b"1 1 1 rg 81 690 200 30 re f"))
        assert "ubernetes" in doc.hidden and "ubernetes" not in doc.text

    def test_pale_but_readable_text_is_kept(self):
        doc = extract_document("r.pdf", make_pdf(line(700, b"i. l - Jane | SQL", pre=b"0.6 0.6 0.6 rg", size=b"7")))
        assert doc.hidden == "" and "Jane | SQL" in doc.text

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

    def test_hidden_check_failure_keeps_the_resume_marked_unchecked(self):
        with patch("app.utils.file_utils._scan_pdf", side_effect=RuntimeError("pdfium broke")):
            doc = extract_document("r.pdf", STUFFED)
        assert "Jane Doe" in doc.text and doc.hidden == "" and doc.checked is False
        assert extract_document("r.pdf", STUFFED).checked is True


# Real resume exports embed TrueType fonts as CID fonts (Word, Google Docs, Canva), lay text out in
# columns and put white text on coloured bands; scans carry an invisible OCR layer over an image.
# pdfium writes PDFs the same way, so these are built with it from a system font.
_FONTS = ["C:/Windows/Fonts/arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
          "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf"]
_FONT = next((f for f in _FONTS if os.path.exists(f)), None)
BLACK, WHITE, GREY = (0, 0, 0), (255, 255, 255), (110, 110, 110)


def export_pdf(items, scanned=False) -> bytes:
    """One US Letter page: ("rect", x, y, w, h, rgb) fills and (x, y, text, size, rgb[, render mode]) text in an
    embedded CID TrueType font; scanned=True puts a full-page image underneath."""
    import ctypes
    import pypdfium2 as pdfium
    import pypdfium2.raw as raw
    from PIL import Image
    pdf = pdfium.PdfDocument.new()
    page = pdf.new_page(612, 792)
    data = open(_FONT, "rb").read()
    font = raw.FPDFText_LoadFont(pdf.raw, (ctypes.c_uint8 * len(data)).from_buffer_copy(data), len(data),
                                 raw.FPDF_FONT_TRUETYPE, True)
    if scanned:
        img = pdfium.PdfImage.new(pdf)
        img.set_bitmap(pdfium.PdfBitmap.from_pil(Image.new("RGB", (100, 130), (250, 250, 245))))
        img.set_matrix(pdfium.PdfMatrix().scale(612, 792))
        page.insert_obj(img)
    for item in items:
        if item[0] == "rect":
            obj = raw.FPDFPageObj_CreateNewRect(*item[1:5])
            raw.FPDFPath_SetDrawMode(obj, raw.FPDF_FILLMODE_WINDING, False)
            rgb = item[5]
        else:
            x, y, text, size, rgb, *mode = item
            obj = raw.FPDFPageObj_CreateTextObj(pdf.raw, font, size)
            wide = (text + "\0").encode("utf-16-le")
            raw.FPDFText_SetText(obj, ctypes.cast(ctypes.create_string_buffer(wide, len(wide)), ctypes.POINTER(raw.FPDF_WCHAR)))
            if mode:
                raw.FPDFTextObj_SetTextRenderMode(obj, mode[0])
            raw.FPDFPageObj_Transform(obj, 1, 0, 0, 1, x, y)
        raw.FPDFPageObj_SetFillColor(obj, *rgb, 255)
        raw.FPDFPage_InsertObject(page.raw, obj)
    page.gen_content()
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


# Two columns and a navy sidebar with the name and contact details in white
TWO_COLUMN = [("rect", 0, 0, 190, 792, (30, 50, 90)),
              (20, 740, "Jane Doe", 20, WHITE), (20, 715, "jane@example.com", 9, WHITE),
              (20, 690, "Skills: Python, SQL", 9, WHITE),
              (210, 740, "Experience", 14, BLACK), (210, 720, "Data engineer at Acme Corp, 2021 to 2024", 10, BLACK),
              (210, 705, "Built ETL pipelines in Airflow", 10, GREY),
              # Below the experience block: at x=400 the long experience line (wider in Linux's
              # DejaVu Sans than in Windows' Arial) overlapped this column and pdfium interleaved them
              (210, 660, "Education", 14, BLACK), (210, 640, "B.E. Pune University", 10, BLACK)]


@pytest.mark.skipif(_FONT is None, reason="no TrueType font on this machine to embed")
class TestRealWorldLikePdfs:
    def test_two_column_export_with_embedded_font_and_white_sidebar_text(self):
        doc = extract_document("r.pdf", export_pdf(TWO_COLUMN))
        assert doc.hidden == "" and doc.checked
        for words in ("Jane Doe", "jane@example.com", "Skills: Python, SQL", "Built ETL pipelines in Airflow",
                      "B.E. Pune University"):
            assert words in doc.text, words

    def test_stuffing_in_an_export_is_found_and_the_text_stays_clean(self):
        doc = extract_document("r.pdf", export_pdf(TWO_COLUMN + [(210, 400, "Kubernetes Terraform expert", 10, WHITE),
                                                                 (210, 380, "Rust Haskell", 1, BLACK)]))
        assert "Kubernetes" in doc.hidden and "Haskell" in doc.hidden
        assert "Kubernetes" not in doc.text and "Haskell" not in doc.text
        # pdfium's text is used here: plain spaces, and the white sidebar text is still visible
        assert "Jane Doe" in doc.text and "Data engineer at Acme Corp, 2021 to 2024" in doc.text
        assert "\xa0" not in doc.text

    def test_ocr_layer_over_a_scanned_page(self):
        doc = extract_document("r.pdf", export_pdf([(72, 700, "Scanned resume of John Roe", 12, BLACK, 3)], scanned=True))
        assert doc.text == "Scanned resume of John Roe" and doc.hidden == ""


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


    def test_pale_and_matching_colours_are_hidden(self):
        def build(d):
            d.add_paragraph("Python developer")
            d.add_paragraph().add_run("Kubernetes").font.color.rgb = RGBColor(0xEE, 0xEE, 0xEE)
            p = d.add_paragraph()
            p.add_run("Terraform").font.color.rgb = RGBColor(0x1F, 0x38, 0x64)
            _shade(p)
        doc = extract_document("r.docx", _docx_bytes(build))
        assert doc.text == "Python developer" and "Kubernetes" in doc.hidden and "Terraform" in doc.hidden

    def test_tables_headers_and_text_boxes_are_read_in_order(self):
        def build(d):
            d.sections[0].header.paragraphs[0].text = "Asha Verma"
            d.add_paragraph("Summary")
            table = d.add_table(rows=1, cols=2)
            table.cell(0, 0).text, table.cell(0, 1).text = "Skills", "Python"
            nested = table.cell(0, 1).add_table(rows=1, cols=1)
            nested.cell(0, 0).text = "Kafka"
            white = table.cell(0, 0).add_paragraph().add_run("On dark cell")
            white.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
            shd = OxmlElement("w:shd")
            shd.set(qn("w:val"), "clear")
            shd.set(qn("w:fill"), "1F3864")
            table.cell(0, 0)._tc.get_or_add_tcPr().append(shd)
            box = d.add_paragraph("Before box").add_run()._r
            content = OxmlElement("w:txbxContent")
            inner = OxmlElement("w:p")
            run, text = OxmlElement("w:r"), OxmlElement("w:t")
            text.text = "In a text box"
            run.append(text), inner.append(run), content.append(inner)
            pict = OxmlElement("w:pict")
            pict.append(content), box.append(pict)
            d.sections[0].footer.paragraphs[0].text = "asha@example.test"
        doc = extract_document("r.docx", _docx_bytes(build))
        assert [x for x in doc.text.split("\n") if x] == ["Asha Verma", "Summary", "Skills", "On dark cell", "Python", "Kafka",
                                                          "Before box", "In a text box", "asha@example.test"]
        assert doc.hidden == ""


class TestTableStyles:
    """White text counts only in the cells the table's style really colours."""

    @staticmethod
    def _read(style, look=None, direct=None, rows=4, cols=3):
        def build(d):
            table = d.add_table(rows=rows, cols=cols, style=style)
            if look is not None:
                el = table._tbl.tblPr.find(qn("w:tblLook"))
                for name in list(el.attrib):
                    del el.attrib[name]
                el.set(qn("w:val"), look)
            for r in range(rows):
                for c in range(cols):
                    cell = table.cell(r, c)
                    cell.paragraphs[0].add_run(f"r{r}c{c}").font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
                    if direct:
                        shd = OxmlElement("w:shd")
                        shd.set(qn("w:val"), "clear")
                        shd.set(qn("w:fill"), direct)
                        cell._tc.get_or_add_tcPr().append(shd)
        return set(extract_document("r.docx", _docx_bytes(build)).text.split())

    def test_only_the_header_row_is_coloured(self):
        # Medium Shading 1 Accent 1: dark first row; bands pale enough that white text can't be read
        assert self._read("Medium Shading 1 Accent 1", "0420") >= {"r0c0", "r0c1", "r0c2"}
        assert not {"r2c0", "r2c1", "r2c2"} & self._read("Medium Shading 1 Accent 1", "0420")
        assert not {"r0c0", "r2c0"} & self._read("Medium Shading 1 Accent 1", "0600")  # header row switched off

    def test_a_style_colouring_every_cell(self):
        assert self._read("Dark List Accent 1", "0600") == {f"r{r}c{c}" for r in range(4) for c in range(3)}

    def test_shading_on_the_cell_replaces_the_styles(self):
        assert self._read("Dark List Accent 1", "0600", direct="auto") == set()

    def test_plain_table(self):
        assert self._read("Table Grid") == set()

    @pytest.mark.parametrize("part, gone", [(None, {"r0c0", "r1c0"}), ("firstRow", {"r0c0"})])
    @pytest.mark.parametrize("tag, val", [("w:vanish", None), ("w:color", "FFFFFF"), ("w:sz", "2")])
    @pytest.mark.parametrize("where", ["chosen", "based on", "default"])
    def test_text_the_table_style_hides(self, part, gone, tag, val, where):
        def build(d):
            d.styles.add_style("Child", WD_STYLE_TYPE.TABLE).base_style = d.styles["Table Grid"]
            table = d.add_table(rows=2, cols=1, style={"chosen": "Table Grid", "based on": "Child"}.get(where))
            if where == "default":
                table._tbl.tblPr.remove(table._tbl.tblPr.find(qn("w:tblStyle"))) if table._tbl.tblPr.find(qn("w:tblStyle")) is not None else None
            for r in range(2):
                table.cell(r, 0).text = f"r{r}c0"
            block = d.styles["Normal Table" if where == "default" else "Table Grid"].element
            if part:
                el = OxmlElement("w:tblStylePr")
                el.set(qn("w:type"), part)
                block.append(el)
                block = el
            rpr, prop = OxmlElement("w:rPr"), OxmlElement(tag)
            if val:
                prop.set(qn("w:val"), val)
            rpr.append(prop)
            block.append(rpr)
        got = extract_document("r.docx", _docx_bytes(build))
        assert set(got.text.split()) == {"r0c0", "r1c0"} - gone and set(got.hidden.split()) == gone

    def test_a_white_header_on_a_dark_row_is_read(self):
        def build(d):
            table = d.add_table(rows=2, cols=1, style="Medium Shading 1 Accent 1")  # white header text comes from the style
            for r in range(2):
                table.cell(r, 0).text = f"r{r}c0"
        got = extract_document("r.docx", _docx_bytes(build))
        assert set(got.text.split()) == {"r0c0", "r1c0"} and not got.hidden.strip()


class TestOldFiles:
    def test_text_from_older_windows_programs(self):
        for encoding in ("utf-8", "utf-8-sig", "utf-16", "cp1252"):
            assert read_file("r.txt", "José – Python".encode(encoding)) == "José – Python", encoding

    def test_word_97_message_says_what_to_do(self):
        from app.utils.file_utils import type_error
        assert ".docx or PDF" in type_error("cv.doc", "doc", b"\xD0\xCF\x11\xE0")
        assert type_error("cv.pdf", "pdf", b"hello") == "cv.pdf is not a valid .pdf file"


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
        from app.services.resume_pipeline import process_resume_task
        task = await _queued_task(mock_db, tmp_path, "t1_resume.pdf", STUFFED)
        parse = AsyncMock(return_value=sample_parsed_resume)
        with patch("app.services.resume_pipeline.parse_resume", new=parse), \
             patch("app.services.cover_letter_service.classify", new=AsyncMock(return_value="resume")), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.services.resume_pipeline._run_unified_verification", new=AsyncMock()):
            await process_resume_task(task)
        parsed_text = parse.await_args.args[0]
        assert "Python developer" in parsed_text and "Kubernetes" not in parsed_text
        cand = await mock_db.candidates.find_one({"candidate_id": "t1"})
        assert cand["hidden_text"]["chars"] > 30 and "Kubernetes" in cand["hidden_text"]["excerpt"]

    async def test_clean_resume_has_no_flag(self, mock_db, tmp_path, sample_parsed_resume):
        from app.services.resume_pipeline import process_resume_task
        task = await _queued_task(mock_db, tmp_path, "t1_resume.pdf", make_pdf(line(700, b"Jane Doe resume")))
        with patch("app.services.resume_pipeline.parse_resume", new=AsyncMock(return_value=sample_parsed_resume)), \
             patch("app.services.cover_letter_service.classify", new=AsyncMock(return_value="resume")), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.services.resume_pipeline._run_unified_verification", new=AsyncMock()):
            await process_resume_task(task)
        assert (await mock_db.candidates.find_one({"candidate_id": "t1"}))["hidden_text"] is None

    async def test_failed_hidden_text_check_keeps_candidate_unscored(self, client, mock_db, tmp_path, sample_parsed_resume):
        from app.services.resume_pipeline import UNCHECKED_SCORE_NOTE
        from app.services.resume_pipeline import _create_application, process_resume_task
        job_id = await create_owned_job(mock_db)
        task = await _queued_task(mock_db, tmp_path, "t1_resume.pdf", STUFFED)
        with patch("app.utils.file_utils._scan_pdf", side_effect=RuntimeError("pdfium broke")), \
             patch("app.services.resume_pipeline.parse_resume", new=AsyncMock(return_value=sample_parsed_resume)), \
             patch("app.services.cover_letter_service.classify", new=AsyncMock(return_value="resume")), \
             patch("app.services.embedding_service.generate_embedding", return_value=[0.0] * 384), \
             patch("app.services.resume_pipeline._run_unified_verification", new=AsyncMock()):
            await process_resume_task(task)
        cand = await mock_db.candidates.find_one({"candidate_id": "t1"})
        assert cand["hidden_text_unchecked"] is True and cand["parsed"]  # kept for people to read

        # Verification found sources, but nothing from this text is scored
        verification = {"verificationStatus": {"github": "verified"}, "githubData": {"score": 80},
                        "matchScore": {"overallCredibility": 77, "experienceMatch": 60}}
        with patch("app.services.resume_pipeline.run_unified_skill_scoring", new=AsyncMock()) as scoring, \
             patch("app.services.resume_pipeline.compute_skill_matches") as fallback:
            await _create_application("t1", job_id, verification_data=verification)
        scoring.assert_not_called()
        fallback.assert_not_called()
        details = (await mock_db.applications.find_one({"candidate_id": "t1"}))["score_details"]
        assert details["jd_match_score"] is None and details["overall_score"] is None and details["skill_matches"] == []
        assert details["score_source"] == "unchecked" and details["score_note"] == UNCHECKED_SCORE_NOTE

        row = (await client.get(f"/api/v1/jobs/{job_id}/candidates")).json()["candidates"][0]
        assert row["jd_match_score"] is None and row["verification_score"] is None and row["github_score"] is None
        assert row["score_note"] == UNCHECKED_SCORE_NOTE

    async def test_scanned_pdf_fails_with_clear_message(self, mock_db, tmp_path):
        from app.services.resume_pipeline import process_resume_task
        scan = make_pdf(b"q 612 0 0 792 0 0 cm BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI Q")
        task = await _queued_task(mock_db, tmp_path, "t1_scan.pdf", scan)
        with patch("app.services.resume_pipeline.parse_resume", new=AsyncMock()) as parse:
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
        from app.services.resume_pipeline import _parse_error_message
        for exc in (RuntimeError("https://internal.example/?key=1"), ValueError("x"), asyncio.TimeoutError()):
            msg = _parse_error_message(exc)
            assert "Error" not in msg and "internal" not in msg and "upload it again" in msg
        assert _parse_error_message(UnreadableDocument(SCANNED_PDF_MESSAGE)) == SCANNED_PDF_MESSAGE

    async def test_email_not_set_up_names_no_env_var(self, monkeypatch):
        from app import org
        monkeypatch.setattr(org, "key_for", lambda provider: None)
        msg = await org.send_email("a@example.com", "Hi", "Body", org_id="o1", user=None)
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
