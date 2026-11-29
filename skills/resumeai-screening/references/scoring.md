# How the numbers are made

Two numbers per candidate, both 0-100, both `null` (shown "n/a") when nothing could be
measured. `null` is never 0: "not checked" is not "not credible".

## Role match (score.py)

Ported from `backend/app/services/skill_matching/` (normalizer, evidence_scorer, pipeline).

For each required and nice-to-have skill:

1. **Terms.** The skill as the job writes it, its canonical name and its aliases from
   `skill-aliases.json` (K8s -> Kubernetes, Postgres -> PostgreSQL, "hypothesis testing"
   -> Statistics). Whole-word match; names of 2 characters or less (Go, R, ML) match only
   as the job wrote them or in capitals, so "go live" is not Go. Aliases are one-way for
   broader skills: PostgreSQL or MySQL evidences a "SQL" requirement, but a "MySQL" requirement
   needs MySQL itself (a specific database or dialect is never widened to generic SQL).
2. **Evidence per section** (0-1), only for sections the resume has:
   - experience (weight 0.30): 1.0 if named in any role's title, company or description.
   - projects (0.25): 1.0 if named in a project's name, description or technologies.
   - skills list (0.10): 1.0 if listed.
3. **Score** = (sum of weight x evidence + 0.25 x best evidence) / (weights of the
   sections present + 0.25), x 100. The 0.25 "max bonus" stops one strong signal being
   diluted by empty sections.
4. **Skills-list cap**: a skill only in the self-declared skills list (no experience or
   project evidence of 0.5 or more) is capped at 60. A skill is "found" at 30 or more.

Role match = mean of all skill scores (required and nice-to-have weigh the same, as in
the app). "Required found" counts required skills scoring 30+. Ties sort by name.

Differences from the app, on purpose:
- **No embeddings.** The app adds semantic similarity (MiniLM) so "deployed clusters on
  GKE" counts towards Kubernetes. sentence-transformers is too heavy for a skill, so
  only literal and alias matches count. If a candidate describes a skill without naming
  it, tell the user in the report notes rather than adjusting a number by hand.
- **No GitHub section** in role match (the app weighs GitHub 0.35). Here GitHub only feeds
  credibility, so role match is the same whether or not the network step runs.
- **Optional recency** (`score.py --recency`, off by default, not in the app): experience
  evidence counts 1.0 if the role ended within 24 months or is current, 0.75 within 60
  months or undated, 0.5 older. The result is a separate `recency_role_match`, shown
  beside role match and never used for ranking: discounting older work can disadvantage
  career returners and older applicants, so check local rules and run a bias audit first.
- The app's fuzzy keyword fallback (`compute_skill_matches`) is not needed: this scorer
  never fails silently to 0.

## Credibility (report.py)

Ported from `unified_verification._calculate_match_scores`: a weighted average over the
sources that were actually checked. Missing sources drop out; they never pull the score down.

| Source | Weight | In this skill |
|---|---|---|
| GitHub | 0.5 | `verify_github.py` (needs network and the user's OK) |
| LinkedIn | 0.2 | manual only: the user looks and tells you; `manual_checks.json` `matches`=100, `partly`=50, `contradicts`=0 |
| Web check | 0.3 | not available (the app used DuckDuckGo and scoring heuristics); always "not checked" |

No source checked -> credibility `null`.

### GitHub score (verify_github.py)

Ported from `github_services_v2` (config, github_service step 4, matching stages 1-2,
scoring/signal_fusion), limited to what the REST API gives without cloning:

- **ResumeConsistency** = claimed projects found as repos / claimed projects. Match =
  same name ignoring case, `-`, `_` and spaces, or token-set similarity 85+.
  Unavailable when the resume names no projects.
- **RepositoryAuthenticity** = 0.40 x original (non-fork) ratio + 0.25 x depth
  (average repo size / 10 KB per commit, capped at 50 commits) + 0.15 x recency
  (last push within 90 days = 1, 0 at 365) + 0.20 x non-trivial ratio (names like
  todo, demo, tutorial, calculator count as trivial).
- Weights 0.20 each, redistributed over the signals available.
- **Confidence** is LOW whenever fewer than 3 signals exist, so it is always LOW here.
  The app's other signals (code and README originality via CodeBERT/BGE, commit
  behaviour, open-source contributions) need cloning or many more calls and are dropped.
- **Red flags** (rule-based, as in `RED_FLAG_RULES`): fewer than half of claimed projects
  found; most repos are forks. Added here: linked account not found (check for a typo).
  A new account or no public repos is not flagged: absence of evidence isn't evidence.
- **Pagination**: up to 3 pages of 100 repos (most recently pushed first). If the account
  has more public repos than were read, the result is marked `partial`, ResumeConsistency
  becomes unavailable when a project wasn't found, and that red flag is suppressed.
- **Languages**: repo languages vs the programming languages in the skills list are
  shown as evidence ("Rust claimed, no Rust repos"). Not scored.

## Never scored

Cover letters, portfolios, coding profiles (LeetCode, Kaggle...), project websites and
interview answers are evidence for the human reviewer only. They never change role match
or credibility (app rule).
