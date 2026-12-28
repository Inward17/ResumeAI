"""
Evidence Scorer
===============
Core per-skill scoring logic.

For each required skill, we:
  1. Normalise to canonical form  (GCP → google cloud platform)
  2. Build a skill-phrase embedding  ("candidate experienced with <skill>")
  3. Compute cosine similarity against every resume section embedding
  4. Turn each section into evidence 0–1: 1.0 if the skill is written there
     (BARE_MENTION if it is only named, with nothing said about it; 0 if every mention
     says the candidate doesn't have it), otherwise the similarity rescaled from
     SIM_FLOOR..SIM_FULL
  5. Apply evidence-weighted scoring with a max-evidence bonus

Score formula:
    weighted_sum = Σ(section_weight_i × evidence_i)
    max_bonus    = max(evidence_i) × MAX_BONUS_WEIGHT
    score        = clamp((weighted_sum + max_bonus) / max_possible, 0, 1) × 10
    max_possible = weights of the sections counted + MAX_BONUS_WEIGHT

GitHub and projects are extra evidence: they are counted only when that raises the score,
so an unrelated repository or hobby project never costs a candidate anything.

The max-bonus prevents a strong single signal (e.g. 0.90 GitHub similarity)
from being diluted by zero values in weaker sections.

Evidence weights reflect evidential reliability:
    github      → 0.35   (proved via actual code — hardest to fake)
    experience  → 0.30   (professional context)
    projects    → 0.25   (personal/academic context)
    skills      → 0.10   (self-declared — weakest, most gameable)

A skill backed only by the skills list scores at most SKILLS_ONLY_CAP.
"""

from __future__ import annotations

import asyncio
import logging
import re
from itertools import combinations
from typing import Any, Dict, List, Optional, Tuple

from .normalizer import ExactCase, normalize_skill, other_names
from .section_embedder import HEAD_END

logger = logging.getLogger(__name__)

# ── Evidence weights ─────────────────────────────────────────────────────────
SECTION_WEIGHTS: Dict[str, float] = {
    "github":     0.35,
    "experience": 0.30,
    "projects":   0.25,
    "skills":     0.10,
}

# Bonus for the single strongest evidence signal (prevents dilution)
MAX_BONUS_WEIGHT: float = 0.25


# Minimum score to consider the skill "found"
_FOUND_THRESHOLD: float = 3.0

# MiniLM similarity between the skill phrase and a whole section sits around
# 0.3-0.45 for unrelated skills, so only similarity above SIM_FLOOR counts, and
# SIM_FULL or more counts as full evidence. A literal mention is always full evidence.
SIM_FLOOR: float = 0.35
SIM_FULL: float = 0.75

# A skill only written in the self-declared skills list, with no real evidence
# in experience, projects or GitHub, is easy to stuff, so its score is capped
SKILLS_ONLY_CAP: float = 6.0
_OTHER_EVIDENCE: float = 0.5

# A skill named in an experience or project entry that says nothing else is worth no more
# than one in the skills list. MIN_CONTEXT_WORDS: words besides the job's skills that count as saying something.
BARE_MENTION: float = 0.4  # below _OTHER_EVIDENCE, so it doesn't lift SKILLS_ONLY_CAP
MIN_CONTEXT_WORDS: int = 3
# "Deployed Kubernetes clusters": with a word for doing something, one more word is enough
_USE = re.compile(
    r"\b(?:administer|architect|automat|configur|creat|deliver|deploy|design|develop|engineer|implement|integrat|launch|"
    r"maintain|manag|migrat|monitor|operat|optimi[sz]|orchestrat|provision|refactor|releas|scal|ship|support|test|train|"
    r"upgrad|us|work|writ)(?:ed|ing|ten)\b"
    r"|\b(?:built|building|led|leading|ran|running|set\s+up|taught|teaching|wrote)\b", re.IGNORECASE)
_NEED_CONTEXT = ("experience", "projects")

# Sections that count only when they help
_OPTIONAL_SECTIONS = ("github", "projects")

# Where one statement ends and another starts ("no Kubernetes, but built Terraform modules")
_CLAUSE_END = re.compile(
    r"\n|[.!?;](?=\s|$)|\s[-–—|•]\s|\b(?:but|however|although|though|whereas)\b"
    r"|,\s*(?=(?:strong|expert|proficient|skilled|experienced|built|used|worked|now)\b)", re.IGNORECASE)
# "no experience with X", "interested in learning X": said before the skill, in the same statement
# "no downtime using X" denies the downtime, so before a verb only words that go with the verb may stand in between
_DENIED_BEFORE = re.compile(
    r"\b(?:no|not(?!\s+(?:only|just|merely|simply)\b)|never|without|lack(?:s|ed|ing)?|zero|little|limited|haven['’]?t|hasn['’]?t|don['’]?t|didn['’]?t)\b"
    r"(?:(?:\s+[\w-]+){0,3}?\s+(?:experience|experienced|knowledge|exposure|expertise|familiar(?:ity)?|background|skills?)"
    r"|(?:\s+(?:\w+ly|yet|ever|even|once|much|any|been|be|have|had|has|having|got|get|gotten|in|at|on|my|our|this|the|a|an|chance|opportunity|to|i|we|so|far|"
    r"longer|prior|previous|past|practical|hands-on|real|real-world|direct|commercial|professional|production|industry|formal))*"
    r"\s+(?:know|used?|using|worked|work|touched|learn(?:ed|t)?))\b"
    r"|\binterest(?:ed)?\s+in\b"
    r"|\b(?:want(?:s|ed|ing)?|keen|eager|willing|hop(?:e|es|ing)|plan(?:s|ning)?|look(?:s|ing)?(?:\s+forward)?|like|love|excited|"
    r"aim(?:s|ing)?|yet)\s+to\s+(?:learn|study|explore|try|use|work|gain|get|pick|start)\w*"
    r"|\b(?:currently|still|just|started|begun|beginning)\s+(?:to\s+)?(?:learn|study|explor)\w*", re.IGNORECASE)
# "Kubernetes: none", "Kubernetes (no experience)": said right after it
_DENIED_AFTER = re.compile(r"\s*[:(–—-]\s*(?:none|nil|never\s+used|not\s+(?:used|yet)|"
                           r"no\s+(?:experience|exposure|knowledge))\b", re.IGNORECASE)


# "Docker (no experience), ", "Docker: none, ": about the skill before it, not the one after
_ABOUT_ANOTHER = re.compile(rf"(?<=[\w+#.])(?:\s*\([^()]*\)|{_DENIED_AFTER.pattern}\s*(?=[,;]))", re.IGNORECASE)
# "Docker - no experience" is one statement, though " - " usually starts another
_DASH_DENIAL = re.compile(r"\s+[-–—]\s+(?=(?:none|nil|never\s+used|not\s+(?:used|yet)|no\s+(?:experience|exposure|knowledge))\s*(?:[,;.]|$))",
                          re.IGNORECASE)


def _pattern(term: str) -> "re.Pattern[str]":
    """The term as a whole word ("C++", "Node.js" and "Go" included)."""
    # Short names like "Go" or "R" only count with the job's own capitalisation
    return re.compile(rf"(?<![\w+#.]){re.escape(term)}(?![\w+#])", 0 if len(term) <= 2 or isinstance(term, ExactCase) else re.IGNORECASE)


def _mentions(text: str, terms: List[str]) -> bool:
    """True if any term appears as a whole word."""
    return any(_pattern(term).search(text) for term in terms)


def _has_context(entry: str, skills: List[str]) -> bool:
    """True if the entry says something besides naming the job's skills."""
    for term in sorted(skills, key=len, reverse=True):
        entry = _pattern(term).sub(" ", entry)
    words = len(re.findall(r"[^\W\d_]{2,}", entry))
    return words >= MIN_CONTEXT_WORDS or (words >= 2 and bool(_USE.search(entry)))


def _parts(line: str) -> List[Tuple[str, str]]:
    """(text, what says how the skills in it were used): a title and company say nothing about a bare list
    under them, while the whole entry says something about a skill in the title."""
    head, _, body = line.partition(HEAD_END)
    return [(head, line), (body, body)] if body else [(line, line)]


def _mention_evidence(section: str, text: str, terms: List[str], job_skills: List[str]) -> Optional[float]:
    """Evidence 0–1 from the skill being written in this section, or None if it isn't.

    A mention that denies the skill or only wishes for it is worth 0.
    ponytail: English phrases only; other languages count as a plain mention.
    """
    best = None
    for entry, around in (part for line in text.split("\n") for part in _parts(line)):
        for clause in _CLAUSE_END.split(_DASH_DENIAL.sub(": ", entry)):
            for hit in (m for term in terms for m in _pattern(term).finditer(clause or "")):
                if _DENIED_BEFORE.search(_ABOUT_ANOTHER.sub(" ", clause[:hit.start()])) or _DENIED_AFTER.match(clause[hit.end():]):
                    value = 0.0
                elif section in _NEED_CONTEXT and not _has_context(around, job_skills):
                    value = BARE_MENTION
                else:
                    value = 1.0
                best = value if best is None else max(best, value)
    return best


def _evidence(sim: float) -> float:
    return min(max((sim - SIM_FLOOR) / (SIM_FULL - SIM_FLOOR), 0.0), 1.0)


def _combine(evidence: Dict[str, float]) -> float:
    """Weighted score 0–10 of these sections, leaving out optional ones that would lower it."""
    def ratio(sections: List[str]) -> float:
        if not sections:
            return 0.0
        weighted = sum(SECTION_WEIGHTS.get(s, 0.0) * evidence[s] for s in sections)
        bonus = max(evidence[s] for s in sections) * MAX_BONUS_WEIGHT
        # Over the sections counted: no GitHub or projects section must not cap the score
        return (weighted + bonus) / (sum(SECTION_WEIGHTS.get(s, 0.0) for s in sections) + MAX_BONUS_WEIGHT)

    always = [s for s in evidence if s not in _OPTIONAL_SECTIONS]
    extra = [s for s in evidence if s in _OPTIONAL_SECTIONS]
    options = [always + list(some) for n in range(len(extra) + 1) for some in combinations(extra, n)]
    return round(min(max(ratio(o) for o in options), 1.0) * 10, 2)


def _skill_phrase(canonical: str) -> str:
    """
    Build an enriched query phrase for a skill.

    Embedding a natural-language phrase captures semantic context better than
    embedding the bare skill token. E.g.:
        "kubernetes" → "candidate with hands-on experience using kubernetes"
    This improves cosine similarity with phrases like "deployed clusters on GKE"
    (which doesn't mention "kubernetes" literally).
    """
    return f"candidate with hands-on experience using {canonical} in production"


async def score_skill(
    skill: str,
    section_embeddings: Dict[str, List[float]],
    section_texts: Optional[Dict[str, str]] = None,
    job_skills: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Compute the evidence-weighted score (0–10) for a single *skill*.

    Args:
        skill:              Raw skill name from the job description.
        section_embeddings: Pre-computed embeddings keyed by section name.
        section_texts:      The text of each section, one entry per line.
        job_skills:         All skills of the job: naming those is not context for each other.

    Returns:
        {
            "skill":      str,   # original job-requirement string
            "canonical":  str,   # normalised form used for embedding
            "score":      float, # 0–10
            "found":      bool,  # score >= _FOUND_THRESHOLD
            "evidence":   {section: similarity, ...}
        }
    """
    from app.services.embedding_service import EmbeddingUnavailable, generate_embedding, cosine_similarity

    canonical = normalize_skill(skill)
    phrase = _skill_phrase(canonical)

    try:
        skill_emb = await asyncio.to_thread(generate_embedding, phrase)
    except EmbeddingUnavailable:
        raise  # an outage, not evidence the skill is missing: the caller abandons this scoring run
    except Exception as exc:
        logger.warning("evidence_scorer: failed to embed skill '%s': %s", skill, exc)
        return {
            "skill": skill,
            "canonical": canonical,
            "score": 0.0,
            "found": False,
            "evidence": {},
        }

    # ── Compute per-section similarities ────────────────────────────────────
    section_sims: Dict[str, float] = {}
    for section, emb in section_embeddings.items():
        if emb:
            sim = cosine_similarity(skill_emb, emb)
            section_sims[section] = round(max(0.0, float(sim)), 4)

    if not section_sims:
        return {
            "skill": skill,
            "canonical": canonical,
            "score": 0.0,
            "found": False,
            "evidence": {},
        }

    # ── Evidence per section: literal mention, else calibrated similarity ──
    terms = list(dict.fromkeys([skill.strip(), canonical, *other_names(canonical)]))
    known = [t for name in [skill, *(job_skills or [])]
             for t in (name.strip(), normalize_skill(name), *other_names(normalize_skill(name))) if t]
    section_evidence = {}
    for sec, sim in section_sims.items():
        written = _mention_evidence(sec, (section_texts or {}).get(sec, ""), terms, known)
        section_evidence[sec] = _evidence(sim) if written is None else written

    score = _combine(section_evidence)
    if section_evidence.get("skills") == 1.0 and all(
        ev < _OTHER_EVIDENCE for sec, ev in section_evidence.items() if sec != "skills"
    ):
        score = min(score, SKILLS_ONLY_CAP)
    found = score >= _FOUND_THRESHOLD

    return {
        "skill":     skill,
        "canonical": canonical,
        "score":     score,
        "found":     found,
        "evidence":  section_sims,
    }


async def score_all_skills(
    required_skills: List[str],
    section_embeddings: Dict[str, List[float]],
    section_texts: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """
    Score all required skills concurrently against pre-computed section
    embeddings.  Returns a list in the same order as *required_skills*.
    """
    results = await asyncio.gather(
        *[score_skill(skill, section_embeddings, section_texts, required_skills) for skill in required_skills],
        return_exceptions=True,
    )

    from app.services.embedding_service import EmbeddingUnavailable
    for result in results:
        if isinstance(result, EmbeddingUnavailable):
            raise result

    output = []
    for skill, result in zip(required_skills, results):
        if isinstance(result, Exception):
            logger.warning(
                "evidence_scorer: score_skill failed for '%s': %s", skill, result
            )
            output.append({
                "skill": skill,
                "canonical": normalize_skill(skill),
                "score": 0.0,
                "found": False,
                "evidence": {},
            })
        else:
            output.append(result)

    return output
