"""Role match counts what the resume says about a skill, not only that the word is there."""
import pytest
from unittest.mock import patch

JOB = ["Kubernetes", "Terraform", "AWS"]
EXPERT = {"skills": "Kubernetes, Terraform, AWS",
          "experience": ["SRE at Acme (2019-2024) - ran 40 Kubernetes clusters on AWS with Terraform"]}


async def _score(parsed, skills=JOB, github=None):
    from app.services.skill_matching.evidence_scorer import score_all_skills
    from app.services.skill_matching.section_embedder import extract_section_texts
    texts = extract_section_texts(parsed, github)
    embeddings = {k: [0.1] * 384 for k, v in texts.items() if v}
    with patch("app.services.embedding_service.generate_embedding", return_value=[0.1] * 384), \
         patch("app.services.embedding_service.cosine_similarity", return_value=0.3):  # unrelated text
        return {r["skill"]: r["score"] for r in await score_all_skills(skills, embeddings, texts)}


@pytest.mark.parametrize("line", [
    "Clerk at Acme - No experience with Kubernetes, Terraform or AWS",
    "Clerk at Acme - Interested in learning Kubernetes, Terraform and AWS",
    "Clerk at Acme. I have never used Kubernetes, Terraform or AWS.",
    "Clerk at Acme, eager to learn Kubernetes, Terraform and AWS",
    "Clerk at Acme. Kubernetes: none. Terraform (no experience). AWS: no exposure",
    "Clerk at Acme without any hands-on experience in Kubernetes, Terraform or AWS",
])
async def test_denied_or_wished_for_skills_score_nothing(line):
    assert set((await _score({"skills": "Excel", "experience": [line]})).values()) == {0.0}


@pytest.mark.parametrize("line", [
    "SRE at Acme - no downtime while moving 40 services to Kubernetes on AWS with Terraform",
    "SRE at Acme - not only ran Kubernetes on AWS but wrote every Terraform module",
    "SRE at Acme - not only used Kubernetes, AWS and Terraform but also maintained production clusters",
    "SRE at Acme - used machine learning to size Kubernetes clusters on AWS through Terraform",
    "SRE at Acme - cut costs without changing the Kubernetes, AWS and Terraform setup",
])
async def test_real_use_keeps_full_marks(line):
    assert set((await _score({"skills": ", ".join(JOB), "experience": [line]})).values()) == {10.0}


async def test_denial_covers_only_its_own_statement():
    scores = await _score({"skills": "Terraform", "experience": [
        "Engineer at Acme - No experience with Kubernetes, but built Terraform modules for AWS every week"]})
    assert scores["Kubernetes"] == 0 and scores["Terraform"] == 10 and scores["AWS"] > 6


async def test_pasted_skill_names_are_worth_no_more_than_the_skills_list():
    names = " ".join(JOB)
    pasted = await _score({"skills": names, "experience": [names], "projects": [{"name": names}]})
    listed = await _score({"skills": names})
    assert set(pasted.values()) == set(listed.values()) == {6.0}


async def test_extra_sections_never_lower_a_score():
    alone = await _score(EXPERT)
    more = await _score({**EXPERT, "projects": [{"name": "Chess clock", "description": "small mobile app"}]},
                        github={"cloneAnalysis": {"repoDetails": [{"repo": "dotfiles"}]}})
    assert set(alone.values()) == {10.0} and more == alone


async def test_short_forms_count_as_the_skill():
    line = "Engineer at Acme - shipped ML and NLP models to production, wrote REST services on K8s"
    asked = ["Machine Learning", "Natural Language Processing", "REST API", "Kubernetes"]
    assert set((await _score({"skills": "ML, NLP, REST, K8s", "experience": [line]}, asked)).values()) == {10.0}
    # The same letters as ordinary words, or with another meaning, don't
    line = "Nurse at Acme (RN) - looked after the rest of the ward, wrote my CV for a PG diploma"
    assert set((await _score({"skills": "Care", "experience": [line]}, ["REST API", "Computer Vision", "React Native", "PostgreSQL"])).values()) == {0.0}


@pytest.mark.parametrize("second", ["Used Terraform to provision production infrastructure",
                                    "built Terraform modules for production infrastructure"])
async def test_a_line_break_ends_a_denial(second):
    for parsed in ({"experience": ["Engineer at Acme\nNo experience with Kubernetes\n" + second]},
                   {"projects": [{"name": "Lab", "description": "No experience with Kubernetes\n" + second}]}):
        scores = await _score({"skills": "Excel", **parsed})
        assert scores["Kubernetes"] == 0 and scores["Terraform"] > 5


@pytest.mark.parametrize("entry", ["Clerk at Acme\nNo experience with\nKubernetes", "Clerk at Acme\nNo hands-on\nexperience with Kubernetes",
                                   "Clerk at Acme\nNo experience with Docker,\nKubernetes"])
async def test_a_wrapped_line_keeps_its_denial(entry):
    assert (await _score({"skills": "Excel", "experience": [entry]}))["Kubernetes"] == 0


async def test_a_list_of_short_forms_is_only_a_list():
    skills = ["Machine Learning", "Natural Language Processing", "Amazon Web Services", "Kubernetes"]
    short = await _score({"skills": "Excel", "experience": ["ML, NLP, AWS, K8s"]}, skills)
    full = await _score({"skills": "Excel", "experience": [", ".join(skills)]}, skills)
    assert short == full and max(short.values()) < 5


@pytest.mark.parametrize("line", [
    "SRE at Acme. Kubernetes (no experience), Terraform (used in production)",
    "SRE at Acme. Kubernetes: no experience, Terraform: five years in production",
    "SRE at Acme. Kubernetes - no experience, Terraform - five years in production",
])
async def test_a_denial_in_brackets_covers_only_the_skill_before_it(line):
    scores = await _score({"skills": "Terraform", "experience": [line]})
    assert scores["Kubernetes"] == 0 and scores["Terraform"] == 10


@pytest.mark.parametrize("line", ["Clerk at Acme (no experience with Kubernetes, Terraform or AWS)",
                                  "Clerk at Acme. Skills: no experience with Kubernetes, Terraform, AWS",
                                  "Clerk at Acme. (No experience) Kubernetes, Terraform, AWS"])
async def test_a_denied_list_stays_denied(line):
    assert set((await _score({"skills": "Excel", "experience": [line]})).values()) == {0.0}


@pytest.mark.parametrize("line", ["Deployed Kubernetes clusters", "Built Kubernetes operators", "Used Kubernetes daily"])
async def test_a_short_line_about_real_use_counts_in_full(line):
    assert (await _score({"skills": "Kubernetes", "experience": [line]}))["Kubernetes"] == 10
    assert (await _score({"skills": "Kubernetes", "projects": [{"description": line}]}))["Kubernetes"] == 10


@pytest.mark.parametrize("line", ["Tools: Kubernetes, Terraform, AWS", "Used Kubernetes, Terraform, AWS"])
async def test_a_list_with_a_label_is_only_a_list(line):
    assert max((await _score({"skills": "Excel", "experience": [line]})).values()) < 5


async def test_short_names_count_as_they_are_usually_written():
    lines = ["Built dbt models for production analytics", "Shipped iOS apps to the App Store", "Wrote gRPC services for payments"]
    asked = ["Data Build Tool", "iOS Swift Development", "gRPC Protocol Buffers"]
    assert set((await _score({"skills": "dbt, iOS, gRPC", "experience": lines}, asked)).values()) == {10.0}


async def test_title_and_company_do_not_turn_a_bare_list_into_evidence():
    job = {"title": "Software Engineer", "company": "Acme Industries"}
    bare = await _score({"skills": "Excel", "experience": [{**job, "description": "Kubernetes, Terraform, AWS"}]})
    assert bare == await _score({"skills": "Excel", "experience": ["Kubernetes, Terraform, AWS"]}) and max(bare.values()) < 5
    used = await _score({"skills": ", ".join(JOB), "experience": [{**job, "description": EXPERT["experience"][0]}]})
    assert set(used.values()) == {10.0}


async def test_a_job_title_that_names_the_skill_still_counts():
    for title, description in (("Senior Kubernetes Platform Engineer", None), ("Kubernetes Engineer", "Looked after the build servers")):
        entry = {"title": title, "company": "Acme", "description": description}
        assert (await _score({"skills": "Kubernetes", "experience": [entry]}))["Kubernetes"] == 10


@pytest.mark.parametrize("line", ["Deployed Kubernetes with no downtime using Terraform", "Moved to Kubernetes without data loss using Terraform",
                                  "Zero failed releases working with Terraform on Kubernetes"])
async def test_a_problem_that_did_not_happen_is_not_a_denial(line):
    assert (await _score({"skills": "Terraform", "experience": [line]}))["Terraform"] == 10


@pytest.mark.parametrize("line", ["I have not yet used Terraform at work", "Never really worked with Terraform in a team", "No production use of Terraform so far",
                                  "Haven't had the chance to use Terraform yet", "No longer using Terraform in any project", "Without ever having used Terraform before", "Never in production used Terraform"])
async def test_a_denial_with_words_in_between_still_counts(line):
    assert (await _score({"skills": "Excel", "experience": [line]}))["Terraform"] == 0
