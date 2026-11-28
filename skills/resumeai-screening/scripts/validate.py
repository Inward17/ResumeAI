#!/usr/bin/env python3
"""Check work/job.json and work/candidates/*.json against references/candidate-schema.md.

    python3 validate.py work/            # job.json + every candidate file
    python3 validate.py work/candidates/aisha-rahman-resume.json

Exit code 1 when any file has errors.
"""
import glob
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import ID_RE, STATUSES, load_json  # noqa: E402

DATE_RE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2]))?$")
STR, OPT, LIST = "str", "opt", "list"

CANDIDATE = {
    "id": STR, "source_file": STR, "name": OPT, "summary": OPT,
    # No location and no education dates: both are proxies for protected characteristics
    "contact": {"email": OPT, "phone": OPT},
    "links": {"github": OPT, "linkedin": OPT, "portfolio": LIST},
    "skills": LIST, "certifications": LIST, "red_flags": LIST,
    "experience": [{"title": OPT, "company": OPT, "description": OPT, "start": "date", "end": "end"}],
    "projects": [{"name": OPT, "description": OPT, "technologies": LIST, "url": OPT, "year": "date"}],
    "education": [{"degree": OPT, "institution": OPT}],
}
JOB = {"title": STR, "description": OPT, "seniority": OPT, "location": OPT,
       "required_skills": LIST, "preferred_skills": LIST}


def _check(value, spec, where: str, errors: list) -> None:
    if isinstance(spec, dict):
        if not isinstance(value, dict):
            errors.append(f"{where}: expected an object")
            return
        for key in value.keys() - spec.keys():
            errors.append(f"{where}.{key}: unknown field (not in the schema)")
        for key, sub in spec.items():
            if key not in value:
                errors.append(f"{where}.{key}: missing (use null or [] when the resume doesn't say)")
            else:
                _check(value[key], sub, f"{where}.{key}", errors)
    elif isinstance(spec, list):
        if not isinstance(value, list):
            errors.append(f"{where}: expected a list")
            return
        for i, item in enumerate(value):
            _check(item, spec[0], f"{where}[{i}]", errors)
    elif spec == STR:
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{where}: expected a non-empty string")
    elif spec == OPT:
        if value is not None and not isinstance(value, str):
            errors.append(f"{where}: expected a string or null")
    elif spec == LIST:
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            errors.append(f"{where}: expected a list of strings")
    elif spec in ("date", "end"):
        ok = value is None or (isinstance(value, str) and (
            DATE_RE.match(value) or (spec == "end" and value.lower() == "present")))
        if not ok:
            allowed = '"YYYY", "YYYY-MM", "present"' if spec == "end" else '"YYYY", "YYYY-MM"'
            errors.append(f"{where}: expected {allowed} or null")


def validate_candidate(data, filename: str = "") -> list[str]:
    errors: list[str] = []
    _check(data, CANDIDATE, "candidate", errors)
    if isinstance(data, dict) and isinstance(data.get("id"), str):
        if not ID_RE.match(data["id"]):
            errors.append("candidate.id: use lowercase letters, digits and hyphens only")
        stem = os.path.splitext(os.path.basename(filename))[0]
        if filename and stem != data["id"]:
            errors.append(f"candidate.id: '{data['id']}' does not match the file name '{stem}'")
    return errors


def validate_job(data) -> list[str]:
    errors: list[str] = []
    _check(data, JOB, "job", errors)
    if isinstance(data, dict):
        req, pref = data.get("required_skills"), data.get("preferred_skills")
        if isinstance(req, list) and not 1 <= len(req) <= 25:
            errors.append("job.required_skills: give 1-25 skills")
        if isinstance(pref, list) and len(pref) > 15:
            errors.append("job.preferred_skills: at most 15 skills")
        for skill in (req if isinstance(req, list) else []) + (pref if isinstance(pref, list) else []):
            if isinstance(skill, str) and (not skill.strip() or len(skill) > 60):
                errors.append(f"job skill '{skill[:70]}': must be 1-60 characters")
    return errors


def validate_statuses(data) -> list[str]:
    if not isinstance(data, dict):
        return ["statuses.json: expected an object of id -> status"]
    return [f"statuses.json[{k}]: '{v}' is not one of {', '.join(STATUSES)}"
            for k, v in data.items() if v not in STATUSES]


def _load(path: str, errors: list):
    try:
        return load_json(path)
    except (OSError, ValueError) as exc:
        errors.append(f"{os.path.basename(path)}: not valid JSON ({exc})")
        return None


def main(argv=None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        print(__doc__)
        return 2
    report: dict[str, list[str]] = {}
    for target in args:
        if os.path.isdir(target):
            job = os.path.join(target, "job.json")
            if os.path.exists(job):
                errs: list[str] = []
                data = _load(job, errs)
                report[job] = errs + (validate_job(data) if data is not None else [])
            statuses = os.path.join(target, "statuses.json")
            if os.path.exists(statuses):
                errs = []
                data = _load(statuses, errs)
                report[statuses] = errs + (validate_statuses(data) if data is not None else [])
            folder = os.path.join(target, "candidates") if os.path.isdir(os.path.join(target, "candidates")) else target
            files = sorted(glob.glob(os.path.join(folder, "*.json")))
            files = [f for f in files if os.path.basename(f) not in ("job.json", "statuses.json",
                                                                     "manual_checks.json", "manifest.json",
                                                                     "scores.json")]
        else:
            files = [target]
        for path in files:
            errs = []
            data = _load(path, errs)
            if data is not None:
                errs += validate_job(data) if os.path.basename(path) == "job.json" else validate_candidate(data, path)
            report[path] = errs
    bad = 0
    for path, errs in report.items():
        print(f"{'OK  ' if not errs else 'FAIL'} {path}")
        for e in errs:
            print(f"     - {e}")
        bad += bool(errs)
    print(f"\n{len(report) - bad}/{len(report)} files valid")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
