"""
Unified Verification Service - Orchestrates concurrent verification of GitHub, LinkedIn, and web search
"""
import asyncio
import logging
import os
from typing import Dict, List, Optional, Any, Tuple
from datetime import datetime

from pymongo.errors import DuplicateKeyError
from rapidfuzz import fuzz

from app import database, telemetry
from app.services.linkedinScraper import scrape_linkedin_profiles
from app.services.verifier import verify_profile, _clean_company_name, _clean_education_name
from app.services.github_services_v2 import verify_github, GitHubVerificationResult
from app.services.github_services_v2 import ownership
from app.services.github_services_v2.github_service import OWNERSHIP_FLAG
from app.services.coding_profiles import fetch_all as fetch_coding_profiles, check_profiles
from app.services.portfolios import fetch_all as fetch_portfolios, check_portfolios
from app.services.http_retry import source_status
from app.models.verification_data_model import (
    VerificationDataModel,
    GitHubDataModel,
    LinkedInDataModel,
    LinkedInPosition,
    LinkedInEducation,
    LinkedInCertification,
    LinkedInSkill,
    TimePeriod,
    WebSearchDataModel,
    WebSearchResult,
    EducationVerification,
    ExperienceVerification,
    EducationDetail,
    ExperienceDetail,
    VerificationStatusModel,
    MatchScoreModel,
    Discrepancy,
)

logger = logging.getLogger(__name__)

# Most the web check ("organisation found") can contribute, on 0-100
WEB_CHECK_MAX = 50

# Fuzzy score (0-100) at which a resume entry counts as present on LinkedIn
LINKEDIN_MATCH_THRESHOLD = 80


class VerificationCache:
    """In-memory cache for temporary verification data storage"""
    
    def __init__(self):
        self._cache: Dict[str, Dict[str, Any]] = {}
    
    def set(self, candidate_id: str, key: str, value: Any):
        """Store a value in cache"""
        if candidate_id not in self._cache:
            self._cache[candidate_id] = {}
        self._cache[candidate_id][key] = value
    
    def get(self, candidate_id: str, key: str = None) -> Any:
        """Retrieve a value from cache"""
        if candidate_id not in self._cache:
            return None
        if key is None:
            return self._cache[candidate_id]
        return self._cache[candidate_id].get(key)
    
    def get_all(self, candidate_id: str) -> Dict:
        """Get all cached data for a candidate"""
        return self._cache.get(candidate_id, {})
    
    def clear(self, candidate_id: str):
        """Clear cache for a candidate"""
        if candidate_id in self._cache:
            del self._cache[candidate_id]
    
    def has_complete_data(self, candidate_id: str) -> bool:
        """Check if all verification data is cached"""
        data = self._cache.get(candidate_id, {})
        return all(key in data for key in ["github", "linkedin", "webSearch"])


class UnifiedVerificationService:
    """Service orchestrating concurrent verification from all sources"""
    
    def __init__(self, db_client=None):
        self._db = db_client
        self.cache = VerificationCache()

    @property
    def db(self):
        # Resolved at call time so tests (and reconnects) see the current app.database.db
        return self._db if self._db is not None else database.db

    @db.setter
    def db(self, value):
        self._db = value
    
    async def run_unified_verification(
        self,
        candidate_id: str,
        github_username: Optional[str] = None,
        linkedin_url: Optional[str] = None,
        profile_data: Optional[dict] = None,
        parsed_resume: Optional[dict] = None,
        coding_profiles: Optional[Dict[str, str]] = None,
        coding_claims: Optional[List[dict]] = None,
        portfolios: Optional[Dict[str, str]] = None,
        portfolio_claims: Optional[List[dict]] = None,
        previous: Optional[dict] = None,
        resume_version: Optional[str] = None,
    ) -> VerificationDataModel:
        """
        Run all verifications concurrently and store results.
        
        Args:
            candidate_id: Unique ID linking to candidates collection
            github_username: GitHub username to verify
            linkedin_url: LinkedIn profile URL to scrape
            profile_data: Parsed resume/profile data for web verification
            coding_profiles: {platform: handle} for LeetCode, Codeforces, etc.
            coding_claims: claims about those profiles found in the resume text
            portfolios: {platform: handle} for Behance, Dribbble, Kaggle, Stack Overflow, plus "website": url
            portfolio_claims: claims about those found in the resume text
            previous: the candidate's stored verification doc; sources it checked fine are
                reused instead of re-run (Retry re-runs only the ones that failed)
            resume_version: the resume version checked (app.services.app_resume.version); the
                result is stored for that version only, beside other versions' results
            
        Returns:
            Complete verification data model
        """
        # Run all verifications concurrently
        # Using return_exceptions=True so one failure doesn't block others
        # Per-run cache so concurrent verifications for the same candidate_id stay isolated
        run_cache = VerificationCache()
        tasks = []
        task_names = []
        # Kept so LinkedIn data can be compared with the resume's claims
        run_cache.set(candidate_id, "resume", parsed_resume or {})
        run_cache.set(candidate_id, "codingClaims", coding_claims or [])
        run_cache.set(candidate_id, "portfolioClaims", portfolio_claims or [])
        reused = _reusable(previous)
        if "github" in reused:
            github_username = None
        if "linkedin" in reused:
            linkedin_url = None
        if "webSearch" in reused:
            profile_data = None
        if "codingProfiles" in reused:
            coding_profiles = None
        if "portfolios" in reused:
            portfolios = None
        
        if github_username:
            # Pass the full parsed resume (not just the web-search stub)
            # so that projects reach the resume→repo matching stage.
            tasks.append(telemetry.verification_source("github", self._verify_github(candidate_id, github_username, parsed_resume, cache=run_cache)))
            task_names.append("github")
        else:
            run_cache.set(candidate_id, "github", None)
        
        if linkedin_url:
            tasks.append(telemetry.verification_source("linkedin", self._verify_linkedin(candidate_id, linkedin_url, cache=run_cache)))
            task_names.append("linkedin")
        else:
            run_cache.set(candidate_id, "linkedin", None)
        
        if profile_data:
            tasks.append(telemetry.verification_source("webSearch", self._verify_web_search(candidate_id, profile_data, cache=run_cache)))
            task_names.append("webSearch")
        else:
            run_cache.set(candidate_id, "webSearch", None)

        if coding_profiles:
            tasks.append(telemetry.verification_source("codingProfiles", self._verify_coding_profiles(candidate_id, coding_profiles, cache=run_cache)))
            task_names.append("codingProfiles")

        if portfolios:
            tasks.append(telemetry.verification_source("portfolios", self._verify_portfolios(candidate_id, portfolios, cache=run_cache)))
            task_names.append("portfolios")
        
        for key, value in reused.items():
            run_cache.set(candidate_id, key, value)

        # Execute all tasks concurrently
        if tasks:
            results = await asyncio.gather(*tasks, return_exceptions=True)
            
            # Log any exceptions
            for i, result in enumerate(results):
                if isinstance(result, Exception):
                    logger.warning("Verification error for %s (candidate %s): %s", task_names[i], candidate_id, result)
        
        # Build and persist unified verification data
        verification_data = await self._build_and_persist(candidate_id, cache=run_cache, resume_version=resume_version)
        
        # Clear run-local cache after persistence
        run_cache.clear(candidate_id)
        
        return verification_data
    
    async def _verify_github(
        self,
        candidate_id: str,
        username: str,
        parsed_resume: Optional[dict] = None,
        cache: Optional[VerificationCache] = None,
    ) -> dict:
        """Run GitHub verification using the new async pipeline"""
        target_cache = cache or self.cache
        try:
            # Build a parsed_resume dict suitable for verify_github
            resume_for_github = parsed_resume or {}
            # Ensure github_username is present in the resume data
            if "github_username" not in resume_for_github:
                resume_for_github = {**resume_for_github, "github_username": username}
            
            # Run the async verification pipeline directly
            result: GitHubVerificationResult = await verify_github(
                candidate_id=candidate_id,
                parsed_resume=resume_for_github,
            )
            
            # Cache the result object
            target_cache.set(candidate_id, "github", result)
            return result
            
        except Exception as e:
            # Returned by the verification API: plain words; the exception goes to the log
            logger.warning("GitHub check failed for %s: %r", candidate_id, e)
            error_result = {
                "success": False,
                "error": "The GitHub check couldn't be completed",
                "score": 0,
                "redFlags": ["GitHub verification failed"],
                "source_status": source_status(e),
            }
            target_cache.set(candidate_id, "github", error_result)
            return error_result
    
    async def _verify_linkedin(
        self,
        candidate_id: str,
        linkedin_url: str,
        cache: Optional[VerificationCache] = None,
    ) -> dict:
        """Run LinkedIn scraping"""
        target_cache = cache or self.cache
        try:
            # LinkedIn scraping via Apify
            result = await scrape_linkedin_profiles([linkedin_url])
            
            if result.get("status") == "success" and result.get("data"):
                linkedin_data = result["data"][0] if result["data"] else {}
                target_cache.set(candidate_id, "linkedin", linkedin_data)
                return linkedin_data
            else:
                error_result = {"error": "No LinkedIn profile found", "status": "failed"}
                target_cache.set(candidate_id, "linkedin", error_result)
                return error_result
                
        except Exception as e:
            # Returned by the verification API: plain words; the exception goes to the log
            logger.warning("LinkedIn check failed for %s: %r", candidate_id, e)
            error_result = {"error": "The LinkedIn check couldn't be completed", "status": "failed",
                            "source_status": source_status(e)}
            target_cache.set(candidate_id, "linkedin", error_result)
            return error_result
    
    async def _verify_web_search(
        self,
        candidate_id: str,
        profile_data: dict,
        cache: Optional[VerificationCache] = None,
    ) -> dict:
        """Run web search verification"""
        target_cache = cache or self.cache
        try:
            result = await verify_profile(profile_data)
            target_cache.set(candidate_id, "webSearch", result)
            return result
            
        except Exception as e:
            # Returned by the verification API: plain words; the exception goes to the log
            logger.warning("web check failed for %s: %r", candidate_id, e)
            error_result = {"error": "The web check couldn't be completed", "status": "failed",
                            "source_status": source_status(e)}
            target_cache.set(candidate_id, "webSearch", error_result)
            return error_result
    
    async def _verify_coding_profiles(
        self,
        candidate_id: str,
        handles: Dict[str, str],
        cache: Optional[VerificationCache] = None,
    ) -> list:
        """Look up the candidate's competitive-programming profiles (never raises into the pipeline)."""
        target_cache = cache or self.cache
        try:
            profiles = await fetch_coding_profiles(handles)
        except Exception as e:
            logger.warning("Coding profile lookup failed for candidate %s: %s", candidate_id, type(e).__name__)
            profiles = []
        target_cache.set(candidate_id, "codingProfiles", profiles)
        return profiles

    async def _verify_portfolios(
        self,
        candidate_id: str,
        portfolios: Dict[str, str],
        cache: Optional[VerificationCache] = None,
    ) -> list:
        """Look up portfolio and community profiles (never raises into the pipeline)."""
        target_cache = cache or self.cache
        try:
            entries = await fetch_portfolios(portfolios)
        except Exception as e:
            logger.warning("Portfolio lookup failed for candidate %s: %s", candidate_id, type(e).__name__)
            entries = []
        target_cache.set(candidate_id, "portfolios", entries)
        return entries

    async def _build_and_persist(
        self,
        candidate_id: str,
        cache: Optional[VerificationCache] = None,
        resume_version: Optional[str] = None,
    ) -> VerificationDataModel:
        """Build verification model from cache and persist to MongoDB"""
        cached = (cache or self.cache).get_all(candidate_id)
        now = datetime.utcnow()
        
        # Build GitHub data model
        github_data = None
        github_status = "pending"
        gh_cached = cached.get("github")
        if gh_cached is not None:
            # Handle new GitHubVerificationResult object (duck-type check)
            if hasattr(gh_cached, 'to_mongo_dict'):
                gh = gh_cached
                if gh.success:
                    github_status = "verified"
                    
                    github_data = GitHubDataModel(
                        username=gh.username,
                        success=True,
                        score=gh.score100,
                        score100=gh.score100,
                        score40=gh.score40,
                        confidenceLevel=gh.confidenceLevel,
                        redFlags=gh.redFlags or [],
                        verifiedAt=now,
                        # Store the full v2 result as a dict for rich data
                        github_v2_data=gh.to_mongo_dict(),
                    )
                else:
                    owner = getattr(gh, "ownership", None)
                    owner = owner if isinstance(owner, str) else None
                    github_status = "unconfirmed" if owner else "unverified"
                    github_data = GitHubDataModel(
                        username=gh.username if owner else None,
                        success=False,
                        ownership=owner,
                        redFlags=gh.redFlags or [],
                        verifiedAt=now
                    )
            # Handle legacy dict format (from error path)
            elif isinstance(gh_cached, dict):
                gh = gh_cached
                if gh.get("success"):
                    github_status = "verified"
                    github_data = GitHubDataModel(
                        username=gh.get("username"),
                        success=True,
                        score=gh.get("score", 0),
                        redFlags=gh.get("redFlags", []),
                        verifiedAt=now,
                    )
                else:
                    github_status = "unverified"
                    github_data = GitHubDataModel(
                        success=False,
                        redFlags=gh.get("redFlags", []),
                        verifiedAt=now
                    )
        
        # Build LinkedIn data model
        linkedin_data = None
        linkedin_status = "pending"
        linkedin_match: Optional[float] = None
        discrepancies: List[Discrepancy] = []
        if cached.get("linkedin") and not cached["linkedin"].get("error"):
            li = cached["linkedin"]
            
            # Parse positions
            positions = []
            for pos in li.get("positions", []) or li.get("experiences", []):
                positions.append(LinkedInPosition(
                    title=pos.get("title"),
                    companyName=pos.get("companyName") or pos.get("subtitle"),
                    locationName=pos.get("locationName"),
                    description=pos.get("description"),
                    totalDuration=pos.get("totalDuration"),
                    companyLogo=pos.get("companyLogo"),
                    companyUrl=pos.get("companyUrl"),
                    timePeriod=TimePeriod(**pos["timePeriod"]) if pos.get("timePeriod") else None
                ))
            
            # Parse educations
            educations = []
            for edu in li.get("educations", []):
                educations.append(LinkedInEducation(
                    schoolName=edu.get("schoolName") or edu.get("title"),
                    degreeName=edu.get("degreeName"),
                    fieldOfStudy=edu.get("fieldOfStudy"),
                    timePeriod=TimePeriod(**edu["timePeriod"]) if edu.get("timePeriod") else None
                ))
            
            # Parse certifications
            certifications = []
            for cert in li.get("certifications", []):
                certifications.append(LinkedInCertification(
                    name=cert.get("name"),
                    authority=cert.get("authority"),
                    issuer=cert.get("issuer")
                ))
            
            # Parse skills
            skills = []
            for skill in li.get("skills", []):
                if isinstance(skill, dict):
                    skills.append(LinkedInSkill(
                        name=skill.get("name"),
                        endorsements=skill.get("endorsements", 0)
                    ))
                elif isinstance(skill, str):
                    skills.append(LinkedInSkill(name=skill))
            
            linkedin_data = LinkedInDataModel(
                profileId=li.get("profileId") or li.get("id"),
                publicIdentifier=li.get("publicIdentifier"),
                profileUrl=li.get("profileUrl") or li.get("url"),
                verifiedAt=now,
                firstName=li.get("firstName"),
                lastName=li.get("lastName"),
                headline=li.get("headline"),
                summary=li.get("summary"),
                location=li.get("location") or li.get("geoLocation"),
                countryCode=li.get("countryCode"),
                pictureUrl=li.get("pictureUrl") or li.get("profilePicture"),
                positions=positions,
                educations=educations,
                certifications=certifications,
                skills=skills
            )
            # A scraped profile only counts as verified if it agrees with the resume
            linkedin_match, discrepancies = _compare_linkedin_with_resume(
                linkedin_data, cached.get("resume") or {}
            )
            linkedin_status = "verified" if linkedin_match is not None and linkedin_match >= 60 else "unverified"
        elif cached.get("linkedin"):
            linkedin_status = "unverified"
        
        # Build web search data model
        web_search_data = None
        web_status = "pending"
        if cached.get("webSearch") and not cached["webSearch"].get("error"):
            ws = cached["webSearch"]
            # "verified" here means the organisations were found (the UI says so),
            # not that the candidate's history with them is confirmed
            found = [(ws.get(k) or {}).get("average_score", 0) for k in ("education", "experience")]
            web_status = "verified" if max(found) >= 60 else "unverified"
            
            # Build education details
            edu_details = []
            if ws.get("education") and ws["education"].get("details"):
                for detail in ws["education"]["details"]:
                    edu_details.append(EducationDetail(
                        college=detail.get("college"),
                        verified=detail.get("verified", False),
                        top_result=detail.get("top_result"),
                        title=detail.get("title"),
                        snippet=detail.get("snippet"),
                        score=detail.get("score", 0),
                        tag=detail.get("tag")
                    ))
            
            # Build experience details
            exp_details = []
            if ws.get("experience") and ws["experience"].get("details"):
                for detail in ws["experience"]["details"]:
                    exp_details.append(ExperienceDetail(
                        company=detail.get("company"),
                        position=detail.get("position"),
                        verified=detail.get("verified", False),
                        top_result=detail.get("top_result"),
                        title=detail.get("title"),
                        snippet=detail.get("snippet"),
                        score=detail.get("score", 0),
                        tag=detail.get("tag")
                    ))
            
            web_search_data = WebSearchDataModel(
                status="success",
                verifiedAt=now,
                results=[WebSearchResult(
                    profile_url=ws.get("profile_url"),
                    # verify_profile() returns "education"/"experience" — these were
                    # previously read from non-existent keys, so web checks never counted
                    education=EducationVerification(
                        average_score=ws["education"].get("average_score", 0),
                        overall_tag=ws["education"].get("overall_tag"),
                        details=edu_details
                    ) if edu_details else None,
                    experience=ExperienceVerification(
                        average_score=ws["experience"].get("average_score", 0),
                        overall_tag=ws["experience"].get("overall_tag"),
                        details=exp_details
                    ) if exp_details else None
                )]
            )
        elif cached.get("webSearch"):
            web_status = "unverified"
        
        # Competitive-programming profiles
        coding_profiles = cached.get("codingProfiles")
        coding_status = "pending"
        if coding_profiles:
            resume_name = ((cached.get("resume") or {}).get("personal_info") or {}).get("full_name")
            coding_status, coding_discrepancies = check_profiles(
                coding_profiles, cached.get("codingClaims") or [], resume_name
            )
            discrepancies.extend(Discrepancy(**d) for d in coding_discrepancies)

        # Portfolios and community profiles: evidence only, like coding profiles
        portfolio_entries = cached.get("portfolios")
        portfolio_status = "pending"
        if portfolio_entries:
            portfolio_status, portfolio_discrepancies = check_portfolios(
                portfolio_entries, cached.get("portfolioClaims") or [], cached.get("resume") or {}
            )
            discrepancies.extend(Discrepancy(**d) for d in portfolio_discrepancies)

        if github_data and github_data.ownership == ownership.DIFFERENT_NAME:
            # Contradicting evidence, unlike an account that says nothing about its owner
            discrepancies.append(Discrepancy(field="github", source="github", severity="major", description=OWNERSHIP_FLAG))

        # Build verification status. "sources" says whether each check could run at all
        # (ok / failed / rate_limited / unavailable / skipped), so partial results are visible.
        verification_status = VerificationStatusModel(
            linkedin=linkedin_status,
            github=github_status,
            webCheck=web_status,
            codingProfiles=coding_status,
            portfolios=portfolio_status,
            discrepancies=discrepancies,
            sources={"github": _source_status(gh_cached), "linkedin": _source_status(cached.get("linkedin")),
                     "webCheck": _source_status(cached.get("webSearch"))},
        )
        
        # Calculate match scores. Coding profiles and portfolios are extra evidence only: they never
        # change credibility, and alone they give no score (the UI shows "not verified").
        # None when no source could be used: "couldn't check" is not "0% credible".
        match_score = self._calculate_match_scores(github_data, linkedin_match, web_search_data)
        
        # Create verification data model
        verification_data = VerificationDataModel(
            candidateId=candidate_id,
            resumeVersion=resume_version,
            createdAt=now,
            updatedAt=now,
            githubData=github_data,
            linkedinData=linkedin_data,
            webSearchData=web_search_data,
            codingProfilesData=coding_profiles or None,
            portfoliosData=portfolio_entries or None,
            verificationStatus=verification_status,
            matchScore=match_score
        )
        
        # Persist to MongoDB
        await self._persist_to_db(verification_data)
        
        return verification_data
    
    def _calculate_match_scores(
        self,
        github_data: Optional[GitHubDataModel],
        linkedin_match: Optional[float],
        web_search_data: Optional[WebSearchDataModel]
    ) -> Optional[MatchScoreModel]:
        """Calculate credibility match scores (None when no source could be used).

        Each source only takes part in the weighted average when it actually
        had something to check, so a missing source never drags the score down.
        """
        experience_match = 0
        skills_match = 0
        web_scores: List[float] = []
        
        # Experience/education verification scores from web search
        if web_search_data and web_search_data.results:
            for result in web_search_data.results:
                if result.experience:
                    experience_match = max(experience_match, result.experience.average_score)
                    web_scores.append(result.experience.average_score)
                if result.education:
                    web_scores.append(result.education.average_score)
        
        # Skills credibility from GitHub score
        if github_data and github_data.success:
            skills_match = github_data.score100 if github_data.score100 else github_data.score
        
        # Overall credibility is weighted average
        # GitHub (50%) + LinkedIn presence (20%) + Web verification (30%)
        overall = 0
        weights = 0
        used: List[str] = []
        
        github_score = github_data.score100 if (github_data and github_data.score100) else (github_data.score if github_data else 0)
        if github_data and github_data.success:
            overall += github_score * 0.5
            weights += 0.5
            used.append("github")
        
        # LinkedIn scores by agreement with the resume, not mere existence
        if linkedin_match is not None:
            overall += linkedin_match * 0.2
            weights += 0.2
            used.append("linkedin")
        
        if web_scores:
            # The web check only shows the organisations exist, not that the
            # candidate worked or studied there, so it can't carry the score alone
            avg_web = min(sum(web_scores) / len(web_scores), WEB_CHECK_MAX)
            overall += avg_web * 0.3
            weights += 0.3
            used.append("webCheck")

        # Sources that failed or were unavailable are left out and the weights re-normalised
        if not used:
            return None
        overall_credibility = round(overall / weights, 2)
        
        return MatchScoreModel(
            experienceMatch=experience_match,
            skillsMatch=skills_match,
            linkedinMatch=round(linkedin_match, 2) if linkedin_match is not None else 0,
            overallCredibility=overall_credibility,
            sourcesUsed=used,
        )
    
    async def _persist_to_db(self, verification_data: VerificationDataModel):
        """Persist verification data to MongoDB, unless a newer run already saved its result.

        Each save carries ``runStartedAt``: the start of the queue claim it ran under (now, outside
        the queue). A run whose task was taken over by another run saves nothing, and the write is
        a compare-and-set, so an older run that finishes last can't replace a newer run's result.
        """
        from app.services import task_queue  # imports this module's dependents; avoid a cycle
        run = task_queue.current_run()
        if run and await task_queue.claim_taken(run[0]):
            logger.info("Verification of %s dropped: its task was taken over by another run",
                        verification_data.candidateId)
            return
        started = (run and run[1]) or datetime.utcnow()
        doc = verification_data.to_mongo_dict()
        doc["runStartedAt"] = started
        created_at = doc.pop("createdAt", None)
        # to_mongo_dict leaves out empty fields, so clear them explicitly: a source
        # that is gone on re-verification (e.g. the resume no longer links GitHub)
        # must not keep showing the result from an earlier run
        cleared = {field: "" for field in type(verification_data).model_fields
                   if field not in doc and field not in ("createdAt", "resumeVersion")}
        update = {"$set": doc, "$setOnInsert": {"createdAt": created_at}}
        if cleared:
            update["$unset"] = cleared

        candidate_id = verification_data.candidateId
        # One result per person and resume version (app.services.app_resume); results from before
        # versions have no resumeVersion. The compare-and-set and the insert work within that version.
        version = verification_data.resumeVersion
        this_result = {"candidateId": candidate_id, "resumeVersion": version if version else {"$exists": False}}
        newer_or_same = {**this_result, "$or": [{"runStartedAt": {"$exists": False}},
                                                {"runStartedAt": {"$lte": started}}]}
        if (await self.db.verification_data.update_one(newer_or_same, update)).matched_count:
            return
        # No result this run may replace. Only the first result for the version is inserted, and
        # insert-only: the unique index (app.database) refuses it if another run inserted first,
        # and the guarded update is then tried once more, so a newer result is never replaced.
        if not await self.db.verification_data.find_one(this_result, {"_id": 1}):
            try:
                await self.db.verification_data.insert_one({**doc, "createdAt": created_at})
                return
            except DuplicateKeyError:
                if (await self.db.verification_data.update_one(newer_or_same, update)).matched_count:
                    return
        logger.info("Verification of %s dropped: a newer run already saved its result", candidate_id)


def _source_status(value) -> str:
    """ok / failed / rate_limited / unavailable / skipped for one cached source result."""
    if value is None:
        return "skipped"
    if hasattr(value, "to_mongo_dict"):  # GitHubVerificationResult (or a reused one)
        status = getattr(value, "sourceStatus", None)
        return status if isinstance(status, str) and status else "ok"
    if isinstance(value, dict) and (value.get("error") or value.get("success") is False):
        return value.get("source_status") or "failed"
    return "ok"


class _StoredGitHub:
    """A GitHub result from an earlier run, in the shape _build_and_persist reads."""

    sourceStatus = None

    def __init__(self, d: dict):
        self.success = bool(d.get("success"))
        self.username = d.get("username")
        self.score100 = d.get("score100") or d.get("score") or 0
        self.score40 = d.get("score40") or 0
        self.confidenceLevel = d.get("confidenceLevel") or "LOW"
        self.redFlags = d.get("redFlags") or []
        self.ownership = d.get("ownership")
        self._v2 = d.get("github_v2_data") or {}

    def to_mongo_dict(self) -> dict:
        return self._v2


def _reusable(previous: Optional[dict]) -> Dict[str, Any]:
    """Cache entries from a stored verification doc for the sources that were checked fine.

    Docs from before per-source statuses existed reuse nothing (everything re-runs).
    """
    if not previous:
        return {}
    sources = (previous.get("verificationStatus") or {}).get("sources") or {}
    out: Dict[str, Any] = {}
    if sources.get("github") == "ok" and previous.get("githubData"):
        out["github"] = _StoredGitHub(previous["githubData"])
    if sources.get("linkedin") == "ok" and previous.get("linkedinData"):
        out["linkedin"] = previous["linkedinData"]  # same field names as the scraped profile
    web_results = (previous.get("webSearchData") or {}).get("results") or []
    if sources.get("webCheck") == "ok" and web_results:
        out["webSearch"] = web_results[0]  # same shape verify_profile returns
    # One lookup per profile; a list with an "unavailable" entry (site down) is fetched again
    for key, field in (("codingProfiles", "codingProfilesData"), ("portfolios", "portfoliosData")):
        entries = previous.get(field)
        if sources and entries and not any(isinstance(e, dict) and e.get("status") == "unavailable" for e in entries):
            out[key] = entries
    return out


def _resume_companies(parsed: dict) -> List[str]:
    companies = [c for c in (parsed.get("company") or []) if isinstance(c, str) and c.strip()]
    if companies:
        return companies
    # Older parses have no "company" list — fall back to "<role> at <company>" lines
    found = []
    for exp in parsed.get("experience") or []:
        if isinstance(exp, str) and " at " in exp:
            found.append(exp.split(" at ", 1)[1].split("(")[0].split("|")[0].split(" - ")[0].strip())
    return [c for c in found if c]


def _best_ratio(value: str, candidates: List[str]) -> float:
    return max((fuzz.token_set_ratio(value.lower(), c.lower()) for c in candidates if c), default=0)


def _compare_linkedin_with_resume(
    linkedin: LinkedInDataModel, parsed: dict
) -> Tuple[Optional[float], List[Discrepancy]]:
    """
    Compare the scraped LinkedIn profile with the resume's claims.

    Returns (match 0-100, discrepancies). Match is the share of checks that
    agree: candidate name, each resume company and each resume university.
    None when there was nothing to compare.
    """
    checks: List[bool] = []
    discrepancies: List[Discrepancy] = []

    resume_name = ((parsed.get("personal_info") or {}).get("full_name") or "").strip()
    linkedin_name = " ".join(filter(None, [linkedin.firstName, linkedin.lastName])).strip()
    if resume_name and linkedin_name:
        ok = fuzz.token_set_ratio(resume_name.lower(), linkedin_name.lower()) >= LINKEDIN_MATCH_THRESHOLD
        checks.append(ok)
        if not ok:
            discrepancies.append(Discrepancy(
                field="name", resumeValue=resume_name, linkedinValue=linkedin_name,
                severity="critical", description="Name on resume differs from LinkedIn profile",
            ))

    linkedin_companies = [_clean_company_name(p.companyName) for p in linkedin.positions if p.companyName]
    for company in _resume_companies(parsed):
        ok = _best_ratio(_clean_company_name(company), linkedin_companies) >= LINKEDIN_MATCH_THRESHOLD
        checks.append(ok)
        if not ok:
            discrepancies.append(Discrepancy(
                field="experience", resumeValue=company, linkedinValue=None, severity="major",
                description="Company on resume not found in LinkedIn experience",
            ))

    linkedin_schools = [_clean_education_name(e.schoolName) for e in linkedin.educations if e.schoolName]
    for school in parsed.get("university") or []:
        if not isinstance(school, str) or not school.strip():
            continue
        ok = _best_ratio(_clean_education_name(school), linkedin_schools) >= LINKEDIN_MATCH_THRESHOLD
        checks.append(ok)
        if not ok:
            discrepancies.append(Discrepancy(
                field="education", resumeValue=school, linkedinValue=None, severity="major",
                description="University on resume not found in LinkedIn education",
            ))

    if not checks:
        return None, discrepancies
    return round(100 * sum(checks) / len(checks), 2), discrepancies


# Singleton instance
unified_verification_service = UnifiedVerificationService()
