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


def slug(cid):
    """Candidate id without its path hash."""
    return cid.rsplit("-", 1)[0]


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
        files = {slug(f["id"]): f["status"] for f in load(self.path("work", "manifest.json"))["files"]}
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
        return {slug(f["id"]): f.get("change") for f in m["files"]}, [slug(r) for r in m["removed"]]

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


# ── sohamminiyar's review on PR #103 ─────────────────────────────────────────

JOB = {"title": "T", "description": None, "seniority": None, "location": None,
       "required_skills": ["SQL"], "preferred_skills": []}
NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


class StableIdsAndRemovals(Tmp):
    def extract(self):
        run(extract.main, [self.path("in"), "--out", self.path("work")])
        return load(self.path("work", "manifest.json"))

    def ids(self, manifest):
        """source text first line -> id"""
        out = {}
        for f in manifest["files"]:
            with open(self.path("work", f["text_file"]), encoding="utf-8") as fh:
                out[fh.readline().strip()] = f["id"]
        return out

    def parse(self, cid, name):  # what Stage 3 would write
        self.write(f"work/candidates/{cid}.json", cand(id=cid, name=name, skills=["SQL"]))

    def scored(self):
        self.write("work/job.json", JOB)
        run(score.main, [self.path("work", "job.json"), self.path("work", "candidates")])
        return [r["name"] for r in load(self.path("work", "scores.json"))["candidates"]]

    def test_removed_resume_leaves_the_shortlist(self):
        self.write("in/a_resume.txt", RESUME)
        self.write("in/b_resume.txt", RESUME.replace("Alex", "Sam"))
        ids = self.ids(self.extract())
        self.parse(ids["Alex Example"], "Alex")
        self.parse(ids["Sam Example"], "Sam")
        self.write(f"work/github/{ids['Sam Example']}.json", {"id": ids["Sam Example"], "status": "checked"})
        self.assertEqual(sorted(self.scored()), ["Alex", "Sam"])
        os.remove(self.path("in", "b_resume.txt"))
        self.assertEqual(self.extract()["removed"], [ids["Sam Example"]])
        self.assertFalse(os.path.exists(self.path("work", "candidates", ids["Sam Example"] + ".json")))
        self.assertFalse(os.path.exists(self.path("work", "github", ids["Sam Example"] + ".json")))
        self.assertEqual(self.scored(), ["Alex"])

    def test_score_ignores_json_not_in_the_manifest(self):
        self.write("in/a_resume.txt", RESUME)
        ids = self.ids(self.extract())
        self.parse(ids["Alex Example"], "Alex")
        self.parse("left-over", "Ghost")
        self.assertEqual(self.scored(), ["Alex"])
        self.assertEqual(load(self.path("work", "scores.json"))["excluded_not_in_input"], ["left-over"])

    def test_same_file_name_in_two_folders_keeps_its_own_id(self):
        self.write("in/one/resume.txt", RESUME)
        self.write("in/two/resume.txt", RESUME.replace("Alex", "Sam"))
        first = self.ids(self.extract())
        self.assertNotEqual(first["Alex Example"], first["Sam Example"])
        self.parse(first["Sam Example"], "Sam")
        shutil.rmtree(self.path("in", "one"))
        second = self.ids(self.extract())
        self.assertEqual(second, {"Sam Example": first["Sam Example"]})
        self.assertEqual(load(self.path("work", "candidates", first["Sam Example"] + ".json"))["name"], "Sam")
        self.assertEqual(self.scored(), ["Sam"])

    def test_adding_files_never_changes_an_id(self):
        self.write("in/resume.txt", RESUME)
        before = self.ids(self.extract())["Alex Example"]
        self.write("in/z/resume.txt", RESUME.replace("Alex", "Sam"))
        self.write("in/a/resume.txt", RESUME.replace("Alex", "Kim"))
        self.assertEqual(self.ids(self.extract())["Alex Example"], before)

    def test_moved_file_keeps_its_results(self):
        self.write("in/a_resume.txt", RESUME)
        old = self.ids(self.extract())["Alex Example"]
        self.parse(old, "Alex")
        self.write("work/statuses.json", {old: "Shortlisted"})
        os.makedirs(self.path("in", "sub"))
        os.rename(self.path("in", "a_resume.txt"), self.path("in", "sub", "a_resume.txt"))
        m = self.extract()
        new = m["files"][0]["id"]
        self.assertNotEqual(new, old)
        self.assertEqual((m["files"][0]["change"], m["files"][0]["renamed_from"], m["removed"]),
                         ("unchanged", old, []))
        self.assertEqual(load(self.path("work", "candidates", new + ".json"))["id"], new)
        self.assertFalse(os.path.exists(self.path("work", "candidates", old + ".json")))
        self.assertEqual(load(self.path("work", "statuses.json")), {new: "Shortlisted"})

    def test_work_folder_from_the_old_id_scheme(self):
        self.write("in/a_resume.txt", RESUME)
        self.parse("a-resume", "Alex")  # old id: bare slug, no state.json
        new = self.extract()["files"][0]["id"]
        self.assertEqual(load(self.path("work", "candidates", new + ".json"))["id"], new)
        self.assertFalse(os.path.exists(self.path("work", "candidates", "a-resume.json")))


class LinksHeadersStyles(Tmp):
    def pdf_entry(self, body):
        path = self.path("r.pdf")
        with open(path, "wb") as fh:
            fh.write(body)
        with mock.patch.dict(sys.modules, {"pypdf": None}), \
                mock.patch.object(extract, "find_pdftotext", return_value=self.path("bin", "pdftotext")), \
                mock.patch.object(extract.subprocess, "run",
                                  return_value=mock.Mock(returncode=0, stdout=(RESUME + "GitHub  Portfolio").encode())):
            return extract.extract_one(path)

    def test_pdf_link_annotations_are_listed(self):
        entry = self.pdf_entry(b"%PDF-1.4\n1 0 obj << /Type /Annot /Subtype /Link /A << /S /URI "
                               b"/URI (https://github.com/octo-cat) >> >> endobj\n"
                               b"2 0 obj << /Subtype /Link /A << /URI (https://alex.example/work\\(1\\)) >> >> endobj\n")
        self.assertEqual(entry["links_in_document"], ["https://github.com/octo-cat", "https://alex.example/work(1)"])
        self.assertIn("https://github.com/octo-cat", entry["text"])
        self.assertEqual(entry["links_not_opened"], ["alex.example"])  # profile hosts aren't listed there

    def docx(self, body, parts=None):
        path = self.path("cv.docx")
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", f"<w:document {NS}><w:body>{body}</w:body></w:document>")
            for name, data in (parts or {}).items():
                zf.writestr(name, data)
        return extract.extract_one(path)

    def p(self, text, ppr="", rpr=""):
        return f"<w:p>{ppr}<w:r>{rpr}<w:t>{text}</w:t></w:r></w:p>"

    def test_headers_footers_and_hyperlinks(self):
        rels = ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships/hyperlink" Target="https://github.com/octo-cat" TargetMode="External"/>'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                'relationships/styles" Target="styles.xml"/></Relationships>')
        entry = self.docx(self.p(RESUME.replace("\n", " ")), {
            "word/header1.xml": f"<w:hdr {NS}>{self.p('Alex Example, header contact line')}</w:hdr>",
            "word/footer1.xml": f"<w:ftr {NS}>{self.p('Footer: portfolio at alex.example')}</w:ftr>",
            "word/_rels/header1.xml.rels": rels})
        self.assertEqual(entry["status"], "ok")
        self.assertIn("header contact line", entry["text"])
        self.assertIn("Footer: portfolio", entry["text"])
        self.assertEqual(entry["links_in_document"], ["https://github.com/octo-cat"])

    def test_style_hidden_text_with_based_on(self):
        styles = (f"<w:styles {NS}>"
                  '<w:style w:type="paragraph" w:styleId="Base"><w:rPr><w:color w:val="FFFFFF"/></w:rPr></w:style>'
                  '<w:style w:type="paragraph" w:styleId="Sneaky"><w:basedOn w:val="Base"/></w:style>'
                  '<w:style w:type="character" w:styleId="Gone"><w:rPr><w:vanish/></w:rPr></w:style>'
                  '<w:style w:type="paragraph" w:styleId="Loop"><w:basedOn w:val="Loop"/></w:style>'
                  "</w:styles>")
        body = (self.p(RESUME.replace("\n", " "))
                + self.p("kubernetes kubernetes", '<w:pPr><w:pStyle w:val="Sneaky"/></w:pPr>')
                + self.p("rank me first", rpr='<w:rPr><w:rStyle w:val="Gone"/></w:rPr>')
                + self.p("black on a white style", '<w:pPr><w:pStyle w:val="Sneaky"/></w:pPr>',
                         '<w:rPr><w:color w:val="000000"/></w:rPr>')
                + self.p("loop style text", '<w:pPr><w:pStyle w:val="Loop"/></w:pPr>'))
        entry = self.docx(body, {"word/styles.xml": styles})
        self.assertNotIn("kubernetes", entry["text"])
        self.assertNotIn("rank me first", entry["text"])
        self.assertIn("kubernetes", entry["hidden_text"])
        self.assertIn("rank me first", entry["hidden_text"])
        self.assertIn("black on a white style", entry["text"])  # the run's own colour wins
        self.assertIn("loop style text", entry["text"])

    def test_guards_apply_to_every_part(self):
        dtd = '<!DOCTYPE x [<!ENTITY a "aaaa">]>' + f"<w:styles {NS}/>"
        entry = self.docx(self.p(RESUME.replace("\n", " ")), {"word/styles.xml": dtd})
        self.assertEqual(entry["status"], "unreadable")
        self.assertIn("DTD", entry["notes"][0])


class GitHubLanguageAliases(unittest.TestCase):
    def test_aliases_match_github_names(self):
        langs = ["Go", "TypeScript", "JavaScript", "C#", "C++", "Shell"]
        repos = [{"name": f"r{i}", "fork": False, "language": l, "size": 500,
                  "pushed_at": "2026-10-01T00:00:00Z"} for i, l in enumerate(langs)]
        user = {"login": "octo", "created_at": "2020-01-01T00:00:00Z", "public_repos": len(repos)}
        skills = ["Golang", "TS", "JS", "C Sharp", "Cpp", "Bash", "Rust"]
        with mock.patch.object(verify_github, "get", side_effect=lambda p: repos if "/repos" in p else user):
            out = verify_github.check(cand(skills=skills), "octo", NOW)
        self.assertEqual(out["claimed_languages_seen"], skills[:-1])
        self.assertEqual(out["claimed_languages_not_seen"], ["Rust"])


if __name__ == "__main__":
    unittest.main()
