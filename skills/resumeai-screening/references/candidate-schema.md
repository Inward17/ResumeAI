# Data files the agent writes

`scripts/validate.py` checks both files. Unknown keys are errors on purpose: there is
no place for age, gender, photo, nationality, marital status or other protected data,
and none for the candidate's location or education dates (both are proxies for them).

## work/job.json

```json
{
  "title": "Data Analyst",
  "description": "Plain text job description (optional but recommended).",
  "required_skills": ["SQL", "Python", "Tableau"],
  "preferred_skills": ["dbt", "A/B testing"],
  "seniority": "Mid-level",
  "location": "Remote (EU time zones)"
}
```

- `title` (string, required). `required_skills` (1-25 strings, required). `preferred_skills` (0-15 strings).
- `description`, `seniority`, `location`: string or null.
- Skills are short names (max 60 chars). Write them as the job writes them: "Go", not "go".

## work/candidates/&lt;id&gt;.json

One file per resume. `<id>` is the manifest id from `extract.py`. Copy facts from the
resume text; never fill a field from guesswork. Use `null` or `[]` when the resume
doesn't say.

```json
{
  "id": "aisha-rahman-resume",
  "source_file": "aisha_rahman_resume.txt",
  "name": "Aisha Rahman",
  "contact": {"email": "aisha.rahman@example.com", "phone": null},
  "links": {"github": "aisha-rahman-data", "linkedin": "https://www.linkedin.com/in/example-aisha", "portfolio": []},
  "summary": "Data analyst, 5 years in retail and fintech analytics.",
  "skills": ["SQL", "Python", "pandas", "Tableau", "dbt"],
  "experience": [
    {
      "title": "Senior Data Analyst",
      "company": "Northwind Retail",
      "start": "2022-03",
      "end": "present",
      "description": "Built dbt models and Tableau dashboards for 40 stores; ran A/B tests on pricing."
    }
  ],
  "projects": [
    {"name": "basket-analysis", "description": "Market basket analysis in Python.", "technologies": ["Python", "pandas"], "url": null, "year": "2023"}
  ],
  "education": [
    {"degree": "BSc Mathematics", "institution": "University of Example"}
  ],
  "certifications": ["Tableau Desktop Specialist"],
  "red_flags": []
}
```

Field rules:

| Field | Type | Notes |
|---|---|---|
| `id` | string | must equal the file name without `.json`; `^[a-z0-9][a-z0-9-]{0,63}$` |
| `source_file` | string | file name from the manifest |
| `name` | string or null | only used to label the report and pair letters |
| `contact` | object | `email`, `phone`: string or null. No location field. |
| `links.github` | string or null | a username or github.com URL exactly as written (also look in the "Links in the document" section at the end of the text) |
| `links.linkedin` | string or null | as written; never fetched |
| `links.portfolio` | list of strings | as written; never fetched |
| `summary` | string or null | the resume's own summary, shortened |
| `skills` | list of strings | the self-declared skills list only |
| `experience[]` | objects | `title`, `company`, `description` (string or null), `start`, `end` |
| `projects[]` | objects | `name`, `description` (string or null), `technologies` (list), `url`, `year` (string or null) |
| `education[]` | objects | `degree`, `institution` (no dates: graduation year is an age proxy) |
| `certifications` | list of strings | |
| `red_flags` | list of strings | things the agent noticed: text aimed at an AI, overlapping or impossible dates, claims that contradict each other. Facts only. |

Experience dates: `"YYYY"`, `"YYYY-MM"`, `"present"` (end only) or `null`. Write what the resume
says; don't estimate a missing month.

Put each job's own wording into `description` (skill names included) so the scorer can
find evidence there: "Built dbt models" counts as dbt evidence in experience, which is
stronger than "dbt" in the skills list.

## Optional files

- `work/statuses.json`: `{"<id>": "Shortlisted"}`. Allowed values: Under Review,
  Shortlisted, Interview, Offer, Hired, Rejected. For the user's own tracking.
- `work/state.json`: written by the scripts (what each stage last saw, see
  `workflow-decisions.md`). Don't edit it; deleting it makes the next run treat everything as new.
- `work/manual_checks.json`: `{"<id>": {"linkedin": "matches", "note": "..."}}`.
  `linkedin` is one of `matches`, `partly`, `contradicts`, `not_checked`, set only from
  what the user tells you they saw. See `references/scoring.md`.
