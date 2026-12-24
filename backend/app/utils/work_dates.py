"""Work dates that can't be right: a job that starts in the future, or ends before it starts."""
import re
from datetime import date
from typing import Any, Dict, List, Optional

_MONTHS = ("jan(?:uary)?", "feb(?:ruary)?", "mar(?:ch)?", "apr(?:il)?", "may", "june?", "july?", "aug(?:ust)?",
           "sept?(?:ember)?", "oct(?:ober)?", "nov(?:ember)?", "dec(?:ember)?")
_POINT = r"(?:\b({m})\.?,?\s+|(?<!\d)(\d{{1,2}})/)?(?<!\d)((?:19|20)\d{{2}})(?!\d)".format(m="|".join(_MONTHS))
_RANGE = re.compile(_POINT + r"\s*(?:-|–|—|to|until|till)\s*(?:(present|current|now|today|ongoing)\b|" + _POINT + ")", re.IGNORECASE)


def _month(name: Optional[str], number: Optional[str], missing: int) -> int:
    if name:
        return next(i for i, m in enumerate(_MONTHS, 1) if re.fullmatch(m, name, re.IGNORECASE))
    return int(number) if number and 1 <= int(number) <= 12 else missing


def impossible_dates(entry: str, today: Optional[date] = None) -> List[str]:
    """What is wrong with the date ranges in one resume entry, in words; [] when nothing is.

    ponytail: ranges with a four-digit year only ("Jan 2020 - 2022", "01/2020 to present").
    """
    today = today or date.today()
    problems = []
    for m in _RANGE.finditer(entry if isinstance(entry, str) else ""):
        name, number, year, ongoing, end_name, end_number, end_year = m.groups()
        start = (int(year), _month(name, number, 1))
        written = " ".join(m.group(0).split())
        if start > (today.year, today.month):
            problems.append(f"{written}: starts in the future")
        elif not ongoing and (int(end_year), _month(end_name, end_number, 12)) < start:
            problems.append(f"{written}: ends before it starts")
    return problems


def without_impossible_jobs(parsed: Dict[str, Any]) -> Dict[str, Any]:
    """The parsed resume to score: jobs whose dates can't be right are no evidence of work done
    (the dossier shows them with a warning)."""
    jobs = parsed.get("experience")
    return {**parsed, "experience": [e for e in jobs if not impossible_dates(e)]} if isinstance(jobs, list) else parsed
