#!/usr/bin/env python3
"""Build the shortlist: out/shortlist.html, out/candidates.csv and out/summary.md.

    python3 report.py work/ --out out/ [--kit-written id1,id2]

--kit-written records in work/state.json what each interview kit was based on; later runs
name the kits that are out of date because scores, flags, credibility or cover letters changed.

Reads work/job.json, scores.json (from score.py), manifest.json, candidates/,
and when present github/, manual_checks.json and statuses.json.
Ranked by role match; credibility is shown separately and never re-ranks.
"""
import argparse
import csv
import glob
import html
import os
import re
import sys
import unicodedata

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ID_RE, STATUSES, die, load_json, load_state, save_state, sha  # noqa: E402

# unified_verification._calculate_match_scores: GitHub 50 %, LinkedIn 20 %, web 30 %
CRED_WEIGHTS = {"github": 0.5, "linkedin": 0.2, "web": 0.3}
LINKEDIN_MANUAL = {"matches": 100.0, "partly": 50.0, "contradicts": 0.0}


def _opt(path: str, default):
    return load_json(path) if os.path.exists(path) else default


def na(value, fmt="{:.1f}") -> str:
    return "n/a" if value is None else fmt.format(value)


def credibility(github: dict | None, manual: dict | None) -> tuple[float | None, list[str]]:
    """Weighted over the sources that were actually checked; None when none were."""
    parts, notes = [], []
    if github and github.get("status") == "checked" and github.get("score") is not None:
        parts.append((github["score"], CRED_WEIGHTS["github"]))
        notes.append(f"GitHub {github['score']:.1f} (confidence {github.get('confidence', 'LOW')})")
    elif github:
        notes.append(f"GitHub {github.get('status', 'not_checked').replace('_', ' ')}"
                     + (f": {github['reason']}" if github.get("reason") else ""))
    else:
        notes.append("GitHub not checked")
    li = (manual or {}).get("linkedin", "not_checked")
    if li in LINKEDIN_MANUAL:
        parts.append((LINKEDIN_MANUAL[li], CRED_WEIGHTS["linkedin"]))
        notes.append(f"LinkedIn {li} (checked by the user)")
    else:
        notes.append("LinkedIn not checked")
    notes.append("web check not available in this skill")
    if not parts:
        return None, notes
    return round(sum(v * w for v, w in parts) / sum(w for _, w in parts), 1), notes


def build_rows(work: str) -> tuple[dict, list[dict]]:
    job = load_json(os.path.join(work, "job.json"))
    scores_path = os.path.join(work, "scores.json")
    if not os.path.exists(scores_path):
        die("work/scores.json is missing: run score.py first")
    scores = load_json(scores_path)
    files = {f["id"]: f for f in _opt(os.path.join(work, "manifest.json"), {"files": []})["files"]}
    manual = _opt(os.path.join(work, "manual_checks.json"), {})
    statuses = _opt(os.path.join(work, "statuses.json"), {})
    cands = {}
    for path in glob.glob(os.path.join(work, "candidates", "*.json")):
        c = load_json(path)
        if isinstance(c, dict) and isinstance(c.get("id"), str):
            cands[c["id"]] = c

    rows = []
    for rank, s in enumerate(scores["candidates"], 1):
        cid = s["id"]
        if not ID_RE.match(cid):
            continue
        cand = cands.get(cid, {})
        gh_path = os.path.join(work, "github", cid + ".json")
        github = load_json(gh_path) if os.path.exists(gh_path) else None
        cred, cred_notes = credibility(github, manual.get(cid))
        letters = [f for f in files.values() if f.get("kind") == "cover_letter" and f.get("pairs_with") == cid]
        # A cover letter's flags stay with the letter: anyone can write a letter in someone else's name
        flags = list(files.get(cid, {}).get("flags", []))
        flags += cand.get("red_flags", []) + (github or {}).get("red_flags", [])
        letter_flags = [f"{l['source_file']}: {x}" for l in letters for x in l.get("flags", [])]
        status = statuses.get(cid, "Under Review")
        evidence = []
        for sk in s["skills"]:
            where = "; ".join(sk.get("where") or []) or "no evidence in the resume"
            tag = " (skills list only, capped)" if sk.get("skills_list_only") else ""
            evidence.append({"skill": sk["skill"], "required": sk.get("required", False),
                             "score": sk["score"], "where": where + tag})
        rows.append({
            "rank": rank, "id": cid, "name": s.get("name") or cid,
            "status": status if status in STATUSES else "Under Review",
            "role_match": s["role_match"], "recency_role_match": s.get("recency_role_match"),
            "required_found": s.get("required_found"),
            "required_total": s.get("required_total"), "missing_required": s.get("missing_required", []),
            "credibility": cred, "credibility_notes": cred_notes,
            "github_evidence": (github or {}).get("evidence", []),
            "cover_letters": [l["source_file"] for l in letters], "letter_flags": letter_flags,
            "links_not_opened": files.get(cid, {}).get("links_not_opened", []),
            "listed_only": [sk["skill"] for sk in s["skills"] if sk.get("skills_list_only")],
            "red_flags": list(dict.fromkeys(flags)), "evidence": evidence,
            "source_file": cand.get("source_file") or files.get(cid, {}).get("source_file", ""),
        })
    unread = [f for f in files.values() if f.get("status") != "ok"]
    unpaired = [f for f in files.values() if f.get("kind") == "cover_letter" and not f.get("pairs_with")]
    unclear = [f for f in files.values() if f.get("kind") == "unclear"]
    pairings = [(f["source_file"], files.get(f["pairs_with"], {}).get("source_file", f["pairs_with"]),
                 f.get("paired_by") or "?") for f in files.values()
                if f.get("kind") == "cover_letter" and f.get("pairs_with")]
    meta = {"job": job, "as_of": scores.get("as_of"), "recency": bool(scores.get("recency")), "unread": unread,
            "unpaired": unpaired, "unclear": unclear, "pairings": pairings, "skipped": scores.get("skipped", [])}
    return meta, rows


# ── CSV ──────────────────────────────────────────────────────────────────────

def csv_safe(value) -> str:
    """Stop spreadsheet apps from running a cell as a formula (CSV injection).

    Checks the first non-whitespace character after NFKC, so " =1", NBSP or a newline before
    "=" and fullwidth signs (U+FF1D and friends) are caught; leading whitespace or control also gets the prefix.
    """
    text = "" if value is None else str(value)
    if not text:
        return text
    first = unicodedata.normalize("NFKC", text).lstrip()[:1]
    if first in ("=", "+", "-", "@") or text[0].isspace() or not text[0].isprintable():
        return "'" + text
    return text


def write_csv(path: str, rows: list[dict]) -> None:
    cols = ["rank", "candidate_id", "name", "status", "role_match", "required_found", "missing_required",
            "credibility", "red_flag_count", "red_flags", "cover_letter_flags", "recency_role_match", "source_file"]
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(cols)
        for r in rows:
            req = "n/a" if r["required_found"] is None else f"{r['required_found']}/{r['required_total']}"
            w.writerow([csv_safe(v) for v in (
                r["rank"], r["id"], r["name"], r["status"], na(r["role_match"]), req,
                "; ".join(r["missing_required"]), na(r["credibility"]), len(r["red_flags"]),
                " | ".join(r["red_flags"]), " | ".join(r.get("letter_flags", [])),
                na(r.get("recency_role_match")), r["source_file"])])


# ── Markdown ─────────────────────────────────────────────────────────────────

_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!|<>~&@])")


def md(text) -> str:
    """Untrusted text made inert in Markdown: specials escaped, autolinks (www., scheme://, a@b) broken."""
    text = " ".join(str(text).split())  # no newlines: nothing can start a new block
    text = _MD_SPECIAL.sub(r"\\\1", text)
    text = text.replace("://", ":\\/\\/")
    return re.sub(r"(?i)\bwww\.", r"www\\.", text)


def write_md(path: str, meta: dict, rows: list[dict]) -> None:
    job = meta["job"]
    out = [f"# Shortlist: {md(job['title'])}", "",
           f"Ranked by role match (0-100, evidence in the resume for the job's skills). Credibility "
           f"(0-100) is shown separately and does not change the rank. n/a = could not be scored or checked."
           + (f" Recency-weighted role match (as of {meta['as_of']}) is shown separately and does not rank."
              if meta.get("recency") else ""), "",
           "| Rank | Candidate | Status | Role match | Required skills found | Credibility | Red flags |",
           "|---:|---|---|---:|---:|---:|---:|"]
    for r in rows:
        req = "n/a" if r["required_found"] is None else f"{r['required_found']}/{r['required_total']}"
        out.append(f"| {r['rank']} | {md(r['name'])} | {r['status']} | {na(r['role_match'])} | {req} | "
                   f"{na(r['credibility'])} | {len(r['red_flags'])} |")
    for r in rows:
        out += ["", f"## {r['rank']}. {md(r['name'])}", ""]
        listed_only = r.get("listed_only", [])
        strong = [e for e in r["evidence"] if (e["score"] or 0) >= 50 and e["skill"] not in listed_only]
        if strong:
            out.append("- Evidence: " + "; ".join(f"{md(e['skill'])} {na(e['score'], '{:.0f}')} "
                                                  f"({md(e['where'])})" for e in strong))
        if listed_only:
            out.append("- Only in the skills list, no evidence in experience or projects (score capped): "
                       + ", ".join(md(s) for s in listed_only))
        if r["missing_required"]:
            out.append("- Missing required skills: " + ", ".join(md(s) for s in r["missing_required"]))
        out.append("- Credibility: " + md("; ".join(r["credibility_notes"])))
        if meta.get("recency"):
            out.append(f"- Recency-weighted role match (not used for ranking): {na(r.get('recency_role_match'))}")
        if r["cover_letters"]:
            out.append("- Cover letter: " + ", ".join(md(c) for c in r["cover_letters"]) + " (evidence only)")
        for f in r["red_flags"]:
            out.append(f"- RED FLAG: {md(f)}")
        for f in r.get("letter_flags", []):
            out.append(f"- Cover letter flag (not counted for this candidate): {md(f)}")
        if r.get("links_not_opened"):
            out.append("- Other links in the resume (not opened): " + ", ".join(md(h) for h in r["links_not_opened"]))
    if meta.get("pairings"):
        out += ["", "## Cover letter pairings to confirm", ""]
        out += [f"- {md(l)} -> {md(r_)} (matched by {md(by)}). Confirm this is the same person."
                for l, r_, by in meta["pairings"]]
    notes = []
    notes += [f"- Not read: {md(f['source_file'])}: {md('; '.join(f.get('notes', [])))}" for f in meta["unread"]]
    notes += [f"- Cover letter with no matching resume: {md(f['source_file'])}" for f in meta["unpaired"]]
    notes += [f"- Unclear whether resume or cover letter: {md(f['source_file'])}" for f in meta["unclear"]]
    notes += [f"- Not scored: {md(s)}" for s in meta["skipped"]]
    if notes:
        out += ["", "## Files needing attention", ""] + notes
    out += ["", "---", "Decision support only: a person reviews every candidate and makes every decision. "
            "Scores use job-related skills and evidence only, never protected characteristics.", ""]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out))


# ── HTML (self-contained, everything escaped, no scripts, no links) ──────────

CSS = """
:root{--bg:#f7f7f5;--card:#fff;--ink:#1d1d1b;--muted:#5f5f5a;--line:#e2e1dc;--accent:#2d5bd7;--flag:#b3261e;--flagbg:#fdecea}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecebe6;--muted:#a3a29b;--line:#34332f;--accent:#8aa8ff;--flag:#ff8a80;--flagbg:#3a1f1d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1000px;margin:0 auto;padding:24px 16px}h1{font-size:1.5rem;margin:0 0 4px}p.lede{color:var(--muted);margin:0 0 20px}
.wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;background:var(--card);border:1px solid var(--line)}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}th{font-size:.8rem;color:var(--muted);text-transform:uppercase;letter-spacing:.04em}
td.n{text-align:right;font-variant-numeric:tabular-nums}.card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin:14px 0}
.card h2{font-size:1.1rem;margin:0 0 6px}.muted{color:var(--muted)}.flag{color:var(--flag);background:var(--flagbg);border-radius:4px;padding:2px 6px;display:inline-block;margin:2px 0}
ul{margin:6px 0;padding-left:20px}summary{cursor:pointer;color:var(--accent)}.foot{color:var(--muted);font-size:.85rem;margin-top:24px}
"""


def e(text) -> str:
    return html.escape("" if text is None else str(text), quote=True)


def write_html(path: str, meta: dict, rows: list[dict]) -> None:
    job = meta["job"]
    h = ["<!doctype html><html lang='en'><head><meta charset='utf-8'>",
         "<meta name='viewport' content='width=device-width,initial-scale=1'>",
         "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'\">",
         f"<title>Shortlist: {e(job['title'])}</title><style>{CSS}</style></head><body><main>",
         f"<h1>Shortlist: {e(job['title'])}</h1>",
         "<p class='lede'>Ranked by role match (0-100). Credibility is shown separately and does not change the "
         "rank. n/a means it could not be scored or checked."
         + (f" Recency-weighted role match (as of {e(meta['as_of'])}) is shown separately and does not rank."
            if meta.get("recency") else "") + "</p>",
         "<div class='wrap'><table><thead><tr><th>#</th><th>Candidate</th><th>Status</th><th>Role match</th>"
         "<th>Required</th><th>Credibility</th><th>Red flags</th></tr></thead><tbody>"]
    for r in rows:
        req = "n/a" if r["required_found"] is None else f"{r['required_found']}/{r['required_total']}"
        h.append(f"<tr><td class='n'>{r['rank']}</td><td>{e(r['name'])}</td><td>{e(r['status'])}</td>"
                 f"<td class='n'>{na(r['role_match'])}</td><td class='n'>{req}</td>"
                 f"<td class='n'>{na(r['credibility'])}</td><td class='n'>{len(r['red_flags'])}</td></tr>")
    h.append("</tbody></table></div>")
    for r in rows:
        h.append(f"<section class='card'><h2>{r['rank']}. {e(r['name'])}</h2>"
                 f"<div class='muted'>{e(r['source_file'])} &middot; role match {na(r['role_match'])} &middot; "
                 f"credibility {na(r['credibility'])}</div>")
        for f in r["red_flags"]:
            h.append(f"<div class='flag'>Red flag: {e(f)}</div><br>")
        if r["missing_required"]:
            h.append(f"<p>Missing required skills: {e(', '.join(r['missing_required']))}</p>")
        h.append(f"<p class='muted'>Credibility: {e('; '.join(r['credibility_notes']))}</p>")
        if r["github_evidence"]:
            h.append("<p class='muted'>GitHub: " + e("; ".join(r["github_evidence"])) + "</p>")
        if meta.get("recency"):
            h.append(f"<p class='muted'>Recency-weighted role match (not used for ranking): "
                     f"{na(r.get('recency_role_match'))}</p>")
        if r["cover_letters"]:
            h.append(f"<p class='muted'>Cover letter: {e(', '.join(r['cover_letters']))} (evidence only)</p>")
        for f in r.get("letter_flags", []):
            h.append(f"<p class='muted'>Cover letter flag (not counted): {e(f)}</p>")
        if r.get("links_not_opened"):
            h.append(f"<p class='muted'>Other links in the resume (not opened): "
                     f"{e(', '.join(r['links_not_opened']))}</p>")
        h.append("<details><summary>Skill evidence</summary><ul>")
        for ev in r["evidence"]:
            kind = "required" if ev["required"] else "nice to have"
            h.append(f"<li><b>{e(ev['skill'])}</b> ({kind}): {na(ev['score'], '{:.0f}')} &ndash; {e(ev['where'])}</li>")
        h.append("</ul></details></section>")
    notes = [f"Confirm cover letter pairing: {l} -> {r_} (matched by {by})" for l, r_, by in meta.get("pairings", [])]
    notes += [f"Not read: {f['source_file']}: {'; '.join(f.get('notes', []))}" for f in meta["unread"]]
    notes += [f"Cover letter with no matching resume: {f['source_file']}" for f in meta["unpaired"]]
    notes += [f"Unclear whether resume or cover letter: {f['source_file']}" for f in meta["unclear"]]
    notes += [f"Not scored: {s}" for s in meta["skipped"]]
    if notes:
        h.append("<section class='card'><h2>Files needing attention</h2><ul>"
                 + "".join(f"<li>{e(n)}</li>" for n in notes) + "</ul></section>")
    h.append("<p class='foot'>Decision support only: a person reviews every candidate and makes every decision. "
             "Scores use job-related skills and evidence only, never protected characteristics.</p>"
             "</main></body></html>")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(h))


KIT_INPUTS = ("role_match", "required_found", "missing_required", "listed_only", "credibility",
              "red_flags", "cover_letters", "letter_flags")


def kit_basis(row: dict) -> str:
    """Hash of what the interview questions are built from: when it changes, the kit is stale."""
    return sha({k: row.get(k) for k in KIT_INPUTS})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work")
    ap.add_argument("--out", required=True)
    ap.add_argument("--kit-written", help="comma-separated ids whose interview kit was just written")
    args = ap.parse_args(argv)
    meta, rows = build_rows(args.work)
    kit = load_state(args.work).get("kit") or {}
    basis = {r["id"]: kit_basis(r) for r in rows}
    if args.kit_written:
        for cid in (c.strip() for c in args.kit_written.split(",")):
            if cid in basis:
                kit[cid] = basis[cid]
            elif cid:
                print(f"--kit-written: no scored candidate '{cid}'")
        save_state(args.work, "kit", kit)
    os.makedirs(args.out, exist_ok=True)
    write_html(os.path.join(args.out, "shortlist.html"), meta, rows)
    write_csv(os.path.join(args.out, "candidates.csv"), rows)
    write_md(os.path.join(args.out, "summary.md"), meta, rows)
    for r in rows:
        print(f"{r['rank']}. {r['name']}: role match {na(r['role_match'])}, credibility {na(r['credibility'])}, "
              f"{len(r['red_flags'])} red flag(s)")
    stale = [r["name"] for r in rows if r["id"] in kit and kit[r["id"]] != basis[r["id"]]]
    if stale:
        print("interview kit out of date (scores, flags, credibility or cover letters changed), "
              "regenerate for: " + ", ".join(stale))
    print(f"\nwrote {', '.join(os.path.join(args.out, n) for n in ('shortlist.html', 'candidates.csv', 'summary.md'))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
