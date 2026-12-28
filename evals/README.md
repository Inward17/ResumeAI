# AI evals

Checks what the app's AI features answer, with [promptfoo](https://github.com/promptfoo/promptfoo). `provider.py` calls the app's own functions, so the real prompts, models and validation are tested, on made-up people and companies. No database is used.

Covered: fact checker (routing and answers), job descriptions, interview questions, cover letters, scorecards, GitHub originality ruling, resume parsing and project reviews. Seven of the 32 cases put instructions to the AI inside a resume, letter, README or web page and check they are ignored.

## Run

Needs Node 22.22.2+ or 24.15+, the backend's Python packages, and `GROQ_API_KEY` and `GEMINI_API_KEY` in `backend/.env`. It makes real AI calls (about 40 for one run) that count against those keys, so it is not part of CI.

```bash
cd evals
export EVAL_PYTHON=../backend/venv/bin/python   # the Python with the backend's packages
export PROMPTFOO_DISABLE_TELEMETRY=1
npx promptfoo@0.128.0 eval --no-cache -j 1 --delay 3000
npx promptfoo@0.128.0 view                      # results in the browser
```

`--filter-pattern "cover letter"` runs one feature, `--repeat 3` shows answers that vary. Groq's free tier has a per-minute token limit; keep `-j 1` and the delay.

Run it after changing a prompt, `GROQ_MODEL` or `GEMINI_MODEL`. Most checks are plain code; `llm-rubric` ones are graded by Gemini, so read a surprising failure before trusting it.
