# resumeai-screening (Agent Skill)

A standalone skill in the open [Agent Skills](https://agentskills.io) format that brings
ResumeAI's screening workflow to any agent that supports it, without the ResumeAI backend,
MongoDB, Firebase or any API key. Give the agent a job and a folder of resumes; it extracts
the text, parses each resume, scores every job skill by where the resume shows it,
optionally checks GitHub accounts, and writes a ranked shortlist (HTML, CSV, Markdown),
red flags, interview questions and claim checks.

See `SKILL.md` for the workflow the agent follows and `references/` for the details.

## Install

Copy the `resumeai-screening` folder (the one holding `SKILL.md`) into one of these
folders. `.agents/skills/` (project) or `~/.agents/skills/` (personal) is read by Codex,
Gemini CLI, Cursor and GitHub Copilot, so one copy covers most agents.

| Agent | Project folder | Personal folder | Notes |
|---|---|---|---|
| Claude Code | `.claude/skills/` | `~/.claude/skills/` | |
| OpenAI Codex | `.agents/skills/` | `~/.agents/skills/` | invoke with `$resumeai-screening` or just ask |
| Gemini CLI | `.gemini/skills/` or `.agents/skills/` | `~/.gemini/skills/` or `~/.agents/skills/` | or `gemini skills install <git-url-or-local-dir>` |
| Cursor | `.agents/skills/` or `.cursor/skills/` | `~/.agents/skills/` or `~/.cursor/skills/` | |
| GitHub Copilot (VS Code, CLI) | `.github/skills/` (also reads `.agents/skills/`, `.claude/skills/`) | `~/.copilot/skills/` or `~/.agents/skills/` | |
| Chat apps that accept an uploaded skill zip (with code execution on) | upload `dist/resumeai-screening.zip` | | build it with the command below |

```
cp -r skills/resumeai-screening ~/.agents/skills/        # personal, most agents
python3 skills/resumeai-screening/scripts/package.py      # -> dist/resumeai-screening.zip (folder at the zip root)
```

Then ask something like "screen the resumes in ./applicants for a data analyst role".

The scripts need Python 3.10+ and a shell. A chat-only web app without code execution can
load the instructions but can't run the scripts, so it can't extract or score.

## What works offline vs online

| Step | Offline | Needs |
|---|---|---|
| Extract PDF / DOCX / TXT / MD | yes | PDFs need `pypdf` or `pdftotext` (poppler); DOCX uses only the standard library |
| Parse resumes, score, report, interview kit, fact checker | yes | nothing |
| GitHub check | no | network access to api.github.com and the user's OK. No token needed; for a higher rate limit use a fine-grained token with no repository permissions (public read only) in `GITHUB_TOKEN` |
| LinkedIn and web checks | not automated | the user looks and reports back (the app's Firecrawl / Apify / DuckDuckGo checks need paid services) |

Hosted or sandboxed code execution usually has no internet, so the GitHub step is skipped
and credibility shows n/a.

## Privacy

- Resume text the agent reads is sent to that agent's model provider and may stay in the
  agent's chat or session history. Check your agent's retention settings and clear the
  session when you are done. Known local history locations:
  - Claude Code: `~/.claude/projects/` (one `.jsonl` per session; `cleanupPeriodDays` setting).
  - OpenAI Codex: `~/.codex/sessions/` (or `$CODEX_HOME/sessions/`), `rollout-*.jsonl` files.
  - Others (Gemini CLI, Cursor, Copilot, web apps): see your agent's docs; in a web app,
    delete the conversation.
- Files stay in the local `work/` and `out/` folders; the scripts upload nothing. The only
  outbound request is the optional GitHub lookup, which sends a username and nothing else.
- Delete `work/` and `out/` when you are done.
- Keep your agent's command and network approval prompts on while screening (for example
  Claude Code permission prompts, Codex's approval mode and sandbox, Gemini CLI's tool
  confirmations). Resumes can carry prompt-injection text; the skill parses them in a
  tool-less step, but approvals are the backstop.
- Hiring rules differ by place (NYC AEDT bias audits and notices, the EU AI Act's high-risk
  rules, and others). Check yours and audit outcomes before relying on the ranking.

## Develop

Python 3.10+, stdlib only. Tests (no network, urllib mocked):

```
python -m pytest skills/resumeai-screening/tests -q
```

The worked example's `examples/data-analyst/summary.md` is checked by the tests; after a
scoring change, regenerate it with the commands in SKILL.md's "Worked example".
