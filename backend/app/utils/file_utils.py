import ctypes
import io
import logging
import multiprocessing
import os
import re
import sys
import threading
import unicodedata
import zipfile
from dataclasses import dataclass

import docx
import pdfplumber
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from docx.enum.dml import MSO_COLOR_TYPE, MSO_THEME_COLOR
from docx.oxml.ns import qn
from docx.text.hyperlink import Hyperlink

logger = logging.getLogger(__name__)

# What the first bytes of each accepted upload type must look like
_MAGIC = {
    "pdf": (b"%PDF",),
    "docx": (b"PK\x03\x04",),
    # Real Word 97 files are OLE; .doc files that are really DOCX are common too
    "doc": (b"\xD0\xCF\x11\xE0", b"PK\x03\x04"),
}

SCANNED_PDF_MESSAGE = "This PDF looks scanned (images only). Upload a text PDF or DOCX."
# Text a reader can't see: smaller than this (points), or this close to white (0-255 per channel)
TINY_TEXT_PT = 2.0
NEAR_WHITE = 240
# Fewer letters/digits than this is noise (a stray dot or bullet), not worth a flag
MIN_HIDDEN_CHARS = 3
EXCERPT_CHARS = 200

# Bounds on the work for one uploaded file, whatever its byte size
MAX_DOCUMENT_PAGES = int(os.getenv("MAX_DOCUMENT_PAGES", "30"))
MAX_EXTRACTED_CHARS = int(os.getenv("MAX_EXTRACTED_CHARS", "200000"))
MAX_DOCX_UNCOMPRESSED_MB = int(os.getenv("MAX_DOCX_UNCOMPRESSED_MB", "20"))
MAX_DOCX_RATIO = 100          # uncompressed / compressed, checked once the content passes 1 MB
# Address-space limit for the extraction process (Linux/macOS; Windows has no equivalent)
EXTRACT_MEMORY_MB = int(os.getenv("EXTRACT_MEMORY_MB", "1536"))

TOO_MANY_PAGES_MESSAGE = f"This file has more than {MAX_DOCUMENT_PAGES} pages. Upload a shorter resume."
TOO_MUCH_TEXT_MESSAGE = "This file holds far more text than a resume. Upload a shorter file."
TOO_LARGE_DOCX_MESSAGE = "This document is too large to read. Save it again from Word or upload a PDF."


class UnreadableDocument(ValueError):
    """The file can't be used as a resume; the message is written for the user."""


@dataclass
class Extracted:
    pages: list            # visible text, one entry per page (one entry for non-PDFs)
    hidden: str = ""       # text a reader can't see (invisible, white, tiny); never parsed or scored
    checked: bool = True   # False when the hidden-text check itself failed: the text may include hidden text

    @property
    def text(self) -> str:
        return "\n".join(self.pages)


def content_matches_type(ext: str, content: bytes) -> bool:
    """True if the bytes look like the file type its extension claims."""
    if ext == "txt":
        try:
            content.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    if ext == "pdf":
        # The PDF spec lets the header start anywhere in the first 1024 bytes
        return b"%PDF" in content[:1024]
    return content.startswith(_MAGIC.get(ext, ()))


# ── PDF ────────────────────────────────────────────────────────────────────

# pdfium is not thread-safe and extraction can run in worker threads.
# Uploads are read in a child process (extract_document_bounded), so a timed-out one never holds this.
_PDFIUM_LOCK = threading.Lock()


def _near_white(r, g, b) -> bool:
    return min(r, g, b) >= NEAR_WHITE


def _inside(x, y, box) -> bool:
    left, bottom, right, top = box
    return left <= x <= right and bottom <= y <= top


def _backgrounds(page):
    """(image boxes, coloured-fill boxes) on the page: what light or invisible text may legitimately sit on.

    ponytail: bounding boxes, not exact shapes; objects inside form XObjects are skipped.
    """
    images, fills = [], []
    rgba = [ctypes.c_uint() for _ in range(4)]
    fill_mode, stroke = ctypes.c_int(), ctypes.c_int()
    for obj in page.get_objects(max_depth=1):
        if obj.type == pdfium_c.FPDF_PAGEOBJ_IMAGE:
            images.append(obj.get_bounds())
            fills.append(obj.get_bounds())
        elif obj.type == pdfium_c.FPDF_PAGEOBJ_SHADING:
            fills.append(obj.get_bounds())
        elif obj.type == pdfium_c.FPDF_PAGEOBJ_PATH:
            if not pdfium_c.FPDFPath_GetDrawMode(obj.raw, fill_mode, stroke) or not fill_mode.value:
                continue
            if pdfium_c.FPDFPageObj_GetFillColor(obj.raw, *rgba):
                r, g, b, a = (c.value for c in rgba)
                if a and not _near_white(r, g, b):
                    fills.append(obj.get_bounds())
    return images, fills


def _font_size(tp, i, matrix) -> float:
    """Size as printed: the font size (Tf) scaled by the character's matrix."""
    size = pdfium_c.FPDFText_GetFontSize(tp, i)
    if pdfium_c.FPDFText_GetMatrix(tp, i, matrix):
        size *= abs(matrix.a * matrix.d - matrix.b * matrix.c) ** 0.5
    return size


def _scan_pdf_page(page) -> tuple[str, str]:
    """(visible text, hidden text) of one page, judged per character."""
    images, fills = _backgrounds(page)
    crop = page.get_cropbox()
    tp = page.get_textpage()
    visible, hidden = [], []
    rgba = [ctypes.c_uint() for _ in range(4)]
    matrix = pdfium_c.FS_MATRIX()
    try:
        for i in range(pdfium_c.FPDFText_CountChars(tp)):
            ch = chr(pdfium_c.FPDFText_GetUnicode(tp, i))
            if pdfium_c.FPDFText_IsGenerated(tp, i) or ch.isspace():
                visible.append(ch)
                if hidden and hidden[-1] != " ":
                    hidden.append(" ")
                continue
            left, bottom, right, top = tp.get_charbox(i)
            x, y = (left + right) / 2, (bottom + top) / 2
            obj = pdfium_c.FPDFText_GetTextObject(tp, i)
            mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj) if obj else 0
            pdfium_c.FPDFText_GetFillColor(tp, i, *rgba)
            r, g, b, a = (c.value for c in rgba)
            if mode in (pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE, pdfium_c.FPDF_TEXTRENDERMODE_CLIP):
                # Invisible text over an image is a scan's OCR layer, which is the real content
                is_hidden = not any(_inside(x, y, box) for box in images)
            elif _font_size(tp, i, matrix) <= TINY_TEXT_PT or not _inside(x, y, crop):
                is_hidden = True
            elif a == 0 or _near_white(r, g, b):
                # White text on a coloured band or photo is a normal design; on the page, it's hidden
                is_hidden = a == 0 or not any(_inside(x, y, box) for box in fills)
            else:
                is_hidden = False
            (hidden if is_hidden else visible).append(ch)
    finally:
        tp.close()
    return "".join(visible), "".join(hidden)


def _tidy(text: str) -> str:
    """Join lines the way pdfplumber does, dropping lines emptied by removed hidden text."""
    # pdfium reports some fonts' spaces as no-break spaces (U+00A0): any run of spaces becomes one " "
    lines = (re.sub(r"[^\S\n]+", " ", line).strip() for line in text.replace("\r\n", "\n").split("\n"))
    return "\n".join(line for line in lines if line)


def _scan_pdf(content: bytes) -> tuple[list, str]:
    """(visible text per page, hidden text) using pdfium's per-character render mode, colour and size."""
    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(content)
        try:
            if len(pdf) > MAX_DOCUMENT_PAGES:
                raise UnreadableDocument(TOO_MANY_PAGES_MESSAGE)
            pages, hidden = [], []
            for page in pdf:
                try:
                    vis, hid = _scan_pdf_page(page)
                finally:
                    page.close()
                pages.append(_tidy(vis))
                hidden.append(hid)
            return pages, " ".join(h for h in hidden if h.strip())
        finally:
            pdf.close()


def _check_chars(count: int):
    if count > MAX_EXTRACTED_CHARS:
        raise UnreadableDocument(TOO_MUCH_TEXT_MESSAGE)


def extract_pdf(content: bytes) -> Extracted:
    try:
        with pdfplumber.open(io.BytesIO(content)) as pdf:
            if len(pdf.pages) > MAX_DOCUMENT_PAGES:
                raise UnreadableDocument(TOO_MANY_PAGES_MESSAGE)
            pages, total = [], 0
            for page in pdf.pages:
                text = page.extract_text() or ""
                page.close()
                total += len(text)
                _check_chars(total)
                pages.append(text)
    except UnreadableDocument:
        raise
    except Exception:
        logger.warning("Could not read PDF", exc_info=True)
        return Extracted([""])
    if pages and not any(p.strip() for p in pages):
        raise UnreadableDocument(SCANNED_PDF_MESSAGE)
    try:
        visible, hidden = _scan_pdf(content)
    except Exception:
        # Keep the resume for people to read, but it isn't scored automatically (checked=False)
        logger.warning("Hidden-text check failed for a PDF", exc_info=True)
        return Extracted(pages, checked=False)
    # pdfplumber's layout is kept for normal files; pdfium's text only when something was hidden
    return Extracted(visible, hidden) if hidden.strip() else Extracted(pages)


def read_pdf_bytes(content: bytes) -> str:
    """Visible text of PDF bytes"""
    return extract_pdf(content).text


# ── DOCX ───────────────────────────────────────────────────────────────────

def _fonts(run, para):
    """Run formatting, then its character style chain, then the paragraph style chain."""
    yield run.font
    for style in (run.style, para.style):
        while style is not None:
            yield style.font
            style = style.base_style


def _effective(run, para, get):
    # ponytail: document defaults (w:docDefaults) aren't consulted
    for font in _fonts(run, para):
        value = get(font)
        if value is not None:
            return value
    return None


def _colour(font):
    c = font.color
    if c.type is None:
        return None
    if c.type == MSO_COLOR_TYPE.RGB:
        return tuple(c.rgb) if c.rgb is not None else None
    if c.type == MSO_COLOR_TYPE.THEME:
        return "white" if c.theme_color in (MSO_THEME_COLOR.BACKGROUND_1, MSO_THEME_COLOR.LIGHT_1) else "theme"
    return "auto"


def _shaded(el) -> bool:
    """True when the run or paragraph has a highlight or a non-white shading behind it."""
    pr = el.find(qn("w:rPr")) if el.tag == qn("w:r") else el.find(qn("w:pPr"))
    if pr is None:
        return False
    hl = pr.find(qn("w:highlight"))
    if hl is not None and hl.get(qn("w:val")) not in (None, "none", "white"):
        return True
    shd = pr.find(qn("w:shd"))
    return shd is not None and (shd.get(qn("w:fill")) or "auto").upper() not in ("AUTO", "FFFFFF")


def _docx_run_hidden(run, para) -> bool:
    if _effective(run, para, lambda f: f.hidden):
        return True
    size = _effective(run, para, lambda f: f.size)
    if size is not None and size.pt <= TINY_TEXT_PT:
        return True
    colour = _effective(run, para, _colour)
    white = colour == "white" or (isinstance(colour, tuple) and _near_white(*colour))
    return white and not _shaded(run._r) and not _shaded(para._p)


def _check_docx_size(content: bytes):
    """Refuse a DOCX whose unpacked size (as declared; zipfile won't inflate past it) is out of bounds."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            infos = z.infolist()
    except zipfile.BadZipFile:
        return  # python-docx reports it as unreadable below
    total = sum(i.file_size for i in infos)
    packed = sum(i.compress_size for i in infos) or 1
    if total > MAX_DOCX_UNCOMPRESSED_MB * 1024 * 1024 or (total > 1024 * 1024 and total / packed > MAX_DOCX_RATIO):
        raise UnreadableDocument(TOO_LARGE_DOCX_MESSAGE)


def extract_docx(content: bytes) -> Extracted:
    _check_docx_size(content)
    try:
        doc = docx.Document(io.BytesIO(content))
        lines, hidden, total = [], [], 0
        for para in doc.paragraphs:
            line = []
            for item in para.iter_inner_content():
                for run in (item.runs if isinstance(item, Hyperlink) else [item]):
                    (hidden if _docx_run_hidden(run, para) else line).append(run.text)
                    total += len(run.text)
            _check_chars(total)
            lines.append("".join(line))
        return Extracted(["\n".join(lines).strip()], " ".join(h for h in hidden if h.strip()))
    except UnreadableDocument:
        raise
    except Exception:
        logger.warning("Could not read DOCX", exc_info=True)
        return Extracted([""])


def read_docx_bytes(content: bytes) -> str:
    """Visible text of DOCX bytes"""
    return extract_docx(content).text


# ── Any upload ─────────────────────────────────────────────────────────────

def extract_document(filename: str, content: bytes) -> Extracted:
    """Visible text (per page for PDFs) and hidden text. Raises UnreadableDocument for scanned PDFs."""
    ext = filename.lower().split(".")[-1]
    if ext == "pdf":
        return extract_pdf(content)
    if ext in ("docx", "doc"):
        return extract_docx(content)
    if ext == "txt":
        return Extracted([content.decode("utf-8", errors="ignore")])
    # Fallback: try PDF first, then text
    text = read_pdf_bytes(content)
    return Extracted([text if text else content.decode("utf-8", errors="ignore")])


def read_file(filename: str, content: bytes) -> str:
    """Visible text of an upload, by extension"""
    return extract_document(filename, content).text


# ── Isolated extraction ────────────────────────────────────────────────────
# Uploads are read in a child process so the timeout really stops the work and
# frees its memory (a thread can't be stopped). Tests switch this off to patch internals.
ISOLATE_EXTRACTION = True


def _extract_child(conn, filename: str, content: bytes, memory_mb: int):
    if memory_mb and sys.platform != "win32":
        import resource
        limit = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    try:
        conn.send(("ok", extract_document(filename, content)))
    except UnreadableDocument as e:
        conn.send(("unreadable", str(e)))
    except BaseException as e:  # MemoryError included: report it, never hang the parent
        conn.send(("error", type(e).__name__))
    finally:
        conn.close()


def _extract_isolated(filename: str, content: bytes, timeout: float) -> Extracted:
    # spawn: a fresh interpreter on every OS; fork from a threaded server is unsafe
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_extract_child, args=(child, filename, content, EXTRACT_MEMORY_MB), daemon=True)
    proc.start()
    child.close()
    try:
        if not parent.poll(timeout):
            raise TimeoutError("text extraction timed out")
        try:
            kind, value = parent.recv()
        except EOFError:
            raise RuntimeError("text extraction process ended without a result")
    finally:
        parent.close()
        if proc.is_alive():
            proc.kill()
        proc.join(5)
    if kind == "unreadable":
        raise UnreadableDocument(value)
    if kind == "error":
        raise RuntimeError(f"text extraction failed: {value}")
    return value


async def extract_document_bounded(filename: str, content: bytes, timeout: float) -> Extracted:
    """extract_document with a hard deadline: raises TimeoutError and the work stops with it."""
    import asyncio
    if ISOLATE_EXTRACTION:
        return await asyncio.to_thread(_extract_isolated, filename, content, timeout)
    return await asyncio.wait_for(asyncio.to_thread(extract_document, filename, content), timeout)


def hidden_text_flag(hidden: str) -> dict | None:
    """{"chars", "excerpt"} for the dossier when enough hidden text was found, else None.

    The excerpt is candidate-supplied text: control and format characters are removed
    and it is shortened; the UI shows it as plain text.
    """
    count = sum(ch.isalnum() for ch in hidden or "")
    if count < MIN_HIDDEN_CHARS:
        return None
    clean = "".join(ch for ch in hidden if not unicodedata.category(ch).startswith("C"))
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) > EXCERPT_CHARS:
        clean = clean[:EXCERPT_CHARS].rstrip() + "…"
    return {"chars": count, "excerpt": clean}
