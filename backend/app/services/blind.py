"""
Blind screening: hide who a candidate is while they are screened, so early decisions rest on
skills and evidence rather than name, school or contact details.

- On for a job when ``jobs.blind_screening`` is True, or when it is unset (None) and the
  workspace's ``orgs.blind_screening`` is True. Owners and admins change both ("blind.manage").
- While on, an application is masked until ``applications.identity_revealed = {by, at, reason}``
  is recorded. Only two things record it, each with who and when: an owner/admin's
  "Reveal identity" (``blind.manage``), or the first move to Interview, Offer or Hired by
  someone allowed to change the stage (``candidate.status``; status_history.set_status records
  it). Moving to Interview is the reveal milestone on purpose: interviews need the person's
  name and email (calendar invites). Status history alone never reveals.
- Masked responses swap the name for a stable pseudonym ("Candidate 7F3A"), drop email, phone,
  profile handles and links, the resume file name, school names and education years, and scrub
  the same identifiers from any text (discrepancies, cover letters, interview questions, fact
  checker answers, project reviews). Everyone sees the masked view, owners included.
- Scores are computed at upload and never read this module, so they are the same either way.
"""
import hashlib
import re
from typing import Iterable, Optional

from bson import ObjectId

from app.database import db
from app.org import access, job_filter

HIDDEN = "[hidden]"
# Keys whose values identify the person; dropped (None) from masked payloads. Not "github"/"linkedin":
# they are verification statuses elsewhere; the profile links under those keys are scrubbed as text.
IDENTITY_KEYS = {
    "email", "phone", "phone_number", "handle", "profile_url", "github_url", "linkedin_url", "filename", "original_filename", "location", "address", "avatar_url", "avatar", "picture",
    "photo", "login", "username", "html_url", "blog", "twitter_username", "candidate_email", "screenshot",
}
NAME_KEYS = {"full_name", "candidate_name"}
# Applications and candidates: what deciding and masking need
CANDIDATE_FIELDS = {"candidate_id": 1, "parsed.personal_info": 1, "parsed.university": 1, "parsed.education": 1,
                    "github_username": 1, "linkedin_url": 1, "coding_profiles": 1, "portfolios": 1}
# First names and surnames that are also everyday or technical words: hidden only as a name is written
_ALSO_WORDS = {"will", "grace", "mark", "rose", "may", "june", "april", "august", "hope", "faith", "joy", "dawn", "art",
               "bill", "rich", "frank", "jack", "sky", "summer", "amber", "ruby", "jade", "crystal", "dev", "case",
               "young", "long", "short", "king", "cook", "baker", "carpenter", "miller", "page", "field", "banks", "best",
               "price", "stone", "wood", "woods", "white", "black", "brown", "green", "gray", "grey", "day", "love", "power",
               "powers", "bond", "chase", "drew", "hunter", "major", "max", "miles", "pat", "ray", "rob", "sandy", "sue",
               "tag", "van", "ward", "wells", "west", "north", "java", "scala", "swift", "julia", "cobol"}
# Every repeat below is bounded or can start only once, so no text makes masking slow
_LINK = re.compile(r"(?i)(?:https?://|www\.)[^\s<>\"')\]]+|(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Schools however they are written, not only as the resume lists them
_SCHOOL = re.compile(
    r"\b(?:[A-Z][\w.&'’-]{0,40}\s{1,5}){1,5}(?:University|College|Institute|Polytechnic|Vidyalaya|Vishwavidyalaya)\b"
    r"(?:\s+of(?:\s+(?:[A-Z][\w'-]*|and|&))+)?"
    r"|\b(?:University|College|Institute)\s+of(?:\s+(?:[A-Z][\w'-]*|and|&))+"
    r"|\b(?:IIT|NIT|IIIT|BITS)\b(?:[\s-]+[A-Z][a-z]+)?")
# Family, age, gender, religion: who the person is, not what they can do
_CHILD = r"(?:kid|child|son|daughter|boy|girl|twin|toddler|infant|baby)s?|children|babies"
_PERSONAL = re.compile(
    r"(?i)\b(?:(?:a|an|single|working|proud|new|devoted|busy|married)\s{1,5}){0,5}"
    r"(?:mother|father|mom|mum|dad|parent|wife|husband)\s{1,5}(?:of|to)\s{1,5}(?:(?:an?|the|my|our|young|small|little|beautiful|lovely|twin|baby)\s{1,5}){0,5}"
    r"(?:\d+|one|two|three|four|five|" + _CHILD + r")\b(?:\s+(?:and|an?|young|small|little|beautiful|lovely|\d+|one|two|three|" + _CHILD + r")\b)*"
    r"|\b(?:un)?married\b|\b(?:maternity|paternity)\s+leave\b|\bpregnan(?:t|cy)\b"
    r"|\b(?:gender|sex|marital status|religion|caste|nationality|date of birth|d\.?o\.?b\.?|age|father'?s name|mother'?s name|"
    r"husband'?s name|spouse)\s*[:=-]\s*[^\n,;|]+"
    r"|\b\d{2}[\s-]years?[\s-]old\b|\baged?\s+\d{2}\b")
# First words of school names that say nothing alone
_SCHOOL_WORDS = {"national", "indian", "international", "institute", "university", "college", "school", "department", "faculty",
                 "government", "state", "central", "modern", "global", "technical", "north", "south", "east", "west", "northern",
                 "southern", "eastern", "western", "saint", "royal", "open", "data", "design", "business", "army", "women"}
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def pseudonym(candidate_id: str) -> str:
    """Stable per candidate. ponytail: 4 hex chars can collide in very large jobs; rows still differ by id."""
    return "Candidate " + hashlib.sha256(str(candidate_id).encode()).hexdigest()[:4].upper()


def is_revealed(app: dict) -> bool:
    """Only the recorded reveal counts (see module docstring)."""
    return bool(app.get("identity_revealed"))


def _alternation(terms: Iterable[str]) -> Optional[str]:
    terms = sorted({t.strip() for t in terms if isinstance(t, str) and len(t.strip()) >= 3}, key=len, reverse=True)
    # Any run of spaces or a line break between the words: resumes space names unevenly
    return r"(?<!\w)(?:" + "|".join(r"\s+".join(map(re.escape, t.split())) for t in terms) + r")(?!\w)" if terms else None


def _phone(value) -> Optional[str]:
    """A pattern for the number however it is spaced, with or without its country code."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) < 7:
        return None
    return r"(?<!\d)(?:\+?\d{1,3}[\s().-]*)?" + r"[\s().-]*".join(digits[-10:]) + r"(?!\d)"


def _compile(terms, flags=0):
    pattern = _alternation(terms)
    return re.compile(pattern, flags) if pattern else None


class Masker:
    """Masks one candidate's identity in API payloads."""

    def __init__(self, candidate_id: str, *candidates: dict):
        """candidates: the person record and the resumes their applications keep (app.services.app_resume).
        Each upload can list other contact details: every one of them is hidden."""
        from app.utils.institutions import institution_from_education  # lazy: resume imports this module
        self.pseudonym = pseudonym(candidate_id)
        names, others, phones, self.schools = [], [], [], []
        for candidate in candidates:
            parsed = candidate.get("parsed") or {}
            info = parsed.get("personal_info") or {}
            names.append((info.get("full_name") or "").strip())
            phones += [_phone(info.get("phone_number")), _phone(info.get("phone"))]
            email = (info.get("email") or "").strip()
            education = [e for e in parsed.get("education") or [] if isinstance(e, str)]
            schools = [u for u in parsed.get("university") or [] if isinstance(u, str)] + \
                [s for s in (institution_from_education(e) for e in education) if s]
            self.schools += [s for s in schools if s not in self.schools]
            handles = [h for d in (candidate.get("coding_profiles"), candidate.get("portfolios")) if isinstance(d, dict)
                       for h in d.values() if isinstance(h, str)]
            others += [email, email.split("@")[0], info.get("phone_number"), info.get("phone"), info.get("github"),
                       info.get("linkedin"), candidate.get("github_username"), candidate.get("linkedin_url"),
                       *handles, *schools]
        self._name = _compile(names, re.I)
        self._others = _compile([o for o in others if o], re.I)
        self._phones = re.compile("|".join(sorted({p for p in phones if p}))) if any(phones) else None
        # First and last names in any case, unless they are ordinary words: "Will" must not eat "will"
        tokens = {t for n in names for t in re.split(r"[\s.,]+", n) if len(t) >= 3}
        self._tokens = _compile([t for t in tokens if t.lower() not in _ALSO_WORDS], re.I)
        self._word_names = _compile([v for t in tokens if t.lower() in _ALSO_WORDS for v in (t.capitalize(), t.upper())])
        # Joined, as in handles, files and domains: nehasharma, neha.sharma, neha_sharma
        parts = [re.split(r"[\s.,]+", n) for n in names if len(n.split()) > 1]
        self._joined = re.compile("|".join(r"[._-]?".join(map(re.escape, p)) for p in parts if len("".join(p)) >= 6) or r"(?!)", re.I)
        # Short names of the schools: "DTU"
        initials = {"".join(w[0] for w in re.findall(r"[A-Z]\w+", s)) for s in self.schools}
        self._initials = _compile(i for i in initials if len(i) >= 3)
        # and the word people use alone: "Harvard" for Harvard University
        firsts = {w[0] for s in self.schools if (w := re.findall(r"[^\W\d_]+", s)) and len(w) > 1}
        self._school_names = _compile(v for f in firsts if len(f) >= 4 and f.lower() not in _SCHOOL_WORDS for v in (f.capitalize(), f.upper()))

    def text(self, s: str) -> str:
        if self._name:
            s = self._name.sub(self.pseudonym, s)
        s = _LINK.sub(HIDDEN, s)
        for rx in (self._others, self._phones, self._joined, _SCHOOL, self._initials, self._school_names, self._tokens, self._word_names, _PERSONAL):
            if rx:
                s = rx.sub(HIDDEN, s)
        return s

    def redact(self, value, extra_keys: frozenset = frozenset()):
        if isinstance(value, dict):
            return {k: (self.pseudonym if k in NAME_KEYS and v else None if k in IDENTITY_KEYS or k in extra_keys
                        else [self.education(e) if isinstance(e, str) else self.redact(e, extra_keys) for e in v]
                        if k == "education" and isinstance(v, list)
                        else self.redact(v, extra_keys)) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact(v, extra_keys) for v in value]
        if isinstance(value, str):
            return self.text(value)
        return value

    def education(self, line: str) -> str:
        """Degree level and field only: school names and years removed."""
        from app.utils.institutions import institution_from_education
        parts = []
        for part in re.split(r"[,|]", " ".join(self.text(line).split())):
            part = _YEAR.sub("", part)
            part = re.sub(r"\(\s*[-–—to\s]*\)", "", part).strip(" -–—:()")
            if part and HIDDEN not in part and not institution_from_education(part):
                parts.append(part)
        return ", ".join(parts) or "Education details hidden"

    def row(self, row: dict) -> dict:
        """A candidate-list row (resume.get_job_candidates)."""
        out = self.redact(row)
        out["name"] = self.pseudonym
        for p in out.get("portfolios") or []:
            p["name"] = p["education"] = None
        out["identity_hidden"] = True
        return out


async def blind_job_ids(job_ids: Iterable[str]) -> set:
    """Which of these jobs have blind screening on."""
    oids = []
    for j in set(job_ids):
        try:
            oids.append(ObjectId(j))
        except Exception:
            continue
    if not oids:
        return set()
    jobs = await db.jobs.find({"_id": {"$in": oids}}, {"blind_screening": 1, "org_id": 1}).to_list(None)
    org_ids = []
    for j in jobs:
        if j.get("blind_screening") is None and j.get("org_id"):
            try:
                org_ids.append(ObjectId(j["org_id"]))
            except Exception:
                pass
    on = {str(o["_id"]) async for o in db.orgs.find({"_id": {"$in": org_ids}, "blind_screening": True}, {"_id": 1})} \
        if org_ids else set()
    return {str(j["_id"]) for j in jobs
            if j.get("blind_screening") is True or (j.get("blind_screening") is None and j.get("org_id") in on)}


async def masked_pairs(pairs: Iterable[tuple]) -> set:
    """(job_id, candidate_id) pairs whose identity is hidden right now."""
    pairs = set(pairs)
    blind = await blind_job_ids(j for j, _ in pairs)
    pairs = {p for p in pairs if p[0] in blind}
    if not pairs:
        return set()
    apps = db.applications.find(
        {"job_id": {"$in": list({j for j, _ in pairs})}, "candidate_id": {"$in": list({c for _, c in pairs})}},
        {"job_id": 1, "candidate_id": 1, "identity_revealed": 1})
    return {(a["job_id"], a["candidate_id"]) async for a in apps
            if (a["job_id"], a["candidate_id"]) in pairs and not is_revealed(a)}


async def hidden_pairs(pairs: Iterable[tuple]) -> set:
    """Fail-closed variant of masked_pairs for records that can outlive or predate the application
    (audit events, upload tasks): a pair in a blind job is hidden unless its application exists and
    is revealed. candidate_id may be None (an upload not matched to a candidate yet)."""
    pairs = set(pairs)
    blind = await blind_job_ids(j for j, _ in pairs)
    pairs = {p for p in pairs if p[0] in blind}
    cids = list({c for _, c in pairs if c})
    revealed = {(a["job_id"], a["candidate_id"]) async for a in db.applications.find(
        {"job_id": {"$in": list({j for j, _ in pairs})}, "candidate_id": {"$in": cids}},
        {"job_id": 1, "candidate_id": 1, "identity_revealed": 1}) if is_revealed(a)} if cids else set()
    return pairs - revealed


async def maskers(pairs: Iterable[tuple], fail_closed: bool = False) -> dict:
    """{(job_id, candidate_id): Masker} for the masked ones (hidden_pairs' rule when fail_closed)."""
    hidden = {p for p in await (hidden_pairs if fail_closed else masked_pairs)(pairs) if p[1]}
    if not hidden:
        return {}
    cids = list({c for _, c in hidden})
    docs = {c: [] for c in cids}
    async for c in db.candidates.find({"candidate_id": {"$in": cids}}, CANDIDATE_FIELDS):
        docs[c["candidate_id"]].append(c)
    # And every resume their applications keep, in any job (app.services.app_resume)
    async for a in db.applications.find({"candidate_id": {"$in": cids}, "resume": {"$exists": True}},
                                        {"candidate_id": 1, **{f"resume.{k}": 1 for k in CANDIDATE_FIELDS if k != "candidate_id"}}):
        docs[a["candidate_id"]].append(a.get("resume") or {})
    return {p: Masker(p[1], *(docs[p[1]] or [{}])) for p in hidden}


async def masker(job_id: str, candidate_id: str) -> Optional[Masker]:
    return (await maskers([(job_id, candidate_id)])).get((job_id, candidate_id))


async def masker_for_candidate(candidate_id: str, user) -> Optional[Masker]:
    """For routes without a job: masked only if every application the caller can see is masked
    (an unmasked one shows the identity anyway)."""
    oids = []
    for j in await db.applications.distinct("job_id", {"candidate_id": candidate_id}):
        try:
            oids.append(ObjectId(j))
        except Exception:
            continue
    visible = [str(j["_id"]) async for j in db.jobs.find({"_id": {"$in": oids}, **job_filter(await access(user))}, {"_id": 1})]
    pairs = [(j, candidate_id) for j in visible]
    found = await maskers(pairs)
    return next(iter(found.values())) if pairs and len(found) == len(pairs) else None
