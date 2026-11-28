# resumeai-screening (Agent Skill)

A standalone Agent Skill that brings ResumeAI's screening workflow to Claude without the
ResumeAI backend, MongoDB, Firebase or any API key. Give Claude a job and a folder of
resumes; it extracts the text, parses each resume, scores every job skill by where the
resume shows it, optionally checks GitHub accounts, and writes a ranked shortlist
(HTML, CSV, Markdown), red flags, interview questions and claim checks.

See `SKILL.md` for the workflow Claude follows and `references/` for the details.

## Install

**Claude Code** (personal, all projects):

```
cp -r skills/resumeai-screening ~/.claude/skills/
```

or for one project: copy the folder to `<project>/.claude/skills/resumeai-screening`.
Then ask Claude something like "screen the resumes in ./applicants for a data analyst role".

**claude.ai** (Settings > Capabilities > Skills, code execution on): build the zip and upload it.

```
python3 skills/resumeai-screening/scripts/package.py
# -> skills/resumeai-screening/dist/resumeai-screening.zip (folder at the zip root; tests excluded)
```

**Claude API**: upload the same zip as a custom skill and use it with the code execution tool.

## What works offline vs online

| Step | Offline | Needs |
|---|---|---|
| Extract PDF / DOCX / TXT / MD | yes | PDFs need `pypdf` or `pdftotext` (poppler); DOCX works with the stdlib, python-docx is used if present |
| Parse resumes, score, report, interview kit, fact checker | yes | nothing |
| GitHub check | no | network access to api.github.com and the user's OK. No token needed; for a higher rate limit use a fine-grained token with no repository permissions (public read only) in `GITHUB_TOKEN` |
| LinkedIn and web checks | not automated | the user looks and reports back (the app's Firecrawl / Apify / DuckDuckGo checks need paid services) |

On claude.ai and the API, code execution usually has no internet, so the GitHub step is
skipped and credibility shows n/a.

## Privacy

- Resume text Claude reads is sent to the model provider (Anthropic, or whoever serves
  your Claude deployment) and stays in the chat and its transcript. Claude Code keeps
  transcripts under `~/.claude/projects/` (see the `cleanupPeriodDays` setting); delete the
  session's `.jsonl` to remove it. On claude.ai, delete the conversation.
- Files stay in the local `work/` and `out/` folders; the scripts upload nothing. The only
  outbound request is the optional GitHub lookup, which sends a username and nothing else.
- Delete `work/` and `out/` when you are done.
- Keep Claude Code's permission prompts on while screening: resumes can carry prompt-injection
  text, and the skill parses them in a tool-less step, but prompts are the backstop.
- Hiring rules differ by place (NYC AEDT bias audits and notices, the EU AI Act's high-risk
  rules, and others). Check yours and audit outcomes before relying on the ranking.

## Develop

Python 3.10+, stdlib only. Tests (no network, urllib mocked):

```
python -m pytest skills/resumeai-screening/tests -q
```

The worked example's `examples/data-analyst/summary.md` is checked by the tests; after a
scoring change, regenerate it with the commands in SKILL.md's "Worked example".
