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
from types import SimpleNamespace

import docx
import pdfplumber
import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from docx.enum.dml import MSO_COLOR_TYPE, MSO_THEME_COLOR
from docx.oxml.ns import qn
from docx.text.font import Font
from docx.text.paragraph import Paragraph
from docx.text.run import Run

logger = logging.getLogger(__name__)

# What the first bytes of each accepted upload type must look like
_MAGIC = {
    "pdf": (b"%PDF",),
    "docx": (b"PK\x03\x04",),
    # Only .doc files that are really DOCX: nothing here reads the Word 97 format
    "doc": (b"PK\x03\x04",),
}
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f]")
_WORD_97 = b"\xD0\xCF\x11\xE0"

SCANNED_PDF_MESSAGE = "This PDF looks scanned (images only). Upload a text PDF or DOCX."
# Text a reader can't see: smaller than this (points), or with less contrast (WCAG ratio) against what is behind it
TINY_TEXT_PT = 3.0
MIN_CONTRAST = 1.3
MIN_ALPHA = 25  # of 255: below this even black on white has less contrast than MIN_CONTRAST
# Fewer letters/digits than this is noise (a stray dot or bullet), not worth a flag
MIN_HIDDEN_CHARS = 3
EXCERPT_CHARS = 200

# Pages are drawn at this scale (1 = 72 dpi) to see which text shows, never larger than RENDER_MAX_PX a side
RENDER_SCALE = 2.0
RENDER_MAX_PX = 2400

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


def decode_text(content: bytes) -> str:
    """Text of a .txt file: UTF-8, UTF-16 with a byte-order mark, or Windows-1252 (older Notepad). ValueError if none fits."""
    if content.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = content.decode("utf-16")
    else:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = content.decode("cp1252")
    # Binary data decodes as something too, but text has no control characters
    if _CONTROL.search(text):
        raise ValueError("not a text file")
    return text


def type_error(name: str, ext: str, content: bytes) -> str:
    """The message for a file that isn't what its extension says."""
    if ext == "doc" and content.startswith(_WORD_97):
        return f"{name} is in the old Word 97 format, which can't be read. Save it as .docx or PDF and upload that."
    return f"{name} is not a valid .{ext} file"


def content_matches_type(ext: str, content: bytes) -> bool:
    """True if the bytes look like the file type its extension claims.

    Reads a whole .txt file, so call it off the event loop (asyncio.to_thread).
    """
    if ext == "txt":
        try:
            decode_text(content)
            return True
        except ValueError:
            return False
    if ext == "pdf":
        # The PDF spec lets the header start anywhere in the first 1024 bytes
        return b"%PDF" in content[:1024]
    return content.startswith(_MAGIC.get(ext, ()))


# ── PDF ────────────────────────────────────────────────────────────────────

# pdfium is not thread-safe and extraction can run in worker threads.
# Uploads are read in a child process (extract_document_bounded), so a timed-out one never holds this.
_PDFIUM_LOCK = threading.Lock()


def _luminance(r, g, b) -> float:
    r, g, b = ((c / 255 / 12.92) if c <= 10 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in (r, g, b))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b) -> float:
    """WCAG contrast ratio of two (r, g, b) colours: 1 (the same) to 21 (black on white)."""
    low, high = sorted((_luminance(*a), _luminance(*b)))
    return (high + 0.05) / (low + 0.05)


def _inside(x, y, box) -> bool:
    left, bottom, right, top = box
    return left <= x <= right and bottom <= y <= top


def _drawn(page):
    """contrast(box): how strongly the drawn page varies inside a box in page coordinates (1.0 = one flat
    colour, so nothing can be read there).

    Looking at the picture covers every way to hide text at once: page-coloured, covered by a shape,
    clipped away, on a switched-off layer.
    ponytail: a busy photo behind page-coloured or covered text counts as contrast; draw the page without
    its text and compare the two if that gets used. Transparent text is judged by its own opacity (_see_through).
    """
    scale = min(RENDER_SCALE, RENDER_MAX_PX / max(page.get_size()))
    bitmap = page.render(scale=scale, grayscale=True)
    image = bitmap.to_pil().convert("L")
    width, height = image.size
    x_px, y_px = ctypes.c_int(), ctypes.c_int()

    def pixel(x, y):
        pdfium_c.FPDF_PageToDevice(page.raw, 0, 0, width, height, 0, x, y, x_px, y_px)
        return x_px.value, y_px.value

    def contrast(box) -> float:
        (x0, y0), (x1, y1) = pixel(box[0], box[1]), pixel(box[2], box[3])
        # One pixel around the glyph, so a solid shape like "I" is seen against what surrounds it
        area = (max(min(x0, x1) - 1, 0), max(min(y0, y1) - 1, 0), min(max(x0, x1) + 2, width), min(max(y0, y1) + 2, height))
        if area[0] >= area[2] or area[1] >= area[3]:
            return 1.0
        low, high = image.crop(area).getextrema()
        return _contrast((low,) * 3, (high,) * 3)
    return contrast


def _font_size(tp, i, matrix) -> float:
    """Size as printed: the font size (Tf) scaled by the character's matrix."""
    size = pdfium_c.FPDFText_GetFontSize(tp, i)
    if pdfium_c.FPDFText_GetMatrix(tp, i, matrix):
        size *= abs(matrix.a * matrix.d - matrix.b * matrix.c) ** 0.5
    return size


def _see_through(tp, i, mode, rgba) -> bool:
    """True when nothing of the character is painted: whatever is behind it is all a reader sees."""
    paints = []
    if mode not in (pdfium_c.FPDF_TEXTRENDERMODE_STROKE, pdfium_c.FPDF_TEXTRENDERMODE_STROKE_CLIP):
        paints.append(pdfium_c.FPDFText_GetFillColor)
    if mode in (pdfium_c.FPDF_TEXTRENDERMODE_STROKE, pdfium_c.FPDF_TEXTRENDERMODE_STROKE_CLIP,
                pdfium_c.FPDF_TEXTRENDERMODE_FILL_STROKE, pdfium_c.FPDF_TEXTRENDERMODE_FILL_STROKE_CLIP):
        paints.append(pdfium_c.FPDFText_GetStrokeColor)
    return all(paint(tp, i, *rgba) and rgba[3].value < MIN_ALPHA for paint in paints)


def _scan_pdf_page(page) -> tuple[str, str]:
    """(visible text, hidden text) of one page: judged per character."""
    images = [o.get_bounds() for o in page.get_objects(max_depth=1) if o.type == pdfium_c.FPDF_PAGEOBJ_IMAGE]
    contrast = _drawn(page)
    crop = page.get_cropbox()
    tp = page.get_textpage()
    visible, hidden, word = [], [], []
    matrix = pdfium_c.FS_MATRIX()
    rgba = [ctypes.c_uint() for _ in range(4)]

    def end_word():
        # A thin stroke or full stop has less contrast than the rest of a pale word, so characters are
        # compared with the word's best one, but a readable character never vouches for unreadable ones
        best = max((c for _, c in word), default=0)
        needed = min(MIN_CONTRAST, 1 + (best - 1) * 0.2) if best >= MIN_CONTRAST else MIN_CONTRAST
        for ch, contrast_here in word:
            (visible if contrast_here >= needed else hidden).append(ch)
        word.clear()

    try:
        for i in range(pdfium_c.FPDFText_CountChars(tp)):
            ch = chr(pdfium_c.FPDFText_GetUnicode(tp, i))
            if pdfium_c.FPDFText_IsGenerated(tp, i) or ch.isspace():
                end_word()
                visible.append(ch)
                if hidden and hidden[-1] != " ":
                    hidden.append(" ")
                continue
            box = tp.get_charbox(i)
            x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            obj = pdfium_c.FPDFText_GetTextObject(tp, i)
            mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj) if obj else 0
            if mode in (pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE, pdfium_c.FPDF_TEXTRENDERMODE_CLIP):
                # Invisible text over an image is a scan's OCR layer, which is the real content
                end_word()
                (visible if any(_inside(x, y, b) for b in images) else hidden).append(ch)
            elif _font_size(tp, i, matrix) <= TINY_TEXT_PT or not _inside(x, y, crop) or _see_through(tp, i, mode, rgba):
                end_word()
                hidden.append(ch)
            else:
                word.append((ch, contrast(box)))
        end_word()
    finally:
        tp.close()
    return "".join(visible), "".join(hidden)


def _tidy(text: str) -> str:
    """Join lines the way pdfplumber does, dropping lines emptied by removed hidden text."""
    # pdfium reports some fonts' spaces as no-break spaces (U+00A0): any run of spaces becomes one " "
    lines = (re.sub(r"[^\S\n]+", " ", line).strip() for line in text.replace("\r\n", "\n").split("\n"))
    return "\n".join(line for line in lines if line)


def _scan_pdf(content: bytes) -> tuple[list, str]:
    """(visible text per page, hidden text) using pdfium's render mode, size and drawn page."""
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

def _fonts(run, para, table_fonts=()):
    """Run formatting, then its character style chain, the paragraph style chain and the table style."""
    yield run.font
    for style in (run.style, para.style):
        while style is not None:
            yield style.font
            style = style.base_style
    yield from table_fonts


def _effective(fonts, get):
    # ponytail: document defaults (w:docDefaults) aren't consulted
    for font in fonts:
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
        # ponytail: other theme colours aren't looked up; they count as readable
        return WHITE if c.theme_color in (MSO_THEME_COLOR.BACKGROUND_1, MSO_THEME_COLOR.LIGHT_1) else "theme"
    return "auto"


WHITE = (255, 255, 255)
_HIGHLIGHTS = {"black": (0, 0, 0), "white": WHITE, "yellow": (255, 255, 0), "green": (0, 255, 0), "cyan": (0, 255, 255),
               "magenta": (255, 0, 255), "blue": (0, 0, 255), "red": (255, 0, 0), "darkBlue": (0, 0, 128),
               "darkCyan": (0, 128, 128), "darkGreen": (0, 128, 0), "darkMagenta": (128, 0, 128), "darkRed": (128, 0, 0),
               "darkYellow": (128, 128, 0), "darkGray": (128, 128, 128), "lightGray": (192, 192, 192)}
_HEX = re.compile(r"#?([0-9A-Fa-f]{6})\b")


def _rgb(value):
    found = _HEX.match(value or "")
    return tuple(bytes.fromhex(found.group(1))) if found else None


def _shading(pr):
    """Colour of a w:shd in these properties: (r, g, b), "unknown" (a theme colour), or None when there is none."""
    shd = pr.find(qn("w:shd")) if pr is not None else None
    if shd is None:
        return None
    if shd.get(qn("w:themeFill")) and not _rgb(shd.get(qn("w:fill"))):
        return "unknown"
    return _rgb(shd.get(qn("w:fill")))


def _box_fill(el):
    """Fill of a text box or shape: (r, g, b), "unknown", or None when it has none."""
    if el.tag.endswith("}wsp"):
        props = next((c for c in el if c.tag.endswith("}spPr")), None)
        for fill in (props if props is not None else ()):
            if fill.tag.endswith("}solidFill"):
                rgb = next((c.get("val") for c in fill if c.tag.endswith("}srgbClr")), None)
                return _rgb(rgb) or "unknown"
            if fill.tag.endswith(("}gradFill", "}blipFill", "}pattFill")):
                return "unknown"
        return None
    if el.get("fillcolor") and el.get("filled") not in ("f", "false"):  # VML shapes
        return _rgb(el.get("fillcolor")) or "unknown"
    return None


def _number(parent, path: str, default: int) -> int:
    """The w:val of the first element at ``path`` under ``parent``, as a number."""
    el = parent.find("/".join(map(qn, path.split("/")))) if parent is not None else None
    try:
        return int(el.get(qn("w:val")))
    except (AttributeError, TypeError, ValueError):
        return default


# w:tblLook flags: attribute, and its bit in the older w:val form
_LOOK = {"firstRow": 0x20, "lastRow": 0x40, "firstColumn": 0x80, "lastColumn": 0x100, "noHBand": 0x200, "noVBand": 0x400}


def _table_parts(cell, table, style_pr) -> list:
    """The parts of a table style that apply to this cell, strongest first (ECMA-376 17.7.6)."""
    pr = table.find(qn("w:tblPr"))
    look = pr.find(qn("w:tblLook")) if pr is not None else None

    def on(flag):
        if look is None:
            return False
        if look.get(qn(f"w:{flag}")) is not None:
            return look.get(qn(f"w:{flag}")) in ("1", "true", "on")
        try:
            return bool(int(look.get(qn("w:val")) or "0", 16) & _LOOK[flag])
        except ValueError:
            return False

    rows = [r for r in table.iter(qn("w:tr")) if next(r.iterancestors(qn("w:tbl"))) is table]
    tr = next(cell.iterancestors(qn("w:tr")))
    cells = [c for c in tr.iter(qn("w:tc")) if next(c.iterancestors(qn("w:tr"))) is tr]
    row, place = rows.index(tr), cells.index(cell)
    column = _number(tr, "w:trPr/w:gridBefore", 0) + sum(_number(c, "w:tcPr/w:gridSpan", 1) for c in cells[:place])
    first_row, last_row = on("firstRow") and row == 0, on("lastRow") and row == len(rows) - 1
    first_col, last_col = on("firstColumn") and place == 0, on("lastColumn") and place == len(cells) - 1
    parts = [name for name, here in (
        ("nwCell", first_row and first_col), ("neCell", first_row and last_col),
        ("swCell", last_row and first_col), ("seCell", last_row and last_col),
        ("firstCol", first_col), ("lastCol", last_col), ("firstRow", first_row), ("lastRow", last_row)) if here]
    if not on("noHBand") and not (first_row or last_row):
        band = (row - on("firstRow")) // max(_number(style_pr, "w:tblStyleRowBandSize", 1), 1) % 2
        parts.append(f"band{band + 1}Horz")
    if not on("noVBand") and not (first_col or last_col):
        band = (column - on("firstColumn")) // max(_number(style_pr, "w:tblStyleColBandSize", 1), 1) % 2
        parts.append(f"band{band + 1}Vert")
    return parts + ["wholeTable"]


def _table_style_blocks(cell, table, doc, sets):
    """The formatting blocks of the table's style that apply to this cell, strongest first.
    Nothing when the style never uses ``sets``, the property asked about."""
    styles = [s for s in doc.styles.element.iter(qn("w:style")) if s.get(qn("w:type")) == "table"]
    by_id = {s.get(qn("w:styleId")): s for s in styles}
    pr = table.find(qn("w:tblPr"))
    ref = pr.find(qn("w:tblStyle")) if pr is not None else None
    style = by_id.get(ref.get(qn("w:val"))) if ref is not None else None
    if style is None:  # none chosen: the document's default table style
        style = next((s for s in styles if s.get(qn("w:default")) in ("1", "true", "on")), None)
    chain = []  # the style, then the ones it is based on
    while style is not None and style not in chain:
        chain.append(style)
        ref = style.find(qn("w:basedOn"))
        style = by_id.get(ref.get(qn("w:val"))) if ref is not None else None
    if not any(next(s.iter(qn(sets)), None) is not None for s in chain):
        return
    style_pr = next((p for p in (s.find(qn("w:tblPr")) for s in chain) if p is not None), None)
    for part in _table_parts(cell, table, style_pr):
        for style in chain:
            yield from (b for b in style.iterchildren(qn("w:tblStylePr")) if b.get(qn("w:type")) == part)
            if part == "wholeTable":
                yield style


def _table_style_fill(cell, table, doc):
    """What the table's style paints behind this cell: (r, g, b), "unknown", or None for nothing."""
    for block in _table_style_blocks(cell, table, doc, "w:shd"):
        for props in (block.find(qn("w:pPr")), block.find(qn("w:tcPr"))):
            if props is not None and props.find(qn("w:shd")) is not None:
                return _shading(props)  # None: this part clears the ones under it
    return None


def _table_style_fonts(p, doc) -> list:
    """Text formatting the table style gives a paragraph in a table: hidden text, size, colour."""
    cell = next(p.iterancestors(qn("w:tc")), None)
    if cell is None:
        return []
    blocks = _table_style_blocks(cell, next(cell.iterancestors(qn("w:tbl"))), doc, "w:rPr")
    # Font reads the rPr of whatever it is given
    return [Font(SimpleNamespace(rPr=b.find(qn("w:rPr")))) for b in blocks if b.find(qn("w:rPr")) is not None]


def _behind(run, para, doc):
    """What the run is printed on: (r, g, b), or "unknown" when it can't be told. The nearest background wins."""
    pr = run._r.find(qn("w:rPr"))
    highlight = pr.find(qn("w:highlight")) if pr is not None else None
    if highlight is not None and highlight.get(qn("w:val")) in _HIGHLIGHTS:
        return _HIGHLIGHTS[highlight.get(qn("w:val"))]
    direct = _shading(pr) or _shading(para._p.find(qn("w:pPr")))
    if direct:
        return direct
    style = para.style
    while style is not None:
        direct = _shading(style.element.find(qn("w:pPr")))
        if direct:
            return direct
        style = style.base_style
    cell = None  # the cell whose table style still has a say
    for el in para._p.iterancestors():
        if el.tag == qn("w:tc"):
            props = el.find(qn("w:tcPr"))
            found = _shading(props)
            # Shading set on the cell itself, even "none", replaces the style's
            cell = el if props is None or props.find(qn("w:shd")) is None else None
        elif el.tag == qn("w:tbl"):
            found = _table_style_fill(cell, el, doc) if cell is not None else None
        else:
            found = _box_fill(el)
        if found:
            return found
    return WHITE


def _docx_run_hidden(run, para, doc, table_fonts=()) -> bool:
    fonts = list(_fonts(run, para, table_fonts))  # once: looking styles up is slow
    if _effective(fonts, lambda f: f.hidden):
        return True
    size = _effective(fonts, lambda f: f.size)
    if size is not None and size.pt <= TINY_TEXT_PT:
        return True
    colour = _effective(fonts, _colour)
    if not isinstance(colour, tuple):
        return False  # automatic text colour adapts to its background
    behind = _behind(run, para, doc)
    return behind != "unknown" and _contrast(colour, behind) < MIN_CONTRAST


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


_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def _docx_stories(doc):
    """(element, parent) of each part of the document people read: page headers, body, page footers."""
    def margins(kind):
        for section in doc.sections:
            names = [kind] + ([f"first_page_{kind}"] if section.different_first_page_header_footer else [])
            for part in (getattr(section, name) for name in names):
                if not part.is_linked_to_previous:
                    yield part._element, part
    yield from margins("header")
    yield doc.element.body, doc._body
    yield from margins("footer")


def _own_runs(p):
    """The paragraph's runs, those in links and content controls included, but not those of a text box in it
    (its paragraphs come on their own) or deleted text."""
    for r in p.iter(qn("w:r")):
        if next(r.iterancestors(qn("w:p"))) is p and next(r.iterancestors(qn("w:del"), qn("w:moveFrom")), None) is None:
            yield r


def extract_docx(content: bytes) -> Extracted:
    _check_docx_size(content)
    try:
        doc = docx.Document(io.BytesIO(content))
        lines, hidden, total = [], [], 0
        for element, parent in _docx_stories(doc):
            # Every paragraph wherever it sits: body, tables, text boxes. Shapes are stored twice, once as Fallback
            for p in element.iter(qn("w:p")):
                if next(p.iterancestors(_FALLBACK), None) is not None:
                    continue
                para, line, table_fonts = Paragraph(p, parent), [], _table_style_fonts(p, doc)
                for r in _own_runs(p):
                    run = Run(r, para)
                    (hidden if _docx_run_hidden(run, para, doc, table_fonts) else line).append(run.text)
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
        try:
            return Extracted([decode_text(content)])
        except ValueError:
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
