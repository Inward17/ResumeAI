"""PR #103 review fixes (Codex) and the re-run decisions of references/workflow-decisions.md.
No network. Run: python -m pytest skills/resumeai-screening/tests -q
"""
import datetime
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest import mock

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SKILL, "scripts"))

import extract  # noqa: E402
import report  # noqa: E402
import score  # noqa: E402
import verify_github  # noqa: E402

NOW = datetime.datetime(2026, 11, 29, tzinfo=datetime.timezone.utc)
RESUME = ("Alex Example\nEXPERIENCE\nAnalyst at Example Co, 2020 to present, SQL and Python reporting\n"
          "SKILLS\nSQL, Python, Tableau\n")


def run(fn, *args):
    out = io.StringIO()
    with redirect_stdout(out):
        code = fn(*args)
    return code, out.getvalue()


def load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def cand(**kw):
    base = {"id": "x", "source_file": "x.txt", "name": "X", "summary": None,
            "contact": {"email": None, "phone": None},
            "links": {"github": None, "linkedin": None, "portfolio": []},
            "skills": [], "experience": [], "projects": [], "education": [], "certifications": [],
            "red_flags": []}
    base.update(kw)
    return base


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def path(self, *parts):
        return os.path.join(self.tmp, *parts)

    def write(self, rel, text):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as fh:
            fh.write(text if isinstance(text, str) else json.dumps(text))
        return p


# ── Codex findings on PR #103 ────────────────────────────────────────────────

class CodexFindings(Tmp):
    def test_pdftotext_gets_absolute_input(self):  # 4730956530
        self.write("in/r.pdf", "%PDF-1.4 fake")
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"], seen["cwd"] = cmd, kw.get("cwd")
            return mock.Mock(returncode=0, stdout=RESUME.encode())

        old = os.getcwd()
        os.chdir(self.tmp)
        try:
            with mock.patch.dict(sys.modules, {"pypdf": None}), \
                    mock.patch.object(extract, "find_pdftotext", return_value=self.path("bin", "pdftotext")), \
                    mock.patch.object(extract.subprocess, "run", side_effect=fake_run):
                extract.read_pdf(os.path.join("in", "r.pdf"))
        finally:
            os.chdir(old)
        self.assertEqual(seen["cwd"], self.path("bin"))
        self.assertTrue(os.path.isabs(seen["cmd"][-2]))
        self.assertEqual(os.path.realpath(seen["cmd"][-2]), os.path.realpath(self.path("in", "r.pdf")))

    def test_zero_public_repos_is_unavailable_not_zero(self):  # 4730956535
        user = {"login": "octo", "created_at": "2020-01-01T00:00:00Z", "public_repos": 0}
        with mock.patch.object(verify_github, "get", side_effect=lambda p: [] if "/repos" in p else user):
            out = verify_github.check(cand(projects=[{"name": "churn-model"}]), "octo", NOW)
        self.assertEqual(out["status"], "checked")
        self.assertIsNone(out["signals"]["ResumeConsistency"])
        self.assertIsNone(out["score"])
        self.assertEqual(out["red_flags"], [])

    def test_damaged_docx_stream_is_unreadable_and_batch_continues(self):  # 4730956537
        bad = self.path("in", "bad.docx")
        os.makedirs(os.path.dirname(bad))
        body = "<w:p><w:r><w:t>" + "Analyst at Example Co, SQL and Python reporting. " * 20 + "</w:t></w:r></w:p>"
        with zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/'
                        f'wordprocessingml/2006/main"><w:body>{body}</w:body></w:document>')
        with zipfile.ZipFile(bad) as zf:
            info = zf.getinfo("word/document.xml")
        with open(bad, "r+b") as fh:  # corrupt the first compressed byte
            start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
            fh.seek(start)
            fh.write(b"\xff")
        self.write("in/good_resume.txt", RESUME)
        self.assertEqual(extract.extract_one(bad)["status"], "unreadable")
        code, _ = run(extract.main, [self.path("in"), "--out", self.path("work")])
        self.assertEqual(code, 0)
        files = {f["id"]: f["status"] for f in load(self.path("work", "manifest.json"))["files"]}
        self.assertEqual(files, {"bad": "unreadable", "good-resume": "ok"})

    def test_specific_database_is_not_generic_sql(self):  # 4730956541
        aliases = score.load_aliases()
        pg = cand(skills=["PostgreSQL"], experience=[{"title": "Analyst", "company": "Co", "start": "2020",
                                                      "end": "present", "description": "Built PostgreSQL reports"}])
        job = {"title": "T", "description": None, "seniority": None, "location": None,
               "required_skills": ["MySQL", "SQLite", "PL/SQL", "SQL"], "preferred_skills": []}
        row = {s["skill"]: s for s in score.score_candidate(pg, job, aliases)["skills"]}
        for specific in ("MySQL", "SQLite", "PL/SQL"):
            self.assertFalse(row[specific]["found"], specific)
            self.assertEqual(row[specific]["score"], 0, specific)
        self.assertTrue(row["SQL"]["found"])  # PostgreSQL still evidences generic SQL
        _, mysql = score.skill_terms("MySQL", aliases)
        self.assertNotIn("postgresql", [t.lower() for t in mysql])


# ── Re-run decisions ─────────────────────────────────────────────────────────

class ExtractChanges(Tmp):
    def changes(self):
        run(extract.main, [self.path("in"), "--out", self.path("work")])
        m = load(self.path("work", "manifest.json"))
        return {f["id"]: f.get("change") for f in m["files"]}, m["removed"]

    def test_new_unchanged_changed_removed(self):
        self.write("in/a_resume.txt", RESUME)
        self.write("in/b_resume.txt", RESUME.replace("Alex", "Sam"))
        self.assertEqual(self.changes(), ({"a-resume": "new", "b-resume": "new"}, []))
        self.assertEqual(self.changes(), ({"a-resume": "unchanged", "b-resume": "unchanged"}, []))
        self.write("in/a_resume.txt", RESUME + "Projects: churn model\n")
        os.remove(self.path("in", "b_resume.txt"))
        self.assertEqual(self.changes(), ({"a-resume": "changed"}, ["b-resume"]))


class ScoreSkip(Tmp):
    def setUp(self):
        super().setUp()
        self.job = self.write("work/job.json", {"title": "T", "description": None, "seniority": None,
                                                "location": None, "required_skills": ["SQL"],
                                                "preferred_skills": []})
        self.write("work/candidates/x.json", cand(skills=["SQL"]))

    def score(self, *extra):
        return run(score.main, [self.job, self.path("work", "candidates"), *extra])[1]

    def test_skips_unchanged_and_rescores_on_change(self):
        self.assertIn("wrote", self.score())
        self.assertIn("nothing changed", self.score())
        self.assertIn("wrote", self.score("--force"))
        self.write("work/candidates/x.json", cand(skills=["SQL", "Python"]))
        out = self.score()
        self.assertIn("changed: x.json", out)
        self.assertIn("wrote", out)
        self.write("work/candidates/y.json", cand(id="y", source_file="y.txt"))
        self.assertIn("new: y.json", self.score())
        job = load(self.job)
        job["required_skills"].append("Python")
        self.write("work/job.json", job)
        self.assertIn("job.json changed", self.score())
        self.assertIn("nothing changed", self.score())
        self.assertIn("wrote", self.score("--recency"))  # options are inputs too


class GitHubDue(unittest.TestCase):
    last = {"username": "octo", "status": "checked", "checked_at": "2026-11-20", "repos": {"partial": False}}
    seen = {"candidate_sha": "abc"}

    def due(self, last=None, username="octo", cand_sha="abc", seen=None, **kw):
        return verify_github.due(username, cand_sha, self.last if last is None else last,
                                 self.seen if seen is None else seen, NOW, 30, **kw)

    def test_reasons(self):
        self.assertEqual(self.due(), (False, "checked 2026-11-20, nothing changed"))
        self.assertEqual(self.due(force=True), (True, "forced"))
        self.assertEqual(self.due(last={}), (True, "never checked"))
        self.assertEqual(self.due(username="other"), (True, "GitHub link changed"))
        limited = {**self.last, "status": "not_checked", "reason": "GitHub rate limit reached"}
        self.assertEqual(self.due(last=limited), (True, "last check not_checked (GitHub rate limit reached)"))
        self.assertTrue(self.due(last={**self.last, "repos": {"partial": True}})[0])
        self.assertTrue(self.due(cand_sha="new")[0])
        self.assertEqual(self.due(last={**self.last, "checked_at": "2026-10-01"}),
                         (True, "last checked 2026-10-01, older than 30 days"))
        self.assertFalse(self.due(last={**self.last, "status": "not_found"})[0])  # a typo stays until the link changes


class GitHubRerun(Tmp):
    def lookups(self, *extra):
        calls = []
        user = {"login": "octo", "created_at": "2020-01-01T00:00:00Z", "public_repos": 1}

        def fake_get(path):
            calls.append(path)
            return [{"name": "churn-model", "fork": False, "language": "Python", "size": 500,
                     "pushed_at": "2026-10-01T00:00:00Z"}] if "/repos" in path else user

        with mock.patch.object(verify_github, "get", side_effect=fake_get):
            run(verify_github.main, [self.tmp, "--yes-network", *extra])
        return len(calls)

    def test_only_changed_links_are_looked_up_again(self):
        c = cand(links={"github": "octo", "linkedin": None, "portfolio": []},
                 projects=[{"name": "churn-model", "description": None, "technologies": [], "url": None,
                            "year": None}])
        self.write("candidates/x.json", c)
        self.assertEqual(self.lookups(), 2)
        self.assertEqual(self.lookups(), 0)
        self.assertEqual(self.lookups("--force"), 2)
        c["links"]["github"] = "octo2"
        self.write("candidates/x.json", c)
        self.assertEqual(self.lookups(), 2)
        c["links"]["github"] = None
        self.write("candidates/x.json", c)
        self.assertEqual(self.lookups(), 0)
        self.assertEqual(load(self.path("github", "x.json"))["status"], "not_checked")  # old result replaced


class KitStaleness(Tmp):
    def test_kit_out_of_date_after_score_change(self):
        work = self.path("work")
        job = self.write("work/job.json", {"title": "T", "description": None, "seniority": None, "location": None,
                                           "required_skills": ["SQL"], "preferred_skills": []})
        self.write("work/candidates/x.json", cand(skills=["SQL"]))
        run(score.main, [job, self.path("work", "candidates")])
        out = run(report.main, [work, "--out", self.path("out"), "--kit-written", "x"])[1]
        self.assertNotIn("out of date", out)
        self.assertNotIn("out of date", run(report.main, [work, "--out", self.path("out")])[1])
        self.write("work/candidates/x.json", cand(skills=["SQL"], red_flags=["Overlapping dates at two jobs"]))
        run(score.main, [job, self.path("work", "candidates")])
        self.assertIn("regenerate for: X", run(report.main, [work, "--out", self.path("out")])[1])


if __name__ == "__main__":
    unittest.main()
