"""
Fictional candidates, precomputed: scripts/seed_demo.py fills a demo workspace with
them, and the "Try a sample pipeline" button (app/routes/onboarding_routes.py) adds
one sample job. No AI calls, no external requests, every address is @example.com.
"""
import uuid
from datetime import timedelta

FIRST = ["Aarav", "Priya", "Rohan", "Sneha", "Vikram", "Ananya", "Karan", "Isha", "Arjun", "Meera", "Kabir", "Diya", "Nikhil",
         "Tanvi", "Siddharth", "Aditi", "Varun", "Neha", "Rahul", "Pooja", "Aman", "Riya", "Harsh", "Kavya", "Yash", "Sanya",
         "Dev", "Ira"]
LAST = ["Mehta", "Sharma", "Kulkarni", "Patil", "Desai", "Iyer", "Joshi", "Nair", "Rao", "Kapoor", "Gupta", "Bose",
        "Menon", "Reddy", "Chopra", "Shah", "Pillai", "Verma"]
COMPANIES = ["Acme Corp", "Northwind Labs", "Bluefin Systems", "Kite Analytics", "Orbit Health", "Lumen Retail", "Quill Fintech"]
SCHOOLS = ["B.E. Computer Engineering, Pune University", "B.Tech Information Technology, VIT Vellore",
           "B.Des Interaction Design, NID Ahmedabad", "B.Sc Statistics, St. Xavier's College Mumbai",
           "M.Tech Computer Science, IIIT Hyderabad"]
STATUS_POOL = ["Under Review"] * 5 + ["Shortlisted"] * 3 + ["Interview"] * 2 + ["Offer", "Rejected", "Rejected"]
EXTRA_SKILLS = ["Git", "REST APIs", "Agile", "Jira", "Communication", "Node.js", "GraphQL", "Linux"]

# The one job "Try a sample pipeline" creates
SAMPLE_JOB = dict(
    job_title="Backend Engineer (Python) · Sample", department="Engineering", location="Bengaluru", status="Active",
    days=6, n=8, experience_level="Mid Level", salary=(1800000, 2800000),
    required_skills=["Python", "FastAPI", "MongoDB", "AWS", "Docker"], preferred_skills=["Kafka"],
    job_description="Sample job with fictional candidates, so you can see a screened pipeline before uploading real "
                    "resumes. Remove it any time from the dashboard.\n\nDesign and run the APIs behind resume parsing "
                    "and verification. You'll own async job processing, data modelling in MongoDB and the services' "
                    "reliability on AWS.",
)
SAMPLE_SCORECARD = {"competencies": [
    {"id": "backend", "name": "Backend design", "description": "Designs APIs and data models that hold up in production.",
     "anchors": ["Can't explain their own design", "Works with guidance", "Designs sound services alone", "Raises the bar for the team"],
     "weight": 2},
    {"id": "debugging", "name": "Debugging", "description": "Finds root causes, not symptoms.",
     "anchors": ["Guesses", "Finds the cause with hints", "Methodical, finds the cause", "Prevents the class of bug"], "weight": 1},
    {"id": "ownership", "name": "Ownership", "description": "Follows work through to the outcome.",
     "anchors": ["Hands off problems", "Owns assigned tasks", "Owns outcomes", "Owns outcomes across teams"], "weight": 1},
]}


def person(rng, used: set) -> str:
    while True:
        name = f"{rng.choice(FIRST)} {rng.choice(LAST)}"
        if name not in used:
            used.add(name)
            return name


def questions(job: dict) -> list:
    s = job["required_skills"]
    return [
        {"id": 1, "question": f"Walk me through the most complex project where you used {s[0]}. What would you do differently now?",
         "tags": ["Problem framing", "Trade-offs", "Measurable outcome", s[0]]},
        {"id": 2, "question": f"How do you decide when {s[1]} is the wrong tool for a problem?",
         "tags": ["Alternatives considered", "Team constraints", "Concrete example"]},
        {"id": 3, "question": "Tell me about a time a launch went wrong. How did you find out and what changed afterwards?",
         "tags": ["Detection", "Ownership", "Root cause", "Follow-up action"]},
        {"id": 4, "question": f"Your resume mentions {s[-1]}. How would you teach it to a new teammate in their first week?",
         "tags": ["Fundamentals", "Hands-on exercise", "Common pitfalls"]},
    ]


def candidate_docs(spec: dict, job_id: str, posted_at, owner_uid: str, rng, used: set, tag: dict, now,
                   id_prefix: str, status: str | None = None) -> tuple[dict, dict, dict]:
    """(candidate, application, verification_data) for one fictional, already scored and verified candidate."""
    name = person(rng, used)
    cid = f"{id_prefix}-{uuid.uuid4().hex[:12]}"
    # "_" is not allowed in GitHub usernames, so a sample handle can never point at a real account
    handle = "sample_" + name.lower().replace(" ", "_")
    strength = rng.betavariate(2.2, 1.6)  # most candidates decent, a few weak
    skill_scores = [{"skill": s, "score": round(max(0, min(10, strength * 10 + rng.uniform(-2.5, 2))), 1)}
                    for s in spec["required_skills"]]
    jd_match = round(sum(x["score"] for x in skill_scores) / len(skill_scores), 2)
    has_github = rng.random() < 0.75
    gh_state = ("verified" if rng.random() < 0.8 else "unverified") if has_github else None
    li_state = "verified" if rng.random() < 0.7 else ("unverified" if rng.random() < 0.6 else None)
    web_state = "verified" if rng.random() < 0.6 else None
    credibility = int(min(98, max(25, 35 + strength * 45 + 10 * (gh_state == "verified") + 8 * (li_state == "verified") + rng.uniform(-8, 8))))
    status = status or rng.choice(STATUS_POOL)
    years = rng.randint(1, 9)
    companies = rng.sample(COMPANIES, 2)

    candidate = {
        **tag, "candidate_id": cid, "owner_uid": owner_uid, "filename": f"{name.replace(' ', '_')}_Resume.pdf",
        "github_username": handle if has_github else None,
        "linkedin_url": f"https://www.linkedin.com/in/{handle}" if li_state else None,
        "parsed": {
            # No phone number: a made-up one could belong to someone
            "personal_info": {"full_name": name, "email": f"{name.lower().replace(' ', '.')}@example.com"},
            "skills": rng.sample(spec["required_skills"], k=max(2, len(spec["required_skills"]) - rng.randint(0, 2)))
                      + rng.sample(EXTRA_SKILLS, 3),
            "education": [f"{rng.choice(SCHOOLS)} ({now.year - years - 4})"],
            "experience": [
                f"{spec['job_title'].split('(')[0].strip()} at {companies[0]} ({now.year - min(years, 3)}–present) — "
                f"led {rng.choice(['a platform rewrite', 'the onboarding redesign', 'a migration to AWS', 'search and filtering'])}",
                f"{rng.choice(['Engineer', 'Associate', 'Intern'])} at {companies[1]} ({now.year - years}–{now.year - min(years, 3)})",
            ],
        },
    }
    application = {
        **tag, "candidate_id": cid, "job_id": job_id, "status": status,
        "application_date": posted_at + timedelta(hours=rng.randint(2, 24 * max(1, spec["days"]))),
        "score_details": {"overall_score": credibility, "skills_match_score": rng.randint(45, 95) if gh_state == "verified" else 0,
                          "jd_match_score": jd_match, "skill_matches": skill_scores, "score_source": id_prefix},
        "recruiter_notes": "",
    }
    if application["application_date"] > now:
        application["application_date"] = now - timedelta(hours=rng.randint(1, 12))
    if status in ("Shortlisted", "Interview", "Offer"):
        application["interview_questions"] = questions(spec)
    verification = {**tag, "candidateId": cid, "candidate_id": cid,
                    "verificationStatus": {"github": gh_state, "linkedin": li_state, "webCheck": web_state}}
    return candidate, application, verification


if __name__ == "__main__":
    import random
    from datetime import datetime
    now = datetime.utcnow()
    c, a, v = candidate_docs(SAMPLE_JOB, "j", now - timedelta(days=6), "u", random.Random(1), set(), {"is_sample": True}, now, "sample")
    assert c["is_sample"] and a["is_sample"] and v["is_sample"] and c["candidate_id"].startswith("sample-")
    assert c["parsed"]["personal_info"]["email"].endswith("@example.com") and a["application_date"] <= now
    assert c["github_username"] is None or "_" in c["github_username"]
    print("sample_data self-check OK")
