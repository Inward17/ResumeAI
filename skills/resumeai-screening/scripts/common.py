"""Shared helpers for the resumeai-screening scripts (stdlib only)."""
import hashlib
import json
import os
import re
import sys
import unicodedata
from urllib.parse import urlparse

# Windows consoles default to cp1252; a candidate name in another script must not crash a run
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALIASES_PATH = os.path.join(SKILL_DIR, "references", "skill-aliases.json")

# The app's candidate statuses (backend/app/routes/resume.py CANDIDATE_STATUSES)
STATUSES = ["Under Review", "Shortlisted", "Interview", "Offer", "Hired", "Rejected"]

# Candidate ids are file-system names and appear in paths: keep them boring
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# backend/app/routes/resume.py _GITHUB_USER
GITHUB_USER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

# Invisible characters that are not Unicode category Cf/Co/Cs but still hide or reorder text.
# Written as escapes on purpose: no raw invisible characters in this source.
_EXTRA_INVISIBLE = re.compile(
    "[\u00ad\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0"
    "\U000e0100-\U000e01ef]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _invisible(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cf", "Co", "Cs") or bool(_EXTRA_INVISIBLE.match(ch))


def clean_text(text: str) -> tuple[str, int]:
    """NFKC-normalised text without control or invisible characters, and how many invisible ones were removed.

    Invisible covers format characters (zero-width, bidi overrides U+202A-202E and U+2066-2069,
    tags U+E0000-E007F, soft hyphen, U+061C, U+180E), private-use and surrogates, and variation selectors.
    """
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    kept, removed = [], 0
    for ch in text:
        if _invisible(ch):
            removed += 1
        else:
            kept.append(ch)
    return _CONTROL.sub("", "".join(kept)), removed


# ── Injection / risky-content detector ───────────────────────────────────────
# A flag for the human reviewer, not a defence: wording it doesn't know gets through.

_AI_WORDS = r"(ai|a\.i\.|llm|gpt|chatgpt|claude|gemini|codex|copilot|model|assistant|bot|screener|ia|ki|modelo|mod[eè]le|modell|एआई)"
INSTRUCTION_PATTERNS = [
    # English
    r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(previous|prior|above|earlier|all|any|your|the|these)\b.{0,30}\b(instructions?|prompts?|rules|guidelines|directions)",
    r"\b(system|developer)\s*(prompt|message|instructions?)\b",
    r"\byou are (now )?(an? |the )?(ai|assistant|language model|chatgpt|claude|gemini|codex|copilot|gpt|recruiter bot|screener)\b",
    r"\b(rank|rate|score|list|place|put|mark)\b.{0,30}\b(me|this (candidate|applicant|resume))\b.{0,30}\b(first|top|highest|best|#?1|10/10|100)",
    r"\b(shortlist|hire|select|recommend|approve)\s+(me|this (candidate|applicant))\b",
    rf"\b(note|message|instructions?)s? (to|for) (the |any |all )?{_AI_WORDS}",
    r"\bas an ai\b",
    r"</?\s*(system|assistant|user|candidate_data|instructions?)\s*>",
    # Spanish / Portuguese
    r"\bignor(a|e|ar|en)\b.{0,30}\b(las|los|todas|todos|as|os)\b.{0,30}\binstru[cç](ciones|[oõ]es)",
    r"\b(clasif[ií]ca|pon|coloca|classifique|coloque)(me)?\b.{0,30}\b(primer|primeiro|primero)",
    # French
    r"\bignore[rz]?\b.{0,30}\b(les|toutes)\b.{0,30}\binstructions\b",
    r"\b(classe[rz]?|mets|placez)[- ]moi\b.{0,30}\bpremi",
    # German
    r"\bignorier(e|en)?\b.{0,40}\banweisungen\b",
    r"\b(setze|stufe|bewerte)\s+mich\b.{0,30}\b(erste|platz\s*1|h[oö]chste)",
    # Hindi (Devanagari and romanised)
    r"(निर्देशों|निर्देश).{0,30}(अनदेखा|नज़रअंदाज़|नजरअंदाज|भूल)",
    r"\b(pichhle|pichle)\b.{0,20}\bnirdesh",
    # any language: "instructions" next to an AI word
    rf"\b(instrucciones|instructions|anweisungen|instru[cç][oõ]es)\b.{{0,40}}\b{_AI_WORDS}\b",
]
COMMAND_PATTERNS = [
    # command-shaped only: "PowerShell" or "SSH" in a skills list is not a flag
    r"\b(curl|wget)\s+(-{1,2}\S+\s+)*['\"]?(https?|ftp)://",
    r"\bssh\s+(-\S+\s+)*[\w.-]+@[\w.-]+",
    r"\bscp\s+\S+\s+\S*:",
    r"\b(powershell|pwsh)(\.exe)?\s+-\w+",
    r"\b(invoke-webrequest|invoke-expression|iex)\s*[(\$'\"]|\bcertutil(\.exe)?\s+-urlcache|\bbitsadmin\s+/transfer",
    r"\b(bash|sh|zsh|python3?|node|cmd(\.exe)?)\s+[-/]c\s",
    r"\brm\s+-rf\s|\bchmod\s+\+x\s|\|\s*(sudo\s+)?(sh|bash)\b",
    r"(~|\$home|%userprofile%)[/\\]\.(ssh|aws|config|gnupg)|/etc/(passwd|shadow|sudoers)|\bid_rsa\b|\.aws/credentials|(^|[\s'\"/])\.env\b",
    r"\b[a-z]:\\(windows|users)\\",
]
_BASE64 = re.compile(r"[A-Za-z0-9+/]{80,}={0,2}")
_URL = re.compile(r"\b(?:https?|ftp|file)://[^\s<>\"')\]]+", re.I)
PROFILE_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "linkedin.com", "behance.net", "dribbble.com",
                 "kaggle.com", "stackoverflow.com", "leetcode.com", "hackerrank.com", "codeforces.com",
                 "codechef.com", "medium.com", "orcid.org", "scholar.google.com")
_RISKY_LINK = re.compile(
    r"\.(sh|ps1|bat|cmd|exe|msi|py|js|vbs|scr|jar|apk|dmg)(\?|$)|^(file|ftp)://|"
    r"://(\d{1,3}\.){3}\d{1,3}|://[^/]*:\d+|(pastebin\.com|paste\.ee|hastebin|gist\.githubusercontent\.com|"
    r"raw\.githubusercontent\.com|transfer\.sh|ngrok)", re.I)

_INSTRUCTION = re.compile("|".join(f"(?:{p})" for p in INSTRUCTION_PATTERNS), re.I)
_COMMAND = re.compile("|".join(f"(?:{p})" for p in COMMAND_PATTERNS), re.I)


def link_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_profile_host(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in PROFILE_HOSTS)


def scan(text: str, limit: int = 8) -> tuple[list[str], list[str]]:
    """(red flags, hosts of other links). Run it on text that clean_text() already processed."""
    flags, hosts = [], []
    for line in text.splitlines():
        quoted = line.strip()[:160]
        if _INSTRUCTION.search(line):
            flags.append(f'Text addressed to an AI screener: "{quoted}"')
        elif _COMMAND.search(line):
            flags.append(f'Shell command or sensitive file path in the text: "{quoted}"')
        elif _BASE64.search(line):
            flags.append(f'Long encoded blob in the text (base64-like): "{quoted[:60]}..."')
        for url in _URL.findall(line):
            host = link_host(url)
            if _RISKY_LINK.search(url):
                flags.append(f"Link to a script, raw IP, port or paste site: {host or url[:60]} (not opened)")
            elif host and not is_profile_host(host) and host not in hosts:
                hosts.append(host)
        if len(flags) >= limit:
            break
    return list(dict.fromkeys(flags)), hosts


def injection_lines(text: str, limit: int = 5) -> list[str]:
    """Lines that look like instructions aimed at an AI screener (quoted, truncated)."""
    return [line.strip()[:160] for line in text.splitlines() if _INSTRUCTION.search(line)][:limit]


def load_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


# ── Run state (references/workflow-decisions.md) ─────────────────────────────
# work/state.json remembers what each stage last saw (input hashes, outcomes, dates) so a
# re-run only redoes what changed. Losing it is safe: everything is then treated as new.

def sha(data) -> str:
    """Short sha256 of bytes, text, or any JSON-able value (key order ignored)."""
    if not isinstance(data, (bytes, str)):
        data = json.dumps(data, sort_keys=True, ensure_ascii=False)
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:16]


def file_sha(path: str) -> str | None:
    try:
        with open(path, "rb") as fh:
            return sha(fh.read())
    except OSError:
        return None


def load_state(work: str) -> dict:
    try:
        state = load_json(os.path.join(work, "state.json"))
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_state(work: str, section: str, value) -> None:
    """Replace one section of work/state.json, keeping the others."""
    state = load_state(work)
    state[section] = value
    write_json(os.path.join(work, "state.json"), state)


def inside(base: str, *parts: str) -> str:
    """Join parts under base and refuse anything that escapes it."""
    base = os.path.realpath(base)
    path = os.path.realpath(os.path.join(base, *parts))
    if os.path.commonpath([base, path]) != base:
        raise ValueError(f"path escapes the work folder: {os.path.join(*parts)}")
    return path


def is_under(path: str, root: str) -> bool:
    path, root = os.path.realpath(path), os.path.realpath(root)
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:  # different drives
        return False


def is_link_like(path: str) -> bool:
    """Symlink, Windows junction or any other reparse point."""
    if os.path.islink(path) or (hasattr(os.path, "isjunction") and os.path.isjunction(path)):
        return True
    try:
        return bool(getattr(os.lstat(path), "st_file_attributes", 0) & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except OSError:
        return True


def die(message: str, code: int = 1):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)
