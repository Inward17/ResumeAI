import re
import random
import asyncio
import re
import langextract as lx
from app.utils.file_utils import UnreadableDocument
from app.utils.prompts import PARSER_PROMPT, EXAMPLES
from app import telemetry
from app.services.provider_keys import key_for
from app.services.llm import GEMINI_MODEL
import os

# Max resumes sent to Gemini at the same time (per backend process).
# Raise it if your Gemini quota allows; the free tier only allows a few requests/minute.
PARSE_CONCURRENCY = int(os.getenv("PARSE_CONCURRENCY", "4"))
PARSE_TIMEOUT_SECONDS = float(os.getenv("PARSE_TIMEOUT_SECONDS", "120"))
PARSE_MAX_RETRIES = int(os.getenv("PARSE_MAX_RETRIES", "4"))
# langextract splits text into chunks of this many characters and makes one
# Gemini call per chunk. Its default (1000) turned a typical resume into 4-6
# calls; one chunk per resume cuts quota usage several-fold.
PARSER_MAX_CHAR_BUFFER = int(os.getenv("PARSER_MAX_CHAR_BUFFER", "8000"))

_TRANSIENT_MARKERS = ("429", "resource_exhausted", "rate limit", "quota", "503", "unavailable",
                      "overloaded", "500", "internal", "deadline", "timed out", "timeout")

_parse_semaphore = None


def _get_parse_semaphore() -> asyncio.Semaphore:
    global _parse_semaphore
    if _parse_semaphore is None:
        _parse_semaphore = asyncio.Semaphore(PARSE_CONCURRENCY)
    return _parse_semaphore


def _is_transient(exc: Exception) -> bool:
    message = f"{type(exc).__name__} {exc}".lower()
    return any(marker in message for marker in _TRANSIENT_MARKERS)


def parse_projects(extractions):
    """Parse project extractions into structured format"""
    projects = []
    project_extractions = [ext for ext in extractions if ext.extraction_class == "projects"]
    
    for project_ext in project_extractions:
        text = project_ext.extraction_text.strip()
        if not text:
            continue
        
        project = {
            "name": "",
            "technologies": [],
            "description": "",
            "duration": "",
            "details": text
        }
        
        # A dash between spaces or at the start of a line separates; one inside a word ("E-commerce") or brackets ("(Jan - Mar)") doesn't
        lines = [part.strip() for part in re.split(r"\s+[-–—]\s+(?![^()]*\))|\n\s*[-–—•]\s*", text) if part.strip()]
        if lines:
            first_line = lines[0]
            duration_match = re.search(r'\((.*?)\)', first_line)
            
            if duration_match:
                project["duration"] = duration_match.group(1)
                project["name"] = first_line.split('(')[0].strip()
            else:
                project["name"] = first_line
            
            # Extract technologies
            tech_keywords = [
                "Python", "JavaScript", "React", "Node.js", "Java", "C++", "AWS", "Docker",
                "MongoDB", "PostgreSQL", "MySQL", "Flask", "Django", "FastAPI", "HTML", "CSS",
                "TypeScript", "Vue", "Angular", "Express", "Spring", "TensorFlow", "PyTorch"
            ]
            project["technologies"] = [tech for tech in tech_keywords
                                       if re.search(rf"(?<![\w+#.]){re.escape(tech)}(?![\w+#])", text, re.IGNORECASE)]
            
            if len(lines) > 1:
                project["description"] = " - ".join(lines[1:])
        
        projects.append(project)
    
    return projects


@telemetry.ai_call("gemini", GEMINI_MODEL)
async def _extract_with_retries(text: str):
    """Call langextract with bounded concurrency, retrying rate limits / transient errors."""
    GEMINI_API_KEY = key_for("gemini")
    timeouts = 0
    for attempt in range(PARSE_MAX_RETRIES + 1):
        try:
            async with _get_parse_semaphore():
                # langextract is blocking, so run it in a thread with a timeout
                return await asyncio.wait_for(
                    asyncio.to_thread(
                        lx.extract,
                        text_or_documents=text,
                        prompt_description=PARSER_PROMPT,
                        examples=EXAMPLES,
                        model_id=GEMINI_MODEL,
                        api_key=GEMINI_API_KEY,
                        max_char_buffer=PARSER_MAX_CHAR_BUFFER,
                    ),
                    timeout=PARSE_TIMEOUT_SECONDS,
                )
        except asyncio.TimeoutError:
            timeouts += 1
            print(f"Resume parsing timed out after {PARSE_TIMEOUT_SECONDS:.0f}s (attempt {attempt + 1})")
            if timeouts > 1 or attempt == PARSE_MAX_RETRIES:
                raise ValueError("Resume parsing timed out")
        except Exception as e:
            if attempt == PARSE_MAX_RETRIES or not _is_transient(e):
                raise
            print(f"Resume parsing transient error (attempt {attempt + 1}): {e}")
        # Exponential backoff with jitter so parallel workers don't retry in lockstep
        await asyncio.sleep(min(60, 2 ** (attempt + 1)) + random.uniform(0, 1))


def _require_one_person(text: str, extractions, data: dict) -> None:
    """UnreadableDocument when the file isn't one person's resume, instead of a nameless candidate
    or one where somebody else's details went missing."""
    if not data["full_name"] and not data["experience"] and not data["education"] and not data["projects"]:
        raise UnreadableDocument("This doesn't look like a resume: no name, work history, education or projects were found in it.")
    values = {c: {" ".join(e.extraction_text.lower().split()) for e in extractions if e.extraction_class == c and e.extraction_text.strip()}
              for c in ("full_name", "email")}
    if len(values["full_name"]) < 2 or len(values["email"]) < 2:
        return
    # Two names and two addresses can also be a referee; repeated sections mean a second resume.
    # A heading is matched within its line, so blank lines can't make the search slow
    sections = [len(re.findall(rf"(?im)^[^\w\n]*(?:{words})[^\w\n]*$", text)) for words in (
        r"(?:work |professional )?experience|employment(?: history)?|work history", r"education(?:al background)?", r"(?:technical |key )?skills")]
    if sum(n > 1 for n in sections) >= 2:
        raise UnreadableDocument("This file seems to hold more than one person's resume. Upload each one as its own file.")


async def parse_resume(text: str) -> dict:
    """Parse resume text and extract structured information"""
    
    result = await _extract_with_retries(text)

    # Group extractions
    data = {
        "full_name": "", "email": "", "phone_number": "", "github": "", "linkedin": "",
        "skills": [], "education": [], "experience": [], "projects": [],
        "certifications": [], "achievements": [],
        "university": [], "company": []  # NEW: For verification
    }
    
    for ext in result.extractions:
        cls = ext.extraction_class
        txt = ext.extraction_text.strip()
        if not txt:
            continue
        
        if cls in ["full_name", "email", "phone_number", "github", "linkedin"]:
            if not data[cls]:
                data[cls] = txt
        elif cls in data:  # Only append if key exists in data dict
            if txt not in data[cls]:
                data[cls].append(txt)
    
    _require_one_person(text, result.extractions, data)

    # Parse projects
    structured_projects = parse_projects(result.extractions)
    
    # Build output
    return {
        "personal_info": {
            "full_name": data["full_name"] or None,
            "email": data["email"] or None,
            "phone_number": data["phone_number"] or None,
            "github": data["github"] or None,
            "linkedin": data["linkedin"] or None
        },
        "skills": ", ".join(data["skills"]) if data["skills"] else None,
        "education": data["education"] if data["education"] else None,
        "experience": data["experience"] if data["experience"] else None,
        "projects": structured_projects if structured_projects else None,
        "certifications": data["certifications"] if data["certifications"] else None,
        "achievements": data["achievements"] if data["achievements"] else None,
        # NEW: Extracted entity names for verification
        "university": data["university"] if data["university"] else None,
        "company": data["company"] if data["company"] else None,
    }