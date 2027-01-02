"""
How much each kind of evidence counts, editable per workspace (Settings > Scoring).

Two sets of whole percentages, each adding up to 100: ``role_match`` (where a job's skills show up)
and ``credibility`` (the external checks). Kept on ``orgs.scoring``; unset means DEFAULTS.

Everyone in a job is scored by the same rules: a job copies the workspace's weights when it is
created (``jobs.scoring``; unset, as on older jobs, means DEFAULTS) and keeps them when the
workspace's change, until an owner or admin re-scores that job (app.routes.scoring_routes).
Each application records the weights it was scored with (``score_details.weights``; NOT_SCORED when
its scoring has to be tried again).
"""
from typing import Optional

from bson import ObjectId
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.database import db
from app.services.skill_matching.evidence_scorer import SECTION_WEIGHTS

DEFAULTS = {
    "role_match": {name: round(weight * 100) for name, weight in SECTION_WEIGHTS.items()},
    "credibility": {"github": 50, "linkedin": 20, "web": 30},
}
# In place of an application's weights when skill matching was down: not the weights of any job, nor "none recorded"
NOT_SCORED = "not_scored"
# Verification calls the web check "webCheck"
_SOURCE_WEIGHT = {"github": "github", "linkedin": "linkedin", "webCheck": "web"}
# The web check only shows the organisations exist, not that the candidate worked or
# studied there, so it can't carry the score alone
WEB_CHECK_MAX = 50


class _Weights(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _adds_up(self):
        total = sum(self.model_dump().values())
        if total != 100:
            raise ValueError(f"the percentages add up to {total}, not 100")
        return self


class RoleMatchWeights(_Weights):
    github: int = Field(ge=0, le=100)
    experience: int = Field(ge=0, le=100)
    projects: int = Field(ge=0, le=100)
    skills: int = Field(ge=0, le=100)


class CredibilityWeights(_Weights):
    github: int = Field(ge=0, le=100)
    linkedin: int = Field(ge=0, le=100)
    web: int = Field(ge=0, le=100)


class ScoringWeights(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_match: RoleMatchWeights
    credibility: CredibilityWeights


def weights_of(stored: Optional[dict]) -> dict:
    """Stored weights, or DEFAULTS when there are none (workspaces, jobs and scores from before this setting)."""
    return stored or DEFAULTS


def not_on(weights: dict) -> dict:
    """Condition on ``score_details.weights``: scored with other weights (none recorded = DEFAULTS)."""
    return {"$nin": [weights, None] if weights == DEFAULTS else [weights]}


async def for_org(org_id: Optional[str]) -> dict:
    if not org_id or not ObjectId.is_valid(org_id):
        return DEFAULTS
    return weights_of((await db.orgs.find_one({"_id": ObjectId(org_id)}, {"scoring": 1}) or {}).get("scoring"))


def credibility(scores: dict, weights: dict) -> tuple[Optional[float], list]:
    """(0-100 or None, sources used) from {source: score}, None for a source that had nothing to check.

    A source takes part only when it was checked and counts for something, and the weights of the
    rest are scaled up, so a missing source never drags the score down. None when no source is
    left: "couldn't check" is not "0% credible".
    """
    used = [s for s in _SOURCE_WEIGHT if scores.get(s) is not None and weights[_SOURCE_WEIGHT[s]] > 0]
    if not used:
        return None, []
    total = sum(weights[_SOURCE_WEIGHT[s]] for s in used)
    return round(sum(scores[s] * weights[_SOURCE_WEIGHT[s]] for s in used) / total, 2), used


def web_score(averages: list) -> Optional[float]:
    return min(sum(averages) / len(averages), WEB_CHECK_MAX) if averages else None


def weigh_match_score(verification: Optional[dict], weights: dict) -> dict:
    """The stored ``matchScore`` with its credibility worked out by ``weights`` ({} when nothing can be scored).

    Verification is kept per person and resume, always with the default weights; a job with its own
    weights gets its credibility from the same stored source scores, without checking anything again.
    """
    match = (verification or {}).get("matchScore") or {}
    used = match.get("sourcesUsed")
    # Results from before sourcesUsed was stored can't be split into sources: keep their score
    if not used or weights == DEFAULTS["credibility"]:
        return match
    results = ((verification or {}).get("webSearchData") or {}).get("results") or []
    averages = [r[part].get("average_score", 0) for r in results for part in ("experience", "education") if r.get(part)]
    scores = {"github": match.get("skillsMatch", 0), "linkedin": match.get("linkedinMatch", 0), "webCheck": web_score(averages)}
    overall, counted = credibility({s: scores.get(s) for s in used}, weights)
    return {} if overall is None else {**match, "overallCredibility": overall, "sourcesUsed": counted}
