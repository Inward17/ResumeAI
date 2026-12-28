"""
promptfoo provider: runs one of the app's own AI features on a made-up input and returns what the
app would use, so an eval covers the real prompt, model, untrusted-data wrapping and validation.

``task`` in the test's vars picks the feature. With ``config: {judge: true}`` it is instead the
grader for llm-rubric assertions (Gemini, so Groq's answers aren't marked by the same model).
"""
import asyncio
import os
import sys
from pathlib import Path

# Never the real database: nothing here needs one, and this address can't connect
os.environ["MONGO_URL"] = "mongodb://127.0.0.1:1"
os.environ["PYTHONIOENCODING"] = "utf-8"
BACKEND = Path(__file__).resolve().parents[1] / "backend"
sys.path.insert(0, str(BACKEND))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BACKEND / ".env")  # API keys; doesn't replace what is already set

from app.routes import jd_routes  # noqa: E402
from app.services import cover_letter_service, fact_checker_service, interview_questions_service, parser, scorecards  # noqa: E402
from app.services.github_services_v2.llm.llm_provider import escalate_to_llm  # noqa: E402
from app.services.llm import gemini_generate, groq_chat  # noqa: E402
from app.services.project_reviews import review  # noqa: E402

# One loop for every call: the parser keeps a semaphore that belongs to the loop it was made in
_loop = asyncio.new_event_loop()


async def job_description(v):
    body = jd_routes.GenerateDescriptionRequest(**v["input"])
    raw = await groq_chat(jd_routes.SYSTEM, jd_routes._build_prompt(body), temperature=0.5)
    return jd_routes.validate_result(raw, body.must_have_skills)


async def scorecard_template(v):
    raw = await groq_chat(scorecards.SUGGEST_SYSTEM, scorecards.suggest_prompt(v["job"]), temperature=0.3)
    try:
        draft = scorecards.TemplateIn.model_validate(cover_letter_service._parse_json(raw))
    except ValueError:  # the app shows "unusable draft" here, for example when the model refuses
        return {"competencies": [], "answer": raw[:300]}
    return {"competencies": [c.model_dump() for c in draft.competencies]}


async def scorecard_brief(v):
    prompt, labels = scorecards.brief_prompt(v["template"], v["cards"])
    raw = await groq_chat(scorecards.BRIEF_SYSTEM, prompt, temperature=0.2)
    return scorecards.check_brief(cover_letter_service._parse_json(raw), labels)


async def cover_letter(v):
    analysis, error = await cover_letter_service.analyze_letter(v["letter"], v["job"], v["resume"])
    return analysis or {"error": error}


TASKS = {
    "router": lambda v: fact_checker_service._classify_intent(v["message"], v.get("name", "Asha Patil")),
    "candidate_qa": lambda v: fact_checker_service._handle_general_qa(
        v["message"], {"parsed": v["resume"]}, v.get("verification") or {}, "Asha Patil"),
    "job_description": job_description,
    "interview_questions": lambda v: interview_questions_service.generate_interview_questions(
        v["job"], {"parsed": v["resume"]}, v.get("verification")),
    "cover_letter": cover_letter,
    "document_type": lambda v: cover_letter_service.classify_with_ai(v["text"]),
    "scorecard_template": scorecard_template,
    "scorecard_brief": scorecard_brief,
    "code_originality": lambda v: escalate_to_llm(similarity=0.82, **v["repos"]),
    "resume_parsing": lambda v: parser.parse_resume(v["text"]),
    "project_review": lambda v: review.review_project(v["project"], v["pages"], None, {"parsed": v["resume"]}, v["job"]),
}


def call_api(prompt, options, context):
    try:
        if (options.get("config") or {}).get("judge"):
            return {"output": _loop.run_until_complete(gemini_generate([{"text": prompt}], 0))}
        v = context["vars"]
        output = _loop.run_until_complete(TASKS[v["task"]](v))
        return {"output": output} if output is not None else {"error": "the app got no usable answer"}
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
