#!/usr/bin/env python3
"""Turn resumes and cover letters (PDF, DOCX, TXT, MD) into plain text plus a manifest.

    python3 extract.py <file-or-folder>... --out work/

Writes work/text/<id>.txt and work/manifest.json. Files are only read as text:
nothing embedded is opened or run. Unreadable or scanned files are reported, not guessed.
Classification and letter pairing are ported from backend/app/services/cover_letter_service.py.
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from difflib import SequenceMatcher
from xml.etree import ElementTree

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import clean_text, die, inside, injection_lines, write_json  # noqa: E402

ALLOWED = (".pdf", ".docx", ".txt", ".md")
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PAGES = 20
MAX_CHARS = 100_000
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024  # zip-bomb guard
MIN_TEXT_CHARS = 80  # less than this from a PDF usually means a scanned image

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class Unreadable(Exception):
    pass


# ── Readers ──────────────────────────────────────────────────────────────────

def read_pdf(path: str) -> tuple[str, list[str]]:
    with open(path, "rb") as fh:
        if not fh.read(5).startswith(b"%PDF-"):
            raise Unreadable("not a PDF (content does not match the extension)")
    notes = []
    try:
        import pypdf  # optional
    except ImportError:
        pypdf = None
    if pypdf:
        try:
            reader = pypdf.PdfReader(path)
            if reader.is_encrypted:
                raise Unreadable("password-protected PDF")
            if len(reader.pages) > MAX_PAGES:
                notes.append(f"only the first {MAX_PAGES} of {len(reader.pages)} pages were read")
            return "\n".join((p.extract_text() or "") for p in reader.pages[:MAX_PAGES]), notes
        except Unreadable:
            raise
        except Exception as exc:  # malformed PDF
            raise Unreadable(f"PDF could not be read ({type(exc).__name__})")
    exe = shutil.which("pdftotext")
    if not exe:
        raise Unreadable("no PDF reader: install pypdf (pip install pypdf) or poppler's pdftotext")
    try:
        done = subprocess.run([exe, "-q", "-enc", "UTF-8", "-l", str(MAX_PAGES), path, "-"],
                              capture_output=True, timeout=60, check=False)
    except subprocess.TimeoutExpired:
        raise Unreadable("PDF text extraction timed out")
    if done.returncode != 0:
        raise Unreadable("PDF could not be read (encrypted or damaged)")
    notes.append(f"read with pdftotext (first {MAX_PAGES} pages at most)")
    return done.stdout.decode("utf-8", "replace"), notes


def _docx_xml(path: str) -> bytes:
    try:
        with zipfile.ZipFile(path) as zf:
            info = zf.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise Unreadable("DOCX body is too large")
            xml = zf.read(info)
    except (zipfile.BadZipFile, KeyError):
        raise Unreadable("not a valid DOCX file")
    # A DOCX body never needs a DTD; refusing one blocks entity-expansion tricks
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise Unreadable("DOCX body contains a DTD (refused)")
    return xml


def docx_hidden_text(xml: bytes) -> bool:
    """True if the document has hidden (vanish) or white text runs."""
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        return False
    for run in root.iter(f"{W}r"):
        props = run.find(f"{W}rPr")
        if props is None or not "".join(t.text or "" for t in run.iter(f"{W}t")).strip():
            continue
        color = props.find(f"{W}color")
        if props.find(f"{W}vanish") is not None or (
                color is not None and (color.get(f"{W}val") or "").upper() in ("FFFFFF", "FEFEFE")):
            return True
    return False


def read_docx(path: str) -> tuple[str, list[str]]:
    xml = _docx_xml(path)
    notes = ["has hidden or white text"] if docx_hidden_text(xml) else []
    try:
        import docx  # python-docx, optional
    except ImportError:
        docx = None
    if docx:
        try:
            d = docx.Document(path)
            parts = [p.text for p in d.paragraphs]
            for table in d.tables:
                for row in table.rows:
                    parts.append(" | ".join(c.text for c in row.cells))
            return "\n".join(parts), notes
        except Exception:
            pass  # fall back to the XML below
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        raise Unreadable("DOCX body could not be parsed")
    paragraphs = ["".join(t.text or "" for t in p.iter(f"{W}t")) for p in root.iter(f"{W}p")]
    return "\n".join(paragraphs), notes


def read_text(path: str) -> tuple[str, list[str]]:
    with open(path, "rb") as fh:
        raw = fh.read()
    if b"\x00" in raw[:4096]:
        raise Unreadable("binary content in a text file")
    return raw.decode("utf-8", "replace"), []


READERS = {".pdf": read_pdf, ".docx": read_docx, ".txt": read_text, ".md": read_text}


# ── Classification (cover_letter_service.classify_heuristic) ─────────────────

_SALUTATION = re.compile(r"^\s*(dear\b|to whom it may concern|hello\b|greetings\b)", re.I | re.M)
_CLOSING = re.compile(
    r"^\s*(sincerely|yours sincerely|yours faithfully|yours truly|best regards|kind regards|warm regards|"
    r"regards|respectfully|best wishes|thank you for your (time|consideration))\b", re.I | re.M)
_LETTER_PHRASES = re.compile(
    r"\b(i am writing|i'm writing|to apply for|my application for|the (position|role) of|i am excited|"
    r"i look forward to|i would welcome)\b", re.I)
_SECTION = re.compile(
    r"^\s*(education|experience|work experience|professional experience|employment( history)?|skills|"
    r"technical skills|projects|certifications|achievements|summary|objective|publications|internships?)\s*:?\s*$",
    re.I | re.M)
_NAME_LINE = re.compile(r"^[A-Z][A-Za-z'\-]+(?:\s+[A-Z][A-Za-z'\-\.]*){1,3}$")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_STEM_STOP = {"resume", "cv", "cover", "coverletter", "letter", "cl", "application", "final", "updated",
              "new", "copy", "and", "for", "the", "of", "my", "motivation"}


def _tokens(filename: str) -> list[str]:
    return re.findall(r"[a-z]+", os.path.splitext(os.path.basename(filename or "").lower())[0])


def classify(text: str, filename: str = "") -> str:
    """'resume', 'cover_letter' or 'unclear' (the app asks an AI then; here Claude reads it)."""
    tokens = set(_tokens(filename))
    letter = resume = 0
    if tokens & {"cover", "coverletter", "letter", "motivation", "cl"}:
        letter += 3
    if tokens & {"resume", "cv"}:
        resume += 3
    if _SALUTATION.search("\n".join(text.splitlines()[:25])):
        letter += 2
    if _CLOSING.search(text):
        letter += 2
    if _LETTER_PHRASES.search(text):
        letter += 1
    resume += min(2 * len({m.group(1).lower() for m in _SECTION.finditer(text)}), 6)
    if letter >= 4 and resume <= 2:
        return "cover_letter"
    if letter == 0 or resume - letter >= 3:
        return "resume"
    return "unclear"


def filename_stem(filename: str) -> str:
    """'Jane_Doe_Resume.pdf' and 'Jane_Doe_Cover_Letter.pdf' both give 'doe jane'."""
    return " ".join(sorted({t for t in _tokens(filename) if len(t) > 1 and t not in _STEM_STOP}))


def letter_names(text: str) -> list[str]:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    is_name = lambda l: _NAME_LINE.match(l) and not _SALUTATION.match(l) and not _CLOSING.match(l)  # noqa: E731
    names = []
    for i, line in enumerate(lines):
        if _CLOSING.match(line):
            names += [n for n in lines[i + 1:i + 3] if is_name(n)][:1]
    if lines and is_name(lines[0]):
        names.append(lines[0])
    return list(dict.fromkeys(names))


def resume_name(text: str) -> str | None:
    """First name-like line near the top of a resume (only used for pairing)."""
    for line in [l.strip() for l in text.splitlines() if l.strip()][:5]:
        if _NAME_LINE.match(line) and not _SECTION.match(line):
            return line
    return None


def _name_key(name: str) -> str:
    return " ".join(sorted(t for t in re.findall(r"[a-z]+", (name or "").lower()) if len(t) > 1))


def names_match(a: str, b: str) -> bool:
    ka, kb = _name_key(a), _name_key(b)
    return bool(ka and kb) and SequenceMatcher(None, ka, kb).ratio() >= 0.9


def pair_letters(entries: list[dict]) -> None:
    """Set 'pairs_with' on each cover letter: a resume id, or None when unmatched or ambiguous."""
    resumes = [e for e in entries if e["kind"] == "resume"]
    for letter in (e for e in entries if e["kind"] == "cover_letter"):
        stem = letter["stem"]
        by_stem = {r["id"] for r in resumes if stem and r["stem"] == stem}
        by_name = {r["id"] for r in resumes if r.get("name_guess")
                   and any(names_match(n, r["name_guess"]) for n in letter.get("letter_names", []))}
        by_email = {r["id"] for r in resumes if set(r["emails"]) & set(letter["emails"])}
        match = None
        for found in (by_email, by_stem, by_name):
            if len(found) == 1:
                match = next(iter(found))
                break
            if len(found) > 1:
                break  # ambiguous: leave it to the user
        letter["pairs_with"] = match


# ── Main ─────────────────────────────────────────────────────────────────────

def make_id(path: str, used: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", os.path.splitext(os.path.basename(path))[0].lower()).strip("-")[:50] or "file"
    cid, n = base, 1
    while cid in used:
        n += 1
        cid = f"{base}-{n}"
    used.add(cid)
    return cid


def collect(inputs: list[str]) -> list[str]:
    files = []
    for item in inputs:
        if os.path.isdir(item):
            for root, _dirs, names in os.walk(item):
                files += [os.path.join(root, n) for n in sorted(names) if not n.startswith(".")]
        elif os.path.isfile(item):
            files.append(item)
        else:
            print(f"warning: not found: {item}", file=sys.stderr)
    return sorted(dict.fromkeys(files))


def extract_one(path: str) -> dict:
    ext = os.path.splitext(path)[1].lower()
    entry = {"source_file": os.path.basename(path), "kind": None, "status": "ok", "notes": [], "flags": []}
    if ext not in ALLOWED:
        entry.update(status="skipped", notes=[f"unsupported type {ext or '(none)'}; allowed: {', '.join(ALLOWED)}"])
        return entry
    if os.path.islink(path):
        entry.update(status="skipped", notes=["symbolic link, not followed"])
        return entry
    if os.path.getsize(path) > MAX_FILE_BYTES:
        entry.update(status="unreadable", notes=[f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB"])
        return entry
    try:
        text, notes = READERS[ext](path)
    except Unreadable as exc:
        entry.update(status="unreadable", notes=[str(exc)])
        return entry
    text, zero_width = clean_text(text)
    entry["notes"] += notes
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
        entry["notes"].append(f"text cut at {MAX_CHARS} characters")
    if len(re.sub(r"\s", "", text)) < MIN_TEXT_CHARS:
        entry.update(status="unreadable", notes=entry["notes"] + [
            "almost no text: probably a scanned image; OCR was not attempted. Ask for a text-based file."])
        return entry
    if "has hidden or white text" in notes:
        entry["flags"].append("Hidden or white text in the document (possible attempt to steer automated screening)")
    if zero_width >= 5:
        entry["flags"].append(f"{zero_width} invisible zero-width characters removed (possible hidden text)")
    for line in injection_lines(text):
        entry["flags"].append(f'Text addressed to an AI screener: "{line}"')
    entry["text"] = text
    entry["kind"] = classify(text, path)
    entry["stem"] = filename_stem(path)
    entry["emails"] = sorted({e.lower() for e in _EMAIL.findall(text)})
    if entry["kind"] == "cover_letter":
        entry["letter_names"] = letter_names(text)
    else:
        entry["name_guess"] = resume_name(text)
    entry["chars"] = len(text)
    return entry


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("inputs", nargs="+", help="resume / cover-letter files or folders")
    ap.add_argument("--out", required=True, help="work folder (created if missing)")
    args = ap.parse_args(argv)

    files = collect(args.inputs)
    if not files:
        die("no input files found")
    os.makedirs(args.out, exist_ok=True)
    used, entries = set(), []
    for path in files:
        entry = extract_one(path)
        entry["id"] = make_id(path, used)
        text = entry.pop("text", None)
        if text is not None:
            out_path = inside(args.out, "text", entry["id"] + ".txt")
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as fh:
                fh.write(text)
            entry["text_file"] = f"text/{entry['id']}.txt"
        entries.append(entry)
    pair_letters([e for e in entries if e["status"] == "ok"])
    write_json(inside(args.out, "manifest.json"), {"files": entries})

    for e in entries:
        extra = f" -> pairs with {e['pairs_with']}" if e.get("kind") == "cover_letter" else ""
        print(f"{e['status']:<10} {e.get('kind') or '-':<12} {e['id']}  ({e['source_file']}){extra}")
        for note in e["notes"]:
            print(f"           note: {note}")
        for flag in e["flags"]:
            print(f"           FLAG: {flag}")
    ok = sum(e["status"] == "ok" for e in entries)
    print(f"\n{ok}/{len(entries)} files extracted to {os.path.join(args.out, 'text')}; manifest: "
          f"{os.path.join(args.out, 'manifest.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
