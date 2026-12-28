"""
Institution names from free-text education lines (verification and blind screening use them).
"""
import re

from app.utils.text_utils import without_parentheses


INSTITUTION_WORDS = ("university", "institute", "college", "school", "academy", "polytechnic")


INSTITUTION_ACRONYMS = {"iit", "nit", "iiit", "bits", "mit"}


def institution_from_education(line: str) -> str | None:
    """Pick the institution out of a free-text education line."""
    for part in line.replace("|", ",").split(","):
        part = without_parentheses(part)
        lower = part.lower()
        if any(w in lower for w in INSTITUTION_WORDS) or INSTITUTION_ACRONYMS & set(re.findall(r"[a-z]+", lower)):
            # Drop a leading "B.Tech in CS from ..." style prefix
            return part.split(" from ")[-1].split(" at ")[-1].strip()
    return None
