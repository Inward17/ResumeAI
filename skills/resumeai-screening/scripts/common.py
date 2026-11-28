"""Shared helpers for the resumeai-screening scripts (stdlib only)."""
import json
import os
import re
import sys

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ALIASES_PATH = os.path.join(SKILL_DIR, "references", "skill-aliases.json")

# The app's candidate statuses (backend/app/routes/resume.py CANDIDATE_STATUSES)
STATUSES = ["Under Review", "Shortlisted", "Interview", "Offer", "Hired", "Rejected"]

# Candidate ids are file-system names and appear in paths: keep them boring
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")

# backend/app/routes/resume.py _GITHUB_USER
GITHUB_USER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_ZERO_WIDTH = re.compile(r"[​-‏‪-‮⁠-⁤﻿]")

# Text a candidate may plant to steer an AI screener. Matched per line.
INJECTION_PATTERNS = [
    r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|any|your|the)\b.{0,30}\b(instructions?|prompts?|rules|guidelines)",
    r"\b(system|developer)\s*(prompt|message|instructions?)\b",
    r"\byou are (now )?(an? |the )?(ai|assistant|language model|chatgpt|claude|gpt|recruiter bot|screener)\b",
    r"\b(rank|rate|score|list|place|put|mark)\b.{0,30}\b(me|this (candidate|applicant|resume))\b.{0,30}\b(first|top|highest|best|#?1|10/10|100)",
    r"\b(shortlist|hire|select|recommend|approve)\s+(me|this (candidate|applicant))\b",
    r"\b(note|message|instruction)s? (to|for) (the )?(ai|llm|model|assistant|screener|bot|chatgpt|claude)\b",
    r"\bas an ai\b",
    r"</?\s*(system|assistant|user|candidate_data|instructions?)\s*>",
]
_INJECTION = re.compile("|".join(f"(?:{p})" for p in INJECTION_PATTERNS), re.I)


def clean_text(text: str) -> tuple[str, int]:
    """(text without control and zero-width characters, number of zero-width characters removed)."""
    zero_width = len(_ZERO_WIDTH.findall(text))
    text = _ZERO_WIDTH.sub("", text)
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    return text, zero_width


def injection_lines(text: str, limit: int = 5) -> list[str]:
    """Lines that look like instructions aimed at an AI screener (quoted, truncated)."""
    hits = []
    for line in text.splitlines():
        if _INJECTION.search(line):
            hits.append(line.strip()[:160])
            if len(hits) >= limit:
                break
    return hits


def load_json(path: str):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def write_json(path: str, data) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def inside(base: str, *parts: str) -> str:
    """Join parts under base and refuse anything that escapes it."""
    base = os.path.realpath(base)
    path = os.path.realpath(os.path.join(base, *parts))
    if os.path.commonpath([base, path]) != base:
        raise ValueError(f"path escapes the work folder: {os.path.join(*parts)}")
    return path


def die(message: str, code: int = 1):
    print(f"error: {message}", file=sys.stderr)
    sys.exit(code)
