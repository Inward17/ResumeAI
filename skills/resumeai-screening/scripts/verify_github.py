#!/usr/bin/env python3
"""Check the GitHub accounts named on resumes with the public GitHub REST API.

    python3 verify_github.py work/                 # dry run: lists what would be looked up, sends nothing
    python3 verify_github.py work/ --yes-network   # only after the user agreed
    [--force] [--max-age-days 30] [--only id1,id2]

A candidate is looked up again only when it was never checked, the GitHub link changed, the
last check was not_checked (rate limited, unreachable) or partial, the candidate JSON changed,
or the last check is older than --max-age-days; otherwise the saved result is kept
(work/state.json, references/workflow-decisions.md). --force looks everyone up again.

Optional GITHUB_TOKEN env var raises the rate limit; it is sent as a header only.
Only https://api.github.com is contacted (2 requests per candidate), redirects are
refused, and nothing from the resume is used except a validated username.
Writes work/github/<id>.json. Port of the REST-only parts of
backend/app/services/github_services_v2 (repository stats, project matching, signal fusion).
"""
import argparse
import datetime
import glob
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from difflib import SequenceMatcher
from urllib.parse import quote, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from score import load_aliases, skill_terms  # noqa: E402
from common import GITHUB_USER_RE, ID_RE, inside, load_json, load_state, save_state, sha, write_json  # noqa: E402

API = "https://api.github.com"
TIMEOUT = 15
MAX_BYTES = 5 * 1024 * 1024

# github_services_v2/config.py
SIGNAL_WEIGHTS = {"ResumeConsistency": 0.20, "RepositoryAuthenticity": 0.20}  # the others need cloning
REPO_AUTH = {"original": 0.40, "depth": 0.25, "recency": 0.15, "non_trivial": 0.20}
COMMIT_DEPTH_CAP, RECENCY_FULL_DAYS, RECENCY_ZERO_DAYS = 50.0, 90, 365
FUZZY_MATCH_THRESHOLD = 85
MIN_SIGNALS_FOR_CONFIDENCE = 3
TRIVIAL_TOKENS = {"todo", "clone", "calculator", "test", "demo", "practice", "tutorial", "learning",
                  "sample", "example", "helloworld"}
TRIVIAL_EXCLUSIONS = ["machine-learning", "deep-learning", "reinforcement-learning", "machine_learning",
                      "deep_learning", "reinforcement_learning", "hackathon", "competition", "challenge"]
MAX_REPO_PAGES = 3  # 100 repos per page: up to 300 repos, beyond that the result is marked partial

# Skills that are GitHub languages, so "claimed but no repo in it" is worth showing
LANGUAGES = {"python", "javascript", "typescript", "java", "c", "c++", "c#", "go", "rust", "ruby", "php",
             "r", "scala", "kotlin", "swift", "dart", "julia", "matlab", "shell",
             "haskell", "elixir", "clojure", "lua", "perl", "vue"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # a redirect becomes an HTTPError instead of a request to another host


OPENER = urllib.request.build_opener(NoRedirect)


def github_username(value) -> str | None:
    """Username from a github.com URL or a bare username; None if it isn't valid (routes/resume.py)."""
    if not isinstance(value, str) or not value.strip():
        return None
    value = value.strip()
    if value.startswith("@"):
        value = value[1:]
    if "github.com" in value.lower():
        if "://" not in value:
            value = "https://" + value
        parsed = urlparse(value)
        if (parsed.hostname or "") not in ("github.com", "www.github.com"):
            return None
        value = parsed.path.strip("/").split("/")[0]
    return value if GITHUB_USER_RE.match(value) else None


class Unavailable(Exception):
    pass


def get(path: str):
    """GET a JSON document from api.github.com; the path is built only from a validated username."""
    url = API + path
    if urlparse(url).hostname != "api.github.com":
        raise Unavailable("refused: not api.github.com")
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "resumeai-screening-skill",
               "X-GitHub-Api-Version": "2022-11-28"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with OPENER.open(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as resp:
            body = resp.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code in (403, 429):
            raise Unavailable("GitHub rate limit reached (set GITHUB_TOKEN or try later)")
        if exc.code == 401:
            raise Unavailable("GITHUB_TOKEN was rejected (401)")
        raise Unavailable(f"GitHub answered HTTP {exc.code}")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Unavailable(f"GitHub could not be reached ({type(exc).__name__})")
    if len(body) > MAX_BYTES:
        raise Unavailable("GitHub response too large")
    try:
        return json.loads(body)
    except ValueError:
        raise Unavailable("GitHub sent a response that isn't JSON")


# ── Matching (matching/project_matcher.py, stages 1-2; stage 3 used embeddings) ──

def _norm(text: str) -> str:
    return re.sub(r"[-_\s]+", "", text.lower())


def token_set_ratio(a: str, b: str) -> int:
    """thefuzz.fuzz.token_set_ratio, stdlib version."""
    ta, tb = set(re.findall(r"[a-z0-9]+", a.lower())), set(re.findall(r"[a-z0-9]+", b.lower()))
    if not ta or not tb:
        return 0
    inter = " ".join(sorted(ta & tb))
    s2 = " ".join(filter(None, [inter, " ".join(sorted(ta - tb))]))
    s3 = " ".join(filter(None, [inter, " ".join(sorted(tb - ta))]))
    ratio = lambda x, y: SequenceMatcher(None, x, y).ratio() if x and y else 0.0  # noqa: E731
    return round(100 * max(ratio(inter, s2), ratio(inter, s3), ratio(s2, s3)))


def match_projects(projects: list[dict], repos: list[dict]) -> tuple[list[dict], list[str]]:
    found, missing = [], []
    for p in projects:
        name = (p.get("name") or "").strip()
        if not name:
            continue
        best = None
        for r in repos:
            rname = r.get("name") or ""
            if _norm(name) and _norm(name) == _norm(rname):
                best = {"project": name, "repo": rname, "match": "EXACT"}
                break
            score = token_set_ratio(name, rname)
            if score >= FUZZY_MATCH_THRESHOLD and (best is None or score > best["similarity"]):
                best = {"project": name, "repo": rname, "match": "FUZZY", "similarity": score}
        if best:
            best.pop("similarity", None)
            found.append(best)
        else:
            missing.append(name)
    return found, missing


# ── Signals (github_service.py step 4 + scoring/signal_fusion.py) ─────────────

def _days_since(iso: str | None, now: datetime.datetime) -> int | None:
    if not iso:
        return None
    try:
        return (now - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00"))).days
    except ValueError:
        return None


def repo_stats(repos: list[dict], now: datetime.datetime) -> dict:
    total = len(repos)
    original = sum(not r.get("fork") for r in repos)
    trivial = 0
    for r in repos:
        name = (r.get("name") or "").lower()
        if not any(c in name for c in TRIVIAL_EXCLUSIONS) and set(re.split(r"[-_.]", name)) & TRIVIAL_TOKENS:
            trivial += 1
    pushes = [r.get("pushed_at") for r in repos if r.get("pushed_at")]
    last_push = max(pushes) if pushes else None
    stats = {"total": total, "original": original, "forked": total - original,
             "non_trivial": total - trivial, "last_push": last_push}
    if not total:
        return {**stats, "authenticity": None}
    days = _days_since(last_push, now)
    if days is None or days >= RECENCY_ZERO_DAYS:
        recency = 0.0
    elif days <= RECENCY_FULL_DAYS:
        recency = 1.0
    else:
        recency = (RECENCY_ZERO_DAYS - days) / (RECENCY_ZERO_DAYS - RECENCY_FULL_DAYS)
    avg_size_kb = sum(r.get("size") or 0 for r in repos) / total
    depth = min(1.0, min(avg_size_kb / 10, 200.0) / COMMIT_DEPTH_CAP)  # app heuristic: ~10 KB per commit
    auth = (REPO_AUTH["original"] * original / total + REPO_AUTH["depth"] * depth
            + REPO_AUTH["recency"] * recency + REPO_AUTH["non_trivial"] * (total - trivial) / total)
    return {**stats, "original_ratio": round(original / total, 3), "authenticity": round(min(max(auth, 0), 1), 4)}


def fuse(signals: dict) -> tuple[float | None, str]:
    available = {k: min(max(v, 0.0), 1.0) for k, v in signals.items() if v is not None}
    if not available:
        return None, "LOW"
    total = sum(SIGNAL_WEIGHTS[k] for k in available)
    score = sum(SIGNAL_WEIGHTS[k] / total * v for k, v in available.items())
    values = list(available.values())
    if len(values) < MIN_SIGNALS_FOR_CONFIDENCE:
        confidence = "LOW"
    else:
        mean = sum(values) / len(values)
        std = math.sqrt(sum((v - mean) ** 2 for v in values) / len(values))
        confidence = "HIGH" if std < 0.15 else "MEDIUM" if std <= 0.30 else "LOW"
    return round(score * 100, 1), confidence


def check(candidate: dict, username: str, now: datetime.datetime) -> dict:
    out = {"id": candidate["id"], "username": username, "checked_at": now.strftime("%Y-%m-%d"),
           "status": "not_checked", "score": None, "red_flags": [], "evidence": []}
    try:
        user = get(f"/users/{quote(username)}")
        if user is None:
            out.update(status="not_found",
                       red_flags=[f"GitHub account '{username}' named on the resume was not found (check for a typo)"])
            return out
        repos = []
        for page in range(1, MAX_REPO_PAGES + 1):
            batch = get(f"/users/{quote(username)}/repos?per_page=100&sort=pushed&type=owner&page={page}") or []
            if not isinstance(batch, list):
                repos = None
                break
            repos += batch
            if len(batch) < 100:
                break
    except Unavailable as exc:
        out["reason"] = str(exc)
        return out
    if not isinstance(user, dict) or not isinstance(repos, list):
        out["reason"] = "unexpected GitHub response"
        return out
    repos = [r for r in repos if isinstance(r, dict)]
    age = _days_since(user.get("created_at"), now)
    out["account"] = {"login": user.get("login"), "created_at": user.get("created_at"), "age_days": age,
                      "public_repos": user.get("public_repos")}
    stats = repo_stats(repos, now)
    out["repos"] = {k: v for k, v in stats.items() if k != "authenticity"}
    public = user.get("public_repos") if isinstance(user.get("public_repos"), int) else len(repos)
    partial = public > len(repos)
    out["repos"]["partial"] = partial

    langs: dict[str, int] = {}
    for r in repos:
        if r.get("language") and not r.get("fork"):
            langs[r["language"]] = langs.get(r["language"], 0) + 1
    out["languages"] = dict(sorted(langs.items(), key=lambda kv: -kv[1]))
    # Both sides through skill-aliases.json: "Golang" on a resume is GitHub's "Go", "TS" is "TypeScript"
    aliases = load_aliases()
    canon = lambda name: skill_terms(name, aliases)[0]  # noqa: E731
    seen = {canon(l) for l in langs}
    claimed = [s for s in candidate.get("skills") or [] if isinstance(s, str) and canon(s) in LANGUAGES]
    out["claimed_languages_seen"] = [s for s in claimed if canon(s) in seen]
    out["claimed_languages_not_seen"] = [s for s in claimed if canon(s) not in seen]

    found, missing = match_projects(candidate.get("projects") or [], repos)
    out["projects_found"], out["projects_not_found"] = found, missing
    claimed_projects = len(found) + len(missing)
    consistency = len(found) / claimed_projects if claimed_projects else None
    if (partial and missing) or not repos:
        # an unfetched repo may be the missing project, and no public repos at all says nothing
        # (private or client work): unavailable, never 0
        consistency = None
    out["signals"] = {"ResumeConsistency": None if consistency is None else round(consistency, 3),
                      "RepositoryAuthenticity": stats["authenticity"]}
    out["score"], out["confidence"] = fuse(out["signals"])
    out["status"] = "checked"
    out["note"] = ("Only 2 of the app's 6 GitHub signals are possible without cloning repositories "
                   "(code/README originality, commit behaviour and OSS work are not checked), so confidence is LOW.")

    # signal_fusion RED_FLAG_RULES that need only REST data
    # A new account or no public repos is not a red flag: absence of evidence isn't evidence
    if consistency is not None and consistency < 0.5:
        out["red_flags"].append("Less than half of claimed projects found on GitHub")
    if stats["total"] and stats["original_ratio"] < 0.4:
        out["red_flags"].append("Majority of repositories are forks, not original work")
    if partial:
        out["note"] += (f" Only the {len(repos)} most recently pushed of {public} public repos were read, "
                        "so projects not found may still exist.")
    out["evidence"] = [f"{stats['original']} original / {stats['forked']} forked public repos"] + (
        [f"languages: {', '.join(list(out['languages'])[:6])}"] if langs else []) + (
        [f"projects found: {', '.join(m['project'] + ' -> ' + m['repo'] for m in found)}"] if found else [])
    return out


def due(username: str, cand_sha: str, last: dict | None, seen: dict, now: datetime.datetime,
        max_age_days: int, force: bool = False) -> tuple[bool, str]:
    """(look up again?, why) from the saved result `last` and the state entry `seen`."""
    if force:
        return True, "forced"
    if not isinstance(last, dict) or not last.get("checked_at"):
        return True, "never checked"
    if last.get("username") != username:
        return True, "GitHub link changed"
    if last.get("status") not in ("checked", "not_found"):
        return True, f"last check {last.get('status')}" + (f" ({last['reason']})" if last.get("reason") else "")
    if (last.get("repos") or {}).get("partial"):
        return True, "last check was partial"
    if seen.get("candidate_sha") != cand_sha:
        return True, "candidate data changed (projects and skills feed the check)"
    try:
        checked = datetime.datetime.strptime(last["checked_at"], "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    except (TypeError, ValueError):
        return True, "last check date unreadable"
    if (now - checked).days > max_age_days:
        return True, f"last checked {last['checked_at']}, older than {max_age_days} days"
    return False, f"checked {last['checked_at']}, nothing changed"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", help="work folder with candidates/")
    ap.add_argument("--yes-network", action="store_true", help="the user agreed to contact api.github.com")
    ap.add_argument("--only", help="comma-separated candidate ids")
    ap.add_argument("--force", action="store_true", help="look everyone up again, even if nothing changed")
    ap.add_argument("--max-age-days", type=int, default=30, help="re-check results older than this (default 30)")
    args = ap.parse_args(argv)

    only = {s.strip() for s in args.only.split(",")} if args.only else None
    plan = []
    for path in sorted(glob.glob(os.path.join(args.work, "candidates", "*.json"))):
        cand = load_json(path)
        cid = cand.get("id") if isinstance(cand, dict) else None
        if not isinstance(cid, str) or not ID_RE.match(cid) or (only and cid not in only):
            continue
        raw = (cand.get("links") or {}).get("github")
        plan.append((cand, raw, github_username(raw)))

    now = datetime.datetime.now(datetime.timezone.utc)
    seen = load_state(args.work).get("github") or {}
    decisions = {}
    for cand, raw, user in plan:
        if user:
            last_path = os.path.join(args.work, "github", cand["id"] + ".json")
            try:
                last = load_json(last_path) if os.path.exists(last_path) else None
            except ValueError:
                last = None
            decisions[cand["id"]] = due(user, sha(cand), last, seen.get(cand["id"]) or {}, now,
                                        args.max_age_days, args.force)

    if not args.yes_network:
        print("Dry run, nothing sent. With --yes-network these lookups go to api.github.com:")
        for cand, raw, user in plan:
            if not user:
                print(f"  {cand['id']}: skipped (no valid GitHub username)")
                continue
            run, why = decisions[cand["id"]]
            print(f"  {cand['id']}: {user} - " + ("look up: " if run else "keep saved result: ") + why)
        return 2

    for cand, raw, user in plan:
        if user:
            run, why = decisions[cand["id"]]
            if not run:
                print(f"{cand['id']}: kept ({why})")
                continue
            result = check(cand, user, now)
            seen[cand["id"]] = {"username": user, "candidate_sha": sha(cand)}
        else:
            result = {"id": cand["id"], "username": None, "status": "not_checked", "score": None,
                      "red_flags": [], "evidence": [],
                      "reason": "no GitHub link on the resume" if not raw else "GitHub link is not a valid username"}
            seen.pop(cand["id"], None)  # this not_checked result replaces any earlier one for an old link
        write_json(inside(args.work, "github", cand["id"] + ".json"), result)
        score = "n/a" if result["score"] is None else f"{result['score']:.1f}"
        print(f"{cand['id']}: {result['status']} (score {score})"
              + (f" - {result['reason']}" if result.get("reason") else ""))
        for flag in result["red_flags"]:
            print(f"    FLAG: {flag}")
    save_state(args.work, "github", seen)
    return 0


if __name__ == "__main__":
    sys.exit(main())
