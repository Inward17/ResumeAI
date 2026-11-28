#!/usr/bin/env python3
"""Per-skill evidence scores and role match for every candidate.

    python3 score.py work/job.json work/candidates/ [--out work/scores.json] [--today 2026-11]

Port of backend/app/services/skill_matching (normalizer + evidence_scorer + pipeline)
without embeddings: evidence is a whole-word match of the skill or one of its aliases
(references/skill-aliases.json) in each resume section, so related wording that never
names the skill is not counted. Scores are 0-100; null means nothing could be scored.
"""
import argparse
import datetime
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ALIASES_PATH, die, load_json, write_json  # noqa: E402
from validate import validate_candidate, validate_job  # noqa: E402

# evidence_scorer.SECTION_WEIGHTS without "github" (GitHub feeds credibility here, not role match)
SECTION_WEIGHTS = {"experience": 0.30, "projects": 0.25, "skills": 0.10}
MAX_BONUS_WEIGHT = 0.25
FOUND_THRESHOLD = 3.0      # out of 10
SKILLS_ONLY_CAP = 6.0      # out of 10: a skill only in the skills list can't score higher
OTHER_EVIDENCE = 0.5

# Recency of experience evidence (not in the app, which had no dates in its scorer)
RECENT_MONTHS, OLDER_MONTHS = 24, 60
RECENCY = {"recent": 1.0, "older": 0.75, "old": 0.5, "undated": 0.75}


# ── Aliases (normalizer.normalize_skill) ─────────────────────────────────────

def load_aliases(path: str = ALIASES_PATH) -> dict[str, list[str]]:
    data = load_json(path)
    return {k.lower(): [a.lower() for a in v] for k, v in data.items() if not k.startswith("_")}


def skill_terms(skill: str, aliases: dict[str, list[str]]) -> tuple[str, list[str]]:
    """(canonical name, every term that counts as the skill)."""
    raw = skill.strip()
    key = raw.lower()
    canonical = key if key in aliases else next((c for c, al in aliases.items() if key in al), key)
    terms = [raw, canonical] + aliases.get(canonical, [])
    return canonical, list(dict.fromkeys(t for t in terms if t))


def _pattern(term: str, raw_skill: str) -> re.Pattern:
    body = rf"(?<![\w+#.]){re.escape(term)}(?![\w+#])"
    if len(term) > 2:
        return re.compile(body, re.I)
    # Short names (Go, R, ML) count only as the job wrote them or in capitals
    forms = {term.upper(), term.capitalize()} if term != raw_skill else {term, term.upper()}
    return re.compile("|".join(rf"(?<![\w+#.]){re.escape(f)}(?![\w+#])" for f in sorted(forms)))


def mentions(text: str, terms: list[str], raw_skill: str) -> bool:
    return bool(text) and any(_pattern(t, raw_skill).search(text) for t in terms)


# ── Sections ─────────────────────────────────────────────────────────────────

def _months(value: str | None) -> int | None:
    if not value or not re.match(r"^\d{4}", value):
        return None
    year, month = int(value[:4]), int(value[5:7]) if len(value) >= 7 else 12
    return year * 12 + month


def recency(entry: dict, today: int) -> str:
    end = (entry.get("end") or "").lower()
    if end == "present":
        return "recent"
    ended = _months(end)
    if ended is None:
        return "undated"  # no end date: don't guess
    ago = today - ended
    return "recent" if ago <= RECENT_MONTHS else "older" if ago <= OLDER_MONTHS else "old"


def _join(*parts) -> str:
    return " ".join(p for p in parts if isinstance(p, str) and p.strip())


def sections(candidate: dict) -> dict[str, list[tuple[str, str, str | None]]]:
    """section -> [(text, label shown as evidence, entry-for-recency)]; empty sections left out."""
    out: dict[str, list] = {}
    skills = [s for s in candidate.get("skills") or [] if s.strip()]
    if skills:
        out["skills"] = [(", ".join(skills), "skills list", None)]
    exp = []
    for e in candidate.get("experience") or []:
        text = _join(e.get("title"), e.get("company"), e.get("description"))
        if text:
            when = f"{e.get('start') or '?'} to {e.get('end') or '?'}"
            role = _join(e.get("title"), "at " + e["company"] if e.get("company") else "") or "role"
            exp.append((text, f"{role} ({when}", e))
    if exp:
        out["experience"] = exp
    proj = []
    for p in candidate.get("projects") or []:
        text = _join(p.get("name"), p.get("description"), " ".join(p.get("technologies") or []))
        if text:
            proj.append((text, f"project {p.get('name') or '(unnamed)'}", None))
    if proj:
        out["projects"] = proj
    return out


# ── Scoring (evidence_scorer.score_skill) ────────────────────────────────────

def score_skill(skill: str, secs: dict, aliases: dict, today: int) -> dict:
    canonical, terms = skill_terms(skill, aliases)
    if not secs:
        return {"skill": skill, "canonical": canonical, "score": None, "found": None, "evidence": {}, "where": []}
    evidence, where = {}, []
    for name, items in secs.items():
        best = 0.0
        for text, label, entry in items:
            if mentions(text, terms, skill.strip()):
                if name == "experience":
                    tag = recency(entry, today)
                    value = RECENCY[tag]
                    label = f"{label}, {tag})"
                else:
                    value = 1.0
                best = max(best, value)
                where.append(label)
        evidence[name] = best
    weighted = sum(SECTION_WEIGHTS[s] * ev for s, ev in evidence.items())
    bonus = max(evidence.values()) * MAX_BONUS_WEIGHT
    score_max = sum(SECTION_WEIGHTS[s] for s in evidence) + MAX_BONUS_WEIGHT
    score = round(min((weighted + bonus) / score_max, 1.0) * 10, 2)
    skills_only = evidence.get("skills") == 1.0 and all(
        ev < OTHER_EVIDENCE for s, ev in evidence.items() if s != "skills")
    if skills_only:
        score = min(score, SKILLS_ONLY_CAP)
    return {
        "skill": skill,
        "canonical": canonical,
        "score": round(score * 10, 1),  # 0-100
        "found": score >= FOUND_THRESHOLD,
        "skills_list_only": skills_only,
        "evidence": evidence,
        "where": where[:6],
    }


def score_candidate(candidate: dict, job: dict, aliases: dict, today: int) -> dict:
    required = list(dict.fromkeys(job.get("required_skills") or []))
    preferred = [s for s in dict.fromkeys(job.get("preferred_skills") or []) if s not in required]
    secs = sections(candidate)
    scores = [dict(score_skill(s, secs, aliases, today), required=s in required) for s in required + preferred]
    usable = [s["score"] for s in scores if s["score"] is not None]
    # pipeline.run_unified_skill_scoring: role match = mean over required + preferred skills
    role_match = round(sum(usable) / len(usable), 1) if usable and len(usable) == len(scores) else None
    req = [s for s in scores if s["required"]]
    return {
        "id": candidate["id"],
        "name": candidate.get("name"),
        "role_match": role_match,
        "required_found": None if role_match is None else sum(bool(s["found"]) for s in req),
        "required_total": len(req),
        "missing_required": [s["skill"] for s in req if s["found"] is False],
        "skills": scores,
    }


def rank_key(row: dict):
    return (row["role_match"] is None, -(row["role_match"] or 0), (row.get("name") or row["id"]).lower())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("job")
    ap.add_argument("candidates", help="folder of candidate JSON files")
    ap.add_argument("--out", help="default: scores.json next to job.json")
    ap.add_argument("--today", help="YYYY-MM used for recency (default: this month)")
    args = ap.parse_args(argv)

    job = load_json(args.job)
    errs = validate_job(job)
    if errs:
        die("job.json is invalid:\n  " + "\n  ".join(errs))
    today_s = args.today or datetime.date.today().strftime("%Y-%m")
    today = _months(today_s)
    if not today or not re.match(r"^\d{4}-\d{2}$", today_s):
        die("--today must be YYYY-MM")
    aliases = load_aliases()
    rows, skipped = [], []
    for path in sorted(glob.glob(os.path.join(args.candidates, "*.json"))):
        try:
            cand = load_json(path)
        except ValueError:
            skipped.append(f"{os.path.basename(path)}: not valid JSON")
            continue
        errs = validate_candidate(cand, path)
        if errs:
            skipped.append(f"{os.path.basename(path)}: {errs[0]} (run validate.py)")
            continue
        rows.append(score_candidate(cand, job, aliases, today))
    rows.sort(key=rank_key)
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(args.job)), "scores.json")
    write_json(out, {"job": job["title"], "as_of": today_s, "method": "keyword+alias evidence, no embeddings",
                     "candidates": rows, "skipped": skipped})
    print(f"{'rank':<5}{'role match':<12}{'required':<10}candidate")
    for i, r in enumerate(rows, 1):
        rm = "n/a" if r["role_match"] is None else f"{r['role_match']:.1f}"
        req = "n/a" if r["required_found"] is None else f"{r['required_found']}/{r['required_total']}"
        print(f"{i:<5}{rm:<12}{req:<10}{r.get('name') or r['id']}")
    for s in skipped:
        print(f"skipped: {s}")
    print(f"\nwrote {out}")
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
