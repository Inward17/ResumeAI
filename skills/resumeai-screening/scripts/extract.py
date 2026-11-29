#!/usr/bin/env python3
"""Turn resumes and cover letters (PDF, DOCX, TXT, MD) into plain text plus a manifest.

    python3 extract.py <file-or-folder>... --out work/

Writes work/text/<id>.txt (visible text), work/text/<id>.hidden.txt (DOCX text formatted
to be invisible, kept apart and never parsed) and work/manifest.json. Files are only read
as text: nothing embedded is opened or run. Links, junctions and reparse points are skipped.
Unreadable or scanned files are reported, not guessed. Classification and letter pairing are
ported from backend/app/services/cover_letter_service.py.
"""
import argparse
import os
import re
import subprocess
import sys
import threading
import zipfile
import zlib
from difflib import SequenceMatcher
from xml.etree import ElementTree
from xml.parsers import expat

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import (clean_text, die, inside, is_link_like, is_under, load_state, save_state, scan, sha,  # noqa: E402
                    write_json)

ALLOWED = (".pdf", ".docx", ".txt", ".md")
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_PAGES = 20
MAX_CHARS = 100_000
MIN_TEXT_CHARS = 80  # less than this from a PDF usually means a scanned image
PDF_TIMEOUT = 60
# DOCX zip-bomb guards, checked on the central directory before anything is decompressed
MAX_DOCX_MEMBERS = 2000
MAX_DOCX_TOTAL_BYTES = 50 * 1024 * 1024
MAX_DOCX_XML_BYTES = 20 * 1024 * 1024
MAX_DOCX_RATIO = 100

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class Unreadable(Exception):
    pass


# ── PDF ──────────────────────────────────────────────────────────────────────

def find_pdftotext(unsafe_dirs=()) -> str | None:
    """pdftotext from absolute PATH entries only: never the current, input or work folder."""
    names = ["pdftotext.exe"] if os.name == "nt" else ["pdftotext"]
    cwd = os.getcwd()
    for d in os.environ.get("PATH", "").split(os.pathsep):
        d = d.strip('"')
        if not d or not os.path.isabs(d) or os.path.realpath(d) == os.path.realpath(cwd):
            continue
        if any(is_under(d, u) for u in unsafe_dirs):
            continue
        for n in names:
            exe = os.path.join(d, n)
            if os.path.isfile(exe) and os.access(exe, os.X_OK):
                return exe
    return None


def _pypdf_text(path: str) -> tuple[str, list[str]]:
    import pypdf
    reader = pypdf.PdfReader(path)
    if reader.is_encrypted:
        raise Unreadable("password-protected PDF")
    notes = []
    if len(reader.pages) > MAX_PAGES:
        notes.append(f"only the first {MAX_PAGES} of {len(reader.pages)} pages were read")
    return "\n".join((p.extract_text() or "") for p in reader.pages[:MAX_PAGES]), notes


def read_pdf(path: str, unsafe_dirs=()) -> tuple[str, str, list[str]]:
    with open(path, "rb") as fh:
        if not fh.read(5).startswith(b"%PDF-"):
            raise Unreadable("not a PDF (content does not match the extension)")
    try:
        import pypdf  # noqa: F401  optional, preferred
        have_pypdf = True
    except ImportError:
        have_pypdf = False
    if have_pypdf:
        box = {}

        def work():
            try:
                box["ok"] = _pypdf_text(path)
            except Exception as exc:  # noqa: BLE001
                box["err"] = exc

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(PDF_TIMEOUT)
        if t.is_alive():
            raise Unreadable("PDF text extraction timed out")
        if "err" in box:
            if isinstance(box["err"], Unreadable):
                raise box["err"]
            raise Unreadable(f"PDF could not be read ({type(box['err']).__name__})")
        text, notes = box["ok"]
        return text, "", notes
    exe = find_pdftotext(unsafe_dirs)
    if not exe:
        raise Unreadable("no PDF reader: install pypdf (pip install pypdf) or poppler's pdftotext")
    try:
        # absolute input: the subprocess runs in pdftotext's own folder, not the caller's
        done = subprocess.run([exe, "-q", "-enc", "UTF-8", "-l", str(MAX_PAGES), os.path.abspath(path), "-"],
                              capture_output=True, timeout=PDF_TIMEOUT, check=False,
                              cwd=os.path.dirname(exe))
    except subprocess.TimeoutExpired:
        raise Unreadable("PDF text extraction timed out")
    if done.returncode != 0:
        raise Unreadable("PDF could not be read (encrypted or damaged)")
    return done.stdout.decode("utf-8", "replace")[:MAX_CHARS * 2], "", \
        [f"read with pdftotext (first {MAX_PAGES} pages at most)"]


# ── DOCX ─────────────────────────────────────────────────────────────────────

def _refuse_dtd(*_args):
    raise Unreadable("DOCX XML declares a DTD or entities (refused)")


def safe_xml(data: bytes) -> ElementTree.Element:
    """Parse XML with expat, refusing any DOCTYPE or entity declaration (in any encoding, UTF-16 too)."""
    pre = expat.ParserCreate()
    pre.StartDoctypeDeclHandler = _refuse_dtd
    pre.EntityDeclHandler = _refuse_dtd
    pre.UnparsedEntityDeclHandler = _refuse_dtd
    pre.ExternalEntityRefHandler = lambda *a: _refuse_dtd()
    try:
        pre.Parse(data, True)
    except expat.ExpatError:
        raise Unreadable("DOCX XML could not be parsed")
    try:
        return ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise Unreadable("DOCX XML could not be parsed")


def _docx_xml(path: str) -> bytes:
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_DOCX_MEMBERS:
                raise Unreadable("DOCX has too many parts")
            if sum(i.file_size for i in infos) > MAX_DOCX_TOTAL_BYTES:
                raise Unreadable("DOCX unpacks to more than 50 MB (possible zip bomb)")
            for i in infos:
                if i.file_size > 1024 * 1024 and i.file_size > MAX_DOCX_RATIO * max(i.compress_size, 1):
                    raise Unreadable("DOCX part is compressed more than 100:1 (possible zip bomb)")
            info = zf.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise Unreadable("DOCX body is too large")
            with zf.open(info) as fh:  # read at most the cap, whatever the header claims
                xml = fh.read(MAX_DOCX_XML_BYTES + 1)
            if len(xml) > MAX_DOCX_XML_BYTES:
                raise Unreadable("DOCX body is too large")
            return xml
    except (zipfile.BadZipFile, KeyError, EOFError, NotImplementedError, zlib.error, OSError, ValueError):
        raise Unreadable("not a valid DOCX file (damaged or unsupported compression)")


def _near_white(val: str) -> bool:
    val = (val or "").strip().upper()
    if not re.fullmatch(r"[0-9A-F]{6}", val):
        return False
    return all(int(val[i:i + 2], 16) >= 0xF0 for i in (0, 2, 4))


def _run_hidden(props) -> bool:
    if props is None:
        return False
    for tag in ("vanish", "specVanish", "webHidden"):
        el = props.find(W + tag)
        if el is not None and (el.get(W + "val") or "true").lower() not in ("0", "false", "off"):
            return True
    color = props.find(W + "color")
    if color is not None and _near_white(color.get(W + "val")):
        return True
    for tag in ("sz", "szCs"):
        el = props.find(W + tag)
        if el is not None and (el.get(W + "val") or "").isdigit() and int(el.get(W + "val")) <= 4:  # half-points
            return True
    return False


def docx_text(xml: bytes) -> tuple[str, str]:
    """(visible text, hidden text). A run is hidden when vanished, near-white or 2 pt or smaller."""
    root = safe_xml(xml)
    visible, hidden = [], []

    def walk(el, para_vis, para_hid):
        for child in el:
            if child.tag == W + "p":  # nested paragraphs (text boxes) become their own lines
                v, h = [], []
                walk(child, v, h)
                visible.append("".join(v))
                if h:
                    hidden.append("".join(h))
            elif child.tag == W + "r":
                text = "".join((t.text or "") if t.tag == W + "t" else "\t" if t.tag == W + "tab" else "\n"
                               for t in child if t.tag in (W + "t", W + "tab", W + "br"))
                (para_hid if _run_hidden(child.find(W + "rPr")) else para_vis).append(text)
            else:
                walk(child, para_vis, para_hid)

    walk(root, [], [])
    return "\n".join(visible), "\n".join(hidden)


def read_docx(path: str, unsafe_dirs=()) -> tuple[str, str, list[str]]:
    # python-docx is not used: it can't separate hidden runs from visible text
    text, hidden = docx_text(_docx_xml(path))
    return text, hidden, []


def read_text(path: str, unsafe_dirs=()) -> tuple[str, str, list[str]]:
    with open(path, "rb") as fh:
        raw = fh.read(MAX_FILE_BYTES + 1)
    if b"\x00" in raw[:4096]:
        raise Unreadable("binary content in a text file")
    return raw.decode("utf-8", "replace"), "", []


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
    """'resume', 'cover_letter' or 'unclear' (the app asks an AI then; here the agent reads it)."""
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
    """Set 'pairs_with' (a resume id or None) and 'paired_by' on each cover letter.

    An email in common only counts when the signed name also matches the resume's name,
    so a letter can't attach itself to someone else's resume by quoting their address.
    Every pairing is a suggestion for the user to confirm.
    """
    resumes = [e for e in entries if e["kind"] == "resume"]
    for letter in (e for e in entries if e["kind"] == "cover_letter"):
        names = letter.get("letter_names", [])
        name_ok = lambda r: bool(r.get("name_guess")) and any(names_match(n, r["name_guess"]) for n in names)  # noqa: E731
        by_email = {r["id"] for r in resumes if set(r["emails"]) & set(letter["emails"]) and name_ok(r)}
        by_stem = {r["id"] for r in resumes if letter["stem"] and r["stem"] == letter["stem"]}
        by_name = {r["id"] for r in resumes if name_ok(r)}
        letter["pairs_with"], letter["paired_by"] = None, None
        for how, found in (("email and signed name", by_email), ("file name", by_stem), ("signed name", by_name)):
            if len(found) == 1:
                letter["pairs_with"], letter["paired_by"] = next(iter(found)), how
                break
            if len(found) > 1:
                break  # ambiguous: leave it to the user


# ── Main ─────────────────────────────────────────────────────────────────────

def make_id(path: str, used: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", os.path.splitext(os.path.basename(path))[0].lower()).strip("-")[:50] or "file"
    cid, n = base, 1
    while cid in used:
        n += 1
        cid = f"{base}-{n}"
    used.add(cid)
    return cid


def collect(inputs: list[str]) -> tuple[list[str], list[str]]:
    """(files, skipped notes). Links/junctions are never followed and files must stay under their input root."""
    files, skipped = [], []
    for item in inputs:
        if is_link_like(item):
            skipped.append(f"{item}: link or junction, not followed")
            continue
        if os.path.isdir(item):
            root = os.path.realpath(item)
            for cur, dirs, names in os.walk(item, followlinks=False):
                keep = []
                for d in sorted(dirs):
                    if is_link_like(os.path.join(cur, d)):
                        skipped.append(f"{os.path.join(cur, d)}: link or junction, not followed")
                    elif not d.startswith("."):
                        keep.append(d)
                dirs[:] = keep
                for n in sorted(names):
                    p = os.path.join(cur, n)
                    if n.startswith("."):
                        continue
                    if is_link_like(p) or not is_under(p, root):
                        skipped.append(f"{p}: link or outside the input folder, not followed")
                    else:
                        files.append(p)
        elif os.path.isfile(item):
            files.append(item)
        else:
            print(f"warning: not found: {item}", file=sys.stderr)
    return sorted(dict.fromkeys(files)), skipped


def extract_one(path: str, unsafe_dirs=()) -> dict:
    ext = os.path.splitext(path)[1].lower()
    entry = {"source_file": os.path.basename(path), "kind": None, "status": "ok", "notes": [], "flags": []}
    if ext not in ALLOWED:
        entry.update(status="skipped", notes=[f"unsupported type {ext or '(none)'}; allowed: {', '.join(ALLOWED)}"])
        return entry
    if is_link_like(path):
        entry.update(status="skipped", notes=["link or junction, not followed"])
        return entry
    if os.path.getsize(path) > MAX_FILE_BYTES:
        entry.update(status="unreadable", notes=[f"larger than {MAX_FILE_BYTES // (1024 * 1024)} MB"])
        return entry
    try:
        text, hidden, notes = READERS[ext](path, unsafe_dirs)
    except Unreadable as exc:
        entry.update(status="unreadable", notes=[str(exc)])
        return entry
    text, invisible = clean_text(text)
    hidden, hidden_invisible = clean_text(hidden)
    entry["notes"] += notes
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
        entry["notes"].append(f"text cut at {MAX_CHARS} characters")
    if len(re.sub(r"\s", "", text)) < MIN_TEXT_CHARS:
        entry.update(status="unreadable", notes=entry["notes"] + [
            "almost no visible text: probably a scanned image; OCR was not attempted. Ask for a text-based file."])
        return entry
    if hidden.strip():
        entry["hidden_text"] = hidden[:MAX_CHARS]
        entry["flags"].append(f"{len(hidden.split())} words of hidden, white or tiny text (kept out of the "
                              "resume text, not scored; possible keyword stuffing or instructions)")
    if invisible + hidden_invisible:
        entry["flags"].append(f"{invisible + hidden_invisible} invisible Unicode characters removed "
                              "(zero-width, bidi, tag or similar; possible hidden text)")
    flags, hosts = scan(text)
    hidden_flags, _ = scan(hidden)
    entry["flags"] += flags + [f"(in hidden text) {f}" for f in hidden_flags]
    entry["links_not_opened"] = hosts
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


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("inputs", nargs="+", help="resume / cover-letter files or folders")
    ap.add_argument("--out", required=True, help="work folder (created if missing)")
    args = ap.parse_args(argv)

    files, skipped = collect(args.inputs)
    if not files:
        die("no input files found" + (f" ({len(skipped)} links skipped)" if skipped else ""))
    os.makedirs(args.out, exist_ok=True)
    unsafe = [os.path.realpath(args.out)] + [os.path.realpath(i if os.path.isdir(i) else os.path.dirname(i) or ".")
                                             for i in args.inputs]
    used, entries = set(), []
    seen = load_state(args.out).get("extract") or {}  # id -> text hash from the last run
    for path in files:
        entry = extract_one(path, unsafe)
        entry["id"] = make_id(path, used)
        text = entry.pop("text", None)
        hidden = entry.pop("hidden_text", None)
        if text is not None:
            _write(inside(args.out, "text", entry["id"] + ".txt"), text)
            entry["text_file"] = f"text/{entry['id']}.txt"
            entry["text_sha"] = sha(text)
            # new / changed: (re)parse in Stage 3; unchanged: keep the candidate JSON
            entry["change"] = ("new" if entry["id"] not in seen else
                               "unchanged" if seen[entry["id"]] == entry["text_sha"] else "changed")
        if hidden:
            _write(inside(args.out, "text", entry["id"] + ".hidden.txt"), hidden)
            entry["hidden_text_file"] = f"text/{entry['id']}.hidden.txt"
        entries.append(entry)
    pair_letters([e for e in entries if e["status"] == "ok"])
    removed = sorted(set(seen) - {e["id"] for e in entries})
    write_json(inside(args.out, "manifest.json"), {"files": entries, "skipped_links": skipped, "removed": removed})
    save_state(args.out, "extract", {e["id"]: e["text_sha"] for e in entries if e.get("text_sha")})

    for e in entries:
        extra = ""
        if e.get("kind") == "cover_letter":
            extra = f" -> suggested pair {e['pairs_with']} (by {e['paired_by']}; confirm)" if e.get("pairs_with") \
                else " -> no matching resume"
        change = f" [{e['change']}]" if e.get("change") else ""
        print(f"{e['status']:<10} {e.get('kind') or '-':<12} {e['id']}{change}{extra}")
        for note in e["notes"]:
            print(f"           note: {note}")
        for flag in e["flags"]:
            print(f"           FLAG: {flag}")
    for s in skipped:
        print(f"skipped    {s}")
    for r in removed:
        print(f"removed    {r} (in the last run, not in this one: its old results are stale)")
    ok = sum(e["status"] == "ok" for e in entries)
    print(f"\n{ok}/{len(entries)} files extracted to {os.path.join(args.out, 'text')}; manifest: "
          f"{os.path.join(args.out, 'manifest.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
