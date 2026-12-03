# Which stage to run, skip or re-run

The ResumeAI app does not run every check on every candidate every time. It runs a check only
when its input exists, keeps results that are still valid, and re-runs a check when its input
changed or the last attempt did not finish. This file is that logic for the skill.

## What is remembered

`work/state.json` holds what each stage last saw. The scripts read and write it; don't edit it
by hand. Deleting it is safe: everything is then treated as new and runs again.

| Section | Written by | Holds |
|---|---|---|
| `extract` | `extract.py` | text hash per file id |
| `score` | `score.py` | hashes of `job.json`, each candidate file and `skill-aliases.json`, plus the options |
| `github` | `verify_github.py` | per candidate: username looked up and the candidate JSON hash at that time |
| `kit` | `report.py --kit-written` | per candidate: hash of what the interview kit was built from |

Outcomes and dates live in the results themselves: `manifest.json` (`status`, `change`,
`removed`), `github/<id>.json` (`status`, `reason`, `checked_at`, `repos.partial`).

## Decision table

| Stage / check | Run when | Skip when | Re-run when | Why (app behaviour it follows) |
|---|---|---|---|---|
| 1 Intake, `job.json` | always first | never | the user changes the job: then everything below that depends on the job re-runs (score, kit) | every score is relative to one job |
| 2 Extract | always (cheap, local) | never | always; read `change` per file | the app re-reads each upload; text hashes tell what changed |
| 3 Parse to JSON | `change` is `new` or `changed`, or `candidates/<id>.json` is missing | `change` is `unchanged` and the JSON exists | the resume text changed, the user corrects a parse, or `validate.py` fails | the app parses once per upload; a retried task with a parsed candidate skips the parse (`resolved_candidate_id`) |
| Unreadable file | | `status` is `unreadable`: never guess its content | the user sends another copy | the app marks the task failed and asks for a re-upload |
| Removed file (`removed` in manifest) | | | automatic: `extract.py` deletes its candidate JSON, GitHub result and text; `score.py` only scores resumes in the latest manifest | the app clears a source that is gone on re-verification so old results don't linger |
| Moved or renamed file, same text | | keeps its results: `extract.py` moves them to the new id (`renamed_from`) | | ids hash the path, so the move is detected by identical text |
| Cover-letter pairing | a letter is in the batch | no letter | a new resume or letter arrives (pairing is recomputed by `extract.py`; confirm again) | the app pairs waiting letters once the batch settles; unpaired letters never become candidates |
| 4 Score | any input changed | `score.py` says "nothing changed" (job, candidates, aliases, options same) | `job.json`, any candidate JSON, `skill-aliases.json` or `--recency` changed, or `--force` | the app re-scores on every re-upload but keeps the recruiter's status and notes |
| 5 GitHub | the user agreed, and the candidate has a valid GitHub username | no username (written as `not_checked`, no request); the user said no; no network | never checked; the link changed; last `status` was `not_checked` (rate limited, unreachable, error); last result `partial`; the candidate JSON changed (projects and languages feed the check); older than `--max-age-days` (30); or `--force` | the app verifies only the sources a candidate has; a failed source is "not checked", never a low score; re-verification replaces stale data |
| GitHub `not_found` | | kept until the link changes | the user fixes the username in the candidate JSON | a typo is a fact for the reviewer; asking again changes nothing |
| LinkedIn / web | the user offers to look | by default (not automated) | the user looks again, or the resume's employers changed | the app's scrapers need paid services; never scrape |
| 6 Report | after any score, GitHub or manual-check change | nothing changed since the last report | statuses, manual checks or pairings changed | the shortlist is a view of current data |
| 7 Interview kit | the user picks candidates (default top 3) | the kit exists and `report.py` does not list the candidate as out of date | `report.py` prints "interview kit out of date" (role match, required found, gaps, credibility, red flags, cover letters changed), or the user asks | the app caches questions and marks them stale when the cover-letter analysis changed; a project review clears them |
| Fact checker | the user asks about a claim | | each new question; answers use the current `work/text/<id>.txt` | answers are per question, never cached |

## How to run the stages again

1. `extract.py` on the same folder. Ids hash each file's path inside the input folder, so
   other files coming and going never change them.
2. Parse only `new` and `changed` files (Stage 3), then `validate.py`.
3. Tell the user which `removed` ids were cleaned up.
4. `score.py`. It skips itself when nothing changed.
5. GitHub, with the user's earlier yes for this batch: run the dry run first. It lists each
   candidate as "look up: <reason>" or "keep saved result: <reason>". Show the user the lookups
   that will be sent, then run with `--yes-network`.
6. `report.py`. After writing kits, run `report.py work/ --out out/ --kit-written id1,id2`
   for the candidates whose kit you wrote.
7. Regenerate only the kits `report.py` lists as out of date.

Tell the user what was re-run and why, and what was kept ("Casey: GitHub kept, checked
2026-11-20, nothing changed"). A kept result is still a result: show its date.

## When the user says "run everything again"
Use `--force` on `score.py` and `verify_github.py` (the GitHub lookups still need the user's
yes), re-parse every file, and regenerate every kit.
