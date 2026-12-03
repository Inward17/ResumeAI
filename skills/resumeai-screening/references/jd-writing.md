# Drafting a job description

Adapted from `backend/app/routes/jd_routes.py` (AI JD creation). The agent writes the draft;
the user edits and approves it before it becomes `work/job.json`.

## Ask for

Job title (required), seniority, location / work mode, employment type, must-have skills,
notes on responsibilities, a company blurb, tone (neutral, friendly or formal).

## Write

- Plain text, 200-450 words. Short section titles on their own line: About the role,
  What you'll do, What you'll need, Nice to have, About us (only if a blurb is given).
  "- " bullets, a blank line between sections.
- Don't invent salary, benefits, company facts or a company name that weren't given.
- Inclusive, gender-neutral wording. Don't ask for more years of experience than the
  seniority implies.
- Required skills: up to 12 concrete skills, including every must-have given.
  Nice-to-have: up to 8, none repeated from required.

## Inclusive-language notes

List biased or exclusionary phrases found in the user's notes or blurb, each with a
neutral replacement. Use none when there are none. Common ones:

| Phrase | Suggest |
|---|---|
| rockstar, ninja, guru, wizard | skilled, experienced |
| he / his (for the hire) | they / their, you |
| young, energetic, digital native, recent graduate (as a requirement) | motivated; describe the actual skills |
| native English speaker | fluent / professional English |
| must lift 50 lb (desk job) | drop it, or keep only if the job really needs it |
| culture fit | values / ways of working, spelled out |
| aggressive, dominant | ambitious, proactive |

Show the user the draft, the skill lists and the notes, then write `work/job.json`
(schema in `candidate-schema.md`) only from the version they accept.
